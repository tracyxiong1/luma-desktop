"""Managed desktop and Skill lifecycle. No real sessions or HOME directories."""
from contextlib import contextmanager
from http.client import HTTPConnection
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'scripts'), *sys.path]):
    import agent
    import agent_dashboard
    import collaboration_commands as commands
    import skill
    from collaboration_wait import Unavailable


class PrivateTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)


class SkillTest(PrivateTest):
    def setUp(self):
        super().setUp()
        self.bundle = self.root/'bundle'
        self.dest = self.root/'skills'
        self.installed = self.dest/'luma-desktop'
        for name in ('SKILL.md', 'scripts/client.py', 'agents/openai.yaml'):
            path = self.bundle/name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name)

    def run_command(self, name):
        return skill.install(name, self.dest, self.bundle)

    def test_install_is_idempotent_update_is_explicit_and_preserves_edits(self):
        self.assertEqual(self.run_command('status'), 'absent')
        self.assertFalse(self.dest.exists())
        self.assertEqual(self.run_command('install'), 'installed')
        self.assertEqual(self.run_command('install'), 'current')
        (self.bundle/'SKILL.md').write_text('new version')
        self.assertEqual(self.run_command('status'), 'outdated')
        with self.assertRaisesRegex(ValueError, 'outdated'):
            self.run_command('install')
        self.assertEqual(self.run_command('update'), 'updated')
        self.assertEqual((self.installed/'SKILL.md').read_text(), 'new version')
        (self.installed/'SKILL.md').write_text('local changes')
        self.assertEqual(self.run_command('status'), 'modified')
        with self.assertRaisesRegex(ValueError, 'modified'):
            self.run_command('update')
        self.assertEqual((self.installed/'SKILL.md').read_text(), 'local changes')

    def test_no_replacement_of_unmanaged_or_symlinked_skills(self):
        self.installed.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, 'unmanaged'):
            self.run_command('install')
        self.installed.rmdir()
        self.installed.symlink_to(self.bundle)
        with self.assertRaisesRegex(ValueError, 'unmanaged'):
            self.run_command('update')
        self.assertTrue(self.installed.is_symlink())

    def test_failure_publishing_an_update_leaves_previous_version_complete(self):
        self.run_command('install')
        previous = skill.inventory(self.installed)
        (self.bundle/'SKILL.md').write_text('new')
        with patch.object(skill, 'publish', side_effect=OSError('failed')), self.assertRaises(OSError):
            self.run_command('update')
        self.assertEqual(skill.inventory(self.installed), previous)
        self.assertEqual(list(self.dest.iterdir()), [self.installed])


class ManagementTest(PrivateTest):
    def test_reading_an_empty_registry_does_not_create_it(self):
        registry = self.root/'unused'
        for command, expected, code in [
                (['list'], dict(desktops=[]), 0),
                (['status', 'missing'], dict(error='unknown_desktop'), 1)]:
            run = subprocess.run([ROOT/'luma', 'agent', '--root', registry, *command],
                                 capture_output=True, timeout=10)
            self.assertEqual(run.returncode, code)
            self.assertEqual(json.loads(run.stdout), expected)
            self.assertFalse(registry.exists())

    def test_missing_browser_is_rejected_before_creating_a_desktop(self):
        with patch.object(agent.subprocess, 'Popen') as launch:
            with self.assertRaisesRegex(Unavailable, 'invalid_browser'):
                agent.start(self.root, Mock(name='test', browser=self.root/'missing'))
            launch.assert_not_called()
        self.assertFalse(list(self.root.iterdir()))

    def test_names_and_stale_records_are_rejected(self):
        for name in ('', '..', '../a', '1/2', 'a.json', 'a'*49, '.dashboard'):
            with self.assertRaisesRegex(Unavailable, 'invalid_name'):
                agent.load(self.root, name)
        parent = self.root/'owner'
        (parent/'run-12345678').mkdir(mode=0o700, parents=True)
        parent.chmod(0o700)
        path = parent/'current.json'
        path.write_text(json.dumps(dict(pid=3, generation='run-12345678', ticks='99')))
        path.chmod(0o600)
        with self.assertRaisesRegex(Unavailable, 'session_changed'):
            agent.load(self.root, 'owner', 'run-expired1')
        path.chmod(0o644)
        with self.assertRaisesRegex(Unavailable, 'not_private'):
            agent.load(self.root, 'owner')

    def test_stop_pins_supervisor_before_rechecking_identity(self):
        (self.root/'run-abcdefgh').mkdir(mode=0o700)
        desk = agent.Desktop(self.root, dict(pid=1234, ticks='56', generation='run-abcdefgh'))
        with (patch.object(desk, 'running', side_effect=[True, False]), patch.object(agent.os, 'pidfd_open', return_value=7),
              patch.object(agent.os, 'close') as close, patch.object(agent.signal, 'pidfd_send_signal') as send):
            with self.assertRaisesRegex(Unavailable, 'session_changed'):
                desk.stop()
            send.assert_not_called()
            close.assert_called_once_with(7)

    @contextmanager
    def dashboard(self):
        row = dict(name='desk', generation='first', directory='private')
        resolve = Mock(return_value='http://127.0.0.1:9911/?lite=1&hd=1#token=private')
        with agent_dashboard.create(lambda: [row], resolve) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
            thread.start()
            try:
                yield server, resolve
            finally:
                server.shutdown()
                thread.join(2)

    def test_dashboard_requires_local_origin_and_operator_auth_before_resolving(self):
        with self.dashboard() as (server, resolve):
            headers = {'Authorization': 'Bearer ' + server.token, 'Origin': 'http://' + server.host}

            def post(route, payload, **overrides):
                http = HTTPConnection(server.host, timeout=3)
                try:
                    http.request('POST', route, json.dumps(payload), headers | overrides)
                    reply = http.getresponse()
                    self.assertEqual(reply.headers['Cache-Control'], 'no-store')
                    return reply.status, json.loads(reply.read())
                finally:
                    http.close()

            body = dict(name='desk', generation='first')
            for bad in [dict(Authorization=''), dict(Origin='http://example.org'), dict(Host='example.org')]:
                self.assertEqual(post('/open', body, **bad)[0], 403)
            self.assertEqual(post('/open', dict(name='desk'))[0], 400)
            self.assertEqual(post('/list', {}), (200, [body]))
            resolve.assert_not_called()
            self.assertEqual(post('/open', body), (200, dict(url='http://127.0.0.1:9911/?lite=1&hd=1&join=1#token=private')))
            resolve.assert_called_once_with('desk', 'first')


