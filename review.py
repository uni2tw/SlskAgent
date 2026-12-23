"""Owner-only review endpoints, kept out of the Agent tool schema."""
import asyncio
from pathlib import Path
from aiohttp import web
from slsk_search_py38 import BASE, clean_stem, display, local_name, track_name


async def review_page(request):
    return web.FileResponse(BASE / "recommendations.html", headers={
        "Cache-Control": "no-store", "X-Frame-Options": "DENY",
        "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; "
        "style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; "
        "frame-ancestors 'none'; form-action 'none'"})


class Review:
    def __init__(self, service):
        self.service = service
        self.transfers = {}
        self.queue = asyncio.Queue()

    async def clear(self, request):
        ids = self.service.store.remove(await request.json())
        for sid in ids:
            job = self.service.jobs.get(sid)
            if job:
                job["public"].pop("recommendation", None)
                job.pop("revision", None)
        return web.json_response({"removed": len(ids)})

    async def listing(self, request):
        return web.json_response(dict(enabled=True, demo=self.service.demo,
                                      snapshot=self.service.store.snapshot(),
                                      items=[dict(r, track_name=track_name(r["file"]) if r["candidate_id"] else None)
                                             for r in self.service.store.items()],
                                      transfers=list(self.transfers.values())),
                                 headers={"Cache-Control": "no-store"})

    async def approve(self, request):
        if self.service.console_busy:
            raise web.HTTPConflict(text="主控台下載中，請稍後再試")
        data = await request.json()
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list) or not 1 <= len(items) <= 50:
            raise web.HTTPBadRequest(text="請選取 1 到 50 筆")
        start = data.get("start_number")
        if start is not None and (type(start) is not int or not 1 <= start <= 999):
            raise web.HTTPBadRequest(text="起始曲號須為 1 至 999 的整數")
        lookup = {r["candidate_id"]: r for r in self.service.store.items() if r["candidate_id"]}
        staged = {}
        identities = {(v["user"], v["file"]) for v in self.transfers.values()
                      if v["state"] != "failed"}
        for item in items:
            cid = item.get("candidate_id") if isinstance(item, dict) else None
            r = lookup.get(cid) if isinstance(cid, str) else None
            if not r or item.get("revision") != r["revision"]:
                raise web.HTTPConflict(text="推薦已變更或清除，請重新勾選")
            key = (r["user"], r["file"])
            if key in identities:
                raise web.HTTPConflict(text="同一分享者的相同檔案已選取、已排隊或已完成")
            identities.add(key)
            number = None if start is None else start + len(staged)
            stem = item.get("filename")
            try:
                if stem is not None and clean_stem(stem) != stem:
                    raise ValueError("請移除副檔名、保留名稱或非法字元")
                target = local_name(r["file"], number, stem)
            except ValueError as exc:
                raise web.HTTPBadRequest(text=str(exc))
            staged[cid] = dict(r, track=number, stem=stem, target=target)
        # No await between validation and enqueue. Keep the approved snapshot
        # even if a later recommendation changes or its search expires.
        for cid, r in staged.items():
            self.transfers[cid] = dict(r, state="queued", received=0, speed=0)
            self.queue.put_nowait((cid, dict(r)))
        if not self.service.download_task or self.service.download_task.done():
            self.service.download_task = asyncio.create_task(self.drain())
        return web.json_response({"accepted": list(staged)}, status=202)

    async def drain(self):
        while not self.queue.empty():
            cid, row = self.queue.get_nowait()
            t = self.transfers[cid]
            t["state"] = "starting"
            def update(p):
                t.update(state="active", detail=p.state, received=p.received, speed=p.speed,
                         transfer_size=p.total, warning=p.warning)
            try:
                if self.service.demo:
                    for step in range(1, 7):
                        await asyncio.sleep(.35)
                        t.update(state="active", received=step * row["size"] // 6)
                    t.update(state="simulated")
                else:
                    path = await self.service.client.download(row, on_progress=update, track=row["track"], stem=row["stem"])
                    t.update(state="complete", received=t.get("transfer_size", row["size"]), saved=Path(path).name)
            except Exception as exc:
                t.update(state="failed", error=display(str(exc)) or type(exc).__name__)
            finally:
                self.queue.task_done()
