"""Python 3.8 / aioslsk 1.3.2. Run with --help for CLI usage."""
import argparse
import asyncio
import async_timeout
import json
from itertools import count
import math
import os
import re
import secrets
import sys
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from aioslsk.client import SoulSeekClient
from aioslsk.naming import NamingStrategy
from aioslsk.settings import Settings
from download_paths import destination

BASE = Path(__file__).resolve().parent
AUDIO = (".flac", ".mp3", ".m4a", ".wav", ".ogg", ".aac", ".opus", ".alac", ".ape", ".aiff")


def credentials(path):
    if not path.exists():
        data = dict(username="search" + secrets.token_hex(6), password=secrets.token_hex(16))
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                       "w", encoding="utf-8") as f:
            json.dump(data, f)
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not all(isinstance(data.get(k), str) and data[k] for k in ("username", "password")):
        raise ValueError("請檢查 account.json 的 username 和 password")
    return data


def positive(value):
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("秒數必須是正數")
    return value


def display(value):
    return "".join(c if c.isprintable() else "?" for c in value)


def track_name(remote):
    name = PureWindowsPath(remote)
    stem = re.sub(r"^[0-9]{1,3}[ ._-]+", "", name.stem)
    return (stem or name.stem) + name.suffix


def clean_stem(value):
    """Only a display name, never a directory or an extension."""
    if not isinstance(value, str) or len(value) > 120 or not value.isprintable():
        raise ValueError("檔名請使用 1 至 120 個可顯示的字元")
    stem = re.sub(r'[<>:"/\\|?*]', "_", value).strip().rstrip(". ")
    while stem.lower().endswith(AUDIO):
        stem = stem.rsplit(".", 1)[0].rstrip(". ")
    if not stem or len(stem.encode("utf-8")) > 230:
        raise ValueError("檔名不可空白，且 UTF-8 長度須在 230 bytes 內")
    device = stem.partition(".")[0].rstrip().upper()
    if device in {"AUX", "PRN", "NUL", "CON", "CONIN$", "CONOUT$"} or re.fullmatch(
            r"(COM|LPT)[0-9¹²³]", device):
        stem = "_" + stem
    if len(stem) > 120 or len(stem.encode("utf-8")) > 230:
        raise ValueError("檔名過長")
    return stem


def local_name(remote, number=None, stem=None):
    path = PureWindowsPath(remote)
    if number is not None and (type(number) is not int or number < 1):
        raise ValueError("曲號須為正整數")
    name = path.name if number is None else track_name(remote)
    if stem is not None:
        name = clean_stem(stem) + path.suffix
    return name if number is None else f"{number:02d}_{name}"


class LocalName(NamingStrategy):
    def __init__(self, remote, number, stem):
        self.remote = remote
        self.name = local_name(remote, number, stem)
        self.part = None

    def targets(self, folder):
        path = Path(folder) / self.name
        yield path
        for i in count(1):
            yield path.with_name(f"{path.stem} ({i}){path.suffix}")

    def apply(self, remote_path, local_dir, local_filename):
        if remote_path != self.remote:
            return local_dir, local_filename
        # aioslsk opens in append mode. Reserve an empty file exclusively so
        # a stale partial or another process can never supply a resume offset.
        if self.part is None:
            for target in self.targets(local_dir):
                if os.path.lexists(target):
                    continue
                part = target.with_name(target.name + ".part")
                try:
                    part.touch(exist_ok=False)
                except FileExistsError:
                    continue
                self.part = part
                break
        return local_dir, self.part.name

    def discard(self):
        if self.part is not None:
            try:
                self.part.unlink(missing_ok=True)
            except OSError as exc:
                print("無法清除暫存檔", self.part, exc, file=sys.stderr)

    def publish(self, folder=None):
        # A new file can appear during transfer. Never replace it.
        for target in self.targets(folder if folder is not None else self.part.parent):
            try:
                if os.name == "nt":
                    self.part.rename(target)
                else:
                    # POSIX rename would silently overwrite an existing file.
                    os.link(self.part, target)
                    self.discard()
                return target
            except FileExistsError:
                continue
            except OSError as exc:
                raise IOError(f"無法完成更名，已保留 {self.part}（{exc}）") from exc


def validate(item):
    name = PureWindowsPath(item["file"]).name
    if (not item["user"] or not name.lower().endswith(AUDIO)
            or PureWindowsPath(name).is_reserved()
            or any(c in '<>:"|?*' or not c.isprintable() for c in name)
            or display(item["file"]) != item["file"] or item["size"] < 0):
        raise ValueError("檔名無效或非支援的音檔")


@dataclass(frozen=True)
class Progress:
    state: str
    received: int
    total: int
    speed: float
    warning: str = ""


class StopFailed(Exception):
    """Do not start a fallback when cleanup or local file publication failed."""


class SourceWaiting(Exception):
    """A short start window expired without receiving audio."""
    def __init__(self, place=None):
        self.place = place
        super().__init__(f"排隊第 {place} 位" if place else "尚未開始傳輸")


