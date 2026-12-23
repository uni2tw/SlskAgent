import asyncio
import unittest
from unittest.mock import AsyncMock, patch
from aiohttp.test_utils import TestClient, TestServer
from types import SimpleNamespace
from server import startup, Service, make_app, demo_rows


class ReviewTests(unittest.IsolatedAsyncioTestCase):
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
                self.assertEqual(await self.submit(row), 202)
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
