"""Windows-safe playlist subfolders, stable per playlist ID."""
import os
import re
import unicodedata
from pathlib import Path

_RESERVED = re.compile(r"^(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])$", re.I)


def folder_key(name):
    # Case-insensitive allocation even on Linux, for portable collections.
    return unicodedata.normalize("NFC", name).casefold()


def clean_folder(name, suffix=""):
    name = unicodedata.normalize("NFC", name)
    name = "".join("_" if c in '<>:"/\\|?*' or not c.isprintable() else c for c in name)
    name = name.strip().rstrip(". ")
    if not name or name in (".", ".."):
        name = "Playlist"
    if _RESERVED.fullmatch(name.partition(".")[0].rstrip()):
        name = "_" + name
    # Leave room for collision suffixes and keep each filesystem component short.
    while len(name + suffix) > 100 or len((name + suffix).encode("utf-8")) > 180:
        name = name[:-1]
    return (name.rstrip(". ") or "Playlist") + suffix


def playlist_folder(db, pid, name, root=None):
    """Called inside the enqueue transaction, after validating the whole batch."""
    if not pid or not name:
        return ""
    found = db.execute("SELECT folder FROM playlist_folders WHERE pid=?", (pid,)).fetchone()
    if found:
        return found[0]
    reserved = {key for key, in db.execute("SELECT folder_key FROM playlist_folders")}
    if root is not None and root.is_dir():
        reserved.update(folder_key(p.name) for p in root.iterdir())
    base = clean_folder(name)
    candidate, i = base, 0
    while folder_key(candidate) in reserved:
        i += 1
        suffix = " [" + pid[:8] + ("-" + str(i) if i > 1 else "") + "]"
        candidate = clean_folder(base, suffix)
    db.execute("INSERT INTO playlist_folders VALUES (?,?,?)",
               (pid, candidate, folder_key(candidate)))
    return candidate


def destination(root, folder, create=False):
    """Only a normal, immediate child of the configured download root."""
    root = Path(root).resolve()
    if not folder:
        return root
    if not isinstance(folder, str) or clean_folder(folder) != folder:
        raise ValueError("不合法的歌單資料夾")
    path = root / folder
    # Reject symlinks and Windows junctions (including ones pointing within root).
    if path.is_symlink() or path.resolve() != path:
        raise OSError("歌單資料夾不可為連結或指向其他位置")
    if os.path.lexists(path) and not path.is_dir():
        raise OSError("歌單資料夾與既有檔案衝突")
    if create:
        path.mkdir(exist_ok=True)
        if path.is_symlink() or path.resolve() != path:
            raise OSError("歌單資料夾不可為連結或指向其他位置")
    return path
