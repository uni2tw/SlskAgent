import asyncio
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer
from server import Service, demo_rows, make_app


class PlaylistTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_survives_restart_and_new_recommendation(self):
        entered = asyncio.Event()

        async def hold(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        self.backend.download.side_effect = hold
        await self.batch(second=False)
        await asyncio.wait_for(entered.wait(), 1)
        await self.control("cancel", await self.transfers())
        await self.restart()
        await self.call("POST", self.sources, dict(recommendations=await self.search()))
        self.backend.download.assert_not_called()
        info = await self.track_info()
        self.assertEqual(info["download_status"], "cancelled")
        self.assertFalse(info["needs_new_sources"])

    async def test_agent_suppresses_local_errors(self):
        from slsk_search_py38 import StopFailed
        self.backend.download.side_effect = StopFailed("private local folder")
        await self.batch(second=False)
        await self.service.download_task
        await self.restart()
        info = await self.track_info()
        self.assertFalse(info["needs_new_sources"])
        self.assertNotIn("private local folder", json.dumps(info))
        self.assertTrue(info["requires_owner"])
        self.backend.download.assert_not_called()

    async def restart(self):
        await self.client.close()
        await self.start("restored.flac")

    async def track_info(self):
        return (await self.call("GET", self.pl))["tracks"][0]

    async def test_restore_active_and_queued_approval(self):
        entered = asyncio.Event()

        async def hold(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        self.backend.download.side_effect = hold
        ids = await self.batch()
        await asyncio.wait_for(entered.wait(), 1)
        prior = await self.transfers()
        await self.restart()
        await asyncio.wait_for(self.service.download_task, 2)
        calls = self.backend.download.await_args_list
        self.assertEqual([c.args[0]["candidate_id"] for c in calls], [ids[0], ids[3]])
        self.assertEqual([c.kwargs["track"] for c in calls], [4, 5])
        self.assertEqual([c.kwargs["folder"] for c in calls], ["週末", "週末"])
        self.assertEqual([t["download_id"] for t in await self.transfers()],
                         [t["download_id"] for t in prior])
        self.assertEqual((await self.track_info())["download_status"], "complete")
        await self.restart()
        self.backend.download.assert_not_called()

    async def test_restore_skips_exhausted_and_cancelled(self):
        entered = asyncio.Event()

        async def hold(row, **kwargs):
            if not entered.is_set():
                entered.set()
                raise IOError("unavailable")
            await asyncio.Event().wait()

        self.backend.download.side_effect = hold
        ids = await self.batch()
        await asyncio.wait_for(entered.wait(), 1)
        await self.control("cancel", (await self.transfers())[1:])
        await self.restart()
        await asyncio.wait_for(self.service.download_task, 2)
        self.backend.download.assert_awaited_once()
        self.assertEqual(self.backend.download.await_args.args[0]["candidate_id"], ids[1])
        self.assertEqual((await self.transfers())[1]["state"], "cancelled")

    async def test_agent_feedback_and_repair(self):
        await self.create()
        a = await self.search()
        self.backend.download.side_effect = [asyncio.TimeoutError(), IOError("private path")]
        await self.call("POST", self.sources, dict(recommendations=a[:2]))
        await self.service.download_task
        await self.restart()
        info = await self.track_info()
        self.assertEqual(info["download_status"], "failed")
        self.assertTrue(info["needs_new_sources"])
        self.assertNotIn("private path", json.dumps(info))
        self.assertNotIn("download_id", info)
        self.assertEqual([s["download_status"] for s in info["recommendations"]], ["timeout", "failed"])
        self.backend.download.assert_not_called()
        b = await self.search()
        await self.call("PUT", self.sources, dict(recommendations=b[:2]))
        self.backend.download.assert_not_called()
        repaired = await self.call("POST", self.sources, dict(recommendations=b[2:3]))
        self.assertEqual(repaired["download_action"], "requeued")
        await self.service.download_task
        await self.call("POST", self.sources, dict(recommendations=b[3:4]))
        self.backend.download.assert_awaited_once()
        self.assertEqual(self.backend.download.await_args.args[0]["candidate_id"], b[2]["candidate_id"])
        info = await self.track_info()
        self.assertEqual(info["download_status"], "complete")
        self.assertFalse(info["needs_new_sources"])

    async def test_live_fallback(self):
        from slsk_search_py38 import Progress
        await self.create()
        a = await self.search()
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold(row, **kwargs):
            if not entered.is_set():
                kwargs["on_progress"](Progress("DOWNLOADING", 1, 10, 1))
                entered.set()
                await release.wait()
                raise IOError("failed")
            return "ok.flac"

        self.backend.download.side_effect = hold
        await self.call("POST", self.sources, dict(recommendations=a[:1]))
        await asyncio.wait_for(entered.wait(), 1)
        info = await self.track_info()
        self.assertEqual((info["download_status"], info["received_bytes"]), ("active", 1))
        self.assertIsInstance(info["idle_seconds"], int)
        self.assertFalse(info["needs_new_sources"])
        await self.call("POST", self.sources, dict(recommendations=a[1:2]))
        self.assertEqual(self.backend.download.await_count, 1)
        release.set()
        await self.service.download_task
        self.assertEqual(self.backend.download.await_count, 2)
        self.assertEqual((await self.track_info())["download_status"], "complete")

    async def test_restart_repairs_sources_saved_while_disabled(self):
        await self.create()
        a = await self.search()
        self.backend.download.side_effect = IOError("failed")
        await self.call("POST", self.sources, dict(recommendations=a[:1]))
        await self.service.download_task
        # Simulate the previous release storing sources while its switch was off.
        with patch.object(self.service.review, "on_recommendation", return_value=None):
            await self.call("POST", self.sources, dict(recommendations=a[1:2]))
            await self.call("POST", self.tracks[1]+"/recommendations", dict(recommendations=a[2:3]))
        await self.restart()
        await self.service.download_task
        calls = self.backend.download.await_args_list
        self.assertEqual([c.args[0]["candidate_id"] for c in calls], [x["candidate_id"] for x in a[1:3]])
        await self.restart()
        self.backend.download.assert_not_called()

    async def test_second_pass_yields_to_new_source(self):
        from slsk_search_py38 import Progress, SourceWaiting
        entered, release = asyncio.Event(), asyncio.Event()
        await self.create()
        a = await self.search()

        async def waiting(row, **kw):
            if row["candidate_id"] != a[0]["candidate_id"]:
                return "fresh.flac"
            if kw["start_timeout"]:
                raise SourceWaiting(8)
            entered.set()
            await release.wait()
            kw["on_progress"](Progress("QUEUED", 0, 100, 0))
            return "unexpected.flac"

        self.backend.download.side_effect = waiting
        result = await self.call("POST", self.sources, dict(recommendations=a[:1]))
        self.assertEqual(result["download_action"], "queued")
        await asyncio.wait_for(entered.wait(), 1)
        result = await self.call("POST", self.sources, dict(recommendations=a[:2]))
        self.assertEqual((result["added_sources"], result["duplicate_sources"]), (1, 1))
        self.assertEqual(result["download_action"], "fallback_added")
        release.set()
        await asyncio.wait_for(self.service.download_task, 2)
        self.assertEqual((await self.transfers())[0]["saved"], "週末/fresh.flac")

    async def test_uncertain_publish_requires_owner(self):
        from slsk_search_py38 import Progress
        entered = asyncio.Event()

        async def publish(row, **kwargs):
            kwargs["on_progress"](Progress("PUBLISHING", 3, 3, 0))
            entered.set()
            await asyncio.Event().wait()

        self.backend.download.side_effect = publish
        await self.batch(second=False)
        await asyncio.wait_for(entered.wait(), 1)
        await self.restart()
        self.backend.download.assert_not_called()
        info = await self.track_info()
        self.assertEqual(info["download_status"], "failed")
        self.assertFalse(info["needs_new_sources"])
        self.assertIn("歸檔", (await self.transfers())[0]["error"])

    async def test_clear_does_not_recreate_completed_job(self):
        await self.create()
        a = await self.search()
        await self.call("POST", self.sources, dict(recommendations=a[:1]))
        await self.service.download_task
        await self.control("clear", await self.transfers())
        await self.restart()
        self.assertEqual(await self.transfers(), [])
        b = await self.search()
        result = await self.call("POST", self.sources, dict(recommendations=b[1:2]))
        self.assertEqual(result["download_action"], "cleared")
        self.backend.download.assert_not_called()
        item = dict(revision=result["revision"], candidate_id=a[0]["candidate_id"])
        await self.call("POST", "/review/downloads", dict(items=[item]), 202)
        await self.service.download_task
        self.backend.download.assert_awaited_once()

    async def test_auto_uses_metadata(self):
        await self.create()
        a = await self.search()
        path = self.tracks[1]+"/recommendations"
        await self.call("PATCH", self.tracks[1], dict(order=1200, suggested_filename="Sample"))
        self.backend.download.side_effect = [IOError("offline"), "ok.flac"]
        await self.call("PUT", path, dict(recommendations=a[1:3]))
        await self.service.download_task
        row, = await self.transfers()
        self.assertTrue(row["automatic"])
        self.assertEqual((row["track"], row["stem"], row["state"]), (1200, "Sample", "complete"))
        self.assertEqual(self.backend.download.await_count, 2)
        self.assertEqual([c.kwargs["folder"] for c in self.backend.download.await_args_list], ["週末"] * 2)
        self.assertEqual(row["saved"], "週末/ok.flac")

    async def test_auto_cancel_no_restart(self):
        await self.create()
        a = await self.search()
        entered = asyncio.Event()

        async def wait(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        self.backend.download.side_effect = wait
        body = dict(recommendations=a[:2])
        await self.call("POST", self.sources, body)
        await asyncio.wait_for(entered.wait(), 1)
        await self.control("cancel", await self.transfers())
        await self.service.download_task
        await self.control("clear", await self.transfers())
        await self.call("PUT", self.sources, dict(recommendations=[]))
        await self.call("POST", self.sources, body)
        self.assertEqual(await self.transfers(), [])
        self.backend.download.assert_awaited_once()

    async def test_duplicate_orders_and_append(self):
        numbers = [1, 2, 3, 3, 4, 4, 5, 6, 7, 7, 8, 10, 11]
        data = await self.call("POST", "/playlists", dict(name="清單", tracks=[
            dict(title=str(i), order=n) for i, n in enumerate(numbers)]), 201)
        tracks = data["tracks"]
        self.assertEqual(sorted(t["order"] for t in tracks), list(range(1, 14)))
        for n in set(numbers):
            self.assertEqual(tracks[numbers.index(n)]["order"], n)
        await self.call("PATCH", "/tracks/"+tracks[0]["track_id"], dict(order=2), 409)
        more = await self.call("POST", "/playlists/"+data["playlist_id"]+"/tracks",
                               dict(tracks=[dict(title="D", order=1), dict(title="E")]), 201)
        self.assertEqual([t["order"] for t in more["tracks"]], [14, 15])
        await self.create()
        self.assertEqual((await self.track_info())["order"], 1)

    async def test_single_retry_preserves_slot_after_restart(self):
        await self.create()
        a = await self.search()
        self.backend.download.side_effect = IOError("offline")
        row = await self.call("POST", self.tracks[2]+"/recommendations", dict(recommendations=a[:1]))
        await self.service.download_task
        await self.restart()
        item = dict(candidate_id=a[0]["candidate_id"], revision=row["revision"])
        await self.call("POST", "/review/downloads", dict(items=[item]), 202)
        await self.service.download_task
        self.assertEqual(self.backend.download.await_args.kwargs["track"], 3)

    async def test_disk_collision_keeps_missing_slots(self):
        await self.create()
        self.backend.directory = self.path.parent
        a = await self.search()
        await self.call("POST", self.sources, dict(recommendations=a[:1]))
        await self.service.download_task
        await self.control("clear", await self.transfers())
        folder = self.path.parent / "週末"
        folder.mkdir()
        original = folder / "01_old.FLAC"
        original.write_bytes(b"old")
        (folder / "04_unfinished.mp3.tmp").touch()
        row = (await self.call("GET", self.pl))["tracks"][0]
        item = dict(candidate_id=a[0]["candidate_id"], revision=row["revision"])
        await self.call("POST", "/review/downloads", dict(items=[item], start_number=1), 409)
        await self.call("POST", "/review/downloads", dict(items=[item]), 202)
        await self.service.download_task
        self.assertEqual(self.backend.download.await_args.kwargs["track"], 4)
        self.assertEqual(original.read_bytes(), b"old")

    async def test_legacy_number_reservations(self):
        for expected in (1, 2, 3):
            a = await self.search()
            path = "/searches/"+a[0]["candidate_id"].split("-")[0]+"/recommendation"
            body = dict(candidate_id=None, reason="missing", playlist="週末")
            if expected < 3:
                body.update(suggested_order=1)
            for _ in range(2):
                result = await self.call("POST", path, body)
                self.assertEqual(result["suggested_order"], expected)

    async def test_auto_legacy(self):
        a = await self.search()
        path = "/searches/"+a[0]["candidate_id"].split("-")[0]+"/recommendation"
        await self.call("POST", path, dict(candidate_id=None, reason="missing"))
        self.assertEqual(await self.transfers(), [])
        self.backend.download.return_value = "ok.flac"
        for _ in range(2):
            await self.call("POST", path, dict(candidate_id=a[0]["candidate_id"], reason="ok"))
        await self.service.download_task
        self.backend.download.assert_awaited_once()
        self.assertIsNone((await self.transfers())[0]["track"])
        self.assertIsNone(self.backend.download.await_args.kwargs["folder"])
        self.assertEqual((await self.transfers())[0]["saved"], "ok.flac")

    async def batch(self, strategy="speed", second=True):
        await self.create()
        candidates = await self.search()
        # Two preferred FLAC peers and one MP3, followed by a separate track.
        flacs = [c for c in candidates if self.service.job(c["candidate_id"][:12])["rows"][
            c["candidate_id"]]["file"].endswith(".flac")]
        mp3 = next(c for c in candidates if c not in flacs)
        groups = [[flacs[0], mp3, flacs[1]]]
        if second:
            groups.append([flacs[2]])
        items = []
        for path, group in zip(self.tracks, groups):
            with patch.object(self.service.review, "on_recommendation", return_value="cleared"):
                row = await self.call("POST", path+"/recommendations", dict(recommendations=group))
            items.append(dict(revision=row["revision"], candidate_id=group[0]["candidate_id"],
                              fallback_ids=[c["candidate_id"] for c in group[1:]]))
        self.body = dict(items=items, strategy=strategy, start_number=4)
        await self.call("POST", "/review/downloads", self.body, 202)
        return [c["candidate_id"] for group in groups for c in group]

    async def transfers(self):
        return (await self.call("GET", "/review/items"))["transfers"]

    async def control(self, action, rows, **kw):
        body = dict(action=action, ids=[r["download_id"] for r in rows])
        return await self.call("POST", "/review/downloads/control", body, **kw)

    async def test_folder_history_restart_rename_and_clear(self):
        self.backend.download.return_value = "01_A.flac"
        await self.batch(second=False)
        await self.service.download_task
        first, = await self.transfers()
        self.assertEqual((first["folder"], first["saved"], first["state"]),
                         ("週末", "週末/01_A.flac", "complete"))
        self.assertGreater(first["completed_at"], 0)
        # Rename before restarting; later tracks still belong to original folder.
        await self.call("PATCH", self.pl, dict(name="改名後"))
        await self.client.close()
        await self.start()
        self.assertEqual(await self.transfers(), [first])
        self.backend.download.return_value = "02_B.flac"
        new = await self.search()
        row = await self.call("POST", self.tracks[1]+"/recommendations",
                              dict(recommendations=[new[1]]))
        self.assertEqual(row["download_action"], "queued")
        await self.service.download_task
        rows = await self.transfers()
        self.assertEqual(rows[1]["saved"], "週末/02_B.flac")
        self.assertEqual(self.backend.download.await_args.kwargs["folder"], "週末")
        # Clearing is independent of the underlying audio file and folder map.
        root = self.path.parent / "downloads"
        (root / "週末").mkdir(parents=True)
        file = root / rows[0]["saved"]
        file.write_bytes(b"test")
        await self.control("clear", [rows[0]])
        self.assertEqual(file.read_bytes(), b"test")
        await self.client.close()
        await self.start()
        self.assertEqual(await self.transfers(), [rows[1]])
        self.assertEqual(self.service.store.db.execute(
            "SELECT folder FROM playlist_folders").fetchone()[0], "週末")

    async def test_clear_playlist_does_not_remove_folder_or_history(self):
        self.backend.download.return_value = "A.flac"
        await self.batch(second=False)
        await self.service.download_task
        prior, = await self.transfers()
        state = await self.call("GET", "/review/items")
        await self.call("POST", "/review/clear", dict(snapshot=state["snapshot"],
                                                     playlist_id=prior["playlist_id"]))
        self.assertEqual(await self.transfers(), [prior])
        self.assertEqual(self.service.store.db.execute(
            "SELECT folder FROM playlist_folders").fetchone()[0], "週末")

    async def test_short_pass_and_retry(self):
        from slsk_search_py38 import SourceWaiting
        self.backend.download.side_effect = [SourceWaiting(25), SourceWaiting(4),
                                             SourceWaiting(), "next.flac", "first.mp3"]
        ids = await self.batch()
        await self.service.download_task
        calls = self.backend.download.await_args_list
        self.assertEqual([c.args[0]["candidate_id"] for c in calls], ids + [ids[1]])
        self.assertEqual([c.kwargs["start_timeout"] for c in calls], [15]*4 + [None])
        self.assertEqual([c.kwargs["track"] for c in calls], [4, 4, 4, 5, 4])
        self.assertEqual([t["state"] for t in await self.transfers()], ["complete"]*2)

    async def test_format_preference(self):
        from slsk_search_py38 import SourceWaiting
        self.backend.download.side_effect = [SourceWaiting(1), IOError("offline"),
                                             IOError("failed"), "last.mp3"]
        ids = await self.batch("format", False)
        await self.service.download_task
        calls = self.backend.download.await_args_list
        self.assertEqual([c.args[0]["candidate_id"] for c in calls], [ids[0], ids[2], ids[0], ids[1]])
        self.assertEqual([c.kwargs["start_timeout"] for c in calls], [15, 15, None, 15])

    async def test_order_strategy(self):
        self.backend.download.side_effect = [IOError("offline"), "ok.mp3"]
        await self.batch("order", False)
        await self.service.download_task
        self.assertEqual([c.kwargs["start_timeout"] for c in self.backend.download.await_args_list],
                         [None, None])

    async def test_cancel_and_clear(self):
        entered = asyncio.Event()

        async def hold(row, **kw):
            if kw["track"] == 4:
                entered.set()
                await asyncio.Event().wait()
            return "ok.flac"

        self.backend.download.side_effect = hold
        await self.batch()
        await asyncio.wait_for(entered.wait(), 1)
        rows = await self.transfers()
        await self.control("cancel", rows, key="agent", status=401)
        self.assertEqual((await self.control("clear", rows))["affected"], 0)
        await self.control("cancel", rows[:1])
        await asyncio.wait_for(self.service.download_task, 1)
        self.assertEqual(self.backend.download.await_count, 2)
        self.assertEqual([t["state"] for t in await self.transfers()], ["cancelled", "complete"])
        await self.control("clear", rows)
        self.assertFalse(await self.transfers())
        self.assertEqual(len((await self.call("GET", self.pl))["tracks"]), 3)
        self.backend.download.side_effect = None
        self.backend.download.return_value = "again.flac"
        await self.call("POST", "/review/downloads", self.body, 202)
        await self.service.download_task
        self.assertEqual((await self.control("clear", rows))["affected"], 0)

    async def test_cancel_all_deferred(self):
        from slsk_search_py38 import SourceWaiting
        entered = asyncio.Event()

        async def hold(row, **kw):
            if kw["track"] == 4:
                raise SourceWaiting(2)
            entered.set()
            await asyncio.Event().wait()

        self.backend.download.side_effect = hold
        await self.batch()
        await asyncio.wait_for(entered.wait(), 1)
        rows = await self.transfers()
        self.assertEqual(rows[0]["state"], "deferred")
        await self.control("cancel", rows)
        await asyncio.wait_for(self.service.download_task, 1)
        self.assertEqual([t["state"] for t in await self.transfers()], ["cancelled"]*2)
        self.assertEqual(self.backend.download.await_count, 4)

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/"state.sqlite3"
        await self.start()

    async def start(self, saved=None):
        self.backend = AsyncMock()
        self.backend.download.return_value = saved or "ok.flac"
        self.backend.search.return_value = demo_rows()
        self.service = Service(self.backend, False)
        self.client = TestClient(TestServer(make_app(self.service, "agent", "owner", self.path)))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def call(self, method, path, body=None, status=200, key=None):
        key = key or ("owner" if path.startswith("/review") else "agent")
        res = await self.client.request(method, path, headers={"Authorization": "Bearer "+key}, json=body)
        data = await res.json()
        self.assertEqual(res.status, status, str(data)[:200])
        return data

    async def create(self):
        data = await self.call("POST", "/playlists", dict(name="週末", tracks=[
            dict(title=s) for s in ("A", "B", "C")]), 201)
        self.pl = "/playlists/"+data["playlist_id"]
        self.tracks = ["/tracks/"+t["track_id"] for t in data["tracks"]]
        self.sources = self.tracks[0]+"/recommendations"

    async def search(self):
        s = await self.call("POST", "/searches", {"query": "Blue Sky"}, 202)
        await self.service.task
        data = await self.call("GET", "/searches/"+s["search_id"])
        return [dict(candidate_id=r["candidate_id"], reason="ok", priority=i+1)
                for i, r in enumerate(data["candidates"])]

    async def test_fill_after_restart(self):
        await self.create()
        a = await self.search()
        await self.call("POST", self.sources, dict(recommendations=[a[0]]))
        before = (await self.call("GET", self.pl))["tracks"]
        self.assertEqual((await self.call("GET", "/playlists"))[0]["missing"], 2)
        await self.client.close()
        await self.start()
        await self.call("PATCH", self.tracks[1], dict(title="日文原名", artist="花耶"))
        for i in (1, 2):
            new = await self.search()
            await self.call("POST", self.tracks[i]+"/recommendations", dict(recommendations=[new[i]]))
        after = (await self.call("GET", self.pl))["tracks"]
        self.assertEqual(before[0], after[0])
        self.assertEqual(after[1]["title"], "日文原名")
        self.assertEqual((await self.call("GET", "/playlists"))[0]["missing"], 0)
        await self.service.download_task
        self.assertEqual(self.backend.download.await_count, 2)

    async def test_append_replace_and_expiry(self):
        await self.create()
        a, b = await self.search(), await self.search()
        payload = dict(recommendations=[a[2], b[0], b[2]])
        first = await self.call("POST", self.sources, payload)
        self.assertEqual([x["priority"] for x in first["recommendations"]], [1, 3])
        again = await self.call("POST", self.sources, payload)
        self.assertEqual(first["revision"], again["revision"])
        self.assertEqual(again["download_action"], "duplicate")
        self.assertEqual((again["added_sources"], again["duplicate_sources"]), (0, 3))
        self.service.jobs.clear()
        await self.call("POST", self.sources, dict(recommendations=[a[3]]), 404)
        await self.call("PUT", self.sources, dict(recommendations=[a[2]], revision="stale"), 409)
        result = await self.call("PUT", self.sources, dict(recommendations=[a[2]], revision=first["revision"]))
        self.assertEqual(len(result["recommendations"]), 1)
        cleared = await self.call("PUT", self.sources, dict(recommendations=[]))
        self.assertEqual(cleared["status"], "missing")
        self.assertFalse(any(r.get("file") for r in (await self.call("GET", "/review/items"))["items"]))

    async def test_edits_and_delete(self):
        await self.create()
        await self.call("POST", "/playlists", dict(name="週末", tracks=[dict(title="A")]), 409)
        await self.call("PATCH", self.pl, dict(name="新歌"))
        await self.call("POST", self.pl+"/tracks", dict(tracks=[dict(title="D"), {}]), 400)
        await self.call("POST", self.pl+"/tracks", dict(tracks=[dict(title="D")]), 201)
        result = await self.call("GET", self.pl)
        self.assertEqual(result["name"], "新歌")
        self.assertEqual(len(result["tracks"]), 4)
        old = await self.call("GET", "/review/items")
        delete = dict(snapshot=old["snapshot"], playlist_id=result["playlist_id"])
        await self.call("PATCH", self.tracks[0], dict(order=9, suggested_filename="Song"))
        await self.call("POST", "/review/clear", delete, 409)
        delete.update(snapshot=(await self.call("GET", "/review/items"))["snapshot"])
        await self.call("POST", "/review/clear", delete, 401, key="agent")
        await self.call("POST", "/review/clear", delete)
        self.assertEqual(await self.call("GET", "/playlists"), [])

    async def test_approval(self):
        await self.create()
        a = await self.search()
        with patch.object(self.service.review, "on_recommendation", return_value="cleared"):
            track = await self.call("POST", self.sources, dict(recommendations=a[:2]))
        item = dict(revision=track["revision"], candidate_id=a[0]["candidate_id"])
        await self.call("POST", "/review/downloads", dict(items=[dict(item, fallback_ids=[
            a[2]["candidate_id"]])]), 409)
        self.backend.download.side_effect = [IOError("offline"), IOError("offline"), "ok.mp3"]
        await self.call("POST", "/review/downloads", dict(items=[item]), 202)
        await self.service.download_task
        self.assertEqual(self.backend.download.await_count, 1)
        item["fallback_ids"] = [a[1]["candidate_id"]]
        await self.call("POST", "/review/downloads", dict(items=[item], start_number=2), 202)
        await self.service.download_task
        t = (await self.call("GET", "/review/items"))["transfers"][0]
        self.assertEqual(t["state"], "complete")
        self.assertEqual(t["candidate_id"], a[1]["candidate_id"])
        self.assertEqual(len(t["attempts"]), 1)
        self.assertTrue(t["target"].startswith("02_"))

    async def test_legacy_migration(self):
        await self.client.close()
        self.path.unlink()
        db = sqlite3.connect(str(self.path))
        db.execute("CREATE TABLE recommendations(id INTEGER PRIMARY KEY,sid TEXT UNIQUE,revision TEXT UNIQUE,payload TEXT)")
        for i in ("1", "2"):
            r = dict(search_id=i, revision=i, query="舊歌", reason="舊推薦", created_at=123, candidate_id=None)
            if i == "1":
                r.update(demo_rows()[0], candidate_id="1-1", playlist="舊歌單")
            db.execute("INSERT INTO recommendations(sid,revision,payload) VALUES(?,?,?)", (i,i,json.dumps(r)))
        db.commit()
        db.close()
        await self.start()
        await self.service.download_task
        self.backend.download.assert_awaited_once()
        lists = await self.call("GET", "/playlists")
        self.assertEqual({x["name"] for x in lists}, {"未分類", "舊歌單"})
        await self.client.close()
        await self.start()
        self.assertEqual(await self.call("GET", "/playlists"), lists)
        self.backend.download.assert_not_called()
