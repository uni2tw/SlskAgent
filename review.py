"""Owner-only review endpoints, kept out of the Agent tool schema."""
import asyncio
import time
from pathlib import Path
from aiohttp import web
from slsk_search_py38 import BASE, display


async def review_page(request):
    return web.FileResponse(BASE / "recommendations.html", headers={
        "Cache-Control": "no-store", "X-Frame-Options": "DENY",
        "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; "
        "style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; "
        "frame-ancestors 'none'; form-action 'none'"})


class Review:
    def __init__(self, service, enabled):
        self.service = service
        self.enabled = enabled
        self.transfers = {}
        self.queue = asyncio.Queue()

    def current(self):
        self.service.prune()
        for job in reversed(list(self.service.jobs.values())):
            pub = job["public"]
            rec = pub.get("recommendation")
            if not rec:
                continue
            cid = rec["candidate_id"]
            yield dict(candidate_id=cid, search_id=pub["search_id"], query=pub["query"],
                       reason=rec["reason"], revision=job["revision"],
                       expires_in=max(0, int(job["created"]+1800-time.monotonic())),
                       **(job["rows"][cid] if cid else {}))

    async def listing(self, request):
        return web.json_response(dict(enabled=self.enabled, demo=self.service.demo,
                                      items=list(self.current()), transfers=list(self.transfers.values())),
                                 headers={"Cache-Control": "no-store"})

    async def approve(self, request):
        if not self.enabled:
            raise web.HTTPForbidden(text="請使用 --allow-download 啟動服務")
        if self.service.console_busy:
            raise web.HTTPConflict(text="主控台下載中，請稍後再試")
        data = await request.json()
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list) or not 1 <= len(items) <= 50:
            raise web.HTTPBadRequest(text="請選取 1 到 50 筆")
        lookup = {r["candidate_id"]: r for r in self.current() if r["candidate_id"]}
        staged = {}
        identities = {(v["user"], v["file"]) for v in self.transfers.values()
                      if v["state"] != "failed"}
        for item in items:
            cid = item.get("candidate_id") if isinstance(item, dict) else None
            r = lookup.get(cid) if isinstance(cid, str) else None
            if not r or item.get("revision") != r["revision"]:
                raise web.HTTPConflict(text="推薦已變更或過期，請重新勾選")
            key = (r["user"], r["file"])
            if key in identities:
                raise web.HTTPConflict(text="同一分享者的相同檔案已選取、已排隊或已完成")
            identities.add(key)
            staged[cid] = r
        # No await between validation and enqueue. Keep the approved snapshot
        # even if a later recommendation changes or its search expires.
        for cid, r in staged.items():
            self.transfers[cid] = dict(r, state="queued", received=0, speed=0)
            self.queue.put_nowait((cid, self.service.jobs[r["search_id"]]["rows"][cid]))
        if not self.service.download_task or self.service.download_task.done():
            self.service.download_task = asyncio.create_task(self.drain())
        return web.json_response({"accepted": list(staged)}, status=202)

    async def drain(self):
        while not self.queue.empty():
            cid, row = self.queue.get_nowait()
            t = self.transfers[cid]
            t["state"] = "starting"
            def update(p):
                t.update(state="active", detail=p.state, received=p.received, speed=p.speed)
            try:
                if self.service.demo:
                    for step in range(1, 7):
                        await asyncio.sleep(.35)
                        t.update(state="active", received=step * row["size"] // 6)
                    t.update(state="simulated")
                else:
                    path = await self.service.client.download(row, on_progress=update)
                    t.update(state="complete", received=row["size"], saved=Path(path).name)
            except Exception as exc:
                t.update(state="failed", error=display(str(exc)) or type(exc).__name__)
            finally:
                self.queue.task_done()
