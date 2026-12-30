import asyncio
import unittest
from unittest.mock import AsyncMock, patch
from aiohttp.test_utils import TestClient, TestServer
from types import SimpleNamespace
from server import startup, Service, make_app, demo_rows


class ReviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_playlist_recommendation(self):
        row = await self.create()
        endpoint = "/searches/" + row["search_id"]
        payload = dict(candidate_id=row["candidate_id"], reason="符合", playlist="本週",
                       suggested_order=3, suggested_filename="曲名: Live - 歌手.mp3")
        for bad in (dict(suggested_order=True), dict(suggested_order=0),
                    dict(suggested_order=10000), dict(suggested_filename=".."),
                    dict(playlist=""), dict(download=True), dict(suggested_filename="曲"*80)):
            res = await self.client.post(endpoint+"/recommendation", headers=self.agent,
                                         json=dict(payload, **bad))
            self.assertEqual(res.status, 400)
        res = await self.client.post(endpoint+"/recommendation", headers=self.agent, json=payload)
        payload["suggested_filename"] = "曲名_ Live - 歌手"
        self.assertEqual((await res.json())["download_action"], "duplicate")
        pub = await (await self.client.get(endpoint, headers=self.agent)).json()
        self.assertEqual(pub["recommendation"], payload)
        fresh = (await self.listing())["items"][0]
        for key, value in payload.items():
            self.assertEqual(fresh[key], value)
        self.assertEqual(await self.submit(row), 409)
        self.backend.download.assert_not_called()

    async def test_manual_filename(self):
        first, second = await self.create(), await self.create(1)
        items = [dict(candidate_id=r["candidate_id"], revision=r["revision"],
                      filename="手動修改") for r in (first, second)]
        for bad in ("../x", "C:\\temp", "NUL", "x.mp3", "a.", "x\n", 42):
            items[1]["filename"] = bad
            res = await self.client.post("/review/downloads", headers=self.owner, json=dict(items=items))
            self.assertEqual(res.status, 400)
        self.assertEqual((await self.listing())["transfers"], [])
        items[1]["filename"] = None
        res = await self.client.post("/review/downloads", headers=self.owner, json=dict(items=items))
        self.assertEqual(res.status, 202)
        await self.service.download_task
        calls = self.backend.download.await_args_list
        self.assertEqual(calls[0].kwargs["stem"], "手動修改")
        self.assertIsNone(calls[1].kwargs["stem"])
        self.assertEqual((await self.listing())["transfers"][0]["target"], "手動修改.flac")

    async def test_full_batch_chinese_names(self):
        rows = [dict(candidate_id=str(i), revision=str(i), user="sample", file=str(i)+".mp3",
                     size=1) for i in range(50)]
        items = [dict(candidate_id=r["candidate_id"], revision=r["revision"], filename="歌"*70)
                 for r in rows]
        with patch.object(self.service.store, "items", return_value=rows):
            res = await self.client.post("/review/downloads", headers=self.owner,
                                         json=dict(items=items, start_number=1))
        self.assertEqual(res.status, 202)
        await self.service.download_task
        self.assertEqual(self.backend.download.await_count, 50)

    async def test_complete_with_search_size_warning(self):
        from slsk_search_py38 import Progress

        async def download(row, on_progress, **kwargs):
            on_progress(Progress("COMPLETE", 123, 123, 0, "大小與搜尋紀錄不同"))
            return "song.flac"

        self.backend.download.side_effect = download
        row = await self.create()
        self.assertEqual(await self.submit(row), 202)
        await self.service.download_task
        transfer = (await self.listing())["transfers"][0]
        self.assertEqual(transfer["state"], "complete")
        self.assertEqual(transfer["received"], 123)
        self.assertEqual(transfer["saved"], "song.flac")
        self.assertEqual(transfer["warning"], "大小與搜尋紀錄不同")
        self.assertEqual(await self.submit(row), 409)

    async def test_track_order(self):
        first, second = await self.create(), await self.create(1)
        items = [dict(candidate_id=r["candidate_id"], revision=r["revision"])
                 for r in (second, first)]
        for start in (False, -1, 0, 1.5, 1000, "2", 8):
            resp = await self.client.post("/review/downloads", headers=self.owner,
                                          json=dict(items=items, start_number=start))
            self.assertEqual(resp.status, 202 if start == 8 and type(start) is int else 400)
        await self.service.download_task
        self.assertEqual([c.kwargs["track"] for c in self.backend.download.await_args_list], [8, 9])
        self.assertEqual([x["target"] for x in (await self.listing())["transfers"]],
                         ["08_" + second["track_name"], "09_" + first["track_name"]])

    async def test_local_names(self):
        from aioslsk.naming import DefaultNamingStrategy, NumberDuplicateStrategy, chain_strategies
        from slsk_search_py38 import SlskSearcher, track_name
        rules = [DefaultNamingStrategy(), NumberDuplicateStrategy()]
        searcher = SlskSearcher(base=self.tmp, allow_download=True)
        async def download(user, remote):
            folder, name = chain_strategies(rules, remote, str(searcher.directory))
            local = searcher.directory / name
            self.assertTrue(name.endswith(".part"))
            self.assertEqual(local.stat().st_size, 0)
            with local.open("ab") as f:
                f.write(b"test")
            return SimpleNamespace(local_path=local, filesize=4, bytes_transfered=4, is_finalized=lambda: True,
                                   state=SimpleNamespace(VALUE=SimpleNamespace(name="COMPLETE")))
        searcher.client = SimpleNamespace(shares=SimpleNamespace(naming_strategies=rules),
                                          transfers=SimpleNamespace(download=download))
        for track, remote, expected in [(1, "03_song1.mp3", "01_song1.mp3"),
                                        (2, "07_song2.mp3", "02_song2.mp3"),
                                        (1, "03_song1.mp3", "01_song1 (1).mp3"),
                                        (None, "03_song1.mp3", "03_song1.mp3")]:
            path = await searcher.download(dict(user="test", file="Album\\" + remote, size=4), track=track)
            self.assertEqual(path.name, expected)
            self.assertEqual(len(rules), 2)
        for n, expected in [(None, "歌曲 - 歌手.FLAC"), (1, "01_歌曲 - 歌手.FLAC"),
                            (1, "01_歌曲 - 歌手 (1).FLAC")]:
            path = await searcher.download(dict(user="test", file="07_song.FLAC", size=4),
                                           track=n, stem="歌曲 - 歌手")
            self.assertEqual(path.name, expected)
        self.assertEqual(track_name("1984 - Song.FLAC"), "1984 - Song.FLAC")
        self.assertEqual(track_name("01. 歌曲.FLAC"), "歌曲.FLAC")

    async def asyncSetUp(self):
        import tempfile
        from pathlib import Path
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.backend = AsyncMock()
        self.backend.search.return_value = demo_rows()
        self.backend.download.return_value = "Blue Sky.flac"
        self.service = Service(self.backend, False)
        self.client = TestClient(TestServer(make_app(self.service, "agent", "owner")))
        await self.client.start_server()
        self.owner = {"Authorization": "Bearer owner"}
        self.agent = {"Authorization": "Bearer agent"}

    async def asyncTearDown(self):
        await self.client.close()

    async def listing(self):
        return await (await self.client.get("/review/items", headers=self.owner)).json()

    async def create(self, i=0):
        r = await self.client.post("/searches", headers=self.agent, json={"query": "Blue Sky"})
        sid = (await r.json())["search_id"]
        await self.service.task
        pub = self.service.job(sid)["public"]
        cid = pub["candidates"][i]["candidate_id"] if i is not None else None
        # Seed a saved recommendation for tests of the owner's manual controls.
        with patch.object(self.service.review, "on_recommendation", return_value="cleared"):
            r = await self.client.post("/searches/"+sid+"/recommendation", headers=self.agent,
                                   json={"candidate_id": cid, "reason": "test"})
        self.assertEqual(r.status, 200)
        return (await self.listing())["items"][0]

    async def submit(self, *rows):
        items = [dict(candidate_id=r["candidate_id"], revision=r["revision"]) for r in rows]
        return (await self.client.post("/review/downloads", json=dict(items=items), headers=self.owner)).status

    async def test_separate_access(self):
        for path in ("/recommendations", "/recommendations/"):
            self.assertEqual((await self.client.get(path)).status, 200)
        for h in ({}, self.agent):
            self.assertEqual((await self.client.get("/review/items", headers=h)).status, 401)
            self.assertEqual((await self.client.post("/review/downloads", headers=h, json={})).status, 401)
        with self.assertRaises(ValueError):
            make_app(self.service, "agent", "agent")

    async def test_manual_batch(self):
        first, second = await self.create(), await self.create(1)
        self.backend.download.assert_not_called()
        self.assertEqual(await self.submit(first, second), 202)
        await self.service.download_task
        self.assertEqual(self.backend.download.await_count, 2)
        self.assertEqual([x["state"] for x in (await self.listing())["transfers"]], ["complete"]*2)
        self.assertEqual(await self.submit(first), 409)

    async def test_stale_batch_rejected(self):
        first, second = await self.create(), await self.create(1)
        await self.client.post("/searches/"+second["search_id"]+"/recommendation", headers=self.agent,
                               json={"candidate_id": second["candidate_id"], "reason": "changed"})
        self.assertEqual(await self.submit(first, second), 409)
        self.service.job(first["search_id"])["created"] -= 1810
        self.service.prune()
        self.assertEqual(await self.submit(first), 202)
        await self.service.download_task
        self.backend.download.assert_awaited_once()

    async def test_null_and_duplicate(self):
        self.assertEqual(await self.submit(await self.create(None)), 409)
        self.assertEqual(await self.submit(await self.create(), await self.create()), 409)
        self.backend.download.assert_not_called()

    async def test_continue_and_retry(self):
        first, second = await self.create(), await self.create(1)
        self.backend.download.side_effect = [IOError("offline"), "sample.mp3", "sample.flac"]
        self.assertEqual(await self.submit(first, second), 202)
        await self.service.download_task
        self.assertEqual([x["state"] for x in (await self.listing())["transfers"]], ["failed","complete"])
        self.assertEqual(await self.submit(first), 202)
        await self.service.download_task
        self.assertEqual(self.backend.download.await_count, 3)

    async def test_default_startup_without_console(self):
        with patch("server.BASE", self.tmp), patch("server.read_key", side_effect=["agent", "owner"]), \
                patch("server.sys.stdin", None), patch("server.SlskSearcher") as factory:
            factory.return_value.__aenter__.return_value = self.backend
            app = await startup(SimpleNamespace(demo=False))
            factory.assert_called_once_with(allow_download=True)
            async with TestClient(TestServer(app)) as c:
                r = await c.get("/review/items", headers=self.owner)
                self.assertTrue((await r.json())["enabled"])
                self.backend.download.assert_not_called()

    async def test_simulation(self):
        self.service.demo = True
        self.assertEqual(await self.submit(await self.create()), 202)
        await self.service.download_task
        self.backend.download.assert_not_called()
        self.assertEqual((await self.listing())["transfers"][0]["state"], "simulated")

    async def test_restart_restore_and_download(self):
        path = self.tmp / "state.sqlite3"
        await self.client.close()
        for attempt in range(2):
            self.service = Service(self.backend, False)
            self.client = TestClient(TestServer(make_app(self.service, "agent", "owner", path)))
            await self.client.start_server()
            if not attempt:
                row = await self.create()
                await self.client.close()
            else:
                self.assertEqual((await self.listing())["items"], [row])
                self.assertEqual(await self.submit(row), 409)
                await self.service.download_task
                self.backend.download.assert_awaited_once()

    async def test_clear_and_concurrent_change(self):
        first = await self.create()
        old = (await self.listing())["snapshot"]
        other = await self.create(None)
        async def clear(payload):
            return (await self.client.post("/review/clear", headers=self.owner, json=payload)).status
        self.assertEqual(await clear({"snapshot": old}), 409)
        self.assertEqual(await clear({"revisions": [other["revision"], "stale"]}), 409)
        self.assertEqual(len((await self.listing())["items"]), 2)
        self.assertEqual(await clear({"revisions": [first["revision"]]}), 200)
        self.assertEqual(await self.submit(first), 409)
        self.assertNotIn("recommendation", self.service.job(first["search_id"])["public"])
        self.assertEqual(await clear({"snapshot": (await self.listing())["snapshot"]}), 200)
        self.assertEqual((await self.listing())["items"], [])

    async def test_session(self):
        for route in ("session", "clear", "logout"):
            resp = await self.client.post("/review/"+route, headers=self.agent, json={})
            self.assertEqual(resp.status, 401)
        resp = await self.client.post("/review/session", headers=self.owner, json={"secure": False})
        cookie = resp.cookies["slsk_session"]
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Strict")
        self.assertEqual(int(cookie["max-age"]), 2592000)
        headers = {"Cookie": "slsk_session="+cookie.value}
        self.assertEqual((await self.client.get("/review/items", headers=headers)).status, 401)
        headers["X-Slsk-Review"] = "1"
        self.assertEqual((await self.client.get("/review/items", headers=headers)).status, 200)
        self.assertEqual((await self.client.post("/review/session", headers=headers, json={"secure":False})).status, 401)
        self.assertEqual((await self.client.post("/review/logout", headers=headers, json={})).status, 200)
        self.assertEqual((await self.client.get("/review/items", headers=headers)).status, 401)
