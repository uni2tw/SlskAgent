"""Local search and recommendation tools. Downloads require owner approval."""
import argparse
import asyncio
import json
import re
import secrets
import sys
import threading
import time
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path, PureWindowsPath
from swagger_ui_bundle import swagger_ui_path

from aiohttp import web
from playlists import Playlists
from review import Review, review_page
from storage import Store
from slsk_search_py38 import BASE, AUDIO, SlskSearcher, clean_stem, display, validate, progress

VERSIONS = {
    "live": r"\blive\b|現場|现场|演唱會",
    "remix": r"\b(remix|mix)\b|混音",
    "cover": r"\bcover\b|翻唱",
    "instrumental": r"\b(instrumental|karaoke|off vocal)\b|伴奏|純音樂",
    "acoustic": r"\bacoustic\b|不插電",
    "demo": r"\bdemo\b", "remaster": r"\bremaster(ed)?\b",
    "short": r"\b(tv size|short ver|radio edit)\b",
    "sped/slowed": r"\b(sped up|slowed|nightcore)\b",
}


def norm(s):
    return re.sub(r"[\W_]+", " ", unicodedata.normalize("NFKC", s).casefold()).strip()


def versions(s):
    return {k for k, pattern in VERSIONS.items() if re.search(pattern, s)}


def prepare(row, query, artist, title):
    validate(row)
    p = PureWindowsPath(row["file"])
    stem = re.sub(r"^\s*\d{1,3}\s*[-.)_ ]+\s*", "", p.stem)
    name = norm(stem) or norm(p.stem)
    context = norm(" ".join(p.parts[-4:-1]))
    all_text = (context + " " + name).strip()
    target = norm(title or query)
    group = norm(artist)
    requested = norm(" ".join((query, artist, title)))
    found = versions(name)
    wanted = versions(requested)
    extra, missing = found - wanted, wanted - found
    def has(term, text):
        return (" " + term + " ") in (" " + text + " ") or (
            not term.isascii() and term in text)
    terms = set(target.split())
    matched = sorted(t for t in terms if has(t, all_text))
    in_name = sorted(t for t in terms if has(t, name))
    artist_match = has(group, all_text) if group else None
    expected = norm(artist + " " + title) if title else target
    similarity = max(SequenceMatcher(None, t, name).ratio() for t in (target, expected))
    if title and has(target, name):
        similarity = 1
    score = (40*len(matched) + 25*len(in_name))/max(1, len(terms)) + 35*similarity
    if group and not artist_match:
        score -= 30
    score -= 23*len(extra) + 28*len(missing)
    return dict(filename=p.name, folders=[display(x) for x in p.parts[-4:-1]],
                user=display(row["user"]), size_bytes=row["size"], format=p.suffix[1:].lower(),
                free_slots=row["free_slots"], queue_size=row["queue_size"], speed_Bps=row["speed"],
                text_score=round(max(0, score), 1), artist_match=artist_match,
                terms_in_filename=in_name, terms_not_found=sorted(terms-set(matched)),
                extra_versions=sorted(extra), missing_versions=sorted(missing))


def demo_rows():
    return [dict(user="demo" + str(i), file="Sample Band\\Album\\" + n,
                 size=4000000*(i+1), free_slots=i != 0, queue_size=0 if i else 2, speed=100000)
            for i, n in enumerate(["01 - Sample Band - Blue Sky.flac",
                                    "Sample Band - Blue Sky (Live).mp3",
                                    "Blue Sky (Instrumental).flac",
                                    "Sample Band - Blue Sky (Remix).flac"])]


def field(data, key, limit, required=True):
    val = data.get(key, "")
    if not isinstance(val, str) or len(val) > limit or not val.isprintable() or (required and not val.strip()):
        raise web.HTTPBadRequest(text="Invalid field " + key)
    return val.strip()


