from copy import deepcopy
import hashlib
import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    REPORT = runpy.run_path(str(SCRIPTS/'report-software-matrix.py'))


class MatrixReport(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.local = self.root/'.local'
        self.sessions = self.local/'verification'
        self.sessions.mkdir(parents=True)
        self.bundle = dict(name='build', commit='a'*40, profile='release', payload=dict(sha256='b'*64))
        self.first = dict(scope='M1 software matrix', bundle=self.bundle, passed=True, sealed_after_run=True,
                          complete_matrix=True, interaction_regressions=True, xwayland_drag_regressions=True,
                          cases=[dict(case='one', log='one.log', verifier_sha256='c'*64, exit_code=0)])

    def test_hosts_follow_sessions_and_bundle_identity(self):
        run = self.sessions/'mixed-output'
        for host in ('headless', 'x11'):
            path = run/host
            path.mkdir(parents=True)
            (path/'session.json').write_text(json.dumps(dict(host_backend=host)))
        log = self.root/'case.log'
        log.write_text(f'{run}\n{run}/result.json\n')
        self.assertEqual(REPORT['observed_hosts'](log, self.local, self.bundle), ['headless', 'x11'])
        launcher = {key: self.bundle[key] for key in ('name', 'commit', 'payload')}
        log.write_text(json.dumps(dict(bundle=launcher, host_backend='x11')))
        self.assertEqual(REPORT['observed_hosts'](log, self.local, self.bundle), ['x11'])
        self.assertFalse(REPORT['observed_hosts'](log, self.local, dict(self.bundle, commit='d'*40)))
        (self.sessions/'foreign').symlink_to(self.root)
        (self.root/'session.json').write_text(json.dumps(dict(host_backend='headless')))
        log.write_text(str(self.sessions/'foreign'))
        self.assertFalse(REPORT['observed_hosts'](log, self.local, self.bundle))

    def test_partial_mixed_unsealed_and_duplicate_cases_fail(self):
        for change in (dict(complete_matrix=False), dict(interaction_regressions=False),
                       dict(xwayland_drag_regressions=False), dict(sealed_after_run=False),
                       dict(bundle=dict(self.bundle, name='another')), dict(cases=self.first['cases']*2)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                REPORT['checked_cases'](dict(self.first, **change), 'm1', self.bundle, full=True)

    def test_selected_pass_is_reported_separately(self):
        for stage in REPORT['MILESTONES']:
            report = deepcopy(self.first)
            report.update(scope=stage.upper()+' software matrix', overview_regressions=True,
                          complete_software_matrix=True)
            if stage == 'm1':
                report['cases'][0]['exit_code'] = 1
                report['passed'] = False
            (self.root/stage).mkdir()
            (self.root/stage/'result.json').write_text(json.dumps(report))
            (self.root/stage/'one.log').write_text('')
        again = self.root/'m1-recheck'
        again.mkdir()
        (again/'result.json').write_text(json.dumps(dict(self.first, complete_matrix=False)))
        report = REPORT['summarize']
        with patch.dict(report.__globals__, replay_clicks=lambda *_: dict(devbox_budget_met=True)):
            result = report(self.root, self.local, [again])
        self.assertFalse(result['passed'])
        self.assertEqual(result['functional_failures'], 1)
        self.assertEqual(result['stages']['m1']['failed'], ['one'])
        self.assertEqual(result['stages']['m1']['without_passing_recheck'], [])

    def test_click_replay_checks_raw_report_and_coverage(self):
        records = []
        for browser in ('chromium', 'firefox'):
            for loss in (0, 1):
                case = f'{browser}-latency-loss-{loss}'
                (self.root/case).mkdir()
                (self.root/case/'result.json').write_bytes(b'{}')
                records.append(dict(case=case, valid=True, browser=browser, tcp_loss_percent=loss, exit_code=0,
                                    latency_mode='hd', devbox_budget_met=True,
                                    report_sha256=hashlib.sha256(b'{}').hexdigest(),
                                    observations=[dict(link='rtt20-50mbps', p95_ms=70)]))
        report = dict(bundle=self.bundle, devbox_budget_ms=120, devbox_budget_met=True,
                      latency_mode='hd', latency=records)
        replay = REPORT['replay_clicks']
        with patch.dict(REPORT['M4'], latency_result=lambda *_: (True, records[0]['observations'])):
            self.assertTrue(replay(self.root, report)['devbox_budget_met'])
            with self.assertRaises(ValueError):
                replay(self.root, dict(report, latency=records[:2]*2))
            with self.assertRaises(ValueError):
                replay(self.root, dict(report, devbox_budget_met=False))
            (self.root/records[0]['case']/'result.json').write_bytes(b'{"edited":true}')
            with self.assertRaises(ValueError):
                replay(self.root, report)
