"""A diagnostic run must never change the answer to the merge gate."""
import json
import os
import runpy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import ci_applications, ci_desktop as desktop

SHA = 'a' * 40
ROOT = Path(__file__).resolve().parents[1]
follow = runpy.run_path(str(ROOT / ".github/ci/follow-up.py"))


class RecheckTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, GITHUB_STEP_SUMMARY='', GITHUB_RUN_ID='41', GITHUB_RUN_ATTEMPT='1')
        env.start()
        self.addCleanup(env.stop)

    def run_suite(self, suite, *, diagnose=True, recovered=True):
        def case(name, args, logs):
            self.calls.append((name, args, logs))
            count = sum(row[0] == name for row in self.calls)
            failed = name == 'notes-2x' and (not recovered or count == 1)
            return dict(name=name, status='timeout' if failed else 'passed', seconds=1, location='')

        self.calls = []
        with patch.object(desktop, 'run_case', case):
            return desktop.execute(suite, SHA, self.root / suite, self.root / 'logs', diagnose=diagnose)

    def test_failed_first_attempt_stays_red_even_when_repeat_passes(self):
        self.assertEqual(self.run_suite('smoke'), 1)
        first, second = [row for row in self.calls if row[0] == 'notes-2x']
        self.assertEqual(len(self.calls), 7)
        self.assertNotEqual(first[2], second[2])
        self.assertNotEqual(first[1][-1], second[1][-1])
        self.assertEqual(self.run_suite('collaboration'), 0)
        result = desktop.outcomes(self.root, 'smoke', SHA)
        self.assertEqual(result['notes-2x'], 'intermittent')
        self.assertEqual(result['agent-desktop'], 'passed')
        self.assertEqual(result['viewer-tools'], 'passed')
        self.assertEqual(len(result), 10)
        with self.assertRaises(ValueError):
            desktop.verify_reports(self.root, 'smoke', SHA)
        for suite, failures in (('smoke', 1), ('recheck-smoke', 0)):
            self.assertEqual(json.loads((self.root / suite / 'report.json').read_text())['failures'], failures)

    def test_no_repeat_for_pr_or_healthy_suite(self):
        self.assertEqual(self.run_suite('smoke', diagnose=False), 1)
        self.assertEqual(self.run_suite('collaboration'), 0)
        self.assertFalse(list(self.root.glob('recheck-*')))
        self.assertEqual(desktop.outcomes(self.root, 'smoke', SHA)['notes-2x'], 'timeout')

    def test_repeat_is_bound_to_failed_cases_commit_run_and_attempt(self):
        self.run_suite('smoke', recovered=False)
        self.run_suite('collaboration')
        self.assertEqual(desktop.outcomes(self.root, 'smoke', SHA)['notes-2x'], 'reproduced')
        path = self.root / 'recheck-smoke/report.json'
        data = json.loads(path.read_text())
        for change in (dict(commit='b' * 40), dict(run='39'), dict(attempt='2'), dict(results=[]),
                       dict(results=[dict(data['results'][0], name='startup')])):
            path.write_text(json.dumps(data | change))
            with self.assertRaises(ValueError):
                desktop.outcomes(self.root, 'smoke', SHA)

    def test_a_successful_diagnostic_never_writes_a_receipt(self):
        self.run_suite('smoke')
        self.run_suite('collaboration')
        path = self.root / 'output'
        with patch.dict(os.environ, GITHUB_OUTPUT=str(path), GITHUB_SHA=SHA), patch(
                'sys.argv', ['ci_desktop.py', '--verify', 'smoke', '--report-dir', str(self.root)]):
            with self.assertRaises(ValueError):
                desktop.main()
        self.assertNotIn('verified=', path.read_text())
        self.assertIn('"notes-2x":"intermittent"', path.read_text())

    def test_same_commit_different_run_cannot_pass(self):
        self.run_suite('collaboration')
        with patch.dict(os.environ, GITHUB_RUN_ID='42'), self.assertRaises(ValueError):
            desktop.read_report(self.root / 'collaboration', SHA,
                                ['desktop-handoff', 'viewer-tools', 'codex-collaboration', 'agent-desktop'])


