"""Owner-only review endpoints, kept out of the Agent tool schema."""
import asyncio
import secrets
import sqlite3
import time
from collections import deque
from pathlib import Path
from aiohttp import web
from slsk_search_py38 import BASE, SourceWaiting, StopFailed, clean_stem, display, local_name, track_name


async def review_page(request):
    return web.FileResponse(BASE / "recommendations.html", headers={
        "Cache-Control": "no-store", "X-Frame-Options": "DENY",
        "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; "
        "style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; "
        "frame-ancestors 'none'; form-action 'none'"})


FINISHED = {"complete", "failed", "cancelled", "simulated"}
RETRYABLE = {"failed", "cancelled"}
START_WINDOW = 15


def source_groups(row):
    sources = row["approved"]
    if row["strategy"] != "format":
        return [sources]
    groups = {}
    for source in sources:
        groups.setdefault(Path(source["file"]).suffix.lower(), []).append(source)
    return list(groups.values())


class Review:
    def __init__(self, service):
        self.service = service
        self.transfers = {}
        self.queue = deque()
        self.deferred = deque()
        self.running = None
        self.current = None

        self.auto_download = False
        self.started_tracks = set()

    async def configure(self, request):
        data = await request.json()
        if not isinstance(data, dict) or set(data) != {"enabled"} or type(data["enabled"]) is not bool:
            raise web.HTTPBadRequest(text="enabled 須為布林值")
        self.auto_download = data["enabled"]
        return web.json_response({"auto_download": self.auto_download})

    def on_recommendation(self, row):
        if not self.auto_download or row["track_id"] in self.started_tracks:
            return
        item = dict(candidate_id=row["candidate_id"], revision=row["revision"],
                    filename=row.get("suggested_filename"),
                    fallback_ids=[s["candidate_id"] for s in row["sources"][1:]])
        try:
            self.enqueue({"items": [item]}, automatic_row=row)
        except (web.HTTPConflict, web.HTTPBadRequest) as exc:
            # The recommendation was saved. Keep it available for manual review.
            print("略過自動下載", row["track_id"], exc.text, flush=True)

    async def control(self, request):
        data = await request.json()
        if not isinstance(data, dict) or data.get("action") not in ("cancel", "clear"):
            raise web.HTTPBadRequest(text="請指定取消或清除")
        ids = data.get("ids")
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
            raise web.HTTPBadRequest(text="請指定下載編號")
        # Apply only to the attempts visible at confirmation, never a later retry.
        ids = set(ids)
        count = 0
        for tid, transfer in list(self.transfers.items()):
            if transfer["download_id"] not in ids:
                continue
            if data["action"] == "clear":
                if transfer["state"] not in FINISHED:
                    continue
                self.service.store.clear_completed(transfer["download_id"])
                del self.transfers[tid]
            elif transfer["state"] in FINISHED or transfer["state"] == "cancelling":
                continue
            elif transfer is self.current:
                if self.running.done():
                    continue
                transfer.update(state="cancelling")
                self.running.cancel()
            else:
                transfer.update(state="cancelled")
            count += 1
        return web.json_response({"affected": count})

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
        folders = dict(self.service.store.db.execute("SELECT pid,folder FROM playlist_folders"))
        for row in rows:
            if row.get("playlist_id") in folders:
                row["download_folder"] = folders[row["playlist_id"]]
            for source in row["sources"]:
                source["track_name"] = track_name(source["file"])
            row["track_name"] = row["sources"][0]["track_name"] if row["sources"] else None
        return web.json_response(dict(enabled=True, auto_download=self.auto_download, demo=self.service.demo,
                                      playlists=self.service.store.playlists(),
                                      snapshot=self.service.store.snapshot(),
                                      items=rows,
                                      transfers=list(self.transfers.values())),
                                 headers={"Cache-Control": "no-store"})

    async def approve(self, request):
        data = await request.json()
        if self.service.console_busy:
            raise web.HTTPConflict(text="主控台下載中，請稍後再試")
        return web.json_response({"accepted": self.enqueue(data)}, status=202)

    def enqueue(self, data, automatic_row=None):
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list) or not 1 <= len(items) <= 50:
            raise web.HTTPBadRequest(text="請選取 1 到 50 筆")
        strategy = data.get("strategy", "speed")
        if strategy not in ("speed", "format", "order"):
            raise web.HTTPBadRequest(text="無效的下載策略")
        start = data.get("start_number")
        if start is not None and (type(start) is not int or not 1 <= start <= 999):
            raise web.HTTPBadRequest(text="起始曲號須為 1 至 999 的整數")
        if automatic_row is not None:
            start = automatic_row.get("suggested_order")
            lookup = {automatic_row["revision"]: automatic_row}
        else:
            lookup = {r["revision"]: r for r in self.service.store.items() if r["candidate_id"]}
        staged = {}
        identities = set()
        for v in self.transfers.values():
            if v["state"] not in RETRYABLE:
                identities.add((v["user"], v["file"]))
                if v["state"] not in FINISHED:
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
            if tid in staged or (tid in self.transfers and self.transfers[tid]["state"] not in RETRYABLE):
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
            staged[tid] = dict(r, track_id=tid, track=number, stem=stem, target=target, approved=approved, attempts=[],
                               strategy=strategy, download_id=secrets.token_hex(12))
        # Allocate stable folders only once all approvals have been validated.
        # Do not create the physical folder until the completed audio is published.
        root = getattr(self.service.client, "directory", None)
        root = root if isinstance(root, Path) and not self.service.demo else None
        with self.service.store.db:
            for r in staged.values():
                r["folder"] = self.service.store.download_folder(r, root)
        # No await between validation and enqueue. Keep the approved snapshot
        # even if a later recommendation changes or its search expires.
        for tid, r in staged.items():
            self.started_tracks.add(tid)
            self.transfers[tid] = dict(r, automatic=automatic_row is not None, state="queued", received=0, speed=0)
            self.queue.append((self.transfers[tid], r, source_groups(r), None))
        if not self.service.download_task or self.service.download_task.done():
            self.service.download_task = asyncio.create_task(self.drain())
        return [r["candidate_id"] for r in staged.values()]

    async def drain(self):
        # Give new tracks their short pass before any long retry.
        while self.queue or self.deferred:
            transfer, row, groups, retry = (self.queue or self.deferred).popleft()
            if transfer["state"] == "cancelled":
                continue
            self.current = transfer
            self.running = asyncio.create_task(self.run_group(transfer, row, groups, retry))
            try:
                await self.running
            except asyncio.CancelledError:
                if transfer["state"] != "cancelling":
                    raise
                transfer.update(state="cancelled", speed=0)
            finally:
                self.current = self.running = None

    async def run_group(self, transfer, row, groups, retry):
        quick = retry is None and row["strategy"] != "order"
        waiting = []
        for source in (retry or groups[0]):
            current = dict(row, **source)
            current["target"] = local_name(source["file"], row["track"], row["stem"])
            transfer.update(current)
            transfer.update(state="starting", received=0, speed=0, detail="",
                            transfer_size=source["size"], warning="", quick=quick)
            try:
                await self.attempt(current, transfer, quick)
                return
            except StopFailed as exc:
                transfer.update(state="failed", error=str(exc))
                return
            except SourceWaiting as exc:
                # Prefer a reported queue position, then search-time estimates.
                estimate = source.get("queue_size")
                key = (not bool(exc.place), exc.place or (estimate if estimate is not None else float("inf")))
                if quick:
                    waiting.append((key, source))
                reason = str(exc) + ("，先略過" if quick else "")
            except Exception as exc:
                reason = display(str(exc)) or type(exc).__name__
            if transfer["state"] == "cancelling":
                transfer.update(state="cancelled", speed=0)
                return
            transfer["attempts"].append(source["user"] + " · " + reason)

        if waiting:
            candidates = [s for _, s in sorted(waiting, key=lambda pair: pair[0])]
            transfer.update(state="deferred", detail="等待第二輪", speed=0)
            self.deferred.append((transfer, row, groups, candidates))
        elif len(groups) > 1:
            transfer.update(state="queued", detail="改試下一種格式")
            self.queue.append((transfer, row, groups[1:], None))
        else:
            transfer.update(state="failed", error="所有已確認的來源都失敗了")

    async def attempt(self, row, transfer, quick):
        def update(p):
            transfer.update(state="active", detail=p.state, received=p.received, speed=p.speed,
                            transfer_size=p.total, warning=p.warning)
        if self.service.demo:
            for step in range(1, 7):
                await asyncio.sleep(.35)
                transfer.update(state="active", received=step * row["size"] // 6)
            transfer.update(state="simulated", speed=0)
        else:
            path = await self.service.client.download(row, on_progress=update,
                                                      track=row["track"], stem=row["stem"],
                                                      start_timeout=START_WINDOW if quick else None,
                                                      folder=row.get("folder") or None)
            saved = "/".join(filter(None, (row.get("folder"), Path(path).name)))
            transfer.update(state="complete", received=transfer["transfer_size"], saved=saved, speed=0)
        transfer["completed_at"] = time.time()
        try:
            self.service.store.save_completed(transfer)
        except sqlite3.Error as exc:
            # The audio is already safely published. Never retry the file just
            # because history persistence failed.
            transfer["warning"] = "；".join(filter(None, (transfer.get("warning"),
                "完成紀錄無法保存，重啟後可能消失")))
            print("無法保存完成紀錄", exc, flush=True)
