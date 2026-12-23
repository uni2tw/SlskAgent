import asyncio
import unittest
from unittest.mock import AsyncMock
from aiohttp.test_utils import TestClient, TestServer
from server import Service, make_app, demo_rows


class ReviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.backend = AsyncMock()
        self.backend.search.return_value = demo_rows()
        self.backend.download.return_value = "Blue Sky.flac"
        self.service = Service(self.backend, False)
        self.client = TestClient(TestServer(make_app(self.service, "agent", "owner", True)))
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
            make_app(self.service, "agent", "agent", True)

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
        self.assertEqual(await self.submit(first), 409)
        self.backend.download.assert_not_called()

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

    async def test_disabled(self):
        async with TestClient(TestServer(make_app(self.service,"agent","owner"))) as c:
            r = await c.post("/review/downloads", headers=self.owner, json={"items":[]})
            self.assertEqual(r.status, 403)

    async def test_simulation(self):
        self.service.demo = True
        self.assertEqual(await self.submit(await self.create()), 202)
        await self.service.download_task
        self.backend.download.assert_not_called()
        self.assertEqual((await self.listing())["transfers"][0]["state"], "simulated")
