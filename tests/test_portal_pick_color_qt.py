"""Capture prompts and pickers both need ordered keyboard and pointer delivery."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    import portal_backend


class PickerQtTests(unittest.IsolatedAsyncioTestCase):
    async def test_picker_keeps_the_private_connection_and_snapshot(self):
        parent = dict(QT_QPA_PLATFORM='wayland', WAYLAND_SOCKET='999', LD_LIBRARY_PATH='/project/lib:/wheel',
                      LUMA_QT_GUI_LIBRARY='/project/lib/libQt6Gui.so.6', QT_PLUGIN_PATH='/project/plugins')
        backend = SimpleNamespace(environment=parent.copy(), record=Mock(), screenshot=AsyncMock())
        backend.screenshot.start.return_value = b'epoch'
        backend.screenshot.start_window_list.return_value = b'epoch', []
        frame = (900, 8, 6)
        text = dict(mode='region', purpose='screen-text', requester=42)
        for request, snapshot in [
            (dict(mode='color'), None), (dict(mode='color'), frame),
            (dict(mode='region'), None), (dict(mode='region'), frame),
            (dict(mode='desktop'), None), (dict(text, mode='window-list'), None),
            (text, None), (dict(text, outputs=[]), frame),
            (dict(text, window_capture=True, outputs=[]), frame),
            (dict(mode='region', purpose='other'), frame),
        ]:
            with self.subTest(request=request, snapshot=bool(snapshot)):
                process = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b'canceled\n', None)))
                with patch('portal_backend.asyncio.create_subprocess_exec', return_value=process) as spawn:
                    result = await portal_backend.Backend.screenshot_ui(
                        backend, {'cancelled': False}, request, b'epoch', snapshot)
                self.assertEqual(result, (b'epoch', None))
                self.assertEqual(backend.environment, parent)
                wire = json.loads(process.communicate.await_args.args[0])
                passed = spawn.await_args.kwargs['pass_fds']
                self.assertEqual(passed[1:], (900,) if snapshot else ())
                self.assertEqual(wire.get('frame_fd'), 900 if snapshot else None)
                expected = dict(parent, WAYLAND_SOCKET=str(passed[0]))
                self.assertEqual(spawn.await_args.kwargs['env'], expected)

    async def test_revoked_snapshot_never_starts_the_picker(self):
        backend = SimpleNamespace(screenshot=AsyncMock())
        for mode in ('color', 'region'):
            with self.subTest(mode=mode), patch('portal_backend.asyncio.create_subprocess_exec') as spawn:
                result = await portal_backend.Backend.screenshot_ui(
                    backend, {'cancelled': True}, {'mode': mode}, b'epoch', (900, 8, 6))
                self.assertEqual(result, (b'epoch', None))
                spawn.assert_not_awaited()
