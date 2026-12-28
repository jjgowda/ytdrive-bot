import asyncio
import os
import tempfile
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, MagicMock, patch

from pyrogram import raw
from pyrogram.file_id import FileType

with patch.dict(os.environ, APP_ID="1", API_HASH="test", BOT_TOKEN="test",
                GOOGLE_CLIENT_ID="test", GOOGLE_CLIENT_SECRET="test"):
    import bot


class PipelineTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "payload")
        self.client = AsyncMock()
        self.client.storage.dc_id.return_value = 1
        self.media = Obj(file_size=9 * bot.MIB + 17, file_id="test")
        self.session = AsyncMock()
        self.drive = MagicMock()
        decoded = Obj(file_type=FileType.DOCUMENT, dc_id=1, media_id=1,
                      access_hash=1, file_reference=b"", thumbnail_size="")
        for mock in (patch("pyrogram.file_id.FileId.decode", return_value=decoded),
                     patch("pyrogram.session.Session", return_value=self.session),
                     patch.object(bot, "DRIVE_CHUNK", 4 * bot.MIB),
                     patch.object(bot, "account_drive", return_value=self.drive)):
            mock.start()
            self.addCleanup(mock.stop)

    async def transfer(self):
        return await bot.parallel_download_media(
            self.client, self.media, self.path, bot.ProgressTracker(AsyncMock(), "test"),
            {"folder": "root"})

    async def test_overlap_and_retry(self):
        uploaded = asyncio.Event()
        loop = asyncio.get_running_loop()
        expected = b"".join(bytes([i+1]) * bot.MIB for i in range(9)) + b"x" * 17
        output = bytearray()
        attempts = 0

        async def fetch(req, **kwargs):
            if req.offset == 0:
                await asyncio.sleep(0.05)
            if req.offset >= 8 * bot.MIB:
                await uploaded.wait()
            return raw.types.upload.File(type=raw.types.storage.FileUnknown(), mtime=0,
                                         bytes=expected[req.offset:req.offset+req.limit])

        def chunk():
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                raise TimeoutError()
            media = self.drive.files().create.call_args.kwargs["media_body"]
            output.extend(media.getbytes(len(output), media.chunksize()))
            loop.call_soon_threadsafe(uploaded.set)
            if len(output) == len(expected):
                return None, {"webViewLink": "done"}
            return Obj(resumable_progress=len(output)), None

        self.session.invoke.side_effect = fetch
        self.drive.files().create.return_value.next_chunk.side_effect = chunk
        self.assertEqual(await asyncio.wait_for(self.transfer(), 6), "done")
        self.assertEqual(output, expected)
        self.assertEqual(attempts, 4)
        self.session.stop.assert_awaited_once()

    async def test_cancel(self):
        started = asyncio.Event()

        async def blocked(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        self.session.invoke.side_effect = blocked
        task = asyncio.create_task(self.transfer())
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.session.stop.assert_awaited_once()
        self.drive.files().create.return_value.next_chunk.assert_not_called()
