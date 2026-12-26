"""Exercise the Luma side of AppChooser without a desktop, bus or application."""
from array import array
import asyncio
from contextlib import ExitStack
import json
import os
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    import portal_backend
    import portal_chooser_hints as hints
    import portal_open_uri as uri
    from application_service import ApplicationService, EntryError, PortalBusOpen
    from portal_screenshot import Screenshot


class ChoiceRevocationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        apps = root/'applications'
        apps.mkdir()
        for name in ('Review', 'Other'):
            (apps/(name+'.desktop')).write_text(
                f'[Desktop Entry]\nType=Application\nName={name}\nExec=/usr/bin/true %u\n')
        self.file = root/'sample.txt'
        self.file.write_text('synthetic')
        environment = dict(HOME=str(root), XDG_DATA_HOME=str(root), XDG_DATA_DIRS=str(root), PATH='/usr/bin')
        self.generation = 1
        self.writers = []
        self.addCleanup(self.lock)
        core = Screenshot.__new__(Screenshot)
        core.exchange = self.exchange
        self.grants = {('original', 1)}
        self.owner = SimpleNamespace(active={}, stopping=False, environment=environment, record=Mock(),
            chooser_hints=None, screenshot=core, with_document_portal=True, authorized=AsyncMock(return_value=True),
            application_choice_grants=AsyncMock(side_effect=lambda *_: self.grants.copy()))
        self.choice = uri.OpenURI.__new__(uri.OpenURI)
        self.choice.backend = self.owner
        self.choice.approved = {}
        self.choice.lock = asyncio.Lock()
        self.choice.channel = SimpleNamespace(fileno=lambda: 1)
        self.handle = portal_backend.OBJECT + '/request/1_2/choice'
        self.spawn = AsyncMock(return_value=SimpleNamespace(returncode=0, communicate=self.answer))
        self.enterContext(patch.object(uri, 'asyncio', SimpleNamespace(
            wait_for=asyncio.wait_for, subprocess=asyncio.subprocess, create_subprocess_exec=self.spawn,
            to_thread=self.run_inline, get_running_loop=asyncio.get_running_loop)))

    @staticmethod
    async def run_inline(call, *args):
        return call(*args)

    async def exchange(self, packet, fd):
        generation = self.generation.to_bytes(8, 'little')
        if packet == b'A':
            self.writers.append(os.fdopen(os.dup(fd), 'wb'))
            return generation
        self.assertEqual(packet, b'D' + generation)
        return bytes(8)

    def lock(self):
        for writer in self.writers:
            writer.close()
        self.generation += 1

    async def answer(self, data):
        return json.dumps(dict(choice='Review', generation=json.loads(data)['generation'])).encode(), None

    async def choose(self, expected, address=None):
        message = uri.Message(sender=':1.2', serial=1, path=portal_backend.OBJECT, member='ChooseApplication',
            interface=uri.INTERFACE, signature='ossasa{sv}', body=[self.handle, 'test.Requester', '', ['Review'],
                {'uri': uri.Variant('s', address or self.file.as_uri())}])
        reply = await self.choice.choose(message)
        self.assertFalse(self.owner.active)
        self.assertEqual(reply.body[0], expected)
        if expected:
            self.assertEqual(reply.body[1], {})
            self.assertFalse(self.choice.approved)
        else:
            self.assertEqual(reply.body[1]['choice'].value, 'Review')

    async def test_lost_grant_during_frontend_recheck(self):
        def authorize(_):
            self.grants.clear()
            return True
        self.owner.authorized.side_effect = authorize
        await self.choose(2)

    async def test_sandbox_file_observation_can_only_prove_an_explicit_choice(self):
        monitor = hints.ChooserHints(Mock(), ':1.3')
        now = asyncio.get_running_loop().time()
        with self.file.open('rb') as original:
            request = SimpleNamespace(member='OpenFile', sender=':1.2', destination=hints.FRONTEND,
                unix_fds=[original.fileno()], body=['', 0, {'handle_token': uri.Variant('s', 'choice')}])
            reply = SimpleNamespace(sender=':1.1', serial=4, body=[self.handle, 'test.Requester'])
            monitor.remember_original(request, hints.OPEN_URI, now)
            monitor.remember_backend(reply, hints.OPEN_URI, now)
            source, silent = await monitor.take_file(reply)
            self.assertFalse(silent)
            self.assertIsNotNone(source)
            self.addCleanup(os.close, source[0])
            self.assertEqual(source[1], uri.current_identity(self.file.stat()))
            self.assertFalse(monitor.observations)

    async def test_unmatched_destination_discards_the_sandbox_descriptor(self):
        monitor = hints.ChooserHints(Mock(), ':1.3')
        now = asyncio.get_running_loop().time()
        with self.file.open('rb') as original:
            request = SimpleNamespace(member='OpenFile', sender=':1.2', destination=':1.9',
                unix_fds=[original.fileno()], body=['', 0, {'handle_token': uri.Variant('s', 'choice')}])
            reply = SimpleNamespace(sender=':1.1', serial=4, body=[self.handle, 'test.Requester'])
            monitor.remember_original(request, hints.OPEN_URI, now)
            observed = monitor.originals[(hints.OPEN_URI, self.handle)][2]
            self.assertIsNotNone(observed.source.fd)
            monitor.remember_backend(reply, hints.OPEN_URI, now)
            self.assertIsNone(observed.source.fd)
            self.assertEqual(await monitor.take_file(reply), (None, False))

    def scope(self, *, nested=False):
        root = self.file.parent
        view = root/'doc/by-app/test.Requester/grant'
        original = self.file
        if nested:
            original = root/'folder'
            original.mkdir()
            self.file = self.file.rename(original/'sample.txt')
            view /= original.name
        view.mkdir(parents=True)
        alias = view/self.file.name
        alias.write_bytes(self.file.read_bytes())
        handles = self.enterContext(ExitStack())
        host = uri.pin_choice_file(handles, self.file.as_uri(), self.file)
        source = self.enterContext(alias.open('rb'))
        proof = (source.fileno(), uri.current_identity(os.fstat(source.fileno())))
        grants = {(':1.5', 'grant', original, uri.current_identity(self.file.lstat()))}
        return alias, (root, 'test.Requester', self.file, host, grants, proof)

    def test_only_the_original_caller_view_is_delivered(self):
        alias, args = self.scope()
        content = uri.scoped_choice_file(*args)
        self.assertEqual(content.uris, (alias.as_uri(),))
        saved = uri.ContentIntent.parse(content.public())
        saved.validate_files()
        alias.unlink()
        with self.assertRaises(OSError):
            saved.validate_files()
        self.assertTrue(self.file.is_file())

    def test_directory_export_requires_the_same_child_and_descriptor(self):
        alias, args = self.scope(nested=True)
        self.assertEqual(uri.scoped_choice_file(*args).uris, (alias.as_uri(),))
        wrong = alias.with_name('unrelated')
        wrong.write_bytes(alias.read_bytes())
        wrong.replace(alias)
        with self.assertRaises(ValueError):
            uri.scoped_choice_file(*args)

    def test_matching_file_bytes_cannot_substitute_for_a_caller_grant(self):
        alias, args = self.scope()
        other = args[0]/'doc/by-app/test.Other/grant'/alias.name
        other.parent.mkdir(parents=True)
        other.write_bytes(alias.read_bytes())
        with self.assertRaises(ValueError):
            uri.scoped_choice_file(args[0], 'test.Other', *args[2:])
        with self.assertRaises(ValueError):
            uri.scoped_choice_file(*args[:4], set(), args[5])
        alias.write_text('new data')
        with self.assertRaises(ValueError):
            uri.scoped_choice_file(*args)

    async def test_lock_and_unlock_during_frontend_recheck(self):
        def authorize(_):
            self.lock()
            return True
        self.owner.authorized.side_effect = authorize
        await self.choose(2)
        self.owner.authorized.side_effect = None
        await self.choose(0)

    async def test_lock_before_attach_never_starts_the_ui(self):
        def grants(*_):
            self.lock()
            return self.grants.copy()
        self.owner.application_choice_grants.side_effect = grants
        await self.choose(2)
        self.spawn.assert_not_awaited()

    async def test_lock_during_last_grant_check(self):
        def grants(*_):
            if self.owner.application_choice_grants.await_count == 2:
                self.lock()
            return self.grants.copy()
        self.owner.application_choice_grants.side_effect = grants
        await self.choose(2)

    async def test_managed_choice_cannot_dispatch_after_lock(self):
        def authorize(_):
            if self.owner.authorized.await_count == 2:
                self.lock()
            return True
        self.owner.authorized.side_effect = authorize
        self.owner.chooser_hints = object()
        self.choice.lifetime, writer = os.pipe()
        self.addCleanup(os.close, self.choice.lifetime)
        self.addCleanup(os.close, writer)
        await self.choose(2, 'https://example.invalid/')
        self.assertEqual(self.owner.authorized.await_count, 2)

    async def test_closed_or_updated_choice_cannot_commit(self):
        async def close(_):
            await portal_backend.Backend.stop_request(self.owner, self.owner.active[self.handle])
            return True

        async def update(_):
            value = self.owner.active[self.handle]
            value['updates'] = SimpleNamespace(send=len)
            await self.choice.update_choices(value, ['Review', 'Other'])
            return True

        for action in (close, update):
            with self.subTest(action=action.__name__):
                self.owner.authorized.side_effect = action
                await self.choose(1)

    async def test_no_valid_core_generation_fails_closed(self):
        for reply in (bytes(8), b'\xff'*8, b'bad', TimeoutError(), OSError()):
            with self.subTest(reply=reply):
                self.owner.screenshot.exchange = AsyncMock(side_effect=[reply])
                await self.choose(2)
                self.spawn.assert_not_awaited()

    async def test_followup_launch_needs_the_original_lock_generation(self):
        address = 'https://example.invalid/'
        args = (':1.2', self.handle, 'Review.desktop', address, True, [], 10)
        self.choice.dispatch_launch = AsyncMock(return_value=True)
        await self.choose(0, address)
        self.lock()
        self.assertFalse(await self.choice.launch(*args))
        self.choice.dispatch_launch.assert_not_awaited()
        await self.choose(0, address)
        self.assertTrue(await self.choice.launch(*args))
        self.assertIsInstance(self.choice.dispatch_launch.await_args.kwargs['lock_reader'], int)
        self.assertFalse(await self.choice.launch(*args))

    def test_pending_launch_distinguishes_a_lock_from_request_closure(self):
        for index in range(3):
            with self.subTest(closed=index), ExitStack() as stack:
                pipes = [os.pipe() for _ in range(3)]
                pending = PortalBusOpen('request', None, None, '', 0, '23', None, tuple(r for r, _ in pipes))
                stack.callback(pending.close_readers)
                guards = [stack.enter_context(os.fdopen(w, 'wb')) for _, w in pipes]
                worker = SimpleNamespace(worker_request=Mock(side_effect=EntryError('session_locked')))
                ApplicationService.check_pending_portal(worker, pending)
                worker.worker_request.assert_not_called()
                guards[index].close()
                if index == 2:
                    with self.assertRaisesRegex(EntryError, 'session_locked'):
                        ApplicationService.check_pending_portal(worker, pending)
                    worker.worker_request.assert_called_once_with('worker_portal_lock_generation', lock_generation='23')
                    worker.worker_request.side_effect = None
                with self.assertRaises(uri.PortalRequestClosed):
                    ApplicationService.check_pending_portal(worker, pending)
                if index < 2:
                    worker.worker_request.assert_not_called()

    def test_worker_checks_the_core_reader_before_planning(self):
        for selected, readers, locked, allowed in (
            (False, 2, False, True), (False, 3, False, False),
            (True, 2, False, False), (True, 3, False, True), (True, 3, True, False),
        ):
            with self.subTest(selected=selected, readers=readers, locked=locked), ExitStack() as stack:
                handles = array('i')
                for _ in range(readers):
                    reader, writer = os.pipe()
                    handles.append(reader)
                    guard = stack.enter_context(os.fdopen(writer, 'wb'))
                if locked:
                    guard.close()
                request = json.dumps(['0'*32, 'Review.desktop', uri.portal_content('https://example.invalid/').public(),
                                      'a'*64 if selected else '', time.monotonic_ns()+4_000_000_000]).encode()
                ancillary = [(socket.SOL_SOCKET, socket.SCM_RIGHTS, handles.tobytes())]
                worker = SimpleNamespace(portal_socket=Mock(), worker_control=True, worker_failed=False,
                    portal_waiting=None, portal_bus_open=None, audit=Mock(), portal_result=Mock(),
                    refresh=Mock(), plan_entry=Mock(return_value=None))
                worker.portal_socket.recvmsg.return_value = request, ancillary, 0, None
                ApplicationService.receive_portal_launch(worker)
                self.assertEqual(worker.refresh.called, allowed)
                for reader in handles:
                    with self.assertRaises(OSError):
                        os.fstat(reader)
