"""Playlist records share the existing recommendation table, one row per track."""
import json
import secrets
import time

from aiohttp import web
from slsk_search_py38 import clean_stem


def uid():
    return secrets.token_hex(8)


def require(ok, message="欄位或格式錯誤"):
    if not ok:
        raise web.HTTPBadRequest(text=message)


def fields(data, allowed, required=()):
    require(isinstance(data, dict) and set(required) <= data.keys() <= set(allowed))


def text(value, limit, empty=False):
    require(isinstance(value, str) and value.isprintable() and len(value) <= limit
            and (empty or value.strip()), "文字長度或格式不符")
    return value.strip()


def rank(n):
    require(type(n) is int and 1 <= n <= 9999, "順序必須是 1 至 9999 的整數")
    return n


def free_order(used, start=1):
    for n in range(start, 10000):
        if n not in used:
            return n
    if start > 1:
        return free_order(used)
    raise web.HTTPConflict(text="歌單曲號已用完")


def playlist(db, name, create=False):
    row = db.execute("SELECT pid FROM playlists WHERE name=?", (name,)).fetchone()
    if row:
        if create:
            raise web.HTTPConflict(text="歌單已存在，請先查詢歌單 ID")
        return row[0]
    pid = uid()
    db.execute("INSERT INTO playlists VALUES(?,?)", (pid, name))
    return pid


def legacy(db, row):
    row["track_id"] = row["search_id"]
    row["playlist"] = row.get("playlist") or "未分類"
    row["playlist_id"] = playlist(db, row["playlist"])
    row["title"] = row.get("title") or row["query"]
    row.setdefault("artist", "")
    row["sources"] = []
    if row["candidate_id"]:
        source = {k: row[k] for k in ("candidate_id", "file", "user", "size", "reason",
                                      "free_slots", "speed", "queue_size") if k in row}
        row["sources"].append(dict(source, priority=1))
    return row


def write(db, row):
    db.execute("INSERT OR REPLACE INTO recommendations(sid,revision,payload) VALUES(?,?,?)",
               (row["track_id"], row["revision"], json.dumps(row, ensure_ascii=False)))


def migrate(db):
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS playlists(pid TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL)")
        if db.execute("PRAGMA user_version").fetchone()[0] < 2:
            for key, payload in db.execute("SELECT id,payload FROM recommendations").fetchall():
                row = legacy(db, json.loads(payload))
                db.execute("UPDATE recommendations SET payload=? WHERE id=?", (json.dumps(row), key))
            db.execute("PRAGMA user_version=2")


def public(row, review):
    return dict(**review.feedback(row), track_id=row["track_id"], playlist_id=row["playlist_id"], title=row["title"],
                artist=row["artist"], order=row.get("suggested_order"),
                suggested_filename=row.get("suggested_filename"), revision=row["revision"],
                status="ready" if row["sources"] else "missing", recommendations=review.source_feedback(row))


def modify(row, changes):
    fields(changes, ("title", "artist", "order", "suggested_filename"))
    require(changes)
    if "title" in changes:
        row["title"] = text(changes["title"], 180)
    if "artist" in changes:
        row["artist"] = text(changes["artist"], 120, True)
    if "order" in changes:
        row["suggested_order"] = rank(changes["order"])
    if "suggested_filename" in changes:
        if changes["suggested_filename"] is None:
            row.pop("suggested_filename", None)
        else:
            try:
                row["suggested_filename"] = clean_stem(changes["suggested_filename"])
            except ValueError as exc:
                raise web.HTTPBadRequest(text=str(exc))
    row["query"] = (row["artist"] + " " + row["title"]).strip()
    row["revision"] = uid()


