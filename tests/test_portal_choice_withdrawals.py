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

    def offered(self, choices):
        return uri.chooser_entries(choices, self.value['content'], False, self.owner.environment)

    def test_one_catalog_pass_preserves_first_choice_order_and_nested_ids(self):
        nested = self.apps/'Tools'
        nested.mkdir()
        (self.apps/'First.desktop').rename(nested/'First.desktop')
        with patch.object(uri, 'desktop_paths', wraps=uri.desktop_paths) as scan:
            rows, ids = self.offered(['Second', 'Missing', 'Tools-First', 'Second', 'Tools/First', 'Other'])
        scan.assert_called_once()
        self.assertEqual([row['choice'] for row in rows], ['Second', 'Tools-First', 'Other'])
        self.assertEqual(list(ids), ['Second', 'Tools-First', 'Other'])
        self.assertEqual(rows[1]['name'], 'First')

    def test_hidden_and_broken_overrides_still_mask_system_handlers(self):
        other = self.root/'system'
        self.owner.environment['XDG_DATA_DIRS'] = str(other)
        (other/'applications').mkdir(parents=True)
        for name, override in [('First.desktop', '[Desktop Entry]\nHidden=true\n'), ('Second.desktop', 'invalid')]:
            path = self.apps/name
            path.rename(other/'applications'/name)
            path.write_text(override)
        rows, ids = self.offered(['First', 'Second', 'Other'])
        self.assertEqual(rows, [{'name': 'Other', 'choice': 'Other'}])
        self.assertEqual(list(ids), ['Other'])

    def test_overflow_does_not_expose_entries_past_the_catalog_limit(self):
        # Scan order is First, Other, Second even when the frontend reverses it.
        with patch('desktop_catalog.MAX_FILES', 2):
            rows, ids = self.offered(['Second', 'Other', 'First'])
        self.assertEqual([row['choice'] for row in rows], ['Other', 'First'])
        self.assertEqual(list(ids), ['Other', 'First'])

    async def test_confirm_resolves_again_after_a_higher_priority_override(self):
        home = self.root/'user'
        self.owner.environment.update(XDG_DATA_HOME=str(home))
        rows, ids = self.offered(['Second'])
        self.value.update(fingerprints=ids, offer=dict(generation=4, choices=rows))
        (home/'applications').mkdir(parents=True)
        program = self.apps/'Second.desktop'
        (home/'applications'/program.name).write_text(program.read_text().replace('/usr/bin/true', '/usr/bin/false'))
        self.assertEqual(await self.api.open_choice(None, self.value, 'Second', 4), (2, {}))
        self.api.dispatch_launch.assert_not_awaited()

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

        async def lose_frontend(fn, *args):
            result = fn(*args)
            portal_backend.Backend.owner_gone(backend, self.value['sender'])
            return result

        # Cancellation is synchronous. The separate cleanup may run on the
        # next event-loop turn, even after open_choice has returned.
        async with asyncio.TaskGroup() as cleanup:
            backend.spawn = cleanup.create_task
            with patch.object(uri.asyncio, 'to_thread', lose_frontend):
                self.assertEqual(await self.api.open_choice(None, self.value, 'First', 3), (1, {}))
            self.assertTrue(self.value['cancelled'])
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

    async def request_default(self, scheme='https'):
        # A native OpenURI with a matching request hint and no stored policy
        # takes the default path without creating a chooser or watch task.
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, writer)
        backend = self.owner
        backend.active = {}
        backend.record = Mock()
        backend.chooser_hints = SimpleNamespace(default_requested=AsyncMock(return_value=True))
        backend.screenshot = SimpleNamespace(begin_choice=AsyncMock(return_value=(1, reader)))
        missing = SimpleNamespace(message_type=uri.MessageType.ERROR,
                                  error_name='org.freedesktop.portal.Error.NotFound')
        backend.bus = SimpleNamespace(call=AsyncMock(return_value=missing))
        message = uri.Message(sender=':1.2', serial=1, path=portal_backend.OBJECT,
            member='ChooseApplication', interface=uri.INTERFACE, signature='ossasa{sv}',
            body=[portal_backend.OBJECT + '/request/1_3/native', '', '', ['Second'],
                  {'uri': uri.Variant('s', scheme+'://example.invalid/change'),
                   'content_type': uri.Variant('s', 'x-scheme-handler/'+scheme)}])
        reply = await self.api.choose(message)
        self.assertFalse(backend.active)
        backend.authorized.assert_awaited_once_with(message)
        return reply.body

    async def test_default_sees_removal_during_authorization(self):
        self.config.write_text(f'[Default Applications]\n{MIME}=Second.desktop;\n'
                               f'[Added Associations]\n{MIME}=Second.desktop;\n')
        def withdraw(_):
            self.retire()
            return True
        self.owner.authorized.side_effect = withdraw
        response = await self.request_default()
        self.api.dispatch_launch.assert_not_awaited()
        self.assertEqual(response, [2, {}])

    async def test_default_checks_a_withdrawn_sole_frontend_choice(self):
        self.config.write_text('[Removed Associations]\nx-scheme-handler/ftp=Second.desktop;\n')
        response = await self.request_default('ftp')
        self.api.dispatch_launch.assert_not_awaited()
        self.assertEqual(response, [2, {}])

    async def test_default_still_opens_the_unmodified_sole_frontend_choice(self):
        self.assertEqual(await self.request_default('ftp'), [0, {}])
        self.api.dispatch_launch.assert_awaited_once()
        self.assertEqual(self.api.dispatch_launch.await_args.args[0], 'Second.desktop')
