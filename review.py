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
        rows = list(self.service.store.items())
        for row in rows:
            for source in row["sources"]:
                source["track_name"] = track_name(source["file"])
            row["track_name"] = row["sources"][0]["track_name"] if row["sources"] else None
        return web.json_response(dict(enabled=True, demo=self.service.demo,
                                      playlists=self.service.store.playlists(),
                                      snapshot=self.service.store.snapshot(),
                                      items=rows,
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
        lookup = {r["revision"]: r for r in self.service.store.items() if r["candidate_id"]}
        staged = {}
        identities = set()
        for v in self.transfers.values():
            if v["state"] != "failed":
                identities.add((v["user"], v["file"]))
                if v["state"] in ("active", "queued", "starting"):
                    identities.update((s["user"], s["file"]) for s in v["approved"])
        for item in items:
            cid = item.get("candidate_id") if isinstance(item, dict) else None
            rev = item.get("revision") if isinstance(item, dict) else None
            r = lookup.get(rev) if isinstance(rev, str) else None
            if not r:
                raise web.HTTPConflict(text="推薦已變更或清除，請重新勾選")
            tid = r.get("track_id", cid)
            fallback = item.get("fallback_ids", [])
            if not isinstance(fallback, list) or len(fallback) > 19:
                raise web.HTTPBadRequest(text="備選來源格式不符")
            choices = {s["candidate_id"]: s for s in r.get("sources", [r])}
            approved = []
            for source_id in [cid] + fallback:
                source = choices.get(source_id) if isinstance(source_id, str) else None
                if not source:
                    raise web.HTTPConflict(text="來源已變更，請重新確認")
                key = (source["user"], source["file"])
                if key in identities:
                    raise web.HTTPConflict(text="同一分享者的相同檔案已選取、已排隊或已完成")
                identities.add(key)
                approved.append(source)
            if tid in staged or (tid in self.transfers and self.transfers[tid]["state"] != "failed"):
                raise web.HTTPConflict(text="曲目已選取、已排隊或已完成")
            r = dict(r, **approved[0])
            number = None if start is None else start + len(staged)
            stem = item.get("filename")
            try:
                if stem is not None and clean_stem(stem) != stem:
                    raise ValueError("請移除副檔名、保留名稱或非法字元")
                target = local_name(r["file"], number, stem)
            except ValueError as exc:
                raise web.HTTPBadRequest(text=str(exc))
            staged[tid] = dict(r, track=number, stem=stem, target=target, approved=approved, attempts=[])
        # No await between validation and enqueue. Keep the approved snapshot
        # even if a later recommendation changes or its search expires.
        for tid, r in staged.items():
            self.transfers[tid] = dict(r, state="queued", received=0, speed=0)
            self.queue.put_nowait((tid, dict(r)))
        if not self.service.download_task or self.service.download_task.done():
            self.service.download_task = asyncio.create_task(self.drain())
        return web.json_response({"accepted": [r["candidate_id"] for r in staged.values()]}, status=202)

    async def drain(self):
        while not self.queue.empty():
            tid, row = self.queue.get_nowait()
            transfer = self.transfers[tid]
            try:
                for source in row["approved"]:
                    current = dict(row, **source)
                    current["target"] = local_name(source["file"], row["track"], row["stem"])
                    transfer.update(current)
                    transfer.update(state="starting", received=0, speed=0, detail="",
                                    transfer_size=source["size"], warning="")
                    try:
                        await self.attempt(current, transfer)
                        break
                    except Exception as exc:
                        reason = display(str(exc)) or type(exc).__name__
                        transfer["attempts"].append(source["user"] + " · " + reason)
                else:
                    transfer.update(state="failed", error="所有已確認的來源都失敗了")
            finally:
                self.queue.task_done()

    async def attempt(self, row, transfer):
        def update(p):
            transfer.update(state="active", detail=p.state, received=p.received, speed=p.speed,
                            transfer_size=p.total, warning=p.warning)
        if self.service.demo:
            for step in range(1, 7):
                await asyncio.sleep(.35)
                transfer.update(state="active", received=step * row["size"] // 6)
            transfer.update(state="simulated")
        else:
            path = await self.service.client.download(row, on_progress=update,
                                                      track=row["track"], stem=row["stem"])
            transfer.update(state="complete", received=transfer["transfer_size"], saved=Path(path).name)
