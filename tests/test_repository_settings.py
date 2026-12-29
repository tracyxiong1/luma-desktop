"""Exercise the maintainer-only setup without a network, token or repository writes."""
import contextlib
import io
from pathlib import Path
import runpy
import unittest

SETTINGS = runpy.run_path(str(Path(__file__).resolve().parents[1] / '.github/ci/repository-settings.py'))


class RepositorySettingsTest(unittest.TestCase):
    def setUp(self):
        self.repo = dict(full_name=SETTINGS['REPO'], permissions=dict(admin=True), private=False,
                         owner=dict(id=7598833), default_branch='main', allow_auto_merge=False)
        self.checks = [dict(app=dict(id=15368), conclusion='success')]
        self.rules = {42: dict(name='Unrelated rule')}
        self.policy = dict(approval_policy='first_time_contributors')
        self.writes = []

    def api(self, route, method='GET', data=None):
        if method != 'GET':
            self.writes.append((route, method))
            if route == '/rulesets' and method == 'POST':
                self.rules[len(self.rules)] = data
            elif route == SETTINGS['FORK'] and method == 'PUT':
                self.policy.update(data)
            elif route == '' and method == 'PATCH':
                self.assertEqual(data, dict(allow_auto_merge=True))
                self.repo.update(data)
            else:
                self.fail(f'unexpected write to {route}')
        elif route == '':
            return self.repo
        elif route == SETTINGS['FORK']:
            return self.policy
        elif route.startswith('/commits/main/check-runs?check_name=baseline'):
            return dict(check_runs=self.checks)
        elif route.startswith('/rulesets?'):
            return [dict(id=key, name=value['name']) for key, value in self.rules.items()]
        elif route.startswith('/rulesets/'):
            return self.rules[int(route.split('/')[-1])]
        else:
            self.fail(f'unexpected read from {route}')

    def configure(self, apply=True):
        with contextlib.redirect_stdout(io.StringIO()):
            SETTINGS['configure'](self.api, apply)

    def test_read_only_first_and_idempotent_setup(self):
        with self.assertRaisesRegex(SystemExit, 'Read-only'):
            self.configure(apply=False)
        self.assertEqual(self.writes, [])
        self.configure()
        self.assertEqual(len(self.writes), 4)
        self.assertEqual(self.policy['approval_policy'], 'all_external_contributors')
        self.assertTrue(self.repo['allow_auto_merge'])
        self.assertEqual(self.rules[42], dict(name='Unrelated rule'))
        self.rules[1]['rules'].reverse()
        self.rules[2]['rules'][0]['parameters']['allowed_merge_methods'] = ['merge', 'squash']
        self.configure()
        self.configure(apply=False)
        self.assertEqual(len(self.writes), 4)

    def test_owner_can_only_bypass_the_separate_review_rule(self):
        self.configure()
        baseline, review = self.rules[1], self.rules[2]
        for rule in [baseline, review]:
            self.assertEqual(rule['conditions'], dict(ref_name=dict(include=['refs/heads/main'], exclude=[])))
            self.assertEqual(rule['enforcement'], 'active')
        self.assertEqual(baseline['bypass_actors'], [])
        rules = {row['type']: row.get('parameters') for row in baseline['rules']}
        self.assertEqual(set(rules), {'pull_request', 'deletion', 'non_fast_forward', 'required_status_checks'})
        self.assertTrue(rules['pull_request']['required_review_thread_resolution'])
        checks = rules['required_status_checks']
        self.assertTrue(checks['strict_required_status_checks_policy'])
        self.assertEqual(checks['required_status_checks'], [dict(context='baseline', integration_id=15368)])
        self.assertEqual(review['bypass_actors'], [dict(actor_type='User', actor_id=self.repo['owner']['id'],
                                                       bypass_mode='pull_request')])
        rule, = review['rules']
        self.assertEqual(rule['type'], 'pull_request')
        self.assertEqual(rule['parameters']['required_approving_review_count'], 1)
        self.assertTrue(rule['parameters']['dismiss_stale_reviews_on_push'])
        self.assertTrue(rule['parameters']['require_code_owner_review'])

    def test_missing_untrusted_or_failing_baseline_prevents_any_writes(self):
        for checks in ([], self.checks * 2, [dict(app=dict(id=123), conclusion='success')],
                       [dict(app=dict(id=15368), conclusion='skipped')]):
            self.checks = checks
            with self.assertRaisesRegex(SystemExit, 'successful'):
                self.configure()
        self.repo['permissions']['admin'] = False
        with self.assertRaisesRegex(SystemExit, 'admin access'):
            self.configure()
        self.assertEqual(self.writes, [])

    def test_conflict_never_replaces_an_existing_rule(self):
        self.configure()
        self.writes.clear()
        self.rules[1]['bypass_actors'] = self.rules[2]['bypass_actors']
        self.repo['allow_auto_merge'] = False
        with self.assertRaisesRegex(SystemExit, 'conflicting'):
            self.configure()
        self.assertEqual(self.writes, [])