class IntentTest(unittest.TestCase):
    def setUp(self):
        self.win = dict(id=5, can_close=True, visible=True, active=True)
        self.model = dict(mode='normal', target='t', scene='s', window=self.win, app=dict(kind='notes', focus='editor'),
                          windows=[self.win, dict(id=2, visible=True, blocked_by=5)], controls={}, workspace='1',
                          workspaces=[dict(id='1', active=True)], size=[1280, 800])
        self.scene = commands.Scene()
        self.scene.guard = dict(lock=0, revision=27)

    def test_unsupported_actions_are_not_offered_to_background_or_blocked_windows(self):
        behind = commands.describe(dict(action='capabilities', window=2), self.model)
        active = commands.describe(dict(action='capabilities', window=5), self.model)
        self.assertNotIn('notes.type', behind['capabilities'])
        self.assertNotIn('window.close', behind['capabilities'])
        self.assertIn('notes.type', active['capabilities'])
        self.assertIn('window.close', active['capabilities'])
        self.assertNotIn('window.maximize', active['capabilities'])

    def test_files_open_and_full_name_replacement_require_current_support(self):
        # Some earlier versions use Enter for Open and Ctrl+O for Open With.
        app = dict(kind='files', focus='listing', selection_count=1, selected_name='folder')
        self.model.update(app=app)
        self.assertNotIn('files.open', commands.commands(self.model))
        app.update(can_open=True)
        self.assertEqual(commands.commands(self.model)['files.open'].key, 'Control+o')
        for focus, modal, action in [('destination', 'rename', 'files.name'), ('address', None, 'files.address')]:
            self.model.update(app=dict(kind='files', focus=focus, modal=modal))
            self.assertNotIn(action, commands.commands(self.model))
            self.model['app']['can_replace'] = True
            self.assertIn(action, commands.commands(self.model))

    def test_invalid_intent_cannot_send_anything(self):
        viewer = Mock()
        request = dict(action='window.close', window=5, scene='s')
        for change in (dict(window=True), dict(window=2), dict(force=True), dict(scene='old'),
                       dict(timeout_ms=True), dict(action='window.position', x=-1, y=3)):
            with self.assertRaises(Unavailable):
                self.scene.perform(viewer, request | change, self.model)
        viewer.post.assert_not_called()

    def test_capabilities_describe_only_usable_input_and_current_approvals(self):
        self.model.update(text_input=False)
        caps = commands.describe(dict(action='capabilities'), self.model)
        self.assertEqual(caps['alternatives']['click'], [['control'], ['x', 'y']])
        self.assertEqual(caps['capabilities']['key'], ['target', 'key'])
        self.assertNotIn('notes.type', caps['capabilities'])
        self.assertNotIn('type', caps['capabilities'])
        self.model.update(input_reserved=True)
        limited = commands.describe(dict(action='capabilities'), self.model)
        for command in ('key', 'type', 'click', 'window.close', 'workspace.create'):
            self.assertNotIn(command, limited['capabilities'])
        control = commands.viewer_commands(dict(actions=['allow', 'decline', 'connect'], locked=True))
        self.assertNotIn('connect', control)
        self.assertEqual(control['allow'], ['number'])
        self.assertEqual(control['decline'], ['number'])

    def test_a_lost_lease_after_dispatch_never_causes_a_second_close(self):
        viewer = Mock()
        viewer.post.return_value = dict(sent=True)
        viewer.observe.side_effect = Unavailable('no_control')
        request = dict(action='window.close', window=5, scene='s')
        result = self.scene.perform(viewer, request, self.model)
        self.assertEqual(result, dict(error='no_control', input=False, outcome='unknown', sent=True))
        viewer.post.assert_called_once()

    def test_window_close_waits_for_the_decision_sheet_to_settle(self):
        viewer = Mock()
        viewer.post.return_value = dict(sent=True)
        prompt = dict(self.model, mode='modal', app=dict(kind='notes', modal='discard'))
        settled = dict(prompt, scene='settled', target='final')
        viewer.observe.side_effect = [dict(prompt, scene='opening'), settled, settled]
        with patch.object(commands.time, 'sleep'):
            result = self.scene.perform(viewer, dict(action='window.close', window=5, scene='s'), self.model)
        self.assertEqual(result['outcome'], 'needs_decision')
        self.assertEqual(result['target'], 'final')
        self.assertEqual(viewer.observe.call_count, 3)
        viewer.post.assert_called_once()
