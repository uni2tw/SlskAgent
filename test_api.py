import asyncio
import unittest
from unittest.mock import AsyncMock
from aiohttp.test_utils import TestClient, TestServer
from server import Service, make_app, demo_rows, prepare


class API(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.backend = AsyncMock()
        self.backend.allow_download = True
        self.backend.download.return_value = "ok.flac"
        self.backend.search.return_value = demo_rows()
        self.s = Service(self.backend, False)
        self.http = TestClient(TestServer(make_app(self.s, "test")))
        await self.http.start_server()
        self.headers = {"Authorization": "Bearer test"}

    async def asyncTearDown(self):
        await self.http.close()

    async def post(self, path, data):
        return await self.http.post("/searches"+path, headers=self.headers, json=data)

    async def search(self, q="Blue Sky"):
        resp = await self.post("", dict(query=q, artist="Sample Band", title="Blue Sky"))
        self.assertEqual(resp.status, 202)
        sid = (await resp.json())["search_id"]
        await self.s.task
        return await (await self.http.get("/searches/"+sid, headers=self.headers)).json()

    async def test_auth(self):
        self.assertEqual((await self.http.post("/searches", json={})).status, 401)

    async def test_no_download_api(self):
        self.assertEqual((await self.post("/download", {})).status, 405)
        self.assertEqual((await self.post("", dict(query="x", download=True))).status, 400)

    async def test_rank(self):
        self.assertTrue((await self.search())["candidates"][0]["filename"].endswith(".flac"))
        self.assertIn("Live", (await self.search("Blue Sky Live"))["candidates"][0]["filename"])

    async def test_empty(self):
        self.backend.search.return_value = []
        data = await self.search()
        self.assertEqual(data["total"], 0)
        r = await self.post("/"+data["search_id"]+"/recommendation",
                            dict(candidate_id=None, reason="沒有合適結果"))
        self.assertEqual(r.status, 200)

    async def test_approval(self):
        data = await self.search()
        cid = data["candidates"][0]["candidate_id"]
        payload = dict(candidate_id=cid, reason="符合")
        other = await self.search()
        self.assertEqual((await self.post("/"+other["search_id"]+"/recommendation", payload)).status, 400)
        result = await self.post("/"+data["search_id"]+"/recommendation", payload)
        self.assertEqual((await result.json())["download_action"], "queued")
        await self.s.download_task
        self.backend.download.assert_awaited_once()

    async def test_console_still_requires_confirmation(self):
        data = await self.search()
        cid = data["candidates"][0]["candidate_id"]
        self.s.console(cid)
        self.backend.download.assert_not_called()
        self.s.console("YES")
        await self.s.download_task
        self.backend.download.assert_awaited_once()
        self.assertEqual(self.backend.download.call_args[0][0], demo_rows()[0])

    async def test_expire(self):
        data = await self.search()
        cid = data["candidates"][0]["candidate_id"]
        self.s.console(cid)
        self.s.jobs[data["search_id"]]["created"] -= 2000
        self.s.console("YES")
        self.backend.download.assert_not_called()

    async def test_demo(self):
        self.s.demo = True
        data = await self.search()
        self.s.console(data["candidates"][0]["candidate_id"])
        self.s.console("YES")
        self.backend.download.assert_not_called()
        self.backend.search.assert_not_called()

    async def test_swagger_pages(self):
        for path, prefix in [("/docs", "./"), ("/docs/", "../")]:
            r = await self.http.get(path)
            self.assertEqual(r.status, 200)
            self.assertIn(prefix + "docs/init.js", await r.text())
        for asset in ("init.js", "swagger-ui.css", "swagger-ui-bundle.js"):
            response = await self.http.get("/docs/" + asset)
            self.assertEqual(response.status, 200)
            self.assertTrue(await response.read())

    async def test_public_spec_private_operations(self):
        spec = await (await self.http.get("/openapi.json")).json()
        self.assertEqual(spec["servers"][0]["url"], "./")
        self.assertEqual(spec["security"], [{"bearerAuth": []}])
        self.assertEqual(spec["components"]["securitySchemes"]["bearerAuth"]["scheme"], "bearer")
        for path, operations in spec["paths"].items():
            for method in operations:
                r = await self.http.request(method, path.replace("{sid}", "test"), json={})
                self.assertEqual(r.status, 401)
