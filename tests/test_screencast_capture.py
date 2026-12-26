"""Only a successful chooser may report a selection or a user cancellation."""
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from screencast_capture import ScreencastCapture


class ChooserExitTests(unittest.IsolatedAsyncioTestCase):
    async def review(self, status, reply):
        generation = b'abcdefgh'
        capture = ScreencastCapture(Mock())
        capture.exchange = AsyncMock(side_effect=[generation + b'[{"kind":"display"}]', b''])
        process = Mock(returncode=status, communicate=AsyncMock(return_value=(reply, None)))
        with patch('screencast_capture.asyncio.create_subprocess_exec', return_value=process):
            try:
                return await capture.review({}, 'luma.test')
            finally:
                # Retire exactly the offered generation, without approving a source.
                self.assertEqual([call.args[0] for call in capture.exchange.await_args_list],
                                 [b'P\x01', b'Z' + generation])

    async def test_successful_cancel(self):
        self.assertIsNone(await self.review(0, b'canceled\n'))

    async def test_failed_chooser_cannot_confirm_even_a_complete_reply(self):
        for status, reply in ((-9, b''), (2, b'canceled\n'), (1, b'0\n')):
            with self.subTest(status=status, reply=reply), self.assertRaises(OSError):
                await self.review(status, reply)

    async def test_bad_source_is_not_a_cancel(self):
        for reply in (b'', b'true\n', b'1\n', b'-1\n'):
            with self.subTest(reply=reply), self.assertRaises(ValueError):
                await self.review(0, reply)
