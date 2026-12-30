"""Content source selection, chooser focus and application launch lifetime."""
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace
import unittest

from PySide6.QtCore import QObject, Signal

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'shell'), str(ROOT / 'scripts')]
from content_open import ContentOpen


class Desktop(QObject):
    changed = Signal()
    launchActionFinished = Signal(str, bool, str)

    def record_state(self):
        pass


class ContentOpenTests(unittest.TestCase):
    def activation(self, windows, *, kind='sources', **fields):
        desktop = Desktop()
        desktop.last_snapshot = dict(state=dict(windows=windows, launch_intents=dict(focus_choice_generation='5')))
        desktop.cancel_launches = lambda *args: None
        chooser = ContentOpen(desktop)
        request = {kind: {}, 'activation': dict(press='7', release='8', **fields)}
        reports, lookups = [], []
        chooser.start_lookup = lookups.append
        chooser.peer_pid = 42
        chooser.peer = SimpleNamespace(readAll=lambda: (json.dumps(request) + '\n').encode(),
                                       write=lambda data: reports.append(json.loads(data)),
                                       disconnectFromServer=lambda: None)
        chooser.receive(chooser.peer)
        return desktop, chooser, lookups, reports

    def test_only_the_active_files_window_can_be_nominated_for_a_multi_window_activation(self):
        first = dict(id=1, pid=42, backend='wayland', role='application', mapped=True,
                     launch_instance_generation='3', active=False)
        second = dict(first, id=2, active=True)
        for kind in ('sources', 'terminal_folder'):
            for windows in ([first, second], [second, first]):
                with self.subTest(kind=kind, first=windows[0]['id']):
                    desktop, chooser, lookups, reports = self.activation(windows, kind=kind)
                    self.assertEqual(reports, [])
                    self.assertEqual(lookups, [{kind: {}}])
                    self.assertEqual(chooser.files_focus_origin, ('2', '5'))
                    self.assertEqual(chooser.input_source.public(), dict(window='2', instance_generation='3',
                                                                         pid=42, press='7', release='8'))
                    desktop.last_snapshot['state']['windows'] = [dict(first, active=True)]
                    self.assertEqual(chooser.input_source.window, '2')

    def test_ambiguous_foreground_or_caller_supplied_window_never_starts_lookup(self):
        row = dict(id=1, pid=42, backend='wayland', role='application', mapped=True,
                   launch_instance_generation='3', active=False)
        other = dict(row, id=2)
        active = dict(row, id=3, active=True)
        for windows, fields in (([row, other], {}), ([active, dict(other, active=True)], {}),
                                ([row, other, dict(active, pid=43)], {}),
                                ([row, other, dict(active, launch_instance_generation=None)], {}),
                                ([row, other, dict(active, mapped=False)], {}),
                                ([row, other, dict(active, backend='x11')], {}),
                                ([row, other, dict(active, role='shell')], {}),
                                ([row, active], {'window': '1'})):
            with self.subTest(windows=windows, fields=fields):
                _, chooser, lookups, reports = self.activation(windows, **fields)
                self.assertFalse(lookups)
                self.assertIsNone(chooser.input_source)
                self.assertEqual(reports, [dict(status='closed', message='The original Files window is unavailable.')])

    def test_description_changes_the_launch_target_without_replacing_the_list(self):
        desktop = Desktop()
        chooser = ContentOpen(desktop)
        chooser.content = SimpleNamespace(digest='files', desktop_reveal=False, uris=())
        chooser.rows = [dict(desktop_id='editor.desktop', name='Editor', default=True),
                        dict(desktop_id='viewer.desktop', name='Viewer', default=False)]
        chooser.index = 0
        model = [row.copy() for row in chooser.handlers]
        chooser.awaiting = 'first'
        self.assertFalse(chooser.ready)
        chooser.described('first', dict(status='accepted', desktop_id='editor.desktop',
                                        content_fingerprint='files', entry_fingerprint='approved'))
        self.assertEqual(chooser.handlers, model)
        self.assertTrue(chooser.ready)
        self.assertEqual(chooser.target['entry_fingerprint'], 'approved')
        self.assertEqual(chooser.snapshot()['handlers'][0]['entry_fingerprint'], 'approved')

        chooser.awaiting = 'second'
        self.assertFalse(chooser.ready)
        chooser.described('second', dict(status='refused', reason='Changed'))
        self.assertEqual(chooser.handlers, model)
        self.assertFalse(chooser.ready)
        self.assertEqual(chooser.target['entry_fingerprint'], '')
        self.assertTrue(chooser.messageIsFailure)

        chooser.rows[0]['name'] = 'Another Editor'
        self.assertNotEqual(chooser.handlers, model)

    def reveal(self, *, commit=True, origin='desktop', reveal=True, handler='org.luma.Files.desktop'):
        desktop = Desktop()
        desktop.ready = True
        desktop.cancel_launches = lambda *args: None
        row = dict(desktop_id=handler, instance='files', instance_generation='3', pid=42,
                   execution_state='executed', exit_code=None)
        desktop._directory = SimpleNamespace(ready=True, launches=[row])
        intent = dict(action_id='open', launch_id='7', instance_generation='3',
                      worker_generation='2', focus_choice_generation='9',
                      execution_state='executed', foreground_state='pending')
        desktop.last_snapshot = dict(state=dict(launch_intents=dict(
            worker_generation='2', focus_choice_generation='9', recent=[intent])))
        chooser = ContentOpen(desktop)
        chooser.identity = 'confirmation'
        chooser.item_origin = origin
        chooser.revealing_item = reveal
        chooser.content = SimpleNamespace(desktop_reveal=reveal)
        chooser.accepted_instance = 'files'
        chooser.accepted_at = time.monotonic() - 6
        if commit:
            action = SimpleNamespace(action_id='open', owner=SimpleNamespace(content='selection'),
                                     plan=SimpleNamespace(transport='exec', desktop_id=handler, instance='files'))
            chooser.committed(action, dict(status='accepted', launch_id='7', execution_state='exec_pending'))
        return desktop, chooser, row, intent

    def test_slow_reveal_keeps_the_confirmation_until_its_own_window_maps(self):
        desktop, chooser, _, _ = self.reveal()
        state = desktop.last_snapshot['state']
        state['applications'] = [dict(instance='other', mapped_window_ids=[1])]
        chooser.observe()
        self.assertTrue(chooser.opened and chooser.busy)
        state['applications'].append(dict(instance='files', mapped_window_ids=[2]))
        chooser.observe()
        self.assertFalse(chooser.opened)
        self.assertIsNone(chooser.reveal_commit)

    def test_slow_reveal_keeps_cancellation_exit_and_foreground_retirement(self):
        for change in ('revoked', 'consumed', 'failed', 'claimed', 'retired', 'exit', 'cancel',
                       'launch', 'action', 'generation', 'choice', 'service', 'core', 'stalled',
                       'no_choice', 'no_worker', 'other_worker', 'no_pid', 'waiting_exec'):
            with self.subTest(change=change):
                desktop, chooser, row, intent = self.reveal()
                chooser.observe()
                self.assertTrue(chooser.opened)
                if change == 'retired':
                    desktop.last_snapshot['state']['launch_intents']['recent'].clear()
                elif change == 'exit':
                    row['exit_code'] = 0
                elif change == 'cancel':
                    chooser.cancel()
                elif change in ('launch', 'action'):
                    intent[change + '_id'] = 'other'
                elif change == 'generation':
                    row['instance_generation'] = '4'
                elif change == 'choice':
                    intent['focus_choice_generation'] = '8'
                elif change == 'no_choice':
                    desktop.last_snapshot['state']['launch_intents'].pop('focus_choice_generation')
                    intent.pop('focus_choice_generation')
                elif change == 'no_worker':
                    desktop.last_snapshot['state']['launch_intents'].pop('worker_generation')
                    intent.pop('worker_generation')
                elif change == 'other_worker':
                    intent['worker_generation'] = '1'
                elif change == 'no_pid':
                    row.pop('pid')
                elif change == 'stalled':
                    chooser.accepted_at = time.monotonic() - 30
                elif change == 'waiting_exec':
                    intent['execution_state'] = 'exec_pending'
                elif change == 'service':
                    desktop._directory.ready = False
                elif change == 'core':
                    desktop.ready = False
                else:
                    intent['foreground_state'] = change
                chooser.observe()
                self.assertFalse(chooser.opened)

    def test_normal_no_window_completion_is_unchanged(self):
        for options in (dict(commit=False), dict(origin='launcher'), dict(reveal=False),
                        dict(handler='editor.desktop')):
            with self.subTest(options=options):
                desktop, chooser, _, _ = self.reveal(**options)
                chooser.observe()
                self.assertFalse(chooser.opened)