class Service:
    def __init__(self, client, demo):
        self.client, self.demo = client, demo
        self.jobs = {}
        self.task = None
        self.download_task = None
        self.pending = None
        self.console_busy = False
        self.closing = False
        self.review = Review(self)

    def prune(self):
        now = time.monotonic()
        self.jobs = {k: v for k, v in self.jobs.items() if now-v["created"] < 1800}

    def job(self, sid):
        self.prune()
        if sid not in self.jobs:
            raise web.HTTPNotFound(text="Unknown or expired search")
        return self.jobs[sid]

    async def start(self, request):
        data = await request.json()
        if not isinstance(data, dict) or set(data)-{"query", "artist", "title", "limit"}:
            raise web.HTTPBadRequest(text="Invalid search body")
        q = field(data, "query", 180)
        artist, title = (field(data, k, 120, False) for k in ("artist", "title"))
        limit = data.get("limit", 10)
        if not norm(q) or type(limit) is not int or not 1 <= limit <= 50:
            raise web.HTTPBadRequest(text="Invalid query or limit")
        self.prune()
        if (self.task and not self.task.done()) or len(self.jobs) >= 100:
            raise web.HTTPTooManyRequests(text="Search busy or cache full")
        sid = secrets.token_hex(6)
        job = self.jobs[sid] = dict(created=time.monotonic(), rows={}, public=dict(
            search_id=sid, query=q, artist=artist, title=title, status="searching", demo=self.demo))
        self.task = asyncio.create_task(self.search(job, limit))
        return web.json_response(job["public"], status=202)

    async def search(self, job, limit):
        pub = job["public"]
        try:
            rows = demo_rows() if self.demo else await asyncio.wait_for(
                self.client.search(pub["query"], timeout=25, extensions=AUDIO), 40)
            choices = []
            for row in rows:
                try:
                    info = prepare(row, pub["query"], pub["artist"], pub["title"])
                except ValueError:
                    continue
                choices.append((info, row))
            choices.sort(key=lambda pair: (-pair[0]["text_score"], not pair[0]["free_slots"],
                                           pair[0]["queue_size"], -pair[0]["speed_Bps"]))
            candidates = []
            for i, (info, row) in enumerate(choices[:limit], 1):
                cid = pub["search_id"] + "-" + str(i)
                job["rows"][cid] = row
                candidates.append(dict(candidate_id=cid, **info))
            pub.update(status="done", total=len(choices), candidates=candidates)
        except Exception as exc:
            pub.update(status="failed", error=type(exc).__name__)
            print("搜尋失敗", type(exc).__name__, display(str(exc)))

    async def results(self, request):
        return web.json_response(self.job(request.match_info["sid"])["public"])

    async def recommend(self, request):
        job = self.job(request.match_info["sid"])
        data = await request.json()
        required = {"candidate_id", "reason"}
        optional = {"playlist", "suggested_order", "suggested_filename"}
        if not isinstance(data, dict) or not required <= data.keys() <= required | optional:
            raise web.HTTPBadRequest(text="Require candidate_id and reason. Unknown fields are not allowed.")
        cid = data["candidate_id"]
        if job["public"]["status"] != "done" or (cid is not None and
                (not isinstance(cid, str) or cid not in job["rows"])):
            raise web.HTTPBadRequest(text="Invalid candidate for this search")
        reason = field(data, "reason", 500)
        rec = dict(candidate_id=cid, reason=reason)
        if "playlist" in data:
            rec["playlist"] = field(data, "playlist", 100)
        if "suggested_order" in data:
            order = data["suggested_order"]
            if type(order) is not int or not 1 <= order <= 9999:
                raise web.HTTPBadRequest(text="suggested_order must be an integer from 1 to 9999")
            rec["suggested_order"] = order
        if "suggested_filename" in data:
            try:
                rec["suggested_filename"] = clean_stem(data["suggested_filename"])
            except ValueError as exc:
                raise web.HTTPBadRequest(text=str(exc))
        revision = secrets.token_hex(8)
        previous = job["public"].get("recommendation") or {}
        row = self.store.save(job, rec, revision)
        if "suggested_order" in row:
            rec["suggested_order"] = row["suggested_order"]
        fresh = row["sources"] if cid != previous.get("candidate_id") else []
        receipt = self.review.receipt(row, fresh, int(bool(cid)))
        job["revision"] = revision
        job["public"]["recommendation"] = rec
        print("\nAgent 建議", cid or "無合適候選", reason, flush=True)
        return web.json_response(dict(rec, **receipt, **self.review.feedback(row)))

    def console(self, line):
        value = line.strip()
        if not value:
            return
        if self.download_task and not self.download_task.done():
            print("目前有下載進行中")
            return
        if value == "YES" and self.pending:
            cid = self.pending
            self.pending = None
            approved = True
        else:
            self.pending = None
            cid, approved = value, False
        try:
            job = self.job(cid.split("-")[0])
            row = job["rows"][cid]
        except (web.HTTPNotFound, KeyError):
            print("無效或已過期的編號，未下載")
            return
        if not approved:
            print("搜尋字", job["public"]["query"], "\n檔案", display(row["file"]),
                  "\n分享者", display(row["user"]), "\n大小", row["size"], "bytes")
            self.pending = cid
            print("確認有權下載後輸入 YES，其他文字取消", flush=True)
        elif self.demo:
            print("示範模式，不下載")
        elif self.client.allow_download:
            self.console_busy = True
            self.download_task = asyncio.create_task(self.download(row))

    async def download(self, row):
        try:
            path = await self.client.download(row, on_progress=progress)
            print("\n完成", path)
        except Exception as exc:
            print("\n下載失敗", type(exc).__name__, display(str(exc)))

        finally:
            self.console_busy = False
            if self.review.queue and not self.closing:
                self.download_task = asyncio.create_task(self.review.drain())

    async def close(self, app):
        self.closing = True
        tasks = [t for t in (self.task, self.download_task) if t]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