async def stop_transfer(manager, transfer, position):
    if position is not None:
        position.cancel()
        await asyncio.gather(position, return_exceptions=True)
    if transfer is None:
        return
    # In aioslsk 1.3.2 abort() alone doesn't cancel pending queue/handshake tasks.
    if transfer.is_finalized():
        return
    if transfer.state.VALUE.name in ("QUEUED", "INITIALIZING", "INCOMPLETE"):
        tasks = transfer.cancel_tasks()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
    if not transfer.is_finalized():
        await manager.abort(transfer)


def verify_size(path, advertised, expected, received):
    """Use the live transfer for verification. Search listings may be stale."""
    actual = path.stat().st_size
    details = (f"搜尋 {advertised}、傳輸宣告 {expected}、已接收 {received}、"
               f"本機 {actual} bytes")
    if not actual or actual != expected or actual != received:
        raise IOError(f"無法確認下載大小（{details}），請檢查 {path}")
    if advertised != actual:
        return f"下載完成，大小與搜尋紀錄不同（{details}）。請確認音檔內容。"
    return ""


class SlskSearcher:
    def __init__(self, *, allow_download=False, base=BASE, download_dir=None):
        self.base = Path(base).resolve()
        self.directory = Path(download_dir).resolve() if download_dir else self.base / "downloads"
        self.allow_download = allow_download
        self.client = None
        self._lock = asyncio.Lock()

    async def __aenter__(self):
        self.base.mkdir(parents=True, exist_ok=True)
        settings = Settings(_env_prefix="SLSK_APP_", credentials=credentials(self.base / "account.json"),
                            network={"upnp": {"enabled": False}},
                            shares={"directories": [], "scan_on_start": False,
                                    "download": str(self.directory)})
        self.client = SoulSeekClient(settings)
        try:
            async with async_timeout.timeout(45):
                await self.client.start()
                await self.client.login()
        except BaseException:
            with suppress(Exception):
                await self.client.stop()
            raise
        return self

    async def __aexit__(self, *args):
        await self.client.stop()

    async def search(self, query, timeout=25, extensions=None):
        """Return public results. None keeps all file types in memory."""
        seconds = positive(timeout)
        if not query.strip():
            raise ValueError("搜尋字串不可空白")
        if isinstance(extensions, str):
            extensions = [extensions]
        suffixes = tuple("." + x.lower().lstrip(".") for x in extensions or ())
        manager = self.client.searches
        req = await manager.search(query.strip())
        try:
            await asyncio.sleep(seconds)
        finally:
            if req.ticket in manager.requests:
                manager.remove_request(req)
        unique = {}
        for r in req.results:
            for f in r.shared_items:
                if suffixes and not f.filename.lower().endswith(suffixes):
                    continue
                unique[r.username, f.filename] = dict(
                    user=r.username, file=f.filename, size=f.filesize,
                    free_slots=r.has_free_slots, speed=r.avg_speed, queue_size=r.queue_size)
        return sorted(unique.values(), key=lambda x: -x["size"])

    async def download(self, item, *, timeout=1800, on_progress=None, track=None, stem=None,
                       start_timeout=None, folder=None):
        """Download one audio result. on_progress is a synchronous callback."""
        if self.allow_download is not True:
            raise PermissionError("下載未開啟，請設定 allow_download=True")
        validate(item)
        seconds = positive(timeout)
        window = positive(start_timeout) if start_timeout is not None else None
        async with self._lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            try:
                destination(self.directory, folder)
            except (ValueError, OSError) as exc:
                raise StopFailed("無法使用歌單資料夾：" + str(exc)) from exc
            manager = self.client.transfers
            t = None
            position = None
            loop = asyncio.get_running_loop()
            # The manager reuses completed transfers. Detach the old path before
            # requeueing so aborting this attempt cannot delete the previous file.
            for old in manager.get_downloads() if hasattr(manager, "get_downloads") else ():
                if (old.username == item["user"] and old.remote_path == item["file"]
                        and old.state.VALUE.name in ("COMPLETE", "FAILED")):
                    old.reset_progress()
            rule = LocalName(item["file"], track, stem)
            # Last strategy owns both partial and final name collisions.
            self.client.shares.naming_strategies.append(rule)
            keep_part = False
            try:
                async with async_timeout.timeout(seconds):
                    started = loop.time()
                    pending = asyncio.create_task(manager.download(item["user"], item["file"]))
                    try:
                        t = await asyncio.shield(pending)
                    except asyncio.CancelledError:
                        t = await pending
                        raise
                    while True:
                        state = t.state.VALUE.name
                        if t.is_finalized():
                            if state != "COMPLETE":
                                raise RuntimeError(t.fail_reason or state)
                            keep_part = True
                            path = Path(t.local_path)
                            if path != rule.part:
                                raise IOError("下載暫存路徑不符，請檢查傳輸紀錄")
                            warning = verify_size(path, item["size"], t.filesize, t.bytes_transfered)
                            try:
                                if on_progress:
                                    on_progress(Progress("PUBLISHING", t.bytes_transfered, t.filesize, 0))
                                path = rule.publish(destination(self.directory, folder, create=True))
                            except (OSError, ValueError) as exc:
                                # A successfully verified partial is retained for recovery;
                                # retrying a different peer cannot fix a local path error.
                                raise StopFailed("無法歸檔，已保留暫存檔：" + str(exc)) from exc
                            t.local_path = str(path)
                            if on_progress:
                                on_progress(Progress(state, t.bytes_transfered, t.filesize,
                                                     t.get_speed(), warning))
                            return path
                        if t.bytes_transfered:
                            window = None
                        if window is not None:
                            place = t.place_in_queue if state == "QUEUED" else None
                            if (place and place > 0) or loop.time() - started >= window:
                                raise SourceWaiting(place)
                            if (state == "QUEUED" and t.remotely_queued and position is None
                                    and loop.time() - started >= 1):
                                position = asyncio.create_task(manager.request_place_in_queue(t))
                        if on_progress:
                            on_progress(Progress(state, t.bytes_transfered,
                                                 t.filesize or item["size"], t.get_speed()))
                        await asyncio.sleep(min(.5, window or .5))
            finally:
                try:
                    if position is not None or (t is not None and not t.is_finalized()):
                        cleanup = asyncio.create_task(stop_transfer(manager, t, position))
                        try:
                            await asyncio.shield(cleanup)
                        except asyncio.CancelledError:
                            await cleanup
                            raise
                    if not keep_part:
                        rule.discard()
                except Exception as exc:
                    raise StopFailed("無法確認前一筆已中斷，停止切換來源") from exc
                finally:
                    self.client.shares.naming_strategies.remove(rule)


