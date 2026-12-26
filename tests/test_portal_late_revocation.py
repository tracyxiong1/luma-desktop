"""Pause authority boundaries without starting a bus, desktop, or chooser."""
import asyncio
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'scripts'), str(ROOT/'files'), *sys.path]):
    import portal_backend as backend
    import portal_screenshot as shot
    from chooser_validate import validate
    from chooser_identity import decision_fingerprint


class LateRevocationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.writers = []
        self.addCleanup(self.lock)
        self.core = shot.Screenshot.__new__(shot.Screenshot)
        self.core.directory = self.root
        self.core.exchange = self.exchange
        self.backend = backend.Backend.__new__(backend.Backend)
        self.backend.__dict__.update(bus=Mock(), active={}, tasks=set(), stopping=False, record=Mock(),
            screenshot=self.core, screenshot_handle=None, authorized=AsyncMock(return_value=True), output=None,
            chooser_hints=None, screencast=None, open_uri=None, with_document_portal=False, environment={})
        self.handle = backend.OBJECT+'/request/1_2/example'
        self.epoch = (3).to_bytes(8, 'little')

    def lock(self):
        while self.writers:
            os.close(self.writers.pop())

    async def exchange(self, packet, fd=None):
        if packet == b'A':
            self.writers.append(os.dup(fd))
            return (7).to_bytes(8, 'little')
        self.assertEqual(packet, b'C'+self.epoch)
        # The reply was valid when queued. Core locked and unlocked before
        # the backend could consume it.
        self.lock()
        return self.epoch

    async def request(self, interface, member, *fields):
        signature = 'osssa{sv}' if interface == backend.INTERFACE else 'ossa{sv}'
        message = backend.Message(sender=':1.2', serial=1, path=backend.OBJECT, member=member,
            interface=interface, signature=signature, body=[self.handle, *fields])
        await self.backend.request(message)
        self.assertFalse(self.backend.active)
        self.assertIsNone(self.backend.screenshot_handle)
        return self.backend.bus.send.call_args.args[0].body

    async def file(self, method='OpenFile', *, after_exit=None, app=''):
        options = {'files': backend.Variant('aay', [b'new.txt\0'])} if method == 'SaveFiles' else {}
        target = self.root/'test.txt'
        target.write_text('original')
        if method == 'SaveFiles':
            request = dict(mode='save-files', items=[dict(path=str(self.root))], files=['new.txt'])
        else:
            request = dict(mode='save' if method == 'SaveFile' else 'open', items=[dict(path=str(target))])
        decision = validate(request)
        if decision['status'] == 'confirm':
            decision = validate(dict(request, confirmation=decision['confirmation']))
        data = json.dumps(dict(response=0, fingerprint=decision_fingerprint(decision), results={'uris': decision['uris']})).encode()
        process = SimpleNamespace(returncode=0, wait=AsyncMock(side_effect=after_exit),
            stdout=SimpleNamespace(read=AsyncMock(side_effect=[data, b''])),
            stdin=SimpleNamespace(write=Mock(), drain=AsyncMock(), close=Mock()))
        async def inline(function, *args):
            return function(*args)
        api = SimpleNamespace(create_subprocess_exec=AsyncMock(return_value=process), to_thread=inline, timeout=asyncio.timeout,
            subprocess=asyncio.subprocess, get_running_loop=asyncio.get_running_loop)
        with patch.object(backend, 'asyncio', api):
            return await self.request(backend.INTERFACE, method, app, '', 'Pick', options)

    async def test_chooser_has_exited_before_lock(self):
        for method in ('OpenFile', 'SaveFile', 'SaveFiles'):
            with self.subTest(method=method):
                self.assertEqual(await self.file(method, after_exit=self.lock), [1, {}])
                status, results = await self.file(method)
                self.assertEqual(status, 0)
                self.assertEqual(set(results), {'uris'})
                name = 'new.txt' if method == 'SaveFiles' else 'test.txt'
                self.assertEqual(results['uris'].value, [(self.root/name).as_uri()])

    async def test_unchanged_bytes_do_not_approve_a_different_object(self):
        def replace():
            other = self.root/'different.txt'
            other.write_text('original')
            other.replace(self.root/'test.txt')
        for method in ('OpenFile', 'SaveFile'):
            with self.subTest(method=method):
                self.assertEqual(await self.file(method, after_exit=replace), [2, {}])

    async def test_lock_during_last_documents_owner_check(self):
        def owner():
            if self.backend.document_owner.await_count == 2:
                self.lock()
            return ':1.3'
        self.backend.document_owner = AsyncMock(side_effect=owner)
        self.backend.with_document_portal = True
        self.assertEqual(await self.file(app='test.Requester'), [1, {}])

    async def test_lost_frontend_cannot_receive_a_success_reply(self):
        self.backend.authorized.side_effect = (True, False)
        self.assertEqual(await self.file(), [2, {}])

    async def test_open_native_chooser_is_cancelled_on_lock(self):
        value = dict(cancelled=False)
        self.backend.stop_request = AsyncMock()
        done = asyncio.Event()
        self.backend.stop_request.side_effect = lambda _: done.set()
        with ExitStack() as stack:
            await self.backend.watch_file_chooser(stack, value)
            self.lock()
            await asyncio.wait_for(done.wait(), 1)
        self.assertTrue(value['cancelled'])
        self.backend.stop_request.assert_awaited_once_with(value)

    async def screenshot(self, mode, revoke=None):
        async def frame(_):
            fd = os.memfd_create('synthetic')
            os.write(fd, b'\x22\x44\x66\xff'*4)
            return fd, 2, 2

        async def encode(call, *args):
            if revoke == 'before':
                self.lock()
            result = call(*args)
            if revoke == 'after':
                self.lock()
            return result

        self.core.capture_frame = frame
        selection = b'[0,0]' if mode == 'color' else b'[0,0,1,1]'
        self.backend.screenshot_ui = AsyncMock(side_effect=[(self.epoch, b'approved\n'), (self.epoch, selection)])
        options = {'interactive': backend.Variant('b', True)} if mode == 'region' else {}
        method = 'PickColor' if mode == 'color' else 'Screenshot'
        api = SimpleNamespace(to_thread=encode)
        with patch.object(backend, 'asyncio', api), patch.object(shot, 'asyncio', api):
            return await self.request(shot.INTERFACE, method, '', '', options)

    async def test_lock_either_side_of_png_encoding(self):
        for timing in ('before', 'after'):
            with self.subTest(timing=timing):
                self.assertEqual(await self.screenshot('desktop', timing), [2, {}])
                self.assertFalse(list(self.root.iterdir()))
        status, result = await self.screenshot('desktop')
        self.assertEqual(status, 0)
        path, = self.root.iterdir()
        self.assertEqual(result['uri'].value, path.as_uri())
        self.assertTrue(path.read_bytes().startswith(b'\x89PNG'))

    async def test_queued_selection_does_not_release_pixels_after_lock(self):
        for mode in ('color', 'region'):
            with self.subTest(mode=mode):
                self.assertEqual(await self.screenshot(mode), [2, {}])
                self.assertFalse(list(self.root.iterdir()))
