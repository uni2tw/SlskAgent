"""Local SQLite state. Search results stay in memory. Approved transfers survive restarts."""
import hashlib
import hmac
import json
import secrets
import sqlite3
import time

from aiohttp import web
from playlists import free_order, legacy, migrate, write
from download_paths import playlist_folder

MAX_AGE = 30 * 86400


class Store:
    def __init__(self, path, owner_token, demo):
        self.db = sqlite3.connect(str(path))
        self.key = (owner_token or "").encode()
        self.cookie = "slsk_demo_session" if demo else "slsk_session"
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS recommendations (
                id INTEGER PRIMARY KEY, sid TEXT UNIQUE NOT NULL,
                revision TEXT UNIQUE NOT NULL, payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS playlist_folders (
                pid TEXT PRIMARY KEY, folder TEXT NOT NULL, folder_key TEXT UNIQUE NOT NULL
            );
            CREATE TABLE IF NOT EXISTS completed_downloads (
                track_id TEXT PRIMARY KEY, download_id TEXT UNIQUE NOT NULL, payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cleared_tracks (track_id TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS download_jobs (
                seq INTEGER PRIMARY KEY, track_id TEXT UNIQUE NOT NULL, payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                digest TEXT PRIMARY KEY, expires INTEGER NOT NULL
            );
        """)

        migrate(self.db)

    def download_folder(self, row, root=None):
        pid = row.get("playlist_id")
        if not pid:
            return ""
        # A folder already assigned to this ID takes precedence over the name.
        assigned = self.db.execute("SELECT folder FROM playlist_folders WHERE pid=?", (pid,)).fetchone()
        if assigned:
            return assigned[0]
        # Legacy single searches without a supplied playlist were migrated into
        # the "未分類" group; keep their previous root-directory behavior.
        if row.get("search_id") and row.get("playlist") == "未分類":
            return ""
        found = self.db.execute("SELECT name FROM playlists WHERE pid=?", (pid,)).fetchone()
        if not found:
            raise web.HTTPConflict(text="歌單已不存在，請重新確認")
        return playlist_folder(self.db, pid, found[0], root)

    def completed(self):
        return {tid: json.loads(payload) for tid, payload in self.db.execute(
            "SELECT track_id,payload FROM completed_downloads ORDER BY rowid")}

    def jobs(self):
        return [json.loads(payload) for payload, in self.db.execute(
            "SELECT payload FROM download_jobs ORDER BY seq")]

    def write_job(self, transfer):
        # Caller owns the transaction. Keep FIFO order on checkpoints.
        args = (json.dumps(transfer, ensure_ascii=False), transfer["track_id"])
        if not self.db.execute("UPDATE download_jobs SET payload=? WHERE track_id=?", args).rowcount:
            self.db.execute("INSERT INTO download_jobs(payload,track_id) VALUES (?,?)", args)

    def checkpoint(self, transfer):
        with self.db:
            self.write_job(transfer)

    def save_completed(self, transfer):
        with self.db:
            self.db.execute("DELETE FROM download_jobs WHERE track_id=?", (transfer["track_id"],))
            self.db.execute("INSERT OR REPLACE INTO completed_downloads VALUES (?,?,?)",
                            (transfer["track_id"], transfer["download_id"],
                             json.dumps(transfer, ensure_ascii=False)))

    def cleared_tracks(self):
        return {tid for tid, in self.db.execute("SELECT track_id FROM cleared_tracks")}

    def clear_transfer(self, track_id, download_id):
        with self.db:
            # Do not resurrect a cleared download on the next startup scan.
            self.db.execute("INSERT OR IGNORE INTO cleared_tracks SELECT sid FROM recommendations WHERE sid=?",
                            (track_id,))
            self.db.execute("DELETE FROM download_jobs WHERE track_id=?", (track_id,))
            self.db.execute("DELETE FROM completed_downloads WHERE download_id=?", (download_id,))

    async def close(self, app):
        self.db.close()

    def save(self, job, rec, revision):
        pub = job["public"]
        cid = rec["candidate_id"]
        row = dict(search_id=pub["search_id"], query=pub["query"], revision=revision,
                   created_at=int(time.time()), **rec, **(job["rows"][cid] if cid else {}))
        with self.db:
            row.update(title=pub.get("title"), artist=pub.get("artist", ""))
            legacy(self.db, row)
            if row["playlist"] != "未分類":
                orders = {r["track_id"]: r["suggested_order"] for r in self.items()
                          if r["playlist_id"] == row["playlist_id"] and r.get("suggested_order")}
                previous = orders.pop(row["track_id"], None)
                used = set(orders.values())
                n = row.get("suggested_order", previous)
                if not n or n in used:
                    n = free_order(used, 1 if n else max(used, default=0) + 1)
                row["suggested_order"] = n
            write(self.db, row)
        return row

    def playlists(self):
        result = {pid: dict(playlist_id=pid, name=name, total=0, missing=0)
                  for pid, name in self.db.execute("SELECT pid,name FROM playlists ORDER BY rowid DESC")}
        for row in self.items():
            info = result[row["playlist_id"]]
            info["total"] += 1
            info["missing"] += not row["sources"]
        return list(result.values())

    def items(self):
        for payload, in self.db.execute("SELECT payload FROM recommendations ORDER BY id DESC"):
            yield json.loads(payload)

    def snapshot(self):
        revisions = list(self.db.execute("SELECT revision FROM recommendations ORDER BY id"))
        names = list(self.db.execute("SELECT pid,name FROM playlists ORDER BY pid"))
        return hashlib.sha256(json.dumps([revisions, names]).encode()).hexdigest()

    def remove(self, data):
        if not isinstance(data, dict):
            raise web.HTTPBadRequest(text="請指定要清除的項目")
        with self.db:
            if set(data) == {"snapshot", "playlist_id"}:
                if self.snapshot() != data["snapshot"]:
                    raise web.HTTPConflict(text="歌單已變更，請重新確認")
                pid = data["playlist_id"]
                if not isinstance(pid, str) or not self.db.execute(
                        "DELETE FROM playlists WHERE pid=?", (pid,)).rowcount:
                    raise web.HTTPConflict(text="歌單已不存在")
                ids = [r["track_id"] for r in self.items() if r["playlist_id"] == pid]
                self.db.executemany("DELETE FROM recommendations WHERE sid=?", [(i,) for i in ids])
            elif set(data) == {"snapshot"}:
                if self.snapshot() != data["snapshot"]:
                    raise web.HTTPConflict(text="清單已變更，請重新確認")
                ids = [r[0] for r in self.db.execute("SELECT sid FROM recommendations")]
                self.db.execute("DELETE FROM recommendations")
                self.db.execute("DELETE FROM playlists")
            elif set(data) == {"revisions"}:
                revs = data["revisions"]
                if not isinstance(revs, list) or not 1 <= len(revs) <= 50 or not all(
                        isinstance(r, str) for r in revs):
                    raise web.HTTPBadRequest(text="請選取 1 到 50 筆")
                ids = []
                for rev in revs:
                    found = self.db.execute("SELECT sid FROM recommendations WHERE revision=?", (rev,)).fetchone()
                    if not found:
                        raise web.HTTPConflict(text="推薦已變更，請重新確認")
                    ids.append(found[0])
                    self.db.execute("DELETE FROM recommendations WHERE revision=?", (rev,))
            else:
                raise web.HTTPBadRequest(text="清除條件不正確")
            self.db.executemany("DELETE FROM cleared_tracks WHERE track_id=?", [(tid,) for tid in ids])
        return ids

    def digest(self, value):
        return hmac.new(self.key, value.encode(), hashlib.sha256).hexdigest()

    def authorized(self, request):
        raw = request.cookies.get(self.cookie)
        if not raw or not self.key or request.headers.get("X-Slsk-Review") != "1":
            return False
        return bool(self.db.execute("SELECT 1 FROM sessions WHERE digest=? AND expires>?",
                                    (self.digest(raw), int(time.time()))).fetchone())

    async def login(self, request):
        # Only a valid owner bearer token may mint a session.
        data = await request.json()
        if not isinstance(data, dict) or data.get("secure") not in (True, False):
            raise web.HTTPBadRequest(text="Invalid session request")
        now = int(time.time())
        raw = secrets.token_urlsafe(32)
        with self.db:
            self.db.execute("DELETE FROM sessions WHERE expires<=? OR digest=?",
                            (now, self.digest(request.cookies.get(self.cookie, ""))))
            self.db.execute("INSERT INTO sessions VALUES (?,?)", (self.digest(raw), now + MAX_AGE))
        res = web.json_response({"ok": True}, headers={"Cache-Control": "no-store"})
        # The browser's default cookie path retains any reverse proxy prefix.
        res.set_cookie(self.cookie, raw, httponly=True, samesite="Strict", max_age=MAX_AGE,
                       secure=request.secure or bool(data["secure"]), path="")
        return res

    async def logout(self, request):
        with self.db:
            self.db.execute("DELETE FROM sessions WHERE digest=?",
                            (self.digest(request.cookies.get(self.cookie, "")),))
        res = web.json_response({"ok": True})
        res.del_cookie(self.cookie, path="")
        return res