# Public documentation only. Keep API authentication independent of the URL prefix.
DOCS_HTML = """<!doctype html>
<html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SlskAgent · Swagger UI</title>
<link rel="stylesheet" href="{prefix}docs/swagger-ui.css">
</head><body style="margin:0">
<div id="swagger-ui"></div>
<script src="{prefix}docs/swagger-ui-bundle.js"></script>
<script src="{prefix}docs/init.js"></script>
</body></html>"""

DOCS_INIT = """
const root = new URL(window.location.href);
root.search = root.hash = "";
root.pathname = root.pathname.replace(/docs\\/?$/, "");
SwaggerUIBundle({
  dom_id: "#swagger-ui",
  url: new URL("openapi.json", root).href,
  validatorUrl: null,
  persistAuthorization: false,
  queryConfigEnabled: false,
  supportedSubmitMethods: ["get", "post", "patch", "put"],
  requestInterceptor: function (req) {
    const target = new URL(req.url, root);
    if (target.origin !== root.origin || !target.pathname.startsWith(root.pathname)) {
      throw new Error("Unexpected API destination");
    }
    return req;
  }
});
"""


async def documentation(request):
    headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}
    if request.path == "/openapi.json":
        return web.Response(body=(BASE / "openapi.json").read_bytes(),
                            content_type="application/json", headers=headers)
    if request.path in ("/docs", "/docs/"):
        headers["Content-Security-Policy"] = (
            "default-src 'self'; connect-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'")
        prefix = "../" if request.path.endswith("/") else "./"
        return web.Response(text=DOCS_HTML.format(prefix=prefix),
                            content_type="text/html", headers=headers)
    if request.path == "/docs/init.js":
        return web.Response(text=DOCS_INIT, content_type="application/javascript", headers=headers)
    # Only two explicitly registered filenames are served from the installed wheel.
    return web.FileResponse(Path(swagger_ui_path) / request.path.rsplit("/", 1)[-1],
                            headers=headers)


