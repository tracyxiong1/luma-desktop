from itertools import combinations
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from scripts import ci_desktop as ci


class DesktopSuiteTest(unittest.TestCase):
    def test_pr_stages_and_dependencies_match_selected_cases(self):
        self.assertEqual(ci.stages('pr'), ['smoke'])
        self.assertEqual(ci.stages('pr+apps'), ['smoke', 'extended'])
        self.assertEqual(ci.stages('pr+input'), ['smoke', 'extended', 'editors'])
        self.assertEqual(ci.stages('pr+collaboration'), ['smoke', 'collaboration', 'cross-browser', 'firefox'])
        self.assertEqual(ci.stages('pr+viewer'), ['smoke', 'collaboration', 'extended', 'cross-browser', 'firefox'])
        self.assertEqual(ci.stages('smoke'), ['smoke', 'collaboration'])
        self.assertEqual(ci.stages('full'), [*ci.SUITES, 'editors', 'firefox'])
        self.assertEqual(ci.planned_cases('pr+viewer')['collaboration'], ['desktop-handoff', 'viewer-tools'])
        self.assertEqual(ci.planned_cases('pr+input')['extended'],
                         ['notes-1x', 'chrome-2x', 'chrome-find-2x', 'chrome-notes',
                          'editor-mousepad', 'editor-featherpad', 'editor-code'])
        for invalid in ('', 'docs', 'pr+', 'pr+unknown', 'full+viewer', 'pr+viewer+viewer', 'pr+viewer+apps'):
            with self.assertRaises(ValueError):
                ci.planned_cases(invalid)

    def test_pr_plans_keep_smoke_and_never_duplicate_scenarios(self):
        full = ci.planned_cases('full')
        for size in range(len(ci.PR_GROUPS) + 1):
            for groups in combinations(sorted(ci.PR_GROUPS), size):
                plan = '+'.join(('pr', *groups))
                cases = ci.planned_cases(plan)
                self.assertEqual(cases['smoke'], full['smoke'])
                names = [name for suite in cases.values() for name in suite]
                self.assertEqual(len(names), len(set(names)))
                self.assertEqual(set(names), set(full['smoke']).union(*(ci.PR_GROUPS[g] for g in groups)))
        self.assertEqual(ci.planned_cases('+'.join(('pr', *sorted(ci.PR_GROUPS)))), full)

    def test_pr_receipt_requires_exact_selected_cases_and_current_attempt(self):
        def passed(name, command, logs):
            return dict(name=name, status='passed', seconds=1, location='')

        sha = 'b' * 40
        plan = 'pr+input+viewer'
        with tempfile.TemporaryDirectory() as directory, patch.object(ci, 'run_case', passed), patch.dict(
                os.environ, GITHUB_RUN_ID='42', GITHUB_RUN_ATTEMPT='2', GITHUB_STEP_SUMMARY=''):
            root = Path(directory)
            for suite in ci.planned_cases(plan):
                with self.assertRaises(FileNotFoundError):
                    ci.verify_reports(root, plan, sha)
                self.assertEqual(ci.execute(suite, sha, root / suite, root / 'logs', plan=plan), 0)
            ci.verify_reports(root, plan, sha)
            with self.assertRaises(ValueError):
                ci.verify_reports(root, 'full', sha)
            path = root / 'extended/report.json'
            report = json.loads(path.read_text())
            for change in (dict(attempt='1'), dict(run='41'), dict(results=report['results'][:-1])):
                path.write_text(json.dumps(report | change))
                with self.assertRaises(ValueError):
                    ci.verify_reports(root, plan, sha)

    def test_schedule_and_capture_scope(self):
        report = Path('reports')
        smoke = dict(ci.scenarios('smoke', report))
        extra = dict(ci.scenarios('extended', report))
        self.assertEqual(set(smoke), {'startup', 'gateway-reconnect', 'notes-2x', 'launch-proxy',
                                      'launch-focus', 'chrome-paste'})
        self.assertEqual(smoke['launch-focus'], ['verify-launch-token.py', '--remote-input', '--headless',
                                                  '--profile', 'release'])
        self.assertIn('--shortcut-smoke', smoke['chrome-paste'])
        self.assertIn('--headless-viewer', smoke['chrome-paste'])
        self.assertNotIn('--exposed-control', smoke['chrome-paste'])
        self.assertEqual(set(extra), {'chrome-2x', 'chrome-find-2x', 'notes-1x', 'firefox-1x',
                                      'chrome-notes', 'gtk-activation', 'core-recovery',
                                      'editor-mousepad', 'editor-featherpad', 'editor-code', 'shell-frame'})
        self.assertEqual(extra['shell-frame'], ['verify-shell-frame.py'])
        for editor in ('mousepad', 'featherpad', 'code'):
            self.assertEqual(extra['editor-' + editor], ['verify-editor-paste.py', '--editor', editor])
        self.assertEqual(extra['chrome-notes'], ['verify-chrome-text-roundtrip.py', '--headless', '--remote-input'])
        self.assertIn('--find-copy', extra['chrome-find-2x'])
        self.assertEqual(extra['chrome-find-2x'][extra['chrome-find-2x'].index('--scale') + 1], '2')
        self.assertEqual(extra['gtk-activation'], ['verify-gtk3-runtime.py', '--headless', '--profile',
                                                   'release', '--gtk3', 'system'])
        self.assertNotIn('--recover-core', smoke['gateway-reconnect'])
        self.assertIn('--recover-core', extra['core-recovery'])
        for name, args in (smoke | extra).items():
            self.assertEqual('--failure-image' in args, name.startswith(('notes-', 'firefox-')))
            if '--failure-image' in args:
                self.assertEqual(args[-1], str(report / (name + '.png')))

    def test_viewer_tools_require_login_network_annotation_and_rotation(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(ci, 'ROOT', Path(directory)):
            root = Path(directory)
            (root / 'scripts').mkdir()
            args = dict(ci.scenarios('collaboration', root))['viewer-tools']
            self.assertEqual(args, ['verify-viewer-tools.py', '--hosted'])
            complete = 'CI_VIEWER_TOOLS password network annotation rotation'
            for output in ('', complete.removesuffix(' rotation'), complete.replace(' annotation', ''),
                           complete + ' private-value', complete):
                with self.subTest(output=output):
                    (root / 'scripts' / args[0]).write_text(f'print({output!r})\n')
                    row = ci.run_case('viewer-tools', args, root)
                    self.assertEqual(row['status'], 'passed' if output == complete else 'failed')
                    self.assertNotIn('private-value', json.dumps(row))

    def test_agent_desktop_requires_the_complete_hosted_result(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(ci, 'ROOT', Path(directory)):
            root = Path(directory)
            (root / 'scripts').mkdir()
            args = dict(ci.scenarios('collaboration', root))['agent-desktop']
            self.assertEqual(args, ['verify-agent-desktop.py', '--hosted'])
            complete = 'CI_AGENT_DESKTOP sessions windows handoff browser grants hosted'
            for output in ('', complete.replace(' handoff', ''), complete.removesuffix(' grants hosted'),
                           complete + ' private-value', complete):
                with self.subTest(output=output):
                    (root / 'scripts' / args[0]).write_text(f'print({output!r})\n')
                    row = ci.run_case('agent-desktop', args, root)
                    self.assertEqual(row['status'], 'passed' if output == complete else 'failed')
                    self.assertNotIn('private-value', json.dumps(row))

    def test_editor_requires_its_own_complete_result(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(ci, 'ROOT', Path(directory)):
            root = Path(directory)
            (root / 'scripts').mkdir()
            args = dict(ci.scenarios('extended', root))['editor-mousepad']
            script = root / 'scripts' / args[0]
            complete = 'CI_EDITOR mousepad text empty marked-empty marked-text'
            for output in ('', complete.removesuffix(' marked-text'), complete.replace(' marked-empty', ''),
                           complete.replace('mousepad', 'code'),
                           complete + ' private-value', complete):
                with self.subTest(output=output):
                    script.write_text(f'print({output!r})\n')
                    row = ci.run_case('editor-mousepad', args, root)
                    self.assertEqual(row['status'], 'passed' if output == complete else 'failed')
                    self.assertNotIn('private-value', json.dumps(row))

    def test_shell_frame_requires_the_post_callback_check(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(ci, 'ROOT', Path(directory)):
            root = Path(directory)
            (root / 'scripts').mkdir()
            args = dict(ci.scenarios('extended', root))['shell-frame']
            for output in ('', 'CI_SHELL_FRAME 2 delayed visible dock stable grid',
                           'CI_SHELL_FRAME 2 delayed visible dock stable grid actions'):
                (root / 'scripts' / args[0]).write_text(f'print({output!r})\n')
                row = ci.run_case('shell-frame', args, root)
                self.assertEqual(row['status'], 'passed' if output.endswith(' grid actions') else 'failed')

    def test_editor_failure_discloses_only_known_startup_categories(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(ci, 'ROOT', Path(directory)):
            root = Path(directory)
            (root / 'scripts').mkdir()
            args = dict(ci.scenarios('extended', root))['editor-code']
            (root / 'scripts' / args[0]).write_text(
                "print('CI_EDITOR_START library private-value')\nprint('CI_EDITOR_START private-value')\n"
                "print('CI_EDITOR_START other-window')\nraise AssertionError('private-value')\n")
            row = ci.run_case('editor-code', args, root)
            self.assertEqual(row['status'], 'failed')
            self.assertEqual(row['location'], 'verify-editor-paste.py:4 other-window')
            self.assertNotIn('private-value', json.dumps(row))

    def test_editor_save_diagnostics_never_include_file_contents(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(ci, 'ROOT', Path(directory)):
            root = Path(directory)
            (root / 'scripts').mkdir()
            args = dict(ci.scenarios('extended', root))['editor-code']
            (root / 'scripts' / args[0]).write_text(
                "print('CI_EDITOR_SAVE text paste modified private-value')\n"
                "print('CI_EDITOR_SAVE empty replace readback unchanged')\nraise AssertionError('private-value')\n")
            row = ci.run_case('editor-code', args, root)
            self.assertEqual(row['location'], 'verify-editor-paste.py:3 empty replace readback unchanged')
            self.assertEqual(row['status'], 'failed')
            self.assertNotIn('private-value', json.dumps(row))
            for suffix in (b'blank', b'line-ending', b'residual', b'partial', b'extra', b'matched'):
                line = b'CI_EDITOR_SAVE empty paste readback ' + suffix
                self.assertTrue(ci.EDITOR_SAVE.fullmatch(line))
                self.assertFalse(ci.EDITOR_SAVE.search(line + b' private-value'))

    def test_failed_child_is_blocking_and_diagnostics_are_bounded(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(ci, 'ROOT', Path(directory)):
            root = Path(directory)
            (root / 'scripts').mkdir()
            (root / 'scripts/probe.py').write_text(
                "import sys\nassert sys.argv[1:] == ['--check']\nraise RuntimeError('private-value')\n")
            report = root / 'reports'
            report.mkdir()
            row = ci.run_case('probe', ['probe.py', '--check'], root)
            self.assertEqual(row['location'], 'probe.py:3')
            with patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(report / 'summary')):
                self.assertEqual(ci.publish('smoke', 'a' * 40, [row], report), 1)
            self.assertIn('private-value', (root / 'probe.log').read_text())
            for path in report.iterdir():
                self.assertNotIn('private-value', path.read_text())
                self.assertNotIn(directory, path.read_text())
            self.assertEqual(json.loads((report / 'report.json').read_text())['failures'], 1)
            self.assertEqual(ET.parse(report / 'junit.xml').find('testcase/failure').get('type'), 'failed')

    def test_launch_focus_reports_only_bounded_callers_and_exact_final_timeouts(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(ci, 'ROOT', Path(directory)):
            root = Path(directory)
            (root / 'scripts').mkdir()
            args = dict(ci.scenarios('smoke', root))['launch-focus']
            dock = 'Timed out: Launcher geometry on the mapped Dock'
            search = 'Timed out: Launcher search focus'
            cases = [('AssertionError', dock, ' dock-hover'), ('AssertionError', search, ' search-focus'),
                     ('AssertionError', dock + ' private-value', ''), ('AssertionError', search + ' private-value', ''),
                     ('AssertionError', 'Timed out: private-value', ''), ('RuntimeError', search, '')]
            rows = []
            for error, message, stage in cases:
                with self.subTest(error=error, message=message):
                    (root / 'scripts' / args[0]).write_text(
                        f"def choose():\n    raise {error}({message!r})\n"
                        "def start():\n    choose()\ndef exercise():\n    start()\n"
                        f"print('AssertionError: {dock}', flush=True)\nexercise()\n")
                    row = ci.run_case('launch-focus', args, root)
                    rows.append(row)
                    self.assertEqual(row['status'], 'failed')
                    self.assertEqual(row['location'], f'{args[0]}:2 via 4,6{stage}')
            report = root / 'reports'
            report.mkdir()
            with patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(report / 'summary')):
                self.assertEqual(ci.publish('smoke', 'a' * 40, rows, report), 1)
            for path in report.iterdir():
                for private in (directory, 'private-value', 'AssertionError', 'RuntimeError', 'Timed out:'):
                    self.assertNotIn(private, path.read_text())

    def test_only_bounded_notes_diagnostics_are_published(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(ci, 'ROOT', Path(directory)):
            root = Path(directory)
            script = 'verify-viewer-selection.py'
            (root / 'scripts').mkdir()
            flags = 'focus canvas=0 editor=1 sent=000 copied=0 end=0'
            (root / 'scripts' / script).write_text(
                f"print('CI_NOTES {flags} private-value')\n"
                "print('CI_NOTES unknown')\n"
                f"print('CI_NOTES {flags}')\nraise AssertionError('private-value')\n")
            row = ci.run_case('notes-2x', [script], root)
            self.assertEqual(row['location'], f'{script}:4 {flags}')
            self.assertEqual(row['status'], 'failed')

    def test_find_reports_only_a_known_round_and_step(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(ci, 'ROOT', Path(directory)):
            root = Path(directory)
            (root / 'scripts').mkdir()
            args = dict(ci.scenarios('extended', root))['chrome-find-2x']
            script = root / 'scripts' / args[0]
            flags = 'find round=2 step=edit'
            script.write_text(
                f"print('CI_CHROME {flags} secret')\n"
                f"print('CI_CHROME {flags.replace('round=2', 'round=5')}')\n"
                f"print('CI_CHROME {flags.replace('edit', 'secret')}')\n"
                f"print('CI_CHROME {flags}')\nraise AssertionError('secret')\n")
            row = ci.run_case('chrome-find-2x', args, root)
            self.assertEqual(row['location'], f'{args[0]}:5 {flags}')
            self.assertEqual(row['status'], 'failed')
            self.assertNotIn('secret', json.dumps(row))
            self.assertNotIn('round=', ci.run_case('chrome-2x', args, root)['location'])

    def test_find_needs_all_four_rounds(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(ci, 'ROOT', Path(directory)):
            root = Path(directory)
            (root / 'scripts').mkdir()
            args = dict(ci.scenarios('extended', root))['chrome-find-2x']
            for sequence in ('', '1 2 3', '1 1 3 4', '1 2 3 4'):
                (root / 'scripts' / args[0]).write_text(f"print('CI_FIND {sequence}')\n")
                row = ci.run_case('chrome-find-2x', args, root)
                self.assertEqual(row['status'], 'passed' if sequence == '1 2 3 4' else 'failed')

    def test_chrome_wheel_diagnostic_rejects_extra_data_and_unknown_values(self):
        flags = 'wheel step=3 scroll=fractional selection=match'
        with tempfile.TemporaryDirectory() as directory, patch.object(ci, 'ROOT', Path(directory)):
            root = Path(directory)
            script = 'verify-viewer-selection.py'
            (root / 'scripts').mkdir()
            (root / 'scripts' / script).write_text(
                f"print('CI_CHROME {flags} private-value')\n"
                f"print('CI_CHROME {flags.replace('step=3', 'step=8')}')\n"
                f"print('CI_CHROME {flags.replace('match', 'private')}')\n"
                f"print('CI_CHROME {flags}')\nraise AssertionError('private-value')\n")
            row = ci.run_case('chrome-2x', [script], root)
            self.assertEqual(row['location'], f'{script}:5 {flags}')
            self.assertEqual(row['status'], 'failed')

    def test_selection_diagnostic_allows_only_known_stages_and_positions(self):
        flags = b'CI_NOTES reverse editor=1 anchor=end cursor=start scroll_ok=0'
        self.assertEqual(ci.NOTES_RESULT.fullmatch(flags)[1], flags.removeprefix(b'CI_NOTES '))
        wheel = flags.replace(b'reverse', b'wheel') + b' step=6 dom=replaced wire=missing'
        self.assertIsNotNone(ci.NOTES_RESULT.fullmatch(wheel))
        for value in (b'0', b'1'):
            current = wheel.replace(b' step=', b' live_ok=' + value + b' step=')
            self.assertIsNotNone(ci.NOTES_RESULT.fullmatch(current))
        self.assertIsNone(ci.NOTES_RESULT.search(flags + b' live_ok=private-value'))
        self.assertIsNone(ci.NOTES_RESULT.search(wheel.replace(b'step=6', b'step=29')))
        self.assertIsNone(ci.NOTES_RESULT.search(wheel.replace(b'replaced', b'private')))
        home = flags.replace(b'reverse', b'rewind') + b' same=0 focus=0 sent=0 encoding=1'
        self.assertIsNotNone(ci.NOTES_RESULT.fullmatch(home))
        self.assertIsNone(ci.NOTES_RESULT.fullmatch(home.replace(b'same=0', b'same=unknown')))
        for value in (flags + b' extra', flags.replace(b'end', b'private'), flags.replace(b'reverse', b'unknown')):
            self.assertIsNone(ci.NOTES_RESULT.search(value))

    def test_timeout_is_not_retried(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(subprocess, 'run') as run:
            run.side_effect = subprocess.TimeoutExpired('probe', 240)
            row = ci.run_case('probe', ['probe.py'], Path(directory))
            self.assertEqual(row['status'], 'timeout')
            run.assert_called_once()
