"""Owner-only review endpoints, kept out of the Agent tool schema."""
import asyncio
import re
import secrets
import sqlite3
import time
from collections import deque
from pathlib import Path
from aiohttp import web
from download_paths import destination
from playlists import free_order
from slsk_search_py38 import AUDIO, BASE, SourceWaiting, StopFailed, clean_stem, display, local_name, track_name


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


def source_key(source):
    # Candidate IDs change across searches. Identify the same peer and file.
    return source["user"] + "\0" + source["file"]


class NewSourceAvailable(Exception):
    """Interrupt only a zero-byte second pass, leaving it eligible for retry."""


class Review:
    def __init__(self, service):
        self.service = service
        self.transfers = {}
        self.queue = deque()
        self.deferred = deque()
        self.running = None
        self.current = None

        self.cleared = set()

    async def restore(self, app):
        store = self.service.store
        self.cleared = store.cleared_tracks()
        for job in store.jobs():
            tid = job["track_id"]
            if tid in self.transfers:
                continue
            self.transfers[tid] = job
            if job["state"] == "publishing":
                # The process may have exited between the rename and SQLite commit.
                job.update(state="failed", blocked=True, error="歸檔時中斷，請先檢查檔案再手動重試")
            elif job["state"] == "cancelling":
                job.update(state="cancelled")
            elif job["state"] not in FINISHED:
                job.update(state="queued", received=0, speed=0, detail="重啟後重新下載")
                self.queue.append(job)
            store.checkpoint(job)
        # Old releases saved recommendations without necessarily scheduling them.
        for row in reversed(list(store.items())):
            if not row["sources"]:
                continue
            job = self.transfers.get(row["track_id"])
            sources = row["sources"]
            if job and job["state"] not in FINISHED:
                # Respect the original manual selection. Only add later recommendations.
                known = {source_key(s) for s in job["sources"]}
                sources = [s for s in sources if source_key(s) not in known]
            if sources:
                self.on_recommendation(row, sources)
        self.start_worker()

    def start_worker(self):
        task = self.service.download_task
        if (self.queue or self.deferred) and (not task or task.done()) and not self.service.closing:
            self.service.download_task = asyncio.create_task(self.drain())

    def feedback(self, row):
        job = self.transfers.get(row["track_id"], {})
        state = job.get("state", "not_started")
        needs = state == "failed" and not job.get("blocked") and not any(
            source_key(s) not in job.get("outcomes", {}) for s in row["sources"])
        idle = None
        if state in ("starting", "active") and job.get("progress_at"):
            idle = max(0, int(time.time() - job["progress_at"]))
        return dict(download_status=state, needs_new_sources=needs,
                    requires_owner=bool(job.get("blocked")), idle_seconds=idle,
                    received_bytes=job.get("received", 0), demo=self.service.demo)

    def source_feedback(self, row):
        job = self.transfers.get(row["track_id"], {})
        approved = {source_key(s) for s in job.get("approved", [])}
        result = []
        for s in row["sources"]:
            key = source_key(s)
            status = job.get("outcomes", {}).get(key, "pending" if key in approved else "not_tried")
            if job and key == source_key(job) and job["state"] in ("complete", "simulated", "active", "starting"):
                status = job["state"]
            elif status in ("pending", "waiting") and job.get("state") in FINISHED:
                status = "not_tried"
            result.append(dict(s, download_status=status))
        return result

    def receipt(self, row, fresh, submitted):
        action = self.on_recommendation(row, fresh) if fresh else (
            "duplicate" if submitted else "no_source")
        return dict(added_sources=len(fresh), duplicate_sources=submitted-len(fresh),
                    download_action=action)

    def on_recommendation(self, row, fresh):
        tid = row["track_id"]
        old = self.transfers.get(tid)
        if not old and tid in self.cleared:
            return "cleared"
        if old:
            if old.get("blocked"):
                return "requires_owner"
            if old["state"] in ("complete", "simulated"):
                return "completed"
            if old["state"] in ("cancelled", "cancelling"):
                return "cancelled"
        used = {source_key(s) for job in self.transfers.values()
                if job["state"] not in FINISHED for s in job["approved"]}
        used.update(source_key(job) for job in self.transfers.values()
                    if job["state"] in ("complete", "simulated"))
        if old:
            used.update(old.get("outcomes", {}))
        fresh = [s for s in fresh if source_key(s) not in used]
        if not fresh:
            return "already_used"
        if old and old["state"] != "failed":
            # Replace, rather than mutate, the list seen by the active attempt.
            extra = fresh[:20-len(old["approved"])]
            if extra:
                extended = old["approved"] + extra
                self.service.store.checkpoint(dict(old, approved=extended))
                old["approved"] = extended
                self.start_worker()
                return "fallback_added"
            return "limit_reached"
        item = dict(candidate_id=fresh[0]["candidate_id"], revision=row["revision"],
                    filename=row.get("suggested_filename"),
                    fallback_ids=[s["candidate_id"] for s in fresh[1:]])
        try:
            self.enqueue({"items": [item]}, automatic_row=row)
            return "requeued" if old else "queued"
        except (web.HTTPConflict, web.HTTPBadRequest) as exc:
            print("略過自動下載", tid, exc.text, flush=True)
            return "requires_owner"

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
                self.service.store.clear_transfer(tid, transfer["download_id"])
                self.cleared.add(tid)
                del self.transfers[tid]
            elif transfer["state"] in FINISHED or transfer["state"] == "cancelling":
                continue
            elif transfer is self.current:
                if self.running.done():
                    continue
                self.service.store.checkpoint(dict(transfer, state="cancelling"))
                transfer.update(state="cancelling")
                self.running.cancel()
            else:
                self.service.store.checkpoint(dict(transfer, state="cancelled"))
                transfer.update(state="cancelled")
            count += 1
        return web.json_response({"affected": count})

    async def clear(self, request):
        ids = self.service.store.remove(await request.json())
        self.cleared.difference_update(ids)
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
        return web.json_response(dict(enabled=True, demo=self.service.demo,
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

    def used_numbers(self, folder, root):
        used = {t["track"]: tid for tid, t in self.transfers.items()
                if t.get("folder") == folder and t.get("track")}
        if root is not None:
            path = destination(root, folder)
            if path.is_dir():
                for entry in path.iterdir():
                    match = re.match(r"^([0-9]{1,4})_", entry.name)
                    if match and entry.name.lower().endswith(AUDIO) and entry.is_file():
                        used[int(match[1])] = None
        return used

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
            lookup = {automatic_row["revision"]: automatic_row}
        else:
            lookup = {r["revision"]: r for r in self.service.store.items() if r["candidate_id"]}
        follow = automatic_row is not None or "start_number" not in data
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
            if follow:
                number = self.transfers.get(tid, {}).get("track") or r.get("suggested_order")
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
        occupied = {}
        with self.service.store.db:
            for tid, r in staged.items():
                r["folder"] = self.service.store.download_folder(r, root)
                folder, number = r["folder"], r["track"]
                if folder and number:
                    if folder not in occupied:
                        try:
                            occupied[folder] = self.used_numbers(folder, root)
                        except (OSError, ValueError) as exc:
                            raise web.HTTPConflict(text="無法檢查歌單資料夾，請確認路徑與權限") from exc
                    used = occupied[folder]
                    if number in used and used[number] != tid:
                        if not follow:
                            raise web.HTTPConflict(text=f"曲號 {number:02d} 已使用，請改用其他起始曲號")
                        reserved = {other.get("suggested_order") for other in self.service.store.items()
                                    if other["playlist_id"] == r["playlist_id"] and other["track_id"] != tid}
                        number = free_order(set(used) | reserved)
                        r.update(track=number, target=local_name(r["file"], number, r["stem"]))
                    used[number] = tid
                old = self.transfers.get(tid, {})
                outcomes = dict(old.get("outcomes", {}))
                for s in r["approved"]:
                    outcomes.pop(source_key(s), None)
                r.update(automatic=automatic_row is not None, state="queued", received=0,
                         speed=0, outcomes=outcomes, places={})
                self.service.store.write_job(r)
        for tid, r in staged.items():
            self.transfers[tid] = r
            self.queue.append(r)
        self.start_worker()
        return [r["candidate_id"] for r in staged.values()]

    @staticmethod
    def next_source(job):
        # Recompute after each attempt so late additions and restored jobs use
        # the same ordering. Only a short-pass wait gets a second chance.
        outcomes = job["outcomes"]
        def rank(s):
            place = job["places"].get(source_key(s))
            estimate = s.get("queue_size")
            return (not bool(place), place or (estimate if estimate is not None else float("inf")))
        for group in source_groups(job):
            waiting = []
            for s in group:
                result = outcomes.get(source_key(s))
                if not result:
                    return s, job["strategy"] != "order"
                if result == "waiting":
                    waiting.append(s)
            if waiting:
                return min(waiting, key=rank), False
        return None, False

    async def drain(self):
        while (self.queue or self.deferred) and not self.service.closing:
            transfer = (self.queue or self.deferred).popleft()
            if transfer["state"] in FINISHED:
                continue
            self.current = transfer
            self.running = asyncio.create_task(self.run_group(transfer))
            try:
                await self.running
            except asyncio.CancelledError:
                if transfer["state"] != "cancelling":
                    raise
                transfer.update(state="cancelled", speed=0)
                self.service.store.checkpoint(transfer)
            finally:
                self.current = self.running = None

    async def run_group(self, transfer):
        store = self.service.store
        while True:
            source, quick = self.next_source(transfer)
            if not source:
                transfer.update(state="failed", error="所有已確認的來源都失敗了", speed=0)
                store.checkpoint(transfer)
                return
            key = source_key(source)
            transfer.update(source)
            transfer.update(state="starting", progress_at=time.time(), received=0, speed=0, detail="", warning="", quick=quick,
                            transfer_size=source["size"],
                            target=local_name(source["file"], transfer["track"], transfer["stem"]))
            store.checkpoint(transfer)
            try:
                await self.attempt(dict(transfer), transfer, quick)
                return
            except StopFailed as exc:
                transfer.update(state="failed", blocked=True, error=str(exc), speed=0)
                store.checkpoint(transfer)
                return
            except NewSourceAvailable:
                status = "waiting"
                reason = "尚未收到資料，優先嘗試新來源"
            except SourceWaiting as exc:
                transfer["places"][key] = exc.place
                status = "waiting" if quick else "timeout"
                reason = str(exc) + ("，先略過" if quick else "")
            except Exception as exc:
                status = "timeout" if isinstance(exc, asyncio.TimeoutError) else "failed"
                reason = display(str(exc)) or type(exc).__name__
            if transfer["state"] == "cancelling":
                transfer.update(state="cancelled", speed=0)
                store.checkpoint(transfer)
                return
            transfer["outcomes"][key] = status
            transfer["attempts"].append(source["user"] + " · " + reason)
            following, fast = self.next_source(transfer)
            if following and not fast and transfer["strategy"] != "order" and quick:
                transfer.update(state="deferred", detail="等待第二輪", speed=0)
                store.checkpoint(transfer)
                self.deferred.append(transfer)
                return
            if following and transfer["strategy"] == "format" and (
                    Path(source["file"]).suffix.lower() != Path(following["file"]).suffix.lower()):
                transfer.update(state="queued", detail="改試下一種格式", speed=0)
                store.checkpoint(transfer)
                self.queue.append(transfer)
                return

    async def attempt(self, row, transfer, quick):
        def update(p):
            if transfer["state"] == "cancelling":
                raise asyncio.CancelledError()
            if p.state == "PUBLISHING":
                transfer.update(state="publishing")
                try:
                    self.service.store.checkpoint(transfer)
                except sqlite3.Error as exc:
                    raise StopFailed("無法保存歸檔狀態，請檢查資料庫") from exc
                return
            if (not quick and row["strategy"] == "speed" and not p.received
                    and not transfer["received"] and p.state != "COMPLETE"
                    and len(transfer["approved"]) > len(row["approved"])):
                # Raise from the transfer callback so aioslsk cleanup finishes
                # before the worker starts another source.
                raise NewSourceAvailable()
            if p.received != transfer["received"]:
                transfer["progress_at"] = time.time()
            transfer.update(state="active", detail=p.state, received=p.received, speed=p.speed,
                            transfer_size=p.total, warning=p.warning)
        if self.service.demo:
            for step in range(1, 7):
                await asyncio.sleep(.35)
                transfer.update(state="active", progress_at=time.time(), received=step * row["size"] // 6)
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