def make_app(service, token, owner_token=None, db_path=":memory:"):
    if owner_token == token:
        raise ValueError("owner.token must differ from agent.token")
    store = service.store = Store(db_path, owner_token, service.demo)
    review = service.review
    review.transfers.update(store.completed())
    owner_handlers = (review.listing, review.approve, review.control, review.clear, store.login, store.logout)

    @web.middleware
    async def guard(request, handler):
        if handler in (documentation, review_page):
            return await handler(request)
        supplied = request.headers.get("Authorization", "")
        try:
            expected = owner_token if handler in owner_handlers else token
            valid = expected and secrets.compare_digest(supplied.encode(), ("Bearer " + expected).encode())
            if not supplied and handler in owner_handlers and handler != store.login:
                valid = store.authorized(request)
            if not valid:
                raise web.HTTPUnauthorized(text="Bearer token required")
            if request.method in ("POST", "PUT", "PATCH") and request.content_type != "application/json":
                raise web.HTTPUnsupportedMediaType(text="Use application/json")
            if request.path.startswith(("/playlists", "/tracks/")):
                request = request.clone(client_max_size=1048576)
            if handler in (review.approve, review.control):
                # Up to 50 approved names, including JSON-escaped Unicode.
                request = request.clone(client_max_size=65536)
            return await handler(request)
        except web.HTTPException as err:
            return web.json_response({"error": err.text}, status=err.status)
        except (ValueError, UnicodeError):
            return web.json_response({"error": "Invalid JSON"}, status=400)
    app = web.Application(middlewares=[guard], client_max_size=8192)
    for path in ("/docs", "/docs/", "/docs/init.js", "/docs/swagger-ui.css",
                 "/docs/swagger-ui-bundle.js", "/openapi.json"):
        app.router.add_get(path, documentation)
    # Use a separate owner-only namespace, with no fallback to the agent token.
    app.add_routes([web.get("/recommendations", review_page),
                    web.get("/recommendations/", review_page),
                    web.get("/review/items", review.listing, allow_head=False),
                    web.post("/review/session", store.login),
                    web.post("/review/logout", store.logout),
                    web.post("/review/clear", review.clear),
                    web.post("/review/downloads/control", review.control),
                    web.post("/review/downloads", review.approve)])
    app.add_routes([web.post("/searches", service.start),
                    web.get("/searches/{sid}", service.results),
                    web.post("/searches/{sid}/recommendation", service.recommend)])
    app.add_routes(Playlists(service).routes())
    app.on_startup.append(review.restore)
    app.on_cleanup.append(service.close)
    app.on_cleanup.append(store.close)
    return app


def read_key(name):
    path = BASE / name
    if not path.exists():
        path.write_text(secrets.token_urlsafe(32), encoding="ascii")
        path.chmod(0o600)
    token = path.read_text(encoding="ascii").strip()
    if len(token) < 24:
        raise ValueError(name + " 太短")
    return token


async def startup(args):
    token = read_key("agent.token")
    owner_token = read_key("owner.token")
    if owner_token == token:
        raise ValueError("owner.token must differ from agent.token")

    client = None
    if not args.demo:
        client = SlskSearcher(allow_download=True)
        await client.__aenter__()
    service = Service(client, args.demo)
    db_path = BASE / ("review-demo.sqlite3" if args.demo else "review.sqlite3")
    app = make_app(service, token, owner_token, db_path)
    if client:
        app.on_cleanup.append(stop_callback(client))
    if sys.stdin is not None and sys.stdin.isatty():
        loop = asyncio.get_running_loop()
        def read_console():
            for line in sys.stdin:
                if loop.is_closed():
                    return
                loop.call_soon_threadsafe(service.console, line)
        threading.Thread(target=read_console, daemon=True).start()
        print("本機確認已開啟，輸入完整 candidate_id 預覽，再輸入 YES 確認")
    print("示範模式" if args.demo else "Soulseek 已登入", "｜API 金鑰存於 agent.token")
    return app


def stop_callback(client):
    async def stop(app):
        await client.__aexit__(None, None, None)
    return stop


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--demo", action="store_true")
    args = parser.parse_args()
    web.run_app(startup(args), host="127.0.0.1", port=8787, access_log=None)
