"""Local CLI adapter for agents with command tools. No download operation."""
import argparse
import json
import sys
import time
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
import re


def call(path, body=None):
    token = Path(__file__).with_name("agent.token").read_text("ascii").strip()
    data = None if body is None else json.dumps(body).encode()
    req = Request("http://127.0.0.1:8787/searches" + path, data=data,
                  headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    with urlopen(req, timeout=10) as r:
        return json.load(r)


def main():
    parser = argparse.ArgumentParser()
    cmd = parser.add_subparsers(dest="op", required=True)
    search = cmd.add_parser("search")
    search.add_argument("query")
    search.add_argument("--artist", default="")
    search.add_argument("--title", default="")
    search.add_argument("--limit", type=int, default=10)
    search.add_argument("--no-wait", action="store_true")
    cmd.add_parser("results").add_argument("sid")
    rec = cmd.add_parser("recommend")
    rec.add_argument("sid")
    rec.add_argument("candidate_id", help="ID or none")
    rec.add_argument("reason")
    rec.add_argument("--playlist")
    rec.add_argument("--suggested-order", type=int)
    rec.add_argument("--suggested-filename", help="曲名 - 歌手，不含曲號及副檔名")
    a = parser.parse_args()
    if a.op == "search":
        res = call("", dict(query=a.query, artist=a.artist, title=a.title, limit=a.limit))
        for _ in range(45):
            if a.no_wait or res["status"] != "searching":
                break
            time.sleep(1)
            res = call("/"+res["search_id"])
    else:
        if not re.fullmatch("[0-9a-f]{12}", a.sid):
            parser.error("invalid search id")
        if a.op == "results":
            res = call("/"+a.sid)
        else:
            extra = {k: vars(a)[k] for k in ("playlist", "suggested_order", "suggested_filename")
                     if vars(a)[k] is not None}
            res = call("/"+a.sid+"/recommendation",
                       dict(candidate_id=None if a.candidate_id == "none" else a.candidate_id,
                            reason=a.reason, **extra))
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        main()
    except HTTPError as exc:
        sys.exit(str(exc.code)+" "+exc.read().decode())
    except (URLError, FileNotFoundError, TimeoutError) as exc:
        sys.exit("請先啟動 server.py。"+str(exc))
