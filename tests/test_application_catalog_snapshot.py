"""The application worker may reuse only unchanged, in-budget display rows."""
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from application_model import SessionApplications, install_fixture_entry
    from application_service import ApplicationService, LaunchSlot


class CatalogSnapshot(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root/'control.token').write_text('private-test')
        self.data = self.root/'data'
        self.system = self.root/'system'
        env = dict(HOME=str(self.root), XDG_DATA_HOME=str(self.data), XDG_DATA_DIRS=str(self.system))
        self.service = ApplicationService(SessionApplications(environment=env), self.root, self.root, env)
        self.addCleanup(self.service.shutdown)
        self.ident = 'test.desktop'
        self.binary = self.root/'app'
        self.binary.write_text('#!/bin/sh\n')
        self.binary.chmod(0o700)
        self.path = install_fixture_entry(self.data, self.ident, 'Test', [self.binary], visible=True)

    def test_unchanged_catalog_reuses_rows_but_publishes_other_state(self):
        self.service.refresh()
        self.service.publish()
        original = self.service.previous
        revision = self.service.revision
        self.service.refresh()
        with patch('application_service.json.dumps', wraps=json.dumps) as encode:
            self.service.publish()
            self.assertFalse(any('entry_fingerprint' in call.args[0] for call in encode.call_args_list))
        self.assertEqual(self.service.revision, revision)
        self.service.control_status = 'reconnecting'
        self.service.publish()
        self.assertEqual(self.service.previous['control_status'], 'reconnecting')
        self.assertEqual(self.service.previous['catalog'], original['catalog'])
        self.assertEqual(self.service.revision, revision+1)

    def test_live_mappings_and_latest_launch_take_effect_immediately(self):
        self.service.refresh()
        def row():
            return self.service.snapshot()['catalog'][0]
        self.assertEqual(row()['state'], 'available')
        app = dict(desktop_id=self.ident, id='a', mapped_window_ids=['w'])
        self.service.core_state['applications'] = [app]
        self.assertEqual(row()['application_ids'], ['a'])
        app['mapped_window_ids'].clear()
        self.assertEqual(row()['state'], 'available')
        self.service.recent_launches.append(LaunchSlot(self.ident, 'old', 'Test', state='exited').public())
        slot = LaunchSlot(self.ident, 'new', 'Test', spawned=True, state='running', application_ids=['a'])
        self.service.slots[slot.instance] = slot
        previous = row()
        self.assertEqual(previous['instance'], 'new')
        slot.application_ids[0] = 'b'
        self.assertEqual(row()['application_ids'], ['b'])
        self.assertEqual(previous['application_ids'], ['a'])
        self.service.slots.clear()
        self.assertEqual(row()['state'], 'exited')

    def entry_with_action(self):
        install_fixture_entry(self.data, self.ident, 'Test', [self.binary], visible=True,
                              desktop_actions=[('new', 'New', [self.binary, '--new'])])
        self.service.refresh()
        return self.service.catalog[self.ident]

    def test_only_display_rows_in_one_pass_share_the_default_directory(self):
        entry = self.entry_with_action()
        with patch.dict(os.environ, HOME=str(self.root)+'//'), patch.object(Path, 'home', wraps=Path.home) as home:
            row = self.service.snapshot()['catalog'][0]
            self.assertEqual(home.call_count, 1)
            self.assertEqual(self.service.entry_plan(entry)[0], row['entry_fingerprint'])
            action = self.service.entry_plan(entry, desktop_action='new')
            self.assertEqual(action[0], row['actions'][0]['entry_fingerprint'])
            self.assertEqual(home.call_count, 3)
            os.environ['HOME'] = str(self.root/'other')
            self.assertNotEqual(self.service.entry_plan(entry)[0], row['entry_fingerprint'])
            self.service.catalog_rows_until = 0
            self.assertNotEqual(self.service.snapshot()['catalog'][0], row)
            self.assertEqual(home.call_count, 5)

    def test_display_actions_recheck_home_executable_and_explicit_directory(self):
        entry = self.entry_with_action()
        work = self.root/'work'
        work.mkdir()
        plan = self.service.entry_plan
        for change in ('home', 'executable', 'directory'):
            def changing_plan(*args, **kwargs):
                result = plan(*args, **kwargs)
                if not kwargs.get('desktop_action'):
                    if change == 'home':
                        os.environ['HOME'] = str(self.root/'other')
                    elif change == 'executable':
                        self.binary.chmod(0o600)
                    else:
                        work.rename(self.root/'moved')
                return result

            with self.subTest(change=change), patch.dict(os.environ, HOME=str(self.root)), \
                    patch.object(self.service, 'entry_plan', side_effect=changing_plan):
                self.binary.chmod(0o700)
                self.service.catalog[self.ident] = replace(entry, directory=str(work)) if change == 'directory' else entry
                self.service.catalog_rows_until = 0
                row = self.service.snapshot()['catalog'][0]
                self.assertFalse(row['launch_blocked'])
                action = row['actions'][0]
                self.assertEqual(action['launch_blocked'], change != 'home')
                if change == 'home':
                    self.assertEqual(action['entry_fingerprint'], plan(entry, desktop_action='new')[0])

    def test_unset_home_preserves_account_lookup(self):
        self.entry_with_action()
        with patch.dict(os.environ), patch.object(Path, 'home', return_value=self.root) as home:
            os.environ.pop('HOME', None)
            self.service.display_catalog()
            self.assertEqual(home.call_count, 2)

    def test_permission_change_rechecked_outside_watched_directories(self):
        self.service.refresh()
        with patch('application_service.time.monotonic', return_value=20) as clock:
            first = self.service.snapshot()['catalog'][0]
            self.assertFalse(first['launch_blocked'])
            self.binary.chmod(0o600)
            clock.return_value += 1
            blocked = self.service.snapshot()['catalog'][0]
            self.assertTrue(blocked['launch_blocked'])
            self.assertEqual(blocked['entry_fingerprint'], '')
            self.binary.chmod(0o700)
            clock.return_value += 1
            self.assertEqual(self.service.snapshot()['catalog'][0], first)

    def test_budget_includes_utf8_rows_and_unrelated_diagnostics(self):
        self.path.write_text(self.path.read_text()+'Comment=应用\n')
        self.service.refresh()
        original = self.service.snapshot()['catalog']
        size = len(json.dumps(original[0], ensure_ascii=False).encode())+2
        self.assertEqual(self.service.snapshot_catalog([], size), (original, True))
        self.assertEqual(self.service.snapshot_catalog([], size-1), ([], False))
        with patch('application_service.MAX_OUTPUT', 8192+2048):
            self.assertEqual(self.service.snapshot()['catalog'], original)
            self.service.catalog_errors = [dict(desktop_id='bad.desktop', error='x'*1400)]
            short = self.service.snapshot()
            self.assertEqual(short['catalog'], [])
            self.assertIn('message-size limit', short['catalog_errors'][-1]['error'])
            self.service.catalog_errors.clear()
            self.assertEqual(self.service.snapshot()['catalog'], original)

    def test_no_inotify_observes_nested_directory_edits_moves_and_fallback(self):
        watch = self.service.catalog_watch
        watch.libc = SimpleNamespace(inotify_init1=lambda flags: -1)
        with patch('application_catalog_watch.time.monotonic', return_value=10) as clock:
            def rescan():
                clock.return_value += 1
                self.assertTrue(watch.changed())
                self.service.refresh()
                return [entry['name'] for entry in self.service.snapshot()['catalog']]
            self.service.refresh()
            self.assertEqual(rescan(), ['Test'])
            system = install_fixture_entry(self.system, self.ident, 'System', [self.binary], visible=True)
            self.path.unlink()
            self.assertEqual(rescan(), ['System'])
            nested = system.parent/'nested'/system.name
            nested.parent.mkdir()
            system.rename(nested)
            self.assertEqual(rescan(), ['System'])
            self.assertEqual(self.service.snapshot()['catalog'][0]['desktop_id'], 'nested-test.desktop')
            nested.write_text(nested.read_text().replace('Name=System', 'Name=Edited'))
            self.assertEqual(rescan(), ['Edited'])
            nested.parent.rename(self.root/'moved')
            self.assertEqual(rescan(), [])
