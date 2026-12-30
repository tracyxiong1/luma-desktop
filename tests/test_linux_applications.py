from collections import Counter
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile


SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    from application_environment import application_environment
    from desktop_catalog import read_entry
    from validation_apps import (code_command, desktop, launch, readback_result, saved, save_edit, SESSION,
                                 startup_result)
    from validation_office import check_sheet, contains, wps, wps_editor, writer_saved
    windows = runpy.run_path(str(SCRIPTS/'verify-linux-windows.py'))
    editor = runpy.run_path(str(SCRIPTS/'verify-editor-paste.py'))
    cost = runpy.run_path(str(SCRIPTS/'measure-linux-apps.py'))


class LinuxApplications(unittest.TestCase):
    def test_fixture_exercises_third_party_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            desk = Mock(run=Path(directory))
            launch(desk, ['/usr/bin/smplayer'])
            desktop_id, = desk.request_app.call_args.args
            path = desk.run/'data/applications'/desktop_id
            entry = read_entry(desktop_id, path, {})
            env = dict(DISPLAY=':2', XAUTHORITY='/private/authority',
                       QT_QPA_PLATFORM='wayland', QT_QUICK_BACKEND='software')
            child = application_environment(env, entry, '/usr/bin/smplayer', browser_gtk=False, with_ime=True)
            self.assertEqual(child['QT_QPA_PLATFORM'], 'xcb')
            self.assertEqual(child['QT_IM_MODULE'], 'fcitx')
            self.assertNotIn('QT_QUICK_BACKEND', child)

    def test_window_plan_does_not_shrink_with_discovered_capabilities(self):
        entries = windows['entries']()
        self.assertEqual(len(entries), 114)
        self.assertEqual(Counter(row['backend'] for row in entries.values()), {'wayland': 90, 'x11': 24})
        checks = Counter(key for row in entries.values() for key in row['checks'])
        self.assertEqual(checks, dict(launcher=114, initial_focus=114, active=114, dock=114, in_view=114,
                                      minimize=99, resume=99, fill=81, restore=81, close=103, handoff=1))

    def test_window_startup_failure_stays_failed_with_a_bounded_reason(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            item = windows['entries']()['gnome-system-monitor']
            launch = dict(desktop_id=item['id'] + '.desktop', instance='test',
                          window_ids=[], exit_code=1, detail='private-value')
            (root/'application-service-state.json').write_text(json.dumps(dict(launches=[launch])))
            exercise = windows['exercise']
            result = dict(id=item['id'], checks={})
            with patch.dict(exercise.__globals__, wait=Mock(side_effect=AssertionError('private-value'))):
                with self.assertRaises(AssertionError):
                    exercise(Mock(run=root), Mock(), item, result)
            self.assertEqual(result['stage'], 'first_buffer')
            self.assertEqual(result['startup'], 'exited')
            self.assertEqual(windows['status'](result), 'failed')
            self.assertNotIn('private-value', json.dumps(result))

    def test_manifest_rejects_duplicate_incomplete_and_invalid_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'windows.csv'
            header = 'id,package,backend,app_id,minimize,fill,close\n'
            valid = 'app,example,wayland,app,1,1,1\n'
            for row in ('', valid * 2, valid[:-3], '../' + valid, valid.replace('wayland', 'unknown'),
                        valid.replace('1', 'yes'), valid.replace('wayland,app,', 'wayland,,')):
                with self.subTest(row=row), self.assertRaises(ValueError):
                    path.write_text(header + row)
                    windows['entries'](path)

    def test_keyring_exception_never_masks_another_failure(self):
        prompt = dict(id='chromium', stage='complete', external_prompt=True,
                      checks={'initial_focus': False}, missing=['initial_focus'])
        self.assertEqual(windows['status'](prompt), 'limited')
        for change in (dict(id='google-chrome'), dict(error='AssertionError'), dict(stage='initial_focus'),
                       dict(external_prompt=False), dict(missing=['initial_focus', 'close']), dict(checks={})):
            with self.subTest(change=change):
                self.assertEqual(windows['status'](prompt | change), 'failed')

    def test_empty_paste_requires_a_completed_text_read_from_this_offer(self):
        transfer = dict(id=1, source_generation=3, bytes=0, size=0, active=False, done=True, error='', mime='text/plain')

        def read(*items):
            return editor['transferred']({'send': {'transfers': items}}, 3, 0)

        self.assertTrue(read(transfer))
        self.assertFalse(read())
        for change in (dict(active=True), dict(bytes=1), dict(size=1), dict(done=False), dict(error='cancelled'),
                       dict(source_generation=2), dict(mime='application/x-luma-sensitive')):
            with self.subTest(change=change):
                self.assertFalse(read(transfer | change))
        self.assertFalse(read(transfer, transfer | dict(active=True)))

    def test_protected_paste_must_finish_a_new_read_after_focus(self):
        earlier = dict(id=8, source_generation=4, mime=editor['MIME'], bytes=13, size=13,
                       active=False, done=True, error='')
        aborted = earlier | dict(bytes=0, done=False, error='cancelled')
        current = earlier | dict(id=9)

        def read(*rows):
            return editor['transferred']({'send': {'transfers': rows}}, 4, 13, after=8)

        self.assertFalse(read(earlier))
        self.assertFalse(read(earlier, aborted | dict(id=9)))
        self.assertFalse(read(earlier | dict(active=True), current))
        self.assertFalse(read(current, aborted | dict(id=10)))
        self.assertTrue(read(aborted, current))

    def test_file_readback_does_not_trim_text_or_extra_lines(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'test.txt'
            self.assertFalse(saved(path, '你好'))
            for suffix in ('', '\n', '\n\n', ' ', 'x', '\0'):
                with self.subTest(suffix=suffix):
                    path.write_text('你好' + suffix)
                    self.assertEqual(saved(path, '你好'), suffix in ('', '\n'))
                    self.assertEqual(saved(path, '你好\n'), suffix == '\n')

    def test_failed_readback_exposes_only_a_fixed_result(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'edit.txt'
            def result():
                return readback_result(path, b'old\n', 'seed\n')

            self.assertEqual(result(), 'missing')
            for data, label in ((b'old\n', 'unchanged'), (b'\n', 'blank'), (b'seed', 'line-ending'),
                                (b'seed\n', 'matched'), (b'seed\n\n', 'line-ending'), (b'eed\n', 'partial'),
                                (b'seedold', 'residual'), (b'seedd', 'extra'), (b'private-value', 'changed')):
                with self.subTest(label=label):
                    path.write_bytes(data)
                    self.assertEqual(result(), label)

    def test_save_requires_a_fresh_edit_and_a_completed_save(self):
        with tempfile.TemporaryDirectory() as directory:
            doc = Path(directory)/'edit.txt'
            desk = Mock()
            doc.write_text('original')
            events = []
            states = iter([False, True, True, False])

            def modified(dirty):
                events.append(dirty)
                return next(states) == dirty

            def send(*args):
                events.append(args)
                doc.write_text('luma42\n')

            desk.send.side_effect = send
            save_edit(desk, doc, 'luma42', 'latin', 'replace', modified=modified)
            self.assertEqual(events, [True, True, ('key', 'ctrl+s'), False, False])
            with self.assertRaisesRegex(AssertionError, 'previous save'):
                save_edit(desk, doc, 'luma42', 'latin', 'replace', modified=modified)
            desk.send.assert_called_once()

    def test_save_fails_on_a_lost_first_letter_without_retyping_or_resaving(self):
        with tempfile.TemporaryDirectory() as directory:
            doc = Path(directory)/'edit.txt'
            doc.write_text('original')
            desk = Mock()
            desk.send.side_effect = lambda *args: doc.write_bytes(b'uma42\n')
            with patch('builtins.print') as output, self.assertRaisesRegex(AssertionError, 'exact contents'):
                save_edit(desk, doc, 'luma42', 'latin', 'replace', timeout=0.01)
            desk.send.assert_called_once_with('key', 'ctrl+s')
            output.assert_called_once_with('CI_EDITOR_SAVE', 'latin', 'replace', 'readback', 'partial', flush=True)

    def test_paste_starts_clean_for_text_and_preserves_one_unsaved_line_for_empty(self):
        for name in editor['EDITORS']:
            for payload in ('你好', ''):
                with self.subTest(name=name, payload=payload):
                    desk, dirty = Mock(), Mock(return_value=True)
                    desk.control.request.side_effect = [dict(primary_generation=n) for n in (4, 5)]
                    expected = editor['prepare_paste'](desk, name, payload, 'seed', dirty)
                    self.assertEqual(expected, payload or 'seed\n')
                    actions = [call.args for call in desk.send.call_args_list]
                    self.assertEqual(actions.pop(), ('key', 'ctrl+a'))
                    self.assertEqual(len(actions), 0 if payload else 1)
                    if not payload:
                        self.assertEqual(actions[0][:5], ('key', 'ctrl+a', 'type', '--clearmodifiers', 'seed'))
                        self.assertEqual('Return' in actions[0], name not in ('gedit', 'gnome-text-editor'))
                    self.assertEqual(dirty.called, name == 'code' and not payload)
                    self.assertEqual(desk.control.request.call_count, 2 if name == 'code' else 0)

    def test_disposable_wps_never_confirms_a_prompt(self):
        window = dict(id=4, role='application', active=True, visible=True, mapped=True, buffer=True,
                      app_id='wpsoffice', title='License Agreement', modal_hint=True)
        desk, page = Mock(), Mock()
        desk.state.return_value = dict(windows=[window])
        with patch.dict(os.environ, PWDEBUG='0'), self.assertRaisesRegex(RuntimeError, 'manual setup'):
            wps_editor(desk, page, Path('table.xlsx'))
        page.pause.assert_not_called()
        desk.send.assert_not_called()

    def test_code_keeps_the_electron_sandbox_and_uses_a_private_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            doc = root/'edit.txt'
            args = code_command(root, doc, binary='/usr/share/code/code')
            self.assertEqual(args[0], '/usr/share/code/code')
            self.assertIn('--ozone-platform=wayland', args)
            self.assertFalse(any('sandbox' in str(arg) for arg in args if str(arg).startswith('--')))
            self.assertEqual(args[args.index('--user-data-dir') + 1], root/'user')
            self.assertEqual(args[args.index('--extensions-dir') + 1], root/'extensions')
            self.assertEqual(args[-1], doc)

    def test_editor_launch_diagnostic_is_bounded_and_tied_to_the_expected_instance(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            launch = dict(desktop_id='org.example.AppTest.desktop', instance='fixture', window_ids=[], exit_code=1)

            def status(run):
                return startup_result(run, launch['desktop_id'])

            self.assertEqual(status(root), 'unconfirmed')
            state = root/'application-service-state.json'
            state.write_text(json.dumps(dict(launches=[launch])))
            log = root/'applications/fixture/output.log'
            log.parent.mkdir(parents=True)
            log.write_bytes(b'private-path ' + b'-' * 16384 + b'SUID sandbox helper binary')
            self.assertEqual(status(root), 'exited')
            log.write_bytes(b'SUID sandbox helper binary at private-path')
            self.assertEqual(status(root), 'sandbox-helper')
            log.write_bytes(b'Gio.IOErrorEnum: Unable to find default local file monitor type at private-path')
            self.assertEqual(status(root), 'file-monitor')
            log.write_bytes(b"bwrap: Can't find source path /sys/block\nFailed to fully launch dbus-proxy: private")
            self.assertEqual(status(root), 'nested-sandbox')
            self.assertEqual(startup_result(root, 'unrelated.desktop'), 'unconfirmed')
            state.write_text(json.dumps(dict(launches=[launch, launch])))
            self.assertEqual(status(root), 'unconfirmed')
            state.write_text(json.dumps(dict(launches=[dict(launch, window_ids=[1])])))
            self.assertEqual(status(root), 'other-window')

    def test_wps_clicks_before_navigation_only_in_click_first_mode(self):
        window = dict(id=4, role='application', active=True, visible=True, mapped=True, buffer=True,
                      x=30, y=20, width=800, height=600)
        with (tempfile.TemporaryDirectory() as directory, patch('validation_office.document'),
              patch('validation_office.launch'), patch('validation_office.executable'),
              patch('validation_office.wps_editor', return_value=window)):
            for kind, first in [('docx', 'ctrl+End'), ('xlsx', 'ctrl+Home'), ('pptx', 'PageDown')]:
                for keyboard_only in (False, True):
                    with self.subTest(kind=kind, keyboard_only=keyboard_only):
                        desk = Mock()
                        desk.state.return_value = dict(outputs=[dict(scale=2)], windows=[window])
                        with self.assertRaisesRegex(RuntimeError, 'reached composition'):
                            wps(Path(directory), desk, Mock(), kind=kind, keyboard_only=keyboard_only,
                                compose=Mock(side_effect=RuntimeError('reached composition')), colour=Mock())
                        commands = [c.args for c in desk.send.call_args_list]
                        clicks = [] if keyboard_only else [('mousemove', 860, 940, 'click', 1)]
                        self.assertEqual([c for c in commands if 'click' in c], clicks)
                        self.assertEqual(commands[:len(clicks)+1], clicks + [('key', first)])

    def test_writer_requires_one_replaced_paragraph_in_the_document_body(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'edit.odt'
            self.assertFalse(writer_saved(path, 'writer42'))
            for body, valid in (('<p>writer42</p>', True), ('<p>writer<span>42</span></p>', True),
                                ('<p>writer42Luma 2026</p>', False), ('<p>iter42</p>', False),
                                ('<p>writer42</p><p/>', False), ('<p>writer<s/>42</p>', False),
                                ('<p>writer42</p><h>extra</h>', False), ('', False), ('<p>', False)):
                with self.subTest(body=body):
                    with ZipFile(path, 'w') as archive:
                        archive.writestr('content.xml', '<document xmlns="urn:office"><meta>writer42</meta>'
                                         f'<body><text>{body}</text></body></document>')
                    self.assertEqual(writer_saved(path, 'writer42'), valid)

    def test_office_readback_requires_the_correct_cell_formula_value_and_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'table.xlsx'
            member = 'xl/sharedStrings.xml'
            path.write_bytes(b'incomplete')
            self.assertFalse(contains(path, member, '你好'))
            sheet = ('<worksheet><c r="A4"><f>A2+A3</f><v>9</v></c>'
                     '<c r="B4" t="s"><v>1</v></c></worksheet>')
            for xml in (sheet, sheet.replace('A2+A3', 'A2-A3'), sheet.replace('>9<', '>8<'),
                        sheet.replace('>1<', '>0<'), sheet.replace('B4', 'C4')):
                with self.subTest(sheet=xml):
                    with ZipFile(path, 'w') as archive:
                        archive.writestr(member, '<sst><si><t>old</t></si><si><t>你好</t></si></sst>')
                        archive.writestr('xl/worksheets/sheet1.xml', xml)
                    self.assertTrue(contains(path, member, '你好'))
                    if xml == sheet:
                        check_sheet(path, '你好')
                    else:
                        with self.assertRaises(AssertionError):
                            check_sheet(path, '你好')

    def test_performance_comparisons_require_equivalent_complete_samples(self):
        sample = dict.fromkeys(cost['METRICS'], 100)
        report = dict(configuration=dict(scale=2, cpus=[1, 2]), samples=[sample, sample])
        compare = cost['comparison']
        self.assertEqual(compare(report, report), dict.fromkeys(sample, 0))
        for change in (dict(configuration=dict(scale=1, cpus=[1, 2])), dict(samples=[sample]),
                       dict(samples=[{}, sample]), dict(samples=[dict(sample, notes_key_ms=0), sample]),
                       dict(samples=[dict(sample, desktop_pss_kib=float('nan')), sample])):
            with self.subTest(change=change), self.assertRaises(ValueError):
                compare(report, report | change)

    def test_cpu_affinity_restored_even_if_launch_fails(self):
        with (tempfile.TemporaryDirectory() as directory,
              patch('os.sched_getaffinity', return_value={1, 2}),
              patch('os.sched_setaffinity') as affinity,
              patch.dict(SESSION, launch=Mock(side_effect=RuntimeError('fixture')))):
            with self.assertRaisesRegex(RuntimeError, 'fixture'), desktop(Path(directory), cpus={1}):
                self.fail('failed launch cannot yield a desktop')
            self.assertEqual([call.args for call in affinity.call_args_list], [(0, {1}), (0, {1, 2})])
