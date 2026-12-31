"""The application worker may reuse only unchanged, in-budget display rows."""
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from application_model import SessionApplications, install_fixture_entry
    from application_service import ApplicationService, LaunchSlot, Peer
    from launcher_pinyin import catalog_forms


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

    def test_notes_cache_applies_only_to_the_verified_private_child(self):
        argv = ('/usr/bin/env', '/private/python', '/private/shell/main.py', '--demo')
        slot = LaunchSlot('org.luma.Notes.desktop', 'instance', 'Notes', argv=argv)
        env = {}
        self.service.apply_notes_cache(slot, env)
        self.assertEqual(env, {})
        self.service.notes_cache = argv, '/private/qml'
        for change in (dict(desktop_id='other.desktop'), dict(argv=('/other',)),
                       dict(argv=(*argv, '/document')), dict(content=object()),
                       dict(desktop_action='Other'), dict(portal_sequence=1)):
            self.service.apply_notes_cache(replace(slot, **change), env)
            self.assertEqual(env, {})
        self.service.apply_notes_cache(slot, env)
        self.assertEqual(env, {'QML_DISK_CACHE_PATH': '/private/qml'})
        self.assertEqual(slot.argv, argv)
        env['QML_DISK_CACHE_PATH'] = '/custom'
        self.service.apply_notes_cache(slot, env)
        self.assertEqual(env['QML_DISK_CACHE_PATH'], '/custom')

    def test_pinyin_batches_only_new_labels_and_releases_removed_names(self):
        self.service.refresh()
        original = self.service.catalog[self.ident]
        self.service.catalog[self.ident] = replace(original, chinese_names=('重庆', '重庆'))
        form = ('chong qing', 'cq', '')
        result = SimpleNamespace(stdout=json.dumps([form]))
        with patch('launcher_pinyin.subprocess.run', return_value=result) as run:
            first = self.service.snapshot()['catalog'][0]
            self.assertEqual(first['pronunciation'], (form,))
            self.assertEqual(json.loads(run.call_args.kwargs['input']), ['重庆'])
            self.service.catalog_rows_until = 0
            self.assertEqual(self.service.snapshot()['catalog'][0], first)
            self.service.catalog[self.ident] = original
            self.service.catalog_rows_until = 0
            self.assertNotIn('pronunciation', self.service.snapshot()['catalog'][0])
            self.assertEqual(self.service.pronunciations, {})
            run.assert_called_once()

    def test_pinyin_helper_failure_preserves_search_aliases(self):
        form = ('lü cha', 'lc', 'lv cha')
        with patch('launcher_pinyin.subprocess.run', side_effect=OSError), \
                patch('launcher_pinyin.pinyin_forms', return_value=form) as fallback:
            self.assertEqual(catalog_forms(['绿茶', 'Tea'], {}), {'绿茶': form})
            fallback.assert_called_once_with('绿茶')

    def test_malformed_pinyin_batch_is_never_cached(self):
        form = ('lü cha', 'lc', 'lv cha')
        for invalid in (None, {}, [], ['lü cha'], [['a', 'b', 1]]):
            result = SimpleNamespace(stdout=json.dumps(invalid))
            with self.subTest(invalid=invalid), patch('launcher_pinyin.subprocess.run', return_value=result), \
                    patch('launcher_pinyin.pinyin_forms', return_value=form) as fallback:
                self.assertEqual(catalog_forms(['绿茶'], {}), {'绿茶': form})
                fallback.assert_called_once_with('绿茶')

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

    def test_only_unchanged_display_fingerprints_are_reused(self):
        entry = self.entry_with_action()
        first = self.service.snapshot()['catalog'][0]
        with patch('application_content.hashlib.sha256', wraps=hashlib.sha256) as digest:
            self.service.catalog_rows_until = 0
            self.assertEqual(self.service.snapshot()['catalog'][0], first)
            digest.assert_not_called()
            self.assertEqual(self.service.entry_plan(entry)[0], first['entry_fingerprint'])
            digest.assert_called_once()

        self.service.catalog[self.ident] = replace(entry, name='Other')
        self.service.catalog_rows_until = 0
        edited = self.service.snapshot()['catalog'][0]
        self.assertNotEqual(edited['entry_fingerprint'], first['entry_fingerprint'])
        self.assertNotEqual(edited['actions'][0]['entry_fingerprint'], first['actions'][0]['entry_fingerprint'])
        self.service.refresh()
        self.assertFalse(self.service.display_plans)

    def test_display_fingerprint_rechecks_path_and_bounds_retained_arguments(self):
        self.service.refresh()
        entry = replace(self.service.catalog[self.ident], command='app')
        self.service.catalog[self.ident] = entry
        self.service.environment['PATH'] = str(self.root)
        first = self.service.snapshot()['catalog'][0]
        second = self.root/'other'
        second.mkdir()
        self.binary.rename(second/'app')
        self.service.environment['PATH'] = str(second)
        self.service.catalog_rows_until = 0
        changed = self.service.snapshot()['catalog'][0]
        self.assertNotEqual(changed['entry_fingerprint'], first['entry_fingerprint'])
        self.assertEqual(changed['entry_fingerprint'], self.service.entry_plan(entry)[0])
        self.service.refresh()
        self.service.catalog[self.ident] = replace(entry, command='app ' + 'x'*4096)
        self.assertFalse(self.service.snapshot()['catalog'][0]['launch_blocked'])
        self.assertFalse(self.service.display_plans)

    def test_idle_wait_observes_core_catalog_and_permission_deadlines(self):
        service = self.service
        watch = service.catalog_watch
        reader, writer = socket.socketpair()
        with reader, writer, patch.object(watch, 'fd', reader.fileno()), \
                patch('application_service.time.monotonic', return_value=10), patch.object(service, 'io') as io:
            service.catalog_rows_until = watch.next_scan = 11
            service.wait_for_work(10.25)
            io.assert_called_once_with(.25)
            self.assertNotIn(reader.fileno(), service.selector.get_map())
            for deadline in ('catalog', 'permission'):
                watch.next_scan = 10.125 if deadline == 'catalog' else 11
                service.catalog_rows_until = 10.125 if deadline == 'permission' else 11
                service.wait_for_work(10.25)
                io.assert_called_with(.125)
            with patch.object(service.selector, 'register', side_effect=OSError):
                service.wait_for_work(10.25)
                io.assert_called_with(.05)
            service.wait_for_work(None)
            io.assert_called_with(.05)
        self.assertEqual(watch.fd, -1)
        with patch.object(service, 'io') as io:
            service.wait_for_work(10.25)
            io.assert_called_once_with(.05)

    def test_active_work_or_pending_peer_keeps_short_poll(self):
        service = self.service
        watch = service.catalog_watch
        reader, writer = socket.socketpair()
        with reader, writer, patch.object(watch, 'fd', reader.fileno()), \
                patch('application_service.time.monotonic', return_value=10), patch.object(service, 'io') as io:
            service.catalog_rows_until = watch.next_scan = 11
            peer = Peer(reader)
            with patch.dict(service.peers, {reader.fileno(): peer}):
                service.wait_for_work(10.25)
                io.assert_called_with(.05)
                peer.authenticated = True
                service.wait_for_work(10.25)
                io.assert_called_with(.25)
                for pending in (peer.incoming, peer.outgoing):
                    pending.extend(b'p')
                    service.wait_for_work(10.25)
                    io.assert_called_with(.05)
                    pending.clear()
            for work in ('slots', 'plans', 'children', 'pending_window_owner', 'window_owners', 'owner_failures',
                         'bus_pending', 'portal_waiting', 'portal_bus_open'):
                with self.subTest(work=work), patch.object(service, work, object()):
                    service.wait_for_work(10.25)
                    io.assert_called_with(.05)

    def test_directory_event_wakes_selector_then_backs_off_in_busy_directory(self):
        service = self.service
        watch = service.catalog_watch
        reader, writer = socket.socketpair()
        with reader, writer, patch.object(watch, 'fd', reader.fileno()), \
                patch('application_service.time.monotonic', return_value=10):
            service.catalog_rows_until = watch.next_scan = 11
            writer.sendall(b'event')
            service.wait_for_work(10.25)
            self.assertEqual(reader.recv(5), b'event')  # changed() drains after io()
            self.assertNotIn(reader.fileno(), service.selector.get_map())
            with patch.object(service, 'io') as io:
                service.wait_for_work(10.25)
                io.assert_called_once_with(.05)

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