class Playlists:
    def __init__(self, service):
        self.service = service
        self.store = service.store
        self.db = self.store.db

    def routes(self):
        return [web.get("/playlists", self.listing), web.post("/playlists", self.create),
                web.get("/playlists/{id}", self.detail), web.patch("/playlists/{id}", self.rename),
                web.post("/playlists/{id}/tracks", self.add), web.patch("/tracks/{id}", self.edit),
                web.post("/tracks/{id}/recommendations", self.sources),
                web.put("/tracks/{id}/recommendations", self.sources)]

    def reply(self, value, status=200):
        return web.json_response(value, status=status, headers={"Cache-Control": "no-store"})

    def name(self, pid):
        row = self.db.execute("SELECT name FROM playlists WHERE pid=?", (pid,)).fetchone()
        if not row:
            raise web.HTTPNotFound(text="找不到歌單")
        return row[0]

    def tracks(self, pid):
        return sorted((r for r in self.store.items() if r["playlist_id"] == pid),
                      key=lambda r: r.get("suggested_order", 10000))

    def track(self, request, data):
        row = self.db.execute("SELECT payload FROM recommendations WHERE sid=?",
                              (request.match_info["id"],)).fetchone()
        if not row:
            raise web.HTTPNotFound(text="找不到曲目")
        row = json.loads(row[0])
        require(isinstance(data, dict))
        if data.pop("revision", row["revision"]) != row["revision"]:
            raise web.HTTPConflict(text="曲目已更新，請重新取得歌單")
        return row

    async def listing(self, request):
        return self.reply(self.store.playlists())

    async def detail(self, request):
        pid = request.match_info["id"]
        return self.reply(dict(playlist_id=pid, name=self.name(pid),
                               tracks=[public(r, self.service.review) for r in self.tracks(pid)]))

    def insert(self, pid, entries):
        require(isinstance(entries, list) and 1 <= len(entries) <= 200)
        name = self.name(pid)
        used = {r["suggested_order"] for r in self.tracks(pid) if r.get("suggested_order")}
        # Reserve explicit slots before assigning gaps, even for tracks without sources.
        orders = []
        for data in entries:
            require(isinstance(data, dict) and "title" in data)
            order = rank(data["order"]) if "order" in data else None
            orders.append(None if order in used else order)
            if order:
                used.add(order)
        result = []
        last = max(used, default=0)
        for data, order in zip(entries, orders):
            tid = uid()
            row = dict(track_id=tid, playlist_id=pid, playlist=name, artist="", sources=[],
                       candidate_id=None, reason="尚未找到合適來源", created_at=int(time.time()))
            if order is None:
                order = free_order(used, 1 if "order" in data else last + 1)
                used.add(order)
                last = max(last, order)
            modify(row, dict(data, order=order))
            write(self.db, row)
            result.append(public(row, self.service.review))
        return self.reply(dict(playlist_id=pid, name=name, tracks=result), 201)

    async def create(self, request):
        data = await request.json()
        fields(data, ("name", "tracks"), ("name", "tracks"))
        with self.db:
            return self.insert(playlist(self.db, text(data["name"], 100), True), data["tracks"])

    async def add(self, request):
        data = await request.json()
        fields(data, ("tracks",), ("tracks",))
        with self.db:
            return self.insert(request.match_info["id"], data["tracks"])

    async def rename(self, request):
        data = await request.json()
        fields(data, ("name",), ("name",))
        pid, name = request.match_info["id"], text(data["name"], 100)
        if self.name(pid) != name:
            if self.db.execute("SELECT 1 FROM playlists WHERE name=?", (name,)).fetchone():
                raise web.HTTPConflict(text="歌單已存在")
            with self.db:
                self.db.execute("UPDATE playlists SET name=? WHERE pid=?", (name, pid))
                for r in reversed(self.tracks(pid)):
                    write(self.db, dict(r, playlist=name, revision=uid()))
        return self.reply(dict(playlist_id=pid, name=name))

    async def edit(self, request):
        data = await request.json()
        row = self.track(request, data)
        modify(row, data)
        if "order" in data and any(other["track_id"] != row["track_id"]
                                   and other.get("suggested_order") == data["order"]
                                   for other in self.tracks(row["playlist_id"])):
            raise web.HTTPConflict(text="歌單內已有此曲號，請改用其他曲號")
        with self.db:
            write(self.db, row)
        return self.reply(public(row, self.service.review))

    async def sources(self, request):
        data = await request.json()
        row = self.track(request, data)
        fields(data, ("recommendations",), ("recommendations",))
        entries = data["recommendations"]
        append = request.method == "POST"
        require(isinstance(entries, list) and int(append) <= len(entries) <= 20)
        saved = {s["candidate_id"]: s for s in row["sources"]}
        sources = list(saved.values()) if append else []
        seen = {(s["user"], s["file"]) for s in sources}
        for entry in entries:
            fields(entry, ("candidate_id", "priority", "reason"), ("candidate_id", "reason"))
            cid = entry["candidate_id"]
            require(isinstance(cid, str))
            reason = text(entry["reason"], 500)
            priority = rank(entry.get("priority", len(sources)+1))
            source = saved.get(cid)
            if source is None:
                job = self.service.job(cid.partition("-")[0])
                require(job["public"]["status"] == "done" and cid in job["rows"], "無效的候選編號")
                source = job["rows"][cid]
            key = (source["user"], source["file"])
            if key not in seen:
                sources.append(dict(source, candidate_id=cid, reason=reason, priority=priority))
                seen.add(key)
        require(len(sources) <= 20, "每首最多 20 個來源")
        sources.sort(key=lambda s: s["priority"])
        fresh = []
        if sources != row["sources"]:
            old_keys = {(s["user"], s["file"]) for s in row["sources"]}
            fresh = [s for s in sources if (s["user"], s["file"]) not in old_keys]
            for old in row["sources"]:
                for k in old:
                    row.pop(k, None)
            row.update(sources=sources, revision=uid(), candidate_id=None, reason="尚未找到合適來源")
            if sources:
                row.update(sources[0])
            with self.db:
                write(self.db, row)
        receipt = self.service.review.receipt(row, fresh, len(entries))
        return self.reply(dict(public(row, self.service.review), **receipt))
