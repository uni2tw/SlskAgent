import tempfile
import unittest
from unittest.mock import patch, AsyncMock
from aioslsk.search.model import SearchResult
from aioslsk.protocol.primitives import FileData
from slsk_search_py38 import SlskSearcher, SoulSeekClient, Path, save, asyncio, json


class Tests(unittest.IsolatedAsyncioTestCase):
    async def staged(self, folder=None):
        self.s.allow_download = True
        task = asyncio.create_task(self.s.download(self.row, timeout=3, folder=folder))
        await asyncio.sleep(.03)
        t = self.manager.transfers[0]
        await t.state.initialize()
        await self.manager._prepare_download_path(t)
        await t.state.start_transferring()
        part = Path(t.local_path)
        self.assertEqual(part.suffix, ".part")
        self.assertFalse(part.with_suffix("").exists())
        part.write_bytes(b"abc")
        t.bytes_transfered = t.filesize = 3
        return task, t, part

    async def test_collision_during_transfer(self):
        task, t, part = await self.staged()
        existing = part.with_suffix("")
        existing.write_bytes(b"old")
        await t.state.complete()
        path = await task
        self.assertEqual(path.name, "曲目 (1).flac")
        self.assertEqual(path.read_bytes(), b"abc")
        self.assertEqual(existing.read_bytes(), b"old")
        self.assertFalse(part.exists())

    async def test_playlist_publish_only_after_verified_transfer(self):
        task, t, part = await self.staged("週末")
        final_dir = self.s.directory / "週末"
        self.assertEqual(part.parent, self.s.directory)
        self.assertFalse(final_dir.exists())
        final_dir.mkdir()
        existing = final_dir / "曲目.flac"
        existing.write_bytes(b"old")
        await t.state.complete()
        path = await task
        self.assertEqual(path, final_dir / "曲目 (1).flac")
        self.assertEqual(path.read_bytes(), b"abc")
        self.assertEqual(existing.read_bytes(), b"old")
        self.assertFalse(part.exists())

    async def test_playlist_publish_failure_keeps_part(self):
        from slsk_search_py38 import StopFailed
        task, t, part = await self.staged("週末")
        (self.s.directory / "週末").write_bytes(b"not a folder")
        await t.state.complete()
        with self.assertRaises(StopFailed):
            await task
        self.assertEqual(part.read_bytes(), b"abc")

    async def test_playlist_bad_size_does_not_create_folder(self):
        task, t, part = await self.staged("週末")
        part.write_bytes(b"ab")
        await t.state.complete()
        with self.assertRaises(IOError):
            await task
        self.assertFalse((self.s.directory / "週末").exists())
        self.assertTrue(part.exists())

    async def test_bad_size_keeps_part(self):
        task, t, part = await self.staged()
        part.write_bytes(b"ab")
        await t.state.complete()
        with self.assertRaisesRegex(IOError, "part"):
            await task
        self.assertEqual(part.read_bytes(), b"ab")
        self.assertFalse(part.with_suffix("").exists())
        await self.transfer(False)
        self.assertEqual(part.read_bytes(), b"ab")
        self.assertEqual(part.with_suffix("").read_bytes(), b"abc")

    async def test_failure_discards_part(self):
        task, t, part = await self.staged()
        await t.state.fail("offline")
        with self.assertRaisesRegex(RuntimeError, "offline"):
            await task
        self.assertFalse(part.exists())
        self.assertFalse(part.with_suffix("").exists())

    async def test_abort_active_transfer(self):
        self.s.allow_download = True
        task = asyncio.create_task(self.s.download(self.row, start_timeout=15))
        await asyncio.sleep(.03)
        transfer = self.manager.transfers[0]
        await transfer.state.initialize()
        await self.manager._prepare_download_path(transfer)
        await transfer.state.start_transferring()
        path = Path(transfer.local_path)
        self.assertEqual(path.name, "曲目.flac.part")
        path.write_bytes(b"a")
        transfer.bytes_transfered = 1
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        self.assertEqual(transfer.state.VALUE.name, "ABORTED")
        self.assertFalse(path.exists())

    async def test_abort_requeued_preserves_completed_file(self):
        from slsk_search_py38 import SourceWaiting
        await self.transfer(False)
        transfer = self.manager.transfers[0]
        previous = Path(transfer.local_path)
        with self.assertRaises(SourceWaiting):
            await self.s.download(self.row, start_timeout=.02)
        self.assertEqual(previous.read_bytes(), b"abc")
        self.assertEqual(transfer.state.VALUE.name, "ABORTED")

    async def test_initial_bytes_keep_transfer_alive(self):
        self.s.allow_download = True
        task = asyncio.create_task(self.s.download(self.row, start_timeout=.1, timeout=2))
        await asyncio.sleep(.03)
        t = self.manager.transfers[0]
        await t.state.initialize()
        await self.manager._prepare_download_path(t)
        await t.state.start_transferring()
        t.bytes_transfered = 1
        await asyncio.sleep(.2)
        self.assertFalse(task.done())
        Path(t.local_path).write_bytes(b"abc")
        t.bytes_transfered = t.filesize = 3
        await t.state.complete()
        self.assertEqual((await task).read_bytes(), b"abc")

    async def test_remote_position(self):
        from slsk_search_py38 import SourceWaiting
        self.s.allow_download = True
        task = asyncio.create_task(self.s.download(self.row, start_timeout=15))
        await asyncio.sleep(.03)
        t = self.manager.transfers[0]
        t.place_in_queue = 5
        with self.assertRaises(SourceWaiting) as err:
            await asyncio.wait_for(task, 2)
        self.assertEqual(err.exception.place, 5)
        self.assertEqual(t.state.VALUE.name, "ABORTED")

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        for name in ("start", "login", "stop"):
            mock = patch.object(SoulSeekClient, name, new_callable=AsyncMock)
            mock.start()
            self.addCleanup(mock.stop)
        self.s = await SlskSearcher(base=self.base).__aenter__()
        self.addAsyncCleanup(self.s.__aexit__, None, None, None)
        self.manager = self.s.client.transfers
        self.manager.manage_transfers = AsyncMock()
        self.row = dict(user="tester", file=r"music\曲目.flac", size=3)

    async def test_search(self):
        m = self.s.client.searches
        def respond():
            req = next(iter(m.requests.values()))
            f = FileData(1, self.row["file"], 3, "flac", [])
            req.results.append(SearchResult(req.ticket, "tester", shared_items=[f, f]))
        with patch.object(self.s.client.network, "send_server_messages", new_callable=AsyncMock):
            asyncio.get_running_loop().call_later(.005, respond)
            rows = await self.s.search("曲目", .05, ["flac"])
        self.assertEqual(len(rows), 1)
        self.assertFalse(m.requests)
        save(self.base, {"曲目": rows})
        self.assertEqual(json.loads((self.base/"results.json").read_text("utf8"))["曲目"][0]["id"], 1)
        self.assertIn("#1", (self.base/"results.txt").read_text("utf8"))

    async def test_disabled(self):
        with patch.object(self.manager, "download") as mock:
            with self.assertRaises(PermissionError):
                await self.s.download(self.row)
            mock.assert_not_called()

    async def test_invalid(self):
        self.s.allow_download = True
        with self.assertRaises(ValueError):
            await self.s.download(dict(self.row, file="bad.exe"))

    async def test_timeout(self):
        self.s.allow_download = True
        with self.assertRaises(asyncio.TimeoutError):
            await self.s.download(self.row, timeout=.05)
        self.assertEqual(self.manager.transfers[0].state.VALUE.name, "ABORTED")

    async def transfer(self, fail, advertised=3):
        self.row["size"] = advertised
        self.s.allow_download = True
        seen = []
        task = asyncio.create_task(self.s.download(self.row, timeout=3, on_progress=seen.append))
        await asyncio.sleep(.03)
        t = self.manager.transfers[0]
        if fail:
            await t.state.fail("denied")
            with self.assertRaisesRegex(RuntimeError, "denied"):
                await task
        else:
            await t.state.initialize()
            await self.manager._prepare_download_path(t)
            await t.state.start_transferring()
            Path(t.local_path).write_bytes(b"abc")
            t.bytes_transfered = t.filesize = 3
            await t.state.complete()
            path = await task
            self.assertEqual(path.read_bytes(), b"abc")
            self.assertEqual(path.parent, self.s.directory)
            self.assertEqual(seen[-1].state, "COMPLETE")

            return seen[-1].warning

    async def test_stale_listing(self):
        self.assertIn("大小與搜尋紀錄不同", await self.transfer(False, advertised=2))

    async def test_size_checks(self):
        from slsk_search_py38 import verify_size
        path = self.base / "file.flac"
        path.write_bytes(b"abc")
        self.assertEqual(verify_size(path, 3, 3, 3), "")
        self.assertIn("搜尋 4", verify_size(path, 4, 3, 3))
        for expected, received in [(4, 4), (2, 2), (3, 2), (None, 3)]:
            with self.assertRaisesRegex(IOError, "本機 3 bytes"):
                verify_size(path, 3, expected, received)
        path.write_bytes(b"")
        with self.assertRaises(IOError):
            verify_size(path, 0, 0, 0)

    async def test_success(self):
        await self.transfer(False)

    async def test_failure(self):
        await self.transfer(True)


    async def test_selection(self):
        from slsk_search_py38 import run, argparse
        other = dict(self.row, file="other.mp3", free_slots=True, queue_size=0)
        save(self.base, {"test": [other, dict(other, file="b.flac")]})
        args = argparse.Namespace(base=self.base, download=[2, 2], timeout=2, output=None)
        with patch.object(SlskSearcher, "download", return_value="test") as mock:
            self.assertEqual(await run(args), 0)
            mock.assert_awaited_once()
            self.assertEqual(mock.await_args.args[0]["file"], "b.flac")
            args.download = [1, 99]
            with self.assertRaises(ValueError):
                await run(args)
            mock.assert_awaited_once()
