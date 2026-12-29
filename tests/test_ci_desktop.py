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
    def test_schedule_and_capture_scope(self):
        report = Path('reports')
        smoke = dict(ci.scenarios('smoke', report))
        extra = dict(ci.scenarios('extended', report))
        self.assertEqual(set(smoke), {'startup', 'gateway-reconnect', 'notes-2x', 'launch-proxy'})
        self.assertEqual(set(extra), {'chrome-2x', 'notes-1x', 'firefox-1x', 'core-recovery'})
        self.assertNotIn('--recover-core', smoke['gateway-reconnect'])
        self.assertIn('--recover-core', extra['core-recovery'])
        for name, args in (smoke | extra).items():
            self.assertEqual('--failure-image' in args, name.startswith(('notes-', 'firefox-')))
            if '--failure-image' in args:
                self.assertEqual(args[-1], str(report / (name + '.png')))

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

    def test_selection_diagnostic_allows_only_known_stages_and_positions(self):
        flags = b'CI_NOTES reverse editor=1 anchor=end cursor=start scroll_ok=0'
        self.assertEqual(ci.NOTES_RESULT.fullmatch(flags)[1], flags.removeprefix(b'CI_NOTES '))
        wheel = (flags.replace(b'reverse', b'wheel') +
                 b' step=2 position=top dom=match hit=unknown wire=missing js_error=0 connected=1 core=1')
        self.assertIsNotNone(ci.NOTES_RESULT.fullmatch(wheel))
        self.assertIsNone(ci.NOTES_RESULT.search(wheel.replace(b'step=2', b'step=29')))
        closed = (b'CI_NOTES covered step=6 dom=replaced health=transport_closed gateway=peer_closed'
                  b' decoder=rect prev=tight flags=001')
        self.assertIsNotNone(ci.NOTES_RESULT.fullmatch(closed))
        self.assertIsNotNone(ci.NOTES_RESULT.fullmatch(closed.replace(b'rect', b'encoding_-200')))
        self.assertIsNone(ci.NOTES_RESULT.fullmatch(closed.replace(b'rect', b'private')))
        self.assertIsNone(ci.NOTES_RESULT.search(b'CI_NOTES covered step=6 dom=private'))
        for value in (flags + b' extra', flags.replace(b'end', b'private'), flags.replace(b'reverse', b'unknown')):
            self.assertIsNone(ci.NOTES_RESULT.search(value))

    def test_timeout_is_not_retried(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(subprocess, 'run') as run:
            run.side_effect = subprocess.TimeoutExpired('probe', 240)
            row = ci.run_case('probe', ['probe.py'], Path(directory))
            self.assertEqual(row['status'], 'timeout')
            run.assert_called_once()
