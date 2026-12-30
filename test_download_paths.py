import sqlite3
import tempfile
import unittest
from pathlib import Path

from download_paths import clean_folder, destination, playlist_folder


class DownloadPathTests(unittest.TestCase):
    def test_windows_safe_names(self):
        for name, expected in [
            ("../危險\\名稱", ".._危險_名稱"), ("NUL", "_NUL"),
            ("COM1.txt", "_COM1.txt"), ("Album.flac", "Album.flac"),
            (" .. ", "Playlist"), ("A:B", "A_B"), ("a. ", "a"),
        ]:
            self.assertEqual(clean_folder(name), expected)
        self.assertLessEqual(len(clean_folder("歌"*100).encode("utf-8")), 180)

    def test_folder_collisions_and_stability(self):
        with tempfile.TemporaryDirectory() as temp, sqlite3.connect(":memory:") as db:
            root = Path(temp)
            (root / "Live").mkdir()
            db.execute("CREATE TABLE playlist_folders(pid PRIMARY KEY, folder, folder_key UNIQUE)")
            a = playlist_folder(db, "aaaaaaaaaa", "A:B", root)
            b = playlist_folder(db, "bbbbbbbbbb", "a_b", root)
            c = playlist_folder(db, "cccccccccc", "LIVE", root)
            self.assertEqual(a, "A_B")
            self.assertEqual(b, "a_b [bbbbbbbb]")
            self.assertEqual(c, "LIVE [cccccccc]")
            self.assertEqual(playlist_folder(db, "aaaaaaaaaa", "New name", root), a)

    def test_reject_traversal_and_links(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for bad in ("../outside", "C:\\escape", ".", "..", "A/B", "NUL"):
                with self.assertRaises(ValueError):
                    destination(root, bad, create=True)
            actual = destination(root, "Album", create=True)
            self.assertEqual(actual, root / "Album")
            try:
                (root / "link").symlink_to(actual, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks unavailable")
            with self.assertRaises(OSError):
                destination(root, "link")