def save(base, results):
    lines = []
    index = 0
    for query, rows in results.items():
        audio = [r for r in rows if r["file"].lower().endswith(AUDIO)]
        users = len({r["user"] for r in audio})
        lines.append(f"\n=== {display(query)}：{len(audio)} 個音檔，{users} 位使用者 ===")
        for r in audio:
            index += 1
            r["id"] = index
            slot = "有空位" if r["free_slots"] else "無空位"
            lines.append(f'#{index} [{display(r["user"])}] {display(r["file"])} '
                         f'({r["size"]/1048576:.2f} MiB，{slot}，排隊 {r["queue_size"]})')
    for name, content in (("results.json", json.dumps(results, ensure_ascii=False, indent=2)),
                          ("results.txt", "\n".join(lines))):
        tmp = base / (name + ".tmp")
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(base / name)


def progress(p):
    percent = f"{100*p.received/p.total:.1f}%" if p.total else "?"
    print(f"\r{p.state:14} {percent:>7} {p.received/1048576:.2f} / "
          f"{p.total/1048576:.2f} MiB  {p.speed/1024:.1f} KiB/s     ", end="", flush=True)

    if p.warning:
        print("\n注意", p.warning)


async def run(args):
    base = args.base.resolve()
    if args.download:
        data = json.loads((base / "results.json").read_text(encoding="utf-8-sig"))
        lookup = {r["id"]: r for rows in data.values() for r in rows if "id" in r}
        selected = {}
        for n in args.download:
            if n not in lookup:
                raise ValueError(f"找不到編號 #{n}，請確認最新的 results.txt")
            row = lookup[n]
            validate(row)
            selected.setdefault((row["user"], row["file"]), (n, row))
        failed = 0
        async with SlskSearcher(base=base, allow_download=True, download_dir=args.output) as s:
            for n, row in selected.values():
                print(f'#{n} [{display(row["user"])}] {display(row["file"])}')
                try:
                    path = await s.download(row, timeout=args.timeout, on_progress=progress)
                    print("\n完成", path)
                except Exception as exc:
                    failed += 1
                    print("\n失敗", type(exc).__name__, display(str(exc)))
        return int(failed > 0)

    queries = args.query or (base / "queries.txt").read_text(encoding="utf-8-sig").splitlines()
    queries = list(dict.fromkeys(q.strip() for q in queries if q.strip()))
    if not queries:
        raise ValueError("請在 queries.txt 每行輸入一個關鍵字")
    results = {}
    async with SlskSearcher(base=base) as s:
        for q in queries:
            print("搜尋中", display(q), flush=True)
            results[q] = await s.search(q, timeout=args.wait)
            save(base, results)
            print("公開檔案數", len(results[q]))
    print("請查看", base / "results.txt", "及 results.json")
    return 0


def main():
    p = argparse.ArgumentParser(description="Soulseek 批次搜尋，預設只搜尋。下載限已獲授權的音檔。")
    group = p.add_mutually_exclusive_group()
    group.add_argument("-q", "--query", action="append", help="可重複指定，預設讀取 queries.txt")
    group.add_argument("--download", type=int, nargs="+", metavar="ID", help="啟用下載並指定上次搜尋的編號")
    p.add_argument("--base", type=Path, default=BASE, help="帳號及清單目錄，預設為程式所在目錄")
    p.add_argument("--output", type=Path, help="下載目錄，預設為 base 下的 downloads")
    p.add_argument("--wait", type=positive, default=25, help="每次搜尋秒數")
    p.add_argument("--timeout", type=positive, default=1800, help="單檔下載秒數，含排隊")
    args = p.parse_args()
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(type(exc).__name__, display(str(exc)), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
