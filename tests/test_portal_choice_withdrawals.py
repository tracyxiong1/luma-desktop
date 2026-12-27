"""A profile edit can withdraw, never enlarge, an existing Portal offer."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    import portal_backend
    import portal_open_uri as uri


MIME = 'x-scheme-handler/https'


class URIWithdrawalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = self.root/'mimeapps.list'
        self.apps = self.root/'applications'
        self.apps.mkdir()
        for name in ('First', 'Second', 'Other'):
            (self.apps/(name+'.desktop')).write_text(
                f'[Desktop Entry]\nType=Application\nName={name}\nExec=/usr/bin/true %u\n')
        env = dict(HOME=str(self.root), XDG_CONFIG_HOME=str(self.root),
                   XDG_DATA_HOME=str(self.root), XDG_DATA_DIRS=str(self.root), PATH='/usr/bin')
        self.owner = SimpleNamespace(environment=env, stopping=False, caller_pid=AsyncMock(return_value=23),
                                     authorized=AsyncMock(return_value=True), stop_request=AsyncMock())
        self.api = uri.OpenURI.__new__(uri.OpenURI)
        self.api.backend = self.owner
        self.api.lock = asyncio.Lock()
        self.api.dispatch_launch = AsyncMock(return_value=True)
        content = uri.portal_content('https://example.invalid/change')
        rows, identities = uri.chooser_entries(['First', 'Second'], content, False, env)
        self.assertEqual(len(rows), 2)
        self.notify = Mock(side_effect=len)
        self.value = dict(uri_mime=MIME, content=content, fingerprints=identities,
                          offer=dict(generation=3, choices=rows), sender=':1.5', cancelled=False,
                          updates=SimpleNamespace(send=self.notify), file_identity=False, lock_reader=0)

    def retire(self):
        self.config.write_text(f'[Removed Associations]\n{MIME}=Second.desktop;\n'
                               f'[Added Associations]\n{MIME}=Other.desktop;\n')

    async def observe(self, between=None, *, watched=False, edit=None):
        # Step two observations without spinning a desktop or a real timer.
        steps = []
        async def pause(_):
            steps.append(1)
            if len(steps) == 1 and edit:
                edit()
            if len(steps) == 2:
                self.value['cancelled'] = True

        calls = []
        async def inline(fn, *args):
            if fn is uri.has_inotify:
                return watched
            calls.append(fn)
            result = fn(*args)
            if fn is uri.remaining_choices and between:
                await between()
            return result

        loop = SimpleNamespace(to_thread=inline, sleep=pause, wait_for=asyncio.wait_for)
        with patch.object(uri, 'asyncio', loop):
            await self.api.watch_withdrawals(self.value)
        self.value['cancelled'] = False
        return calls

    async def test_retirement_never_introduces_a_new_handler(self):
        self.retire()
        calls = await self.observe()
        self.assertEqual(calls.count(uri.remaining_choices), 1)
        self.notify.assert_called_once()
        offer = json.loads(self.notify.call_args.args[0])
        self.assertEqual(offer['generation'], 4)
        self.assertEqual([row['choice'] for row in offer['choices']], ['First'])
        self.assertEqual(set(self.value['fingerprints']), {'First'})
        self.assertEqual(await self.api.open_choice(None, self.value, 'First', 3), (1, {}))
        self.api.dispatch_launch.assert_not_awaited()

    async def test_replaced_program_is_not_substituted_under_the_old_name(self):
        old = self.apps/'Second.desktop'
        before = uri.current_identity(self.apps.stat())

        def edit():
            old.write_text(old.read_text().replace('/usr/bin/true', '/usr/bin/false'))
            self.assertEqual(uri.current_identity(self.apps.stat()), before)

        calls = await self.observe(edit=edit)
        self.assertEqual(calls.count(uri.watched_paths), 1)
        self.assertEqual(calls.count(uri.remaining_choices), 2)
        self.assertEqual(set(self.value['fingerprints']), {'First'})

    async def test_missing_data_home_uses_the_catalog_default(self):
        env = self.owner.environment
        del env['XDG_DATA_HOME']
        paths = uri.watched_paths(env, self.value['fingerprints'])
        self.assertIn(self.root/'.local/share/applications', paths)
        self.assertIn(self.apps/'Second.desktop', paths)
        await self.observe(edit=self.retire)
        self.assertEqual(set(self.value['fingerprints']), {'First'})

    async def test_frontend_can_supersede_an_observation(self):
        async def newer():
            await self.api.update_choices(self.value, ['First', 'Other'])
        await self.observe(newer)
        self.notify.assert_called_once()
        self.assertEqual(self.value['offer']['generation'], 4)
        self.assertEqual(set(self.value['fingerprints']), {'First', 'Other'})

    async def test_close_during_observation_never_sends_an_offer(self):
        self.retire()
        async def cancel():
            self.value['cancelled'] = True
        await self.observe(cancel)
        self.notify.assert_not_called()

    async def test_watched_frontend_does_not_poll(self):
        self.assertEqual(await self.observe(watched=True), [])
        self.notify.assert_not_called()

    async def test_confirmation_sees_removal_during_authorization(self):
        def during(_):
            self.retire()
            return True
        self.owner.authorized.side_effect = during
        self.assertEqual(await self.api.open_choice(None, self.value, 'Second', 3), (2, {}))
        self.api.dispatch_launch.assert_not_awaited()
        self.assertEqual(await self.api.open_choice(None, self.value, 'First', 3), (0, {}))
        self.api.dispatch_launch.assert_awaited_once()

    async def test_uncertain_policy_cannot_dispatch(self):
        with patch.object(uri, 'refused_handlers', side_effect=TimeoutError):
            self.assertEqual(await self.api.open_choice(None, self.value, 'First', 3), (2, {}))
        self.api.dispatch_launch.assert_not_awaited()

    async def test_lost_frontend_during_preference_read_aborts_confirmation(self):
        backend = self.owner
        backend.active = {'request': self.value}
        backend.open_uri = backend.screencast = None
        backend.spawn = asyncio.create_task

        async def lose_frontend(fn, *args):
            result = fn(*args)
            portal_backend.Backend.owner_gone(backend, self.value['sender'])
            return result

        with patch.object(uri.asyncio, 'to_thread', lose_frontend):
            self.assertEqual(await self.api.open_choice(None, self.value, 'First', 3), (1, {}))
        self.api.dispatch_launch.assert_not_awaited()
        backend.stop_request.assert_awaited_once_with(self.value)

    async def test_lock_during_preference_read_does_not_reach_the_worker(self):
        self.api.lifetime, writer = os.pipe()
        self.addCleanup(os.close, self.api.lifetime)
        self.addCleanup(os.close, writer)
        self.value['lock_reader'], lock = os.pipe()
        self.addCleanup(os.close, self.value['lock_reader'])
        guard = self.enterContext(os.fdopen(lock, 'wb'))
        self.api.channel = None
        del self.api.dispatch_launch

        async def lose_lock(fn, *args):
            guard.close()
            return fn(*args)

        with patch.object(uri.asyncio, 'to_thread', lose_lock), patch.object(uri.socket, 'send_fds') as send:
            self.assertEqual(await self.api.open_choice(None, self.value, 'First', 3), (2, {}))
            send.assert_not_called()

    async def test_probe_timeout_does_not_suppress_final_check(self):
        self.owner.caller_pid.side_effect = TimeoutError
        self.retire()
        await self.api.watch_withdrawals(self.value)
        self.notify.assert_not_called()
        self.assertEqual(await self.api.open_choice(None, self.value, 'Second', 3), (2, {}))
        self.api.dispatch_launch.assert_not_awaited()