class TrackerTests(unittest.TestCase):
    def setUp(self):
        self.issue = None
        self.repo_labels = []
        self.calls = []
        self.env = dict(GITHUB_REPOSITORY='tracyxiong1/luma-desktop', GITHUB_REF='refs/heads/main',
                        GITHUB_EVENT_NAME='schedule', GITHUB_RUN_ATTEMPT='1', GITHUB_RUN_NUMBER='10',
                        GITHUB_RUN_ID='100', GITHUB_SHA=SHA, PLAN='full', SOURCE='success', PORTABLE='success',
                        DESKTOP='failure', BASELINE='failure', OUTCOMES='{"chrome-find-2x":"intermittent"}')

    def api(self, route, method='GET', data=None):
        self.calls.append((route, method, data))
        if route == 'labels?per_page=100':
            return self.repo_labels
        if route == 'labels':
            self.assertEqual(method, 'POST')
            self.assertEqual(data['name'], 'ci')
            self.repo_labels.append(data)
            return data
        if route == 'issues/42/labels':
            self.assertEqual((method, data), ('POST', {'labels': ['ci']}))
            self.assertIn('ci', [label['name'] for label in self.repo_labels])
            self.issue['labels'].append({'name': 'ci'})
            return self.issue['labels']
        if route.startswith('actions/workflows/'):
            return {'workflow_runs': [
                dict(head_sha='c' * 40, run_attempt=2, run_number=9),
                dict(head_sha='b' * 40, run_attempt=1, run_number=8)]}
        if method == 'GET':
            fake = dict(number=1, title=follow['TITLES']['desktop'], user=dict(login='contributor'),
                        body=follow['MARK'])
            return [fake, *([self.issue] if self.issue else [])]
        if method == 'POST':
            self.assertEqual(route, 'issues')
            self.assertIsNone(self.issue)
            self.issue = dict(number=42, state='open', user=dict(login='github-actions[bot]'), labels=[], **data)
        else:
            self.assertEqual((route, method), ('issues/42', 'PATCH'))
            self.assertNotIn('labels', data)
            self.issue.update(data)
        return self.issue

    def exercise(self, **changes):
        self.calls.clear()
        with patch.dict(follow['main'].__globals__, api=self.api):
            follow['main'](self.env | changes)

    def test_reconcile_repeat_failure_partial_runs_recovery_and_recurrence(self):
        self.exercise()
        self.assertEqual(self.issue['state'], 'open')
        self.assertIn('复测通过', self.issue['body'])
        self.assertIn('/compare/' + 'b' * 40 + '...' + SHA, self.issue['body'])
        self.assertNotIn('c' * 40, self.issue['body'])
        self.exercise(GITHUB_RUN_NUMBER='11', GITHUB_RUN_ID='110', OUTCOMES='{"chrome-find-2x":"reproduced"}')
        self.assertIn('连续两次失败', self.issue['body'])
        for run in ('100', '110'):
            self.assertIn('/runs/' + run + '/attempts/1', self.issue['body'])
        green = dict(DESKTOP='success', BASELINE='success')
        before = dict(self.issue)
        self.exercise(**green, PLAN='smoke', GITHUB_RUN_NUMBER='12', OUTCOMES='{"startup":"passed"}')
        self.assertEqual(before['body'].splitlines()[1:], self.issue['body'].splitlines()[1:])
        self.assertEqual(follow['read_state'](self.issue)[0]['startup'], 12)
        self.exercise(**green, GITHUB_RUN_NUMBER='13', OUTCOMES='{"chrome-find-2x":"passed"}')
        self.assertEqual(self.issue['state'], 'closed')
        self.exercise(GITHUB_RUN_NUMBER='12')
        self.assertEqual(self.issue['state'], 'closed')
        self.exercise(GITHUB_RUN_NUMBER='14')
        self.assertEqual(self.issue['state'], 'open')

    def test_newer_smoke_result_does_not_suppress_older_extended_failure(self):
        self.exercise(GITHUB_RUN_NUMBER='11', GITHUB_RUN_ID='110', PLAN='smoke', DESKTOP='success',
                      PORTABLE='failure', OUTCOMES='{"startup":"passed"}')
        self.exercise(OUTCOMES='{"startup":"failed","chrome-find-2x":"reproduced"}')
        observed, pending = follow['read_state'](self.issue)
        self.assertEqual(set(pending), {'portable', 'chrome-find-2x'})
        self.assertEqual(observed['startup'], 11)
        self.assertEqual(observed['chrome-find-2x'], 10)

    def test_pass_after_closure_prevents_late_failure_from_reopening_issue(self):
        self.exercise()
        for number in ('13', '15'):
            self.exercise(GITHUB_RUN_NUMBER=number, DESKTOP='success', BASELINE='success',
                          OUTCOMES='{"chrome-find-2x":"passed"}')
        self.exercise(GITHUB_RUN_NUMBER='14')
        self.assertEqual(self.issue['state'], 'closed')
        self.assertEqual(follow['read_state'](self.issue)[0]['chrome-find-2x'], 15)
        self.assertEqual([method for _, method, _ in self.calls], ['GET'])

    def test_no_write_on_first_success_or_from_untrusted_contexts(self):
        self.exercise(DESKTOP='success', BASELINE='success', OUTCOMES='{"chrome-find-2x":"passed"}')
        self.assertIsNone(self.issue)
        for change in (dict(GITHUB_RUN_ATTEMPT='2'), dict(GITHUB_EVENT_NAME='pull_request'),
                       dict(GITHUB_REF='refs/heads/fix'), dict(GITHUB_REPOSITORY='fork/luma')):
            self.exercise(**change)
            self.assertEqual(self.calls, [])

    def test_unavailable_reports_cannot_recover_an_existing_failure(self):
        self.exercise()
        self.exercise(GITHUB_RUN_NUMBER='11', OUTCOMES='')
        self.assertIn('desktop-full', self.issue['body'])
        self.assertIn('chrome-find-2x', self.issue['body'])
        self.exercise(GITHUB_RUN_NUMBER='12', PLAN='smoke', DESKTOP='success', BASELINE='success',
                      OUTCOMES='{"startup":"passed"}')
        self.assertEqual(self.issue['state'], 'open')
        self.assertIn('desktop-full', self.issue['body'])

    def test_failed_preparation_and_portable_failures_are_accounted_for(self):
        self.exercise(SOURCE='failure', PLAN='', OUTCOMES='')
        self.assertIn('`source`', self.issue['body'])
        self.exercise(GITHUB_RUN_NUMBER='11', DESKTOP='success', OUTCOMES='{"startup":"passed"}',
                      PORTABLE='failure')
        self.assertIn('`portable`', self.issue['body'])

    def test_green_desktop_without_installer_cannot_clear_a_devbox_failure(self):
        ok = dict(DESKTOP='success', OUTCOMES='{"startup":"passed"}')
        self.exercise(**ok, DEVBOX_REQUESTED='true', DEVBOX='failure')
        self.assertEqual(follow['read_state'](self.issue)[1], {'devbox': [100, 100, 'failed']})
        self.exercise(**ok, GITHUB_RUN_NUMBER='11', BASELINE='success', DEVBOX_REQUESTED='', DEVBOX='skipped')
        self.assertEqual(self.issue['state'], 'open')
        self.exercise(**ok, GITHUB_RUN_NUMBER='12', DEVBOX_REQUESTED='true', DEVBOX='skipped')
        self.assertEqual(follow['read_state'](self.issue)[1]['devbox'][2], 'incomplete')
        self.exercise(**ok, GITHUB_RUN_NUMBER='13', BASELINE='success', DEVBOX_REQUESTED='true', DEVBOX='success')
        self.assertEqual(self.issue['state'], 'closed')

    def test_new_trackers_use_english_titles_and_existing_trackers_keep_their_history(self):
        cases = [
            ('desktop', 'startup', '[CI] Desktop test failures', '[CI] Desktop checks · 待跟进的失败'),
            ('applications', 'window-vim', '[CI] Linux app compatibility failures',
             '[CI] Linux 应用兼容性 · 待跟进的失败'),
        ]
        update = follow['update']
        for domain, case, title, old_title in cases:
            with self.subTest(domain=domain), patch.dict(update.__globals__, api=self.api):
                self.issue = None
                update(domain, {case: 'failed'}, 10, 100, SHA)
                self.assertEqual(self.issue['title'], title)
                self.assertEqual(self.issue['labels'], [{'name': 'ci'}])
                self.issue['title'] = old_title
                update(domain, {case: 'reproduced'}, 11, 110, SHA)
                self.assertEqual(follow['read_state'](self.issue)[1][case], [100, 110, 'reproduced'])
                self.assertEqual(self.issue['labels'], [{'name': 'ci'}])
                update(domain, {case: 'passed'}, 12, 120, SHA)
                self.assertEqual(self.issue['state'], 'closed')
                self.issue['labels'] = [{'name': 'bug'}]
                update(domain, {case: 'failed'}, 13, 130, SHA)
                self.assertEqual(self.issue['state'], 'open')
                self.assertEqual(self.issue['title'], old_title)
                self.assertEqual(self.issue['labels'], [{'name': 'bug'}, {'name': 'ci'}])
        self.assertEqual(len(self.repo_labels), 1)

    def test_label_failure_keeps_report_and_retries_on_next_update(self):
        def fail_label(route, method='GET', data=None):
            if route == 'issues/42/labels':
                raise RuntimeError('label unavailable')
            return self.api(route, method, data)

        with patch.dict(follow['main'].__globals__, api=fail_label), self.assertRaises(RuntimeError):
            follow['main'](self.env)
        self.assertIn('chrome-find-2x', self.issue['body'])
        self.exercise(GITHUB_RUN_NUMBER='11', PLAN='smoke', DESKTOP='success', BASELINE='success',
                      OUTCOMES='{"startup":"passed"}')
        self.assertEqual(self.issue['labels'], [{'name': 'ci'}])
        self.assertIn('chrome-find-2x', self.issue['body'])

    def test_workflows_can_create_the_ci_label_concurrently(self):
        def race(route, method='GET', data=None):
            if route == 'labels':
                self.repo_labels.append({'name': 'ci'})
                raise RuntimeError('label already exists')
            if route == 'labels/ci':
                return self.repo_labels[0]
            return self.api(route, method, data)

        with patch.dict(follow['main'].__globals__, api=race):
            follow['main'](self.env)
        self.assertEqual(self.issue['labels'], [{'name': 'ci'}])

    def test_all_application_failures_fit_one_issue_and_require_matching_recovery(self):
        def matrix(plan, status):
            return json.dumps({f'shard{index}': json.dumps({case.name: status for case in
                               ci_applications.cases(plan, index)}) for index in range(4 if plan == 'full' else 1)})

        self.exercise(DOMAIN='applications', APPLICATIONS='failure', OUTCOMES=matrix('full', 'intermittent'))
        self.assertEqual(self.issue['title'], follow['TITLES']['applications'])
        self.assertLess(len(self.issue['body'].encode()), 65536)
        self.assertEqual(len(follow['read_state'](self.issue)[1]), 144)
        self.assertTrue(any(path.startswith('actions/workflows/linux-applications.yml/') for path, _, _ in self.calls))
        self.exercise(DOMAIN='applications', APPLICATIONS='success', PLAN='quick', GITHUB_RUN_NUMBER='11',
                      GITHUB_RUN_ID='110', OUTCOMES=matrix('quick', 'passed'))
        pending = follow['read_state'](self.issue)[1]
        self.assertEqual(len(pending), 144 - len(ci_applications.QUICK))
        self.assertNotIn('window-google-chrome', pending)
        self.assertIn('window-gnome-system-monitor', pending)
        self.exercise(DOMAIN='applications', APPLICATIONS='success', GITHUB_RUN_NUMBER='12',
                      GITHUB_RUN_ID='120', OUTCOMES=matrix('full', 'passed'))
        self.assertEqual(self.issue['state'], 'closed')
        self.assertEqual(follow['read_state'](self.issue)[1], {})

    def test_private_fields_and_diagnostic_text_cannot_be_published(self):
        for case in ({'unknown|@mention': 'failed'}, {'startup': 'private data'}, {'plugin\nvalue': 'timeout'}):
            with self.assertRaises(ValueError):
                self.exercise(OUTCOMES=json.dumps(case))
            self.assertIsNone(self.issue)

    def test_workflow_isolates_token_and_does_not_gate_on_issue_api(self):
        workflow = (ROOT / '.github/workflows/ci.yml').read_text()
        setup, rest = workflow.split('\n  desktop-follow-up:\n')
        job, gate = rest.split('\n  baseline:\n')
        self.assertNotIn('issues: write', setup + gate)
        self.assertNotIn('GH_TOKEN:', setup + gate)
        self.assertIn('issues: write', job)
        self.assertIn("github.ref == 'refs/heads/main'", job)
        self.assertIn("github.run_attempt == 1", job)
        self.assertNotIn("pull_request", job)
        self.assertNotIn('download-artifact', job)
        self.assertNotIn('desktop-follow-up', gate)
        self.assertIn('needs: [source, portable, desktop, devbox, baseline]', job)
        self.assertIn('DEVBOX_REQUESTED: ${{ needs.source.outputs.devbox }}', job)
        self.assertIn('DEVBOX: ${{ needs.devbox.result }}', job)
        self.assertIn("steps.firefox.outcome == 'success'", setup)
        self.assertIn("github.event_name != 'pull_request'", setup)
