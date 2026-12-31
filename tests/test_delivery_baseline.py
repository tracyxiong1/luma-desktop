"""Run the workflow's actual final decision and verify its inputs without GitHub credentials."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from scripts import ci_desktop as ci

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / '.github/workflows/ci.yml').read_text()
SHA = 'b' * 40


class BaselineTest(unittest.TestCase):
    def test_always_run_gate_without_checkout_or_write_access(self):
        gate = WORKFLOW.split('\n  baseline:\n')[1].split('\n  publish-devbox:\n')[0]
        self.assertIn('needs: [source, portable, desktop, devbox]', gate)
        self.assertIn('if: ${{ always() }}', gate)
        self.assertIn('permissions: {}', gate)
        self.assertNotIn('uses:', gate)
        self.assertNotIn('pull_request_target', WORKFLOW)
        self.assertNotIn('secrets.', WORKFLOW)
        self.assertNotIn('self-hosted', WORKFLOW)
        self.assertIn('permissions:\n  contents: read\n', WORKFLOW)
        self.assertEqual(WORKFLOW.count('uses: actions/checkout@'), WORKFLOW.count('persist-credentials: false'))

    def test_only_complete_runs_for_this_plan_pass(self):
        gate = WORKFLOW.split('\n  baseline:\n')[1].split('\n  publish-devbox:\n')[0]
        script = textwrap.dedent(gate.split('run: |\n')[1])
        keys = ('SUITE', 'SOURCE', 'PORTABLE', 'CHECKED', 'DESKTOP', 'VERIFIED')

        def passes(*values, requested='', devbox='skipped', event='pull_request'):
            result = subprocess.run(['bash', '-c', script], capture_output=True, timeout=5,
                                    env=dict(zip(keys, values), GITHUB_STEP_SUMMARY=os.devnull, GITHUB_EVENT_NAME=event,
                                             DEVBOX_REQUESTED=requested, DEVBOX=devbox))
            return result.returncode == 0

        for invalid in ('pr+', 'pr+unknown', 'pr+apps+apps', 'pr+viewer+apps'):
            self.assertFalse(passes(invalid, 'success', 'success', 'success', 'success', invalid))
        all_groups = '+'.join(('pr', *sorted(ci.PR_GROUPS)))
        for plan in ('smoke', 'full', 'pr', 'pr+input+viewer', all_groups):
            correct = [plan, 'success', 'success', 'success', 'success', plan]
            self.assertTrue(passes(*correct))
            if plan.startswith('pr'):
                self.assertFalse(passes(*correct, event='push'))
                self.assertFalse(passes(*correct[:-1], 'pr+viewer'))
                self.assertFalse(passes(*correct[:-1], 'pr+input'))
            self.assertEqual(passes(*correct, requested='true', devbox='success'), plan == 'full')
            for result in ('', 'cancelled', 'failure', 'skipped'):
                self.assertFalse(passes(*correct, requested='true', devbox=result))
            self.assertFalse(passes(*correct, devbox='success'))
            for field in range(len(keys)):
                for value in ('', 'cancelled', 'failure', 'skipped'):
                    with self.subTest(plan=plan, key=keys[field], value=value):
                        changed = correct.copy()
                        changed[field] = value
                        self.assertFalse(passes(*changed))
            self.assertFalse(passes(*correct[:-1], 'full' if plan == 'smoke' else 'smoke'))
            self.assertFalse(passes('docs', *correct[1:]))
        self.assertTrue(passes('docs', 'success', 'skipped', '', 'skipped', ''))
        for plan, source in (('docs', 'failure'), ('docs', 'cancelled'), ('', 'success'), ('other', 'success')):
            self.assertFalse(passes(plan, source, 'skipped', '', 'skipped', ''))

    def test_hosted_collaboration_isolates_browser_dependencies_and_private_images(self):
        same = dict(ci.scenarios('collaboration', Path('reports')))
        mixed = dict(ci.scenarios('cross-browser', Path('reports')))
        self.assertEqual(set(same), {'desktop-handoff', 'viewer-tools', 'codex-collaboration', 'agent-desktop'})
        self.assertEqual(mixed, {'cross-browser-handoff': [*same['desktop-handoff'], '--cross-browser']})
        for args in same.values():
            self.assertIn('--hosted', args)
            self.assertNotIn('--cross-browser', args)
            self.assertNotIn('--failure-image', args)

    def test_all_results_must_belong_to_the_tested_revision_and_suite(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, GITHUB_STEP_SUMMARY=''):
            root = Path(temp)
            for suite in ('smoke', 'collaboration', 'extended', 'cross-browser'):
                directory = root / suite
                directory.mkdir()
                rows = [dict(name=name, status='passed', seconds=1, location='')
                        for name, _ in ci.scenarios(suite, directory)]
                self.assertEqual(ci.publish(suite, SHA, rows, directory), 0)
                if suite == 'smoke':
                    with self.assertRaises(FileNotFoundError):
                        ci.verify_reports(root, 'smoke', SHA)
                if suite == 'collaboration':
                    ci.verify_reports(root, 'smoke', SHA)
                if suite != 'cross-browser':
                    with self.assertRaises(FileNotFoundError):
                        ci.verify_reports(root, 'full', SHA)
            ci.verify_reports(root, 'full', SHA)
            report = root / 'extended/report.json'
            valid = json.loads(report.read_text())
            rows = valid['results']
            for change in (dict(commit='a' * 40), dict(suite='smoke'), dict(failures=1),
                           dict(results=[]), dict(results=rows[:-1]), dict(results=rows + rows[:1]),
                           dict(results=[*rows[:-1], rows[0]]), dict(results=[*rows[:-1], dict(rows[-1], status='timeout')])):
                report.write_text(json.dumps(valid | change))
                with self.assertRaises(ValueError):
                    ci.verify_reports(root, 'full', SHA)

    def test_handoff_timing_is_numeric_and_does_not_publish_raw_output(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(ci, 'ROOT', Path(temp)):
            directory = Path(temp)
            (directory / 'scripts').mkdir()
            script = directory / 'scripts/verify-desktop-handoff.py'
            script.write_text("print('private-value')\nprint('CI_HANDOFF_MS 7 145 290')\n")
            row = ci.run_case('handoff', [script.name], directory)
            self.assertEqual((row['status'], row['joins'], row['median_ms'], row['max_ms']), ('passed', 7, 145, 290))
            self.assertNotIn('private-value', json.dumps(row))
            script.write_text("print('CI_HANDOFF_MS 7 145 290 private-value')\n")
            self.assertEqual(ci.run_case('handoff', [script.name], directory)['status'], 'failed')

    def test_failed_handoff_identifies_the_caller_of_the_shared_state_check(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(ci, 'ROOT', Path(temp)):
            directory = Path(temp)
            (directory / 'scripts').mkdir()
            script = directory / 'scripts/verify-desktop-handoff.py'
            script.write_text("def state():\n    raise AssertionError('private-value')\n"
                              "def join():\n    state()\ndef exercise():\n    join()\nexercise()\n")
            row = ci.run_case('handoff', [script.name], directory)
            self.assertEqual(row['status'], 'failed')
            self.assertEqual(row['location'], 'verify-desktop-handoff.py:2 via 4,6')
            self.assertNotIn('private-value', json.dumps(row))
            self.assertNotIn(temp, json.dumps(row))
