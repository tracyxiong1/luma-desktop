"""Offline tests for measurement provenance, aggregation and the unified command."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from harness import cli
from harness.evaluate import evaluate, status
from harness.metrics import TASKS, summarize
from harness.report import compare, read_baseline


def keyboard(values=range(1, 21)):
    values = list(values)
    samples = [dict(sequence=i, trusted=True, latency_ms=v) for i, v in enumerate(values)]
    case = dict(samples=samples, scale=2, name='local', summary=dict(count=len(values),
                p95_ms=sorted(values)[(95 * len(values) - 1) // 100]))
    return dict(passed=True, input_kind='keyboard', samples_per_case=len(values), cases=[case],
                browser_family='chromium', backend='headless', viewer_mode='hd', background_load=False,
                links=['local'], scales=[2], browser='123', compositor_build=dict(sha256='aaa'))


def workflow(name):
    return dict(workflow=name, inputs=[dict(passed=True) for _ in range(7)] if name == 'reliability' else [],
                tasks=[dict(name=t, passed=True) for t in TASKS[name]], crash_free=True, passed=True,
                events=dict(session_start=0, first_interaction_confirmed=2500, handoff_approved=3000, delegated=3250),
                reclaim_ms=14, core='abc', browser_version='123')


def recovery():
    return dict(passed=True, fault_resolution='hd', bits_per_second=4000000, rtt_ms=90, detection_s=2.5,
                recovery_s=3.75, after_detection_s=1.25, reconnect_attempts=[dict(confirmed=True, interactive_ms=3900)])


class Benchmarks(unittest.TestCase):
    def test_runtime_fingerprint_includes_session_services_separately_from_probes(self):
        with tempfile.TemporaryDirectory() as root, patch.object(cli, 'ROOT', Path(root)):
            scripts = Path(root) / 'scripts'
            scripts.mkdir()
            before = cli.inputs('keyboard')
            for service in ('application_content', 'appmenu_registrar', 'appmenu_supervision',
                            'gtk_menu_worker', 'dbus_menu_worker',
                            'notification_service', 'portal_runtime', 'portal_documents', 'desktop_package',
                            'session_entry'):
                with self.subTest(service=service):
                    (scripts / (service + '.py')).write_text('changed')
                    after = cli.inputs('keyboard')
                    self.assertNotEqual(before['runtime_sha256'], after['runtime_sha256'])
                    self.assertEqual(before['fixtures_sha256'], after['fixtures_sha256'])
                    before = after

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def read(self, data, code=None, kind=None):
        path = self.root/'result.json'
        path.write_text(json.dumps(data))
        return evaluate(path, code, kind)

    def rows(self, *reports):
        return {row['key']: row for row in summarize(reports)}

    def test_a_single_saved_endpoint_is_never_a_completed_pair(self):
        for data, why in [({'wayvnc': {}}, 'Luma result missing'),
                          ({'luma': {}}, 'exactly one peer'),
                          ({'luma': {}, 'wayvnc': {}, 'tiger': {}}, 'exactly one peer')]:
            for exit_code, verdict in [(None, 2), (0, 2), (1, 1)]:
                with self.subTest(data=data, code=exit_code):
                    report = self.read(data, exit_code, 'pair')
                    self.assertEqual(status(report), verdict)
                    self.assertIn(why, report['missing'][0])
                    self.assertFalse(report['metrics'])

    def test_latency_and_workflow_helpers_are_part_of_their_fixture(self):
        with patch.object(cli, 'ROOT', self.root):
            for probe, relative in [('keyboard', 'tests/clients/qt_bootstrap.py'),
                                    ('pointer', 'scripts/verify-remote-input-integration.py'),
                                    ('pair', 'scripts/peer_trace.py'),
                                    ('x11vnc', 'scripts/display_lease.py'),
                                    ('reliability', 'scripts/verify-notes-recovery.py')]:
                helper = self.root / relative
                helper.parent.mkdir(parents=True, exist_ok=True)
                before = cli.inputs(probe)
                helper.write_text('updated verifier')
                after = cli.inputs(probe)
                self.assertNotEqual(before['fixtures_sha256'], after['fixtures_sha256'])
                self.assertEqual(before['runtime_sha256'], after['runtime_sha256'])

    def test_positional_percentiles_pool_raw_samples(self):
        a = self.read(keyboard())
        b = self.read(keyboard(range(101, 141)))
        row = self.rows(a, b)['keyboard']
        self.assertEqual((row['n'], row['p50'], row['p95'], row['p99'], row['maximum']), (60, 110, 137, 140, 140))
        self.assertEqual(self.rows(a, self.read(keyboard(), 1))['keyboard']['n'], 20)

    def test_latency_must_be_complete_trusted_and_match_summary(self):
        for change in (dict(sequence=1), dict(trusted=False), dict(latency_ms=-1), dict(latency_ms=True),
                       dict(latency_ms=float('nan')), dict(latency_ms=5000)):
            data = keyboard()
            data['cases'][0]['samples'][0].update(change)
            result = self.read(data)
            self.assertEqual(status(result), 2)
            self.assertFalse(result['metrics'])
        self.assertEqual(status(self.read(keyboard(), 0, 'agent')), 2)

    def test_latency_profile_requires_the_relay_and_observed_roundtrip(self):
        for change in ({}, dict(propagation_rtt_ms=0), dict(bits_per_second_each_direction=None),
                       dict(relay_bytes_during_samples=dict(up=0, down=1)), dict(observed_ms=9),
                       dict(sequence=900), dict(observed_ms=28, latency_ms=18),
                       dict(start_ms=90, observed_ms=130)):
            data = keyboard([40] * 100)
            case = data['cases'][0]
            data['links'] = ['rtt20-50mbps']
            case.update(name=data['links'][0], propagation_rtt_ms=20, bits_per_second_each_direction=50_000_000,
                        relay_bytes_during_samples=dict(up=1, down=1))
            for i, sample in enumerate(case['samples']):
                sample.update(start_ms=100 * i + 10, observed_ms=100 * i + 50)
            target = case if change.keys() & case.keys() else case['samples'][0]
            target.update(change)
            self.assertEqual(status(self.read(data)), 2 if change else 0, change)

    def test_measurements_with_mismatched_timestamps_are_rejected(self):
        data = workflow('agent')
        data['events']['delegated'] = 120
        result = self.read(data)
        self.assertEqual(status(result), 2)
        self.assertFalse(result['metrics'])

    def test_reconnect_denominator_not_successes_only(self):
        data = recovery()
        ok = self.read(data)
        data.update(passed=False, reconnect_attempts=[dict(confirmed=False)])
        failed = self.read(data, 1)
        self.assertEqual(status(failed), 1)
        rows = self.rows(ok, failed)
        self.assertEqual(rows['reconnect_rate']['value'], 50)
        self.assertEqual(rows['recovery_s']['value'], 3750)
        self.assertEqual(rows['reconnect_input']['value'], 3900)

    def test_scheduled_grid_and_recovery_require_the_requested_timing_protocol(self):
        data = dict(passed=True, vary_link=True, settle_grid=True, sockets=1, rtt_ms=90, hd_grid=[])
        for bps in (30000000, 1500000, 4000000):
            animation = dict(first_ms=120, changes=81, active_ms=4200, active_gaps_ms=[50] * 80,
                             median_ms=50, p95_ms=50, max_gap_ms=50)
            data['hd_grid'].append(dict(bps=bps, initial_queue_bytes=0, animation=animation,
                                        rgb=dict(first_ms=14)))
        self.assertEqual(status(self.read(data, 0, 'grid')), 0)
        legacy = dict(data, settle_grid=False)
        self.assertEqual(status(self.read(legacy)), 0)
        for raw in (legacy, dict(data, rtt_ms=5)):
            result = self.read(raw, 0, 'grid')
            self.assertEqual(status(result), 2)
            self.assertFalse(result['metrics'])
        data['hd_grid'][0]['animation']['changes'] = 2
        self.assertEqual(status(self.read(data, 0, 'grid')), 2)
        self.assertEqual(status(self.read(recovery())), 0)
        self.assertEqual(status(self.read(recovery(), 0, 'recovery')), 2)
        aligned = dict(recovery(), idle_recovery=True,
                       fault_phase=dict(probe_age_ms=100, echo_age_ms=40, pixel_age_ms=120, frame_age_ms=20))
        self.assertEqual(status(self.read(aligned, 0, 'recovery')), 0)

    def test_idle_cut_requires_two_recent_replies(self):
        times = dict(probe_age_ms=250, echo_age_ms=160, pixel_age_ms=110, frame_age_ms=5)
        data = dict(recovery(), idle_recovery=True, fault_phase=times)
        self.assertEqual(status(self.read(data)), 0)
        for phase in (None, {}, dict(times, probe_age_ms=250.1), dict(times, pixel_age_ms=320),
                      dict(times, echo_age_ms=251), dict(times, frame_age_ms=120),
                      dict(times, frame_age_ms=-1), dict(times, frame_age_ms=False)):
            with self.subTest(phase=phase):
                report = self.read(dict(data, fault_phase=phase))
                self.assertEqual(status(report), 2)
                self.assertFalse(report['metrics'])

    def test_recovery_missing_input_is_not_a_confirmed_reconnect(self):
        data = recovery()
        del data['reconnect_attempts']
        report = self.read(data)
        self.assertEqual(status(report), 2)
        self.assertNotIn('reconnect_rate', self.rows(report))

    def test_refinement_requires_exact_reference_and_real_changes(self):
        sample = dict(lossless_ms=200, baseline_ms=5, settled_ms=820, changes=[300, 820], different_pixels=0)
        data = dict(passed=True, network=dict(mbps=2, rtt_ms=90), grid_refinement=sample,
                    settings_refinement=dict(sample, coverage_difference=0))
        self.assertEqual(self.rows(self.read(data))['sharpness']['value'], 820)
        data['settings_refinement']['coverage_difference'] = 1
        report = self.read(data)
        self.assertEqual(status(report), 1)
        self.assertFalse(any(m['scope'].startswith('settings') for m in report['metrics']))
        sample['settled_ms'] = None
        self.assertTrue(self.read(data)['missing'])

    def test_resource_separation_and_units(self):
        phase = dict(measurement=dict(seconds=10, idle_rendered_frames=2, remote=dict(sent_down=650),
                                     components=dict(compositor=dict(cpu_percent_of_one_core=4, pss_final_kib=512)),
                                     desktop_totals=dict(cpu_percent_of_one_core=12.5, pss_final_kib=2048)))
        data = dict(passed=True, host_backend='headless', connected_browser=True, **phase)
        rows = self.rows(self.read(data))
        self.assertEqual([rows[k]['value'] for k in ('cpu', 'pss', 'redraw', 'downlink')], [12.5, 2, .2, 65])
        self.assertEqual(rows['component_cpu']['value'], 4)
        self.assertEqual(rows['component_pss']['value'], .5)
        data['connection_phases'] = {'connected': phase}
        self.assertEqual(status(self.read(data)), 2)

    def test_correctness_uses_issued_attempts(self):
        data = workflow('reliability')
        ok = self.read(data)
        data.update(passed=False, inputs=[dict(passed=False)], tasks=data['tasks'][:2])
        data['tasks'][-1]['passed'] = False
        failed = self.read(data)
        rows = self.rows(ok, failed)
        self.assertEqual(rows['input_accuracy']['value'], 87.5)
        self.assertEqual(rows['workflow']['value'], 50)
        self.assertEqual(rows['crash_free']['value'], 100)
        del data['crash_free']
        self.assertNotIn('crash_free', self.rows(self.read(data)))

    def test_delegation_requires_task_outcomes_and_reclaim(self):
        data = workflow('agent')
        rows = self.rows(self.read(data))
        self.assertEqual(rows['handoff']['value'], 250)
        self.assertEqual(rows['reclaim']['value'], 14)
        self.assertEqual(rows['agent_tasks']['total'], 2)
        data['tasks'].pop()
        self.assertEqual(status(self.read(data)), 2)

    def test_complete_suite_dry_run_has_no_side_effects(self):
        output = StringIO()
        with patch.object(cli, 'ROOT', self.root), redirect_stdout(output):
            self.assertEqual(cli.main(['bench', 'all', '--repeat', '2', '--dry-run']), 0)
        self.assertEqual(len(output.getvalue().splitlines()), 2 * len(cli.SUITES['all']))
        self.assertFalse((self.root/'.local').exists())
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            cli.main(['bench', 'latency', '--repeat', '0'])

    def test_suite_keeps_failures_and_partial_state(self):
        calls = []

        def launch(name, directory, *, lock):
            if calls:
                prior = json.loads((directory.parent/'report.json').read_text())
                self.assertFalse(prior['complete'])
                with self.assertRaises(ValueError):
                    read_baseline(directory.parent)
            calls.append(name)
            report = self.read(keyboard(), 1 if name == 'keyboard' else 0)
            report.update(probe=name, command=['probe', name], checkout_before={}, checkout_after={})
            return report

        with patch.object(cli, 'ROOT', self.root), patch.object(cli, 'run_identity', return_value={}), \
                patch.object(cli, 'launch', launch), \
                redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            self.assertEqual(cli.main(['bench', 'latency']), 1)
        self.assertEqual(calls, ['keyboard', 'pointer'])
        out, = (self.root/'.local/harness').glob('bench-*/report.json')
        document = read_baseline(out)
        self.assertTrue(document['complete'])
        self.assertEqual(len(document['reports']), 2)

    def test_compare_requires_identical_configuration_and_evidence(self):
        def document(offset):
            report = self.read(keyboard(range(1 + offset, 21 + offset)))
            report.update(verifier_sha256='abc', command=['probe'])
            return dict(environment={'cpu': 'test'}, reports=[report], summary=summarize([report]))
        baseline, current = document(0), document(4)
        compare(current, baseline)
        self.assertEqual(current['summary'][0]['delta'], 4)
        for change in [dict(browser='new'), dict(command=['different']), dict(missing=['dirty']),
                       dict(execution='failed'), dict(verifier_sha256='changed')]:
            current = document(4)
            current['reports'][0].update(change)
            compare(current, baseline)
            self.assertNotIn('delta', current['summary'][0])
