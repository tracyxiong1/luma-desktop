"""The same local evidence must drive both the human report and the CI exit code."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import csv
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from harness import cli
from harness.criteria import CI_GRID, CI_INPUT, DIRTY, compare, gate, hosted_budget_errors, leaderboard
from harness.evaluate import timing_issue
from harness.metrics import PHASES, observe, ratio, summarize
from harness.report import decisions, environment, publish, read_baseline, resource_progress
from harness.sensitivity import paired_sensitivity


def probe(name, scenario=None):
    checkout = dict(head='head', dirty=False)
    return dict(source='private', sha256=name, core='core', browser='123', verifier_sha256='script',
                fixtures_sha256='helpers', runtime_sha256='runtime', checkout_before=checkout, checkout_after=checkout,
                issues=[], missing=[], samples=[], metrics=[], execution='passed', exit_code=0,
                command=['python', name], probe=name, scenario=scenario or name)


def document(reports, selection='ci'):
    return dict(schema=2, started_utc='2026', complete=True, planned=len(reports), selection=selection,
                environment=dict(cpu='chip', logical_cpus=4, kernel='os'), reports=reports, summary=summarize(reports))


def ci(elapsed=50):
    keyboard, pointer = (probe(kind, 'latency') for kind in ('keyboard', 'pointer'))
    observe(keyboard, 'keyboard', CI_INPUT, [elapsed] * 100)
    observe(pointer, 'pointer', CI_INPUT, [55] * 100)
    grid = probe('grid')
    for scope in CI_GRID:
        observe(grid, 'first_change', scope, [120])
        observe(grid, 'motion', scope, [55] * 80)
        ratio(grid, 'stalls', scope, 0, 4 / 60, '/min')
    notes = probe('reliability')
    for key in ('workflow', 'crash_free'):
        ratio(notes, key, 'reliability', 1, 1)
    ratio(notes, 'input_accuracy', 'Notes', 7, 7)
    observe(notes, 'startup', 'reliability', [5000])
    return document([keyboard, pointer, grid, notes])


def extended():
    reports = ci()['reports']
    sharp = probe('sharpness')
    for pane in ('grid', 'settings'):
        observe(sharp, 'sharpness', f'{pane} · 2 Mbps · 90 ms', [1300])
    idle = probe('resources')
    idle['resource_seconds'] = dict.fromkeys(PHASES, 14.95)
    for phase in PHASES:
        for key, value, unit in [('cpu', 4, '% core'), ('pss', 600, 'MiB'), ('redraw', 0, 'fps'), ('downlink', 80, 'B/s')]:
            observe(idle, key, 'headless · ' + phase, [value], unit)
    for phase in ('connected', 'reconnected'):
        observe(idle, 'connect', phase, [900])
    recovery = probe('recovery')
    ratio(recovery, 'reconnect_rate', 'hd · 4 Mbps · 90 ms', 1, 1)
    observe(recovery, 'reconnect_input', 'hd · 4 Mbps · 90 ms', [5000])
    reports.extend([sharp, idle, recovery])
    for name in ('apps', 'agent'):
        app = probe(name)
        for key in ('workflow', 'crash_free'):
            ratio(app, key, name, 1, 1)
        observe(app, 'startup', name, [8000])
        if name == 'agent':
            ratio(app, 'agent_tasks', 'Notes · CLI', 2, 2)
            observe(app, 'handoff', 'CLI', [1800])
            observe(app, 'reclaim', 'Core', [20])
        reports.append(app)
    return document(reports, 'ci-full')


def peers(names=('TigerVNC', 'x11vnc')):
    reports = []
    for i in range(4):
        for name in names:
            r = probe({'TigerVNC': 'pair', 'x11vnc': 'x11vnc', 'KasmVNC': 'kasm', 'WayVNC': 'wayvnc'}[name], 'pair')
            r.update(peer=name, packages={name: '1'}, guest_browser='123', luma_order=i % 2 + 1,
                     sha256=f'{name}-{i}',
                     scroll_pane=[848, 436, 833, 436, 101000], motion_detection='thumbnail-rows',
                     wheel_unit='line', wheel_delta=3,
                     network=dict(mbps=4, rtt_ms=90))
            if 'KasmVNC' in names or 'WayVNC' in names:
                r.update(wheel_unit='pixel', wheel_delta=50)
            if name == 'WayVNC':
                r.update(peer_desktop='Sway', sway_scroll_factor='2/3', fixed_travel=True,
                         scroll_cycles=4, novnc_quality=6)
            for product in ('Luma', name):
                scope = name + ' · ' + product
                luma = product == 'Luma'
                duration = 19160 if name == 'WayVNC' else 4760
                gap, first = (50, 170) if luma else (400, 550)
                intervals = [gap] * ((duration - first) // gap)
                observe(r, 'motion', scope, intervals)
                observe(r, 'first_change', scope, [first])
                ratio(r, 'stalls', scope, 0 if luma else len(intervals), duration / 60000, '/min')
                observe(r, 'notch', scope, [215 if luma else 510] * 16)
                for kind in ('web_key', 'web_pointer'):
                    observe(r, kind, scope, [120 if luma else 145] * 24)
                observe(r, 'traffic', scope, [1500 if luma else 2300], 'KiB')
                observe(r, 'tail_traffic', scope, [0], 'KiB')
                observe(r, 'drain', scope, [260])
                if 'KasmVNC' in names or 'WayVNC' in names:
                    ratio(r, 'cold_wheel', scope, int(product != 'KasmVNC'), 1)
                    ratio(r, 'settled_exact', scope, int(luma), 1)
                ratio(r, 'exact', scope, int(luma), 1)
                ratio(r, 'travel', scope, 1, 1)
            reports.append(r)
    return document(reports, 'peers')


class Criteria(unittest.TestCase):
    def test_hosted_summary_identifies_failed_or_missing_rules_without_echoing_raw_data(self):
        def summary(elapsed):
            result = gate(ci(elapsed), ci=True)
            return dict(schema=1, code=result['code'], checks=result['checks'])

        self.assertEqual(hosted_budget_errors(summary(50)), [])
        bad = summary(90)
        self.assertIn('90.000 ms, limit 85 ms', ' '.join(hosted_budget_errors(bad)))
        bad['code'] = 0
        bad['checks'][0]['passed'] = True
        self.assertTrue(hosted_budget_errors(bad))
        for field, value in [('value', float('nan')), ('n', 1), ('probe', 'secret'), ('unit', 'secret')]:
            bad = summary(50)
            bad['checks'][0][field] = value
            result = ' '.join(hosted_budget_errors(bad))
            self.assertIn('keyboard', result)
            self.assertNotIn('secret', result)
        good = summary(50)
        self.assertTrue(hosted_budget_errors(dict(good, code=2)))
        self.assertTrue(hosted_budget_errors(dict(good, checks=good['checks'][::-1])))
        self.assertTrue(hosted_budget_errors(dict(good, checks=good['checks'] * 2)))

    def test_rejected_baseline_identifies_the_paced_trial_with_drift(self):
        trial = peers()['reports'][0]
        clock = dict(target_ms=40, intervals=119, min_ms=40, p95_ms=42, max_ms=90,
                     sample_after_release_ms=800, active_ms=5023.5)
        trial.update(scroll_clock='paced', fixed_travel=True, scroll_cycles=1,
                     wheel_timing={'Luma': clock, 'TigerVNC': {}})
        data = document([probe('keyboard', 'latency'), trial])
        with tempfile.TemporaryDirectory() as output:
            path = Path(output) / 'report.json'
            path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, 'probe 2 .*Luma invalid timer duration or over 5% drift'):
                read_baseline(path)

    def test_replay_keeps_signed_scroll_diagnostics_out_of_the_ranking(self):
        data = peers()
        before = leaderboard(data)
        travel = dict(wheel=[2400, -2400] * 3, positions=[2400, -2400, 2280, -2280, 2400, -2400])
        data['reports'][0]['page_travel'] = {'Luma': travel}
        with tempfile.TemporaryDirectory() as output:
            path = Path(output) / 'report.json'
            path.write_text(json.dumps(data))
            restored = read_baseline(path)
            self.assertEqual(restored['reports'][0]['page_travel']['Luma'], travel)
            self.assertEqual(leaderboard(restored), before)
            travel['pane_stability'] = dict(initial_changes=0, changes=0, extra_ms=0)
            path.write_text(json.dumps(data))
            self.assertEqual(leaderboard(read_baseline(path)), before)
            travel['pane_stability']['extra_ms'] = 1500
            path.write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                read_baseline(path)
            del travel['pane_stability']
            travel['positions'] = [2400, False]
            path.write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                read_baseline(path)

    def test_csv_separates_relative_regression_from_passing_absolute_budget(self):
        data = ci(59)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            publish(path, '2027', data['reports'][:1], planned=4, selection='ci')
            self.assertFalse(list(path.glob('*.csv')))
            self.assertNotIn('.csv', (path / 'index.html').read_text())
            result = publish(path, '2027', data['reports'], host=data['environment'],
                             baseline=ci(), selection='ci', strict=True)
            self.assertEqual(result['gate']['code'], 1)
            for name in ('metrics.csv', 'targets.csv'):
                self.assertIn(f'href="{name}"', (path / 'index.html').read_text())
                self.assertTrue((path / name).read_bytes().startswith(b'\xef\xbb\xbf'))
                self.assertNotIn('private', (path / name).read_text())
            with (path / 'metrics.csv').open(encoding='utf-8-sig', newline='') as stream:
                key, = [row for row in csv.DictReader(stream) if row['key'] == 'keyboard']
            self.assertEqual([key[k] for k in ('started_utc', 'baseline_utc', 'scope', 'n', 'p95',
                                              'baseline', 'delta', 'limit', 'regression', 'gate_code')],
                             ['2027', '2026', CI_INPUT, '100', '59', '50', '9', '55.0', 'True', '1'])
            with (path / 'targets.csv').open(encoding='utf-8-sig', newline='') as stream:
                targets = list(csv.DictReader(stream))
            self.assertEqual(len(targets), 15)
            check, = [row for row in targets if row['key'] == 'keyboard']
            self.assertEqual([check[k] for k in ('kind', 'value', 'limit', 'passed', 'code')],
                             ['ci', '59', '85', 'True', '1'])

    def test_accepted_ci_run_displaces_old_success_even_when_first_probe_is_interrupted(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            root = Path(directory)
            public = root / 'metrics.json'
            public.write_text(json.dumps(dict(schema=1, code=0, checks=[{'passed': True}])))
            with (patch.object(cli, 'ROOT', root), patch.object(cli, 'run_identity', return_value={}),
                  patch.object(cli, 'launch', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt)):
                cli.main(['bench', 'ci', '--summary', str(public)])
            self.assertEqual(json.loads(public.read_text()), dict(schema=1, code=2, checks=[]))

    def test_final_ci_summary_is_committed_before_completion(self):
        current = ci()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            public = root / 'public' / 'metrics.json'
            reports = current['reports']
            options = dict(planned=4, selection='ci', strict=True, summary_path=public)
            publish(root, '2026', reports[:3], current['environment'], **options)
            self.assertFalse(public.exists())
            replace = Path.replace

            def interrupt(path, target):
                if target == public:
                    raise KeyboardInterrupt
                return replace(path, target)

            with patch.object(Path, 'replace', interrupt), self.assertRaises(KeyboardInterrupt):
                publish(root, '2026', reports, current['environment'], **options)
            self.assertFalse(json.loads((root / 'report.json').read_text())['complete'])
            self.assertFalse(public.exists())
            publish(root, '2026', reports, current['environment'], **options)
            self.assertTrue(read_baseline(root)['complete'])
            self.assertEqual(json.loads(public.read_text())['code'], 0)

    def test_csv_preserves_text_and_numeric_values_from_local_reports(self):
        report = probe('local')
        scope = '  =1,2\r本地'
        observe(report, 'keyboard', scope, [43])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            data = publish(path, '2026', [report])
            self.assertFalse((path / 'targets.csv').exists())
            self.assertNotIn('targets.csv', (path / 'index.html').read_text())
            with (path / 'metrics.csv').open(encoding='utf-8-sig', newline='') as stream:
                key, = csv.DictReader(stream)
            self.assertEqual(key['scope'], "'" + scope)
            self.assertEqual(data['summary'][0]['scope'], scope)
            self.assertEqual((key['gate_code'], key['peer_code'], key['value']), ('', '', '43'))

    def test_ci_full_preview_distinguishes_failed_and_missing_budgets(self):
        reports = extended()['reports']
        reports[0]['metrics'][0]['values'] = [85.001] * 100
        reports[1]['metrics'].clear()
        next(m for m in reports[3]['metrics'] if m['key'] == 'input_accuracy')['count'] = 6
        original = deepcopy(reports)
        with redirect_stderr(io.StringIO()) as err:
            cli.describe_ci_preview(reports)
        lines = err.getvalue().splitlines()
        self.assertIn('12 within limits, 2 failed, 1 missing', lines[0])
        self.assertIn('failed · keyboard', lines[1])
        self.assertIn('85.001 ms · limit 85 ms', lines[1])
        self.assertIn('failed · input_accuracy', lines[2])
        self.assertIn('missing · pointer', lines[3])
        self.assertEqual(reports, original)

    def test_ci_full_preview_precedes_extensions_and_keeps_the_gate_pending_on_resume(self):
        for restored in (0, 3, 4, 5):
            with (self.subTest(restored=restored), tempfile.TemporaryDirectory() as directory,
                  redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err):
                root = Path(directory)
                public = root / 'metrics.json'
                data = extended()
                reports = data['reports'] + deepcopy(data['reports'])
                for row in reports[9:]:
                    row['sha256'] += '-second'
                reports[9]['metrics'][0]['values'] = [90] * 100
                options = ['--resume', directory] if restored else []
                remaining = iter(reports[restored:])

                def launch(name, folder, **kwargs):
                    row = next(remaining)
                    self.assertEqual(row['probe'], name)
                    self.assertEqual(json.loads(public.read_text()), dict(schema=1, code=2, checks=[]))
                    if name in ('sharpness', 'resources'):
                        self.assertIn('15 within limits, 0 failed, 0 missing · final gate pending', err.getvalue())
                    return row

                with (patch.object(cli, 'ROOT', root), patch.object(cli, 'environment', return_value=data['environment']),
                      patch.object(cli, 'run_identity', return_value={}), patch.object(cli, 'launch', side_effect=launch),
                      patch.object(cli.checkpoint, 'open_run', return_value=(root, '2026', reports[:restored]))):
                    code = cli.main(['bench', 'ci-full', '--repeat', '2', '--summary', str(public), *options])
                self.assertEqual(err.getvalue().count('first-round preview'), 1)
                self.assertEqual(code, 1)
                summary = json.loads(public.read_text())
                self.assertEqual((summary['code'], len(summary['checks'])), (1, 46))
                self.assertEqual(summary['checks'][0]['n'], 200)

    def test_early_maximum_requires_complete_clear_observations(self):
        grid = ci()['reports'][2]
        grid['metrics'][0]['values'] = [350]
        grid['metrics'][1]['values'] = [110] * 80  # P95 over budget, maximum within it.
        warned = set()
        with redirect_stderr(io.StringIO()) as err:
            cli.describe_ci_maxima('ci', [grid], 0, warned)
            grid['metrics'][0]['values'] = [930]
            for bad in (dict(issues=['flagged']), dict(missing=['incomplete']), dict(execution='failed'),
                        dict(metrics=grid['metrics'][:-2])):
                cli.describe_ci_maxima('ci', [dict(grid, **bad)], 0, warned)
            incomplete = dict(grid, metrics=grid['metrics'][1:])
            cli.describe_ci_maxima('ci', [incomplete, grid], 1, warned)
            self.assertEqual((err.getvalue(), warned), ('', set()))
            original = deepcopy(grid)
            cli.describe_ci_maxima('ci', [grid], 0, warned)
            cli.describe_ci_maxima('ci', [grid, grid], 1, warned)
        self.assertEqual(grid, original)
        self.assertEqual(len(err.getvalue().splitlines()), 1)
        self.assertIn('ci probe 1 · grid · first_change · HD #1 · 30 Mbps · maximum 930 ms > 350 ms', err.getvalue())

    def test_ci_full_warns_once_per_maximum_before_next_probe_even_on_resume(self):
        for restored in (0, 6, 12, 18):
            with (self.subTest(restored=restored), tempfile.TemporaryDirectory() as directory,
                  redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err):
                root = Path(directory)
                public = root / 'metrics.json'
                data = extended()
                reports = data['reports'] + deepcopy(data['reports'])
                for row in reports[9:]:
                    row['sha256'] += '-second'
                reports[2]['metrics'][0]['values'] = [351]  # Already covered by the preview.
                reports[5]['metrics'][0]['values'] = [12.001]
                reports[11]['metrics'][0]['values'] = [920]
                reports[11]['metrics'][3]['values'] = [930]
                reports[14]['metrics'][0]['values'] = [13]
                options = ['--resume', directory] if restored else []
                remaining = iter(reports[restored:])

                def launch(name, folder, **kwargs):
                    row = next(remaining)
                    self.assertEqual(row['probe'], name)
                    self.assertEqual(json.loads(public.read_text()), dict(schema=1, code=2, checks=[]))
                    if name == 'recovery':
                        self.assertIn('probe 6 · resources · cpu', err.getvalue())
                    return row

                with (patch.object(cli, 'ROOT', root), patch.object(cli, 'environment', return_value=data['environment']),
                      patch.object(cli, 'run_identity', return_value={}), patch.object(cli, 'launch', side_effect=launch),
                      patch.object(cli.checkpoint, 'open_run', return_value=(root, '2026', reports[:restored]))):
                    code = cli.main(['bench', 'ci-full', '--repeat', '2', '--summary', str(public), *options])
                summary = json.loads(public.read_text())
                self.assertEqual((code, summary['code'], len(summary['checks'])), (1, 1, 46))
                self.assertEqual([c['value'] for c in summary['checks'] if not c['passed']], [920, 930, 13])
                messages = err.getvalue()
                if restored == 18:
                    self.assertNotIn('final gate pending', messages)
                else:
                    self.assertEqual(messages.count('ci-full probe '), 2)
                    self.assertIn('maximum 12.001 % core > 12 % core', messages)
                    self.assertIn('probe 12 · grid · first_change · HD #2', messages)
                    self.assertNotIn('maximum 920 ms', messages)

    def test_extended_gate_has_its_own_budget_and_needs_no_vnc_peer(self):
        current = extended()
        self.assertEqual([p for p, _ in cli.schedule('ci-full', 1)], [r['probe'] for r in current['reports']])
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            root = Path(directory)
            public = root / 'metrics.json'
            with patch.object(cli, 'ROOT', root), patch.object(cli, 'run_identity', return_value={}), \
                    patch.object(cli, 'launch', side_effect=current['reports']):
                self.assertEqual(cli.main(['bench', 'ci-full', '--summary', str(public)]), 0)
            self.assertNotIn('private', public.read_text())
            self.assertEqual(len(json.loads(public.read_text())['checks']), 46)
        current['reports'][5]['resource_seconds']['connected'] = 8
        self.assertEqual(gate(current, ci=True)['code'], 2)
        current = extended()
        current['reports'][5]['metrics'][0]['values'] = [13]
        current['reports'][-1]['metrics'][-1]['values'] = [101]
        verdict = gate(current, ci=True)
        self.assertEqual(verdict['code'], 1)
        self.assertEqual([c['key'] for c in verdict['checks'] if not c['passed']], ['cpu', 'reclaim'])

    def test_peer_drift_is_reported_separately_from_a_luma_regression(self):
        old = peers()
        for name in ('TigerVNC', 'Luma'):
            new = peers()
            scope = 'TigerVNC · ' + name
            for report in new['reports']:
                for item in report['metrics']:
                    if item['scope'] == scope and item['key'] == 'web_key':
                        item['values'] = [190] * 24
            new['summary'] = summarize(new['reports'])
            compare(new, old)
            row = next(r for r in new['summary'] if r['scope'] == scope and r['key'] == 'web_key')
            self.assertGreater(row['delta_pct'], 10)
            self.assertEqual(bool(row.get('reference_only')), name == 'TigerVNC')
            self.assertEqual(gate(new, old)['code'], int(name == 'Luma'))
            self.assertEqual(leaderboard(new)['code'], int(name == 'Luma'))

    def test_operator_overrides_invalidate_comparisons_without_being_exported(self):
        original = environment()
        for name in ('GLIBC_TUNABLES', 'QML_DISK_CACHE_PATH', 'QML_DISABLE_DISK_CACHE',
                     'QT_WAYLAND_FRAME_CALLBACK_TIMEOUT'):
            with self.subTest(name=name), patch.dict(os.environ, {name: 'local-setting-for-test'}):
                custom = environment()
                self.assertNotEqual(original['tuning_sha256'], custom['tuning_sha256'])
                self.assertNotIn('local-setting-for-test', json.dumps(custom))
                self.assertEqual(len(custom['cpu_affinity']), custom['logical_cpus'])

    def test_ci_hard_limits_and_coverage(self):
        self.assertEqual(gate(ci(85), ci=True)['code'], 0)
        self.assertEqual(gate(ci(85.01), ci=True)['code'], 1)
        for field in ('execution', 'missing', 'checkout_before', 'metrics', 'exit_code', 'core'):
            with self.subTest(field):
                data = ci()
                data['reports'][0][field] = dict(execution='unknown', missing=['bad'], checkout_before={},
                                                 metrics=[], exit_code=7, core=None)[field]
                self.assertEqual(gate(data, ci=True)['code'], 2)
        data = ci()
        data['reports'][2]['metrics'][1]['values'].pop()
        data['reports'][2]['metrics'][1]['values'][0] = 151
        self.assertEqual(gate(data, ci=True)['code'], 1)
        data = ci()
        data['reports'][0]['metrics'][0]['values'].pop()
        self.assertEqual(gate(data, ci=True)['code'], 2)

    def test_qml_seed_can_change_between_builds_but_not_inside_one_run(self):
        baseline, current = ci(), ci()
        for data, seeded in ((baseline, False), (current, True)):
            for row in data['reports']:
                row['shell_qml_seeded'] = seeded
        compare(current, baseline)
        self.assertEqual(gate(current, baseline, ci=True)['code'], 0)
        current['reports'][0]['shell_qml_seeded'] = False
        verdict = gate(current, baseline, ci=True)
        self.assertEqual(verdict['code'], 2)
        self.assertIn('mixed shell_qml_seeded in one run', verdict['missing'])
        data = peers()
        for row in data['reports']:
            row['shell_qml_seeded'] = True
        data['reports'][0]['shell_qml_seeded'] = False
        self.assertIn('inconsistent shell_qml_seeded', leaderboard(data)['missing'])
        compare(data, peers(), exploratory=True)
        self.assertTrue(any('delta' not in row for row in data['summary']))

    def test_incomplete_probe_does_not_imply_a_second_build(self):
        self.assertEqual(gate(document([]))['code'], 2)
        data = ci()
        data['reports'][0].update(core=None, browser=None, execution='failed', exit_code=1)
        verdict = gate(data, ci=True)
        self.assertEqual(verdict['code'], 1)
        self.assertTrue(verdict['missing'])
        self.assertFalse(any(message.startswith('mixed ') for message in verdict['missing']))
        data['reports'][1]['core'] = 'different'
        self.assertIn('mixed core in one run', gate(data, ci=True)['missing'])

    def test_relative_budget_fails_before_absolute_budget(self):
        baseline = ci()
        for latency, code in ((40, 0), (55, 0), (55.1, 1)):
            current = ci(latency)
            compare(current, baseline)
            self.assertEqual(gate(current, baseline, ci=True)['code'], code)
        current = ci()
        current['reports'][0]['fixtures_sha256'] = 'changed'
        compare(current, baseline)
        self.assertEqual(gate(current, baseline, ci=True)['code'], 2)

    def test_gate_requires_complete_samples_in_both_builds(self):
        for create in (ci, extended, peers):
            short, complete = create(), create()
            if create is ci:
                short['reports'][0]['metrics'][0]['values'].pop()
            elif create is extended:
                idle = next(r for r in short['reports'] if r['probe'] == 'resources')
                idle['resource_seconds']['connected'] = 1
            else:
                next(m for m in short['reports'][0]['metrics'] if m['key'] == 'web_key')['values'].pop()
            short['summary'] = summarize(short['reports'])
            for old, new in ((short, complete), (complete, short)):
                with self.subTest(suite=old['selection'], short_baseline=old is short):
                    compare(new, old)
                    verdict = gate(new, old, ci=create is not peers)
                    self.assertEqual(verdict['code'], 2)
                    if old is short:
                        self.assertTrue(any(msg.startswith('baseline ') for msg in verdict['missing']))

    def test_standalone_probes_require_the_same_evidence_as_ci(self):
        for name in ('keyboard', 'resources'):
            report = next(r for r in extended()['reports'] if r['probe'] == name)
            complete = document([report], name)
            short = deepcopy(complete)
            if name == 'keyboard':
                short['reports'][0]['metrics'][0]['values'].pop()
            else:
                short['reports'][0]['resource_seconds']['connected'] = 1
            short['summary'] = summarize(short['reports'])
            for left, right in ((short, complete), (complete, short)):
                with self.subTest(name=name, baseline_short=left is short):
                    new = deepcopy(right)
                    compare(new, left, exploratory=True)
                    self.assertFalse(any('delta' in row for row in new['summary']))
                    self.assertEqual(gate(new, left)['code'], 2)
            previous, new = deepcopy(complete), deepcopy(complete)
            compare(new, previous)
            self.assertEqual(gate(new, previous)['code'], 0)

    def test_extra_fast_samples_cannot_dilute_an_input_regression(self):
        for probe in ('keyboard', 'pointer'):
            current = ci()
            batch = next(r for r in current['reports'] if r['probe'] == probe)['metrics'][0]
            batch['values'] = [50] * 94 + [110] * 6
            self.assertEqual(gate(current, ci=True)['code'], 1)
            batch['values'].extend([50] * 20)
            self.assertEqual(gate(current, ci=True)['code'], 2)
            new = document(current['reports'], 'ci')
            compare(new, ci(), exploratory=True)
            self.assertNotIn('delta', next(r for r in new['summary'] if r['key'] == probe))

    def test_ci_and_standalone_reject_impossible_roundtrips(self):
        for probe in ('keyboard', 'pointer'):
            current = ci()
            report = next(r for r in current['reports'] if r['probe'] == probe)
            values = report['metrics'][0]['values']
            valid = document([deepcopy(report)], probe)
            values[0] = 18.99
            self.assertEqual(gate(current, ci=True)['code'], 2)
            invalid = document([report], probe)
            for candidate, baseline in ((valid, invalid), (invalid, valid)):
                compare(candidate, baseline)
                self.assertNotIn('delta', candidate['summary'][0])
                self.assertEqual(gate(candidate, baseline)['code'], 2)
            values[0] = 19
            self.assertEqual(gate(current, ci=True)['code'], 0)

    def test_replay_keeps_the_physical_checks_for_each_endpoint(self):
        for side in ('Luma', 'TigerVNC'):
            for key in ('web_key', 'web_pointer', 'notch', 'first_change', 'motion'):
                with self.subTest(key=key, side=side):
                    data = peers()
                    trial = data['reports'][0]
                    values = next(m['values'] for m in trial['metrics']
                                  if m['scope'] == 'TigerVNC · ' + side and m['key'] == key)
                    values[0] = 0 if key == 'motion' else 88.99
                    self.assertEqual(leaderboard(data)['code'], 2)
                    one = document([trial], 'pair')
                    compare(one, deepcopy(one))
                    self.assertEqual(gate(one, deepcopy(one))['code'], 2)
                    values[0] = 1 if key == 'motion' else 89
                    self.assertEqual(leaderboard(data)['code'], 0)

    def test_timing_sample_count_is_only_the_number_of_observations(self):
        current = ci()
        current['reports'][0]['metrics'][0].update(values=[50], total=100)
        self.assertEqual(gate(current, ci=True)['code'], 2)

    def test_extra_partial_input_batch_cannot_hide_behind_a_complete_batch(self):
        old, new = (document(peers()['reports'][:1], 'pair') for _ in range(2))
        rows = new['reports'][0]['metrics']
        key = next(m for m in rows if m['key'] == 'web_key')
        rows.insert(0, dict(key, values=[100]))
        new['summary'] = summarize(new['reports'])
        compare(new, old)
        self.assertEqual(gate(new, old)['code'], 2)

    def test_single_pair_gate_checks_each_endpoint_even_without_a_leaderboard(self):
        for side in ('Luma', 'TigerVNC'):
            for which in ('candidate', 'baseline'):
                with self.subTest(side=side, which=which):
                    old, new = (document(peers()['reports'][:1], 'pair') for _ in range(2))
                    changed = new if which == 'candidate' else old
                    metric = next(m for m in changed['reports'][0]['metrics']
                                  if m['key'] == 'web_key' and m['scope'] == 'TigerVNC · ' + side)
                    metric['values'].pop()
                    changed['summary'] = summarize(changed['reports'])
                    compare(new, old)
                    self.assertEqual(gate(new, old)['code'], 2)

    def test_one_off_pair_keeps_the_same_input_and_fidelity_controls(self):
        for side, key in (('Luma', 'travel'), ('KasmVNC', 'travel'), ('Luma', 'exact'),
                          ('Luma', 'cold_wheel'), ('Luma', 'settled_exact')):
            with self.subTest(key=key, side=side):
                trial = peers(('TigerVNC', 'x11vnc', 'KasmVNC'))['reports'][2]
                valid = document([trial], 'kasm')
                compare(valid, deepcopy(valid))
                self.assertEqual(gate(valid, deepcopy(valid))['code'], 0)
                metric = next(m for m in trial['metrics'] if m['scope'] == 'KasmVNC · ' + side and m['key'] == key)
                metric['count'] = 0
                current = document([trial], 'kasm')
                compare(current, deepcopy(current))
                self.assertEqual(gate(current, deepcopy(current))['code'], 2)

    def test_single_pair_cannot_drop_the_same_control_in_both_reports(self):
        for key in ('motion', 'travel', 'exact', 'cold_wheel', 'settled_exact'):
            with self.subTest(key=key):
                trial = peers(('TigerVNC', 'x11vnc', 'KasmVNC'))['reports'][2]
                trial['metrics'] = [m for m in trial['metrics']
                                    if not (m['scope'] == 'KasmVNC · Luma' and m['key'] == key)]
                new = document([trial], 'kasm')
                old = deepcopy(new)
                compare(new, old)
                self.assertEqual(gate(new, old)['code'], 2)

    def test_gate_checks_selection_independently_of_matching_baseline(self):
        self.assertEqual(set(cli.SUITES['all']), set(cli.PRESETS) - {'kasm', 'wayvnc'})
        for selection, reports in (
                ('latency', ci()['reports'][:1]), ('scroll', ci()['reports'][2:3]),
                ('all', extended()['reports']), ('pointer', ci()['reports'][:1]),
                ('x11vnc', peers()['reports'][:1])):
            with self.subTest(selection=selection):
                old, current = document(reports, selection), document(deepcopy(reports), selection)
                compare(current, old)
                self.assertEqual(gate(current, old)['code'], 2)
        current = document(ci()['reports'][:2], 'latency')
        compare(current, deepcopy(current))
        self.assertEqual(gate(current, deepcopy(current))['code'], 0)

    def test_compare_reports_missing_coverage_in_both_directions_and_keeps_matched_rows(self):
        extra = extended()
        idle = next(r for r in extra['reports'] if r['probe'] == 'resources')
        observe(idle, 'component_cpu', 'headless · connected · shell', [.6], '% core')
        with tempfile.TemporaryDirectory() as directory, patch.object(cli, 'ROOT', Path(directory)):
            root = Path(directory)
            for old, new in ((ci(), document(ci()['reports'][:1], 'keyboard')), (extra, extended())):
                for a, b in ((old, new), (new, old)):
                    left, right = root / 'left', root / 'right'
                    left.write_text(json.dumps(a))
                    right.write_text(json.dumps(b))
                    with redirect_stdout(io.StringIO()) as output:
                        self.assertEqual(cli.main(['compare', str(left), str(right)]), 2)
                    self.assertIn('metric coverage differs', output.getvalue())
                    self.assertIn('Δ', output.getvalue())
                    html = Path(output.getvalue().splitlines()[-1])
                    self.assertIn('metric coverage differs', html.read_text())

    def test_complete_baseline_can_exceed_todays_budget_but_not_change_suites(self):
        old, new = ci(90), ci(50)
        compare(new, old)
        self.assertEqual(gate(new, old, ci=True)['code'], 0)
        old['selection'] = 'ci-full'
        self.assertEqual(gate(new, old, ci=True)['code'], 2)

    def test_dirty_data_is_for_exploration_only(self):
        old, current = ci(), ci(45)
        current['reports'][0]['missing'] = [DIRTY]
        current['reports'][0]['checkout_before']['dirty'] = True
        compare(current, old, exploratory=True)
        self.assertEqual(current['summary'][0]['delta'], -5)
        self.assertEqual(gate(current, old)['code'], 2)
        current = ci()
        old['environment']['cpu'] = 'different'
        compare(current, old)
        self.assertTrue(all('delta' not in row for row in current['summary']))
        self.assertEqual(gate(current, old)['code'], 2)

    def test_slow_but_valid_timings_are_useful_for_optimization_only(self):
        baseline = ci()
        timing_issue(baseline['reports'][2], 'observed long scroll gap')
        current = ci()
        compare(current, baseline, exploratory=True)
        self.assertTrue(all('delta' in row for row in current['summary']))
        self.assertEqual(gate(current, baseline, ci=True)['code'], 2)
        baseline['reports'][2]['issues'].append('wrong final image')
        current = ci()
        compare(current, baseline, exploratory=True)
        self.assertTrue(any('delta' not in row for row in current['summary']))

    def test_comparisons_require_the_same_repetition_and_order_counts(self):
        old = peers()
        for drop in (False, True):
            current = peers()
            compare(current, old, exploratory=True)
            self.assertTrue(all('delta' in row for row in current['summary']))
            current = peers()
            if drop:
                current['reports'].pop()
            else:
                first = current['reports'][0]
                first['luma_order'] = 3 - first['luma_order']
            current['summary'] = summarize(current['reports'])
            compare(current, old, exploratory=True)
            self.assertTrue(any('delta' not in row for row in current['summary']))

    def test_repeated_raw_results_cannot_supply_missing_trials(self):
        for create in (peers, ci):
            with self.subTest(selection=create.__name__):
                valid = create()
                copied = deepcopy(valid)
                if create is peers:
                    copied['reports'][4:] = deepcopy(copied['reports'][:4])
                else:
                    copied['reports'] += deepcopy(copied['reports'])
                    copied['planned'] *= 2
                for i, row in enumerate(copied['reports']):
                    row['source'] = f'redacted trial {i}'
                copied['summary'] = summarize(copied['reports'])
                if create is peers:
                    self.assertEqual(leaderboard(valid)['code'], 0)
                    self.assertEqual(leaderboard(copied)['code'], 2)
                compare(copied, deepcopy(copied), exploratory=True)
                self.assertFalse(any('delta' in row for row in copied['summary']))
                self.assertEqual(gate(copied, ci=create is ci)['code'], 2)

    def test_no_best_of_retries_or_different_arms(self):
        data = peers()
        board = leaderboard(data)
        self.assertEqual(board['code'], 0, board)
        self.assertEqual(len(board['checks']), 7)
        for change, code in [({'luma_order': 2}, 2), ({'execution': 'failed'}, 1), ({'core': 'different'}, 2),
                             ({'guest_browser': 'different'}, 2), ({'guest_background': 'disabled'}, 2),
                             ({'packages': None}, 2),
                             ({'scroll_pane': None}, 2), ({'peer_desktop': 'Xfce'}, 2)]:
            current = deepcopy(data)
            current['reports'][0].update(change)
            self.assertEqual(leaderboard(current)['code'], code)
        data['reports'][0]['metrics'][0]['values'][0] = 151
        self.assertEqual(leaderboard(data)['code'], 1)

    def test_exploratory_peers_keep_the_numbers_without_claiming_a_win(self):
        data = peers()
        for r in data['reports']:
            r['checkout_before']['dirty'] = True
            r['checkout_after']['dirty'] = True
            r['missing'].append(DIRTY)
        board = leaderboard(data)
        self.assertEqual(board['code'], 2)
        self.assertEqual(len(board['checks']), 7)
        self.assertTrue(board['missing'])

    def test_missing_endpoint_does_not_imply_a_change_of_configuration(self):
        data = peers()
        for other, code in [('passed', 2), ('failed', 1)]:
            data['reports'][2] = dict(probe='pair', execution='failed', issues=[], missing=['missing Luma'])
            data['reports'][1]['execution'] = other
            board = leaderboard(data)
            self.assertEqual(board['code'], code)
            self.assertEqual(board['missing'], ['incomplete pair at position 3'])
            self.assertEqual(board['checks'], [])

    def test_first_input_is_visible_and_stays_in_the_score(self):
        data = peers()
        taps = [m['values'] for r in data['reports'] for m in r['metrics']
                if m['scope'] == 'TigerVNC · Luma' and m['key'] == 'web_key']
        for i, values in enumerate(taps):
            values[0] = 200 + i
        taps[0][1] = 175
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            result = publish(path, '2026', data['reports'], selection='peers')
            phase, = [p for p in result['input_phases'] if p['scope'] == 'TigerVNC · Luma' and p['key'] == 'web_key']
            self.assertEqual((phase['runs'], phase['first_median'], phase['first_max']), (4, 201.5, 203))
            self.assertEqual((phase['rest_p95'], phase['all_p95']), (120, 175))
            key, = [c for c in result['leaderboard']['checks'] if c['key'] == 'web_key']
            self.assertEqual(key['value'], 175)
            self.assertFalse(key['passed'])
            self.assertIn('首个按键', (path/'index.html').read_text())
            taps[0].pop()
            self.assertNotIn('input_phases', publish(path, '2026', data['reports'], selection='peers'))

    def test_paired_sample_counts_cannot_be_transferred_between_runs(self):
        data = peers()
        taps = [m['values'] for r in data['reports'] for m in r['metrics']
                if m['scope'] == 'TigerVNC · Luma' and m['key'] == 'web_key']
        taps[1].append(taps[0].pop())
        self.assertEqual(leaderboard(data)['code'], 2)

    def test_sensitivity_retains_both_measurement_orders_and_whole_pairs(self):
        data = peers()
        self.assertIsNone(paired_sensitivity(data['reports'], leaderboard(data)))
        data = document(data['reports'] + deepcopy(data['reports']), 'peers')
        for n, report in enumerate(data['reports']):
            report['sha256'] = str(n)
            for m in report['metrics']:
                if m['key'] == 'traffic':
                    m['values'] = [100 * report['luma_order'] + (0 if m['scope'].endswith('Luma') else 5)]
        board = leaderboard(data)
        stats = paired_sensitivity(data['reports'], board, repetitions=50)
        self.assertEqual(stats['all_rate'], 1)
        traffic = stats['items'][-1]
        self.assertEqual((traffic['margin'], traffic['low'], traffic['high']), (5, 5, 5))
        # One exceptionally slow trial makes the ranking sensitive to resampling.
        data['reports'][0]['metrics'][0]['values'][0] = 170
        board = leaderboard(data)
        stats = paired_sensitivity(data['reports'], board, repetitions=50)
        self.assertEqual(board['code'], 1)
        self.assertTrue(0 < stats['all_rate'] < 1)
        self.assertEqual(stats, paired_sensitivity(data['reports'], board, repetitions=50))
        page = ''.join(decisions(dict(data, leaderboard=board, sensitivity=stats)))
        self.assertIn('重采样达标比例', page)
        self.assertIn('未达目标', page)
        data['reports'][0]['execution'] = 'failed'
        self.assertIsNone(paired_sensitivity(data['reports'], leaderboard(data)))

    def test_peer_gate_label_distinguishes_regressions_from_absolute_goals(self):
        data = peers()
        for report in data['reports']:
            for item in report['metrics']:
                if item['scope'].endswith('Luma') and item['key'] == 'web_pointer':
                    item['values'] = [180] * 24
        data['summary'] = summarize(data['reports'])
        compare(data, deepcopy(data))
        data['gate'] = gate(data, deepcopy(data))
        data['leaderboard'] = leaderboard(data)
        html = ''.join(decisions(data))
        self.assertIn('版本防退化 · 通过', html)
        self.assertIn('同机对标 · 未达目标', html)
        self.assertNotIn('准出 · 通过', html)

    def test_distance_and_final_pixels_gate_the_comparison(self):
        for key, product, expected in [('travel', 'Luma', 1), ('travel', 'x11vnc', 2), ('exact', 'Luma', 1)]:
            data = peers()
            for m in data['reports'][1]['metrics']:
                if m['key'] == key and m['scope'] == 'x11vnc · ' + product:
                    m['count'] = 0
            self.assertEqual(leaderboard(data)['code'], expected)

    def test_third_peer_requires_a_valid_matched_input_and_can_win(self):
        data = peers(('TigerVNC', 'x11vnc', 'KasmVNC'))
        board = leaderboard(data)
        self.assertEqual(board['code'], 0)
        self.assertEqual(list(board['checks'][0]['peers']), ['TigerVNC', 'x11vnc', 'KasmVNC'])
        data['reports'][0]['wheel_delta'] = 60
        self.assertEqual(leaderboard(data)['code'], 2)
        data['reports'][0]['wheel_delta'] = 50
        data['reports'][0]['motion_detection'] = 'raw-hash'
        self.assertEqual(leaderboard(data)['code'], 2)
        data['reports'][0]['motion_detection'] = 'thumbnail-rows'
        cold = next(m for m in data['reports'][0]['metrics']
                    if m['scope'].endswith('Luma') and m['key'] == 'cold_wheel')
        cold['count'] = 0
        self.assertEqual(leaderboard(data)['code'], 1)
        cold['count'] = 1
        for report in data['reports']:
            for m in report['metrics']:
                if m['scope'] == 'KasmVNC · KasmVNC' and m['key'] == 'motion':
                    m['values'] = [45] * 12
        self.assertEqual(leaderboard(data)['code'], 1)
        data['reports'].pop()
        self.assertEqual(leaderboard(data)['code'], 2)

    def test_sway_runs_separately_with_matched_travel(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(['bench', 'wayvnc', '--dry-run']), 0)
        commands = out.getvalue().splitlines()
        self.assertEqual(len(commands), 4)
        self.assertEqual(sum('--luma-first' in c for c in commands), 2)
        for command in commands:
            for arg in ('--peer wayvnc', '--wayvnc-scroll-factor 2/3', '--novnc-quality 6',
                        '--scroll-cycles 4', '--pixel-notch', '--matched-pane',
                        '--disable-smooth-scrolling', '--trace-reversals'):
                self.assertIn(arg, command)
        for suite in ('ci', 'ci-full', 'peers', 'all'):
            self.assertNotIn('wayvnc', cli.SUITES[suite])
        for flags in (['--xfce'], ['--xfce', '--peer-resources']):
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                cli.main(['bench', 'wayvnc', *flags, '--dry-run'])
        doc = peers(('WayVNC',))
        doc['selection'] = 'wayvnc'
        board = leaderboard(doc)
        self.assertEqual(board['code'], 0)
        self.assertEqual(set(board['checks'][0]['peers']), {'WayVNC'})
        short = document(doc['reports'][:2], 'wayvnc')
        compare(short, deepcopy(short))
        self.assertEqual(gate(short, deepcopy(short))['code'], 2)
        doc['reports'][0]['scroll_cycles'] = 1
        self.assertEqual(leaderboard(doc)['code'], 2)
        doc['reports'][0]['scroll_cycles'] = 4
        doc['reports'][0]['sway_scroll_factor'] = 'native'
        self.assertEqual(leaderboard(doc)['code'], 2)

    def test_sway_idle_keeps_calibration_and_scores_resources_separately(self):
        for flags in ([], ['--guest-background']):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(cli.main(['bench', 'wayvnc', '--peer-resources', '--scroll-clock', 'paced',
                                           *flags, '--dry-run']), 0)
            commands = out.getvalue().splitlines()
            self.assertEqual(len(commands), 4)
            self.assertEqual(sum('--luma-first' in c for c in commands), 2)
            for command in commands:
                self.assertNotIn('--xfce', command)
                self.assertEqual('--local-guest' in command, not flags)
                for arg in ('--peer wayvnc', '--peer-resources', '--wayvnc-scroll-factor 2/3',
                            '--scroll-cycles 4', '--scroll-clock paced', '--disable-smooth-scrolling'):
                    self.assertIn(arg, command)
        doc = peers(('WayVNC',))
        doc['selection'] = 'wayvnc'
        for r in doc['reports']:
            r.update(peer_resources=True, guest_background='disabled', guest_age_s={'Luma': 80, 'WayVNC': 89})
            for name in ('Luma', 'WayVNC'):
                scope = 'WayVNC · ' + name
                observe(r, 'cpu', scope, [3 if name == 'Luma' else 1], '% core')
                observe(r, 'pss', scope, [725], 'MiB')
                observe(r, 'downlink', scope, [52], 'B/s')
        board = leaderboard(doc)
        self.assertEqual((board['code'], len(board['checks'])), (0, 7))
        self.assertEqual({c['key']: c['gap'] for c in board['resources']}, {'cpu': 2, 'pss': 0, 'downlink': 0})
        doc['leaderboard'] = board
        self.assertIn('Sway、WayVNC 和 websockify', ''.join(decisions(doc)))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'report.json'
            path.write_text(json.dumps(doc))
            read_baseline(path)
            for change in (dict(guest_age_s=None), dict(guest_background=None),
                           dict(guest_age_s={'Luma': 0, 'WayVNC': 89})):
                changed = deepcopy(doc)
                changed['reports'][0].update(change)
                path.write_text(json.dumps(changed))
                with self.assertRaises(ValueError):
                    read_baseline(path)
        doc['reports'][0]['guest_background'] = 'default'
        self.assertEqual(leaderboard(doc)['code'], 2)

    def test_sway_rejected_travel_is_not_a_different_viewport(self):
        doc = peers(('WayVNC',))
        doc['selection'] = 'wayvnc'
        cause = 'unmatched wheel travel for WayVNC (segment 20 got -2280, expected -2400)'
        trial = doc['reports'][1]
        trial.update(execution='failed', exit_code=1, missing=[cause], metrics=[])
        verdict = leaderboard(doc)
        self.assertEqual(verdict['code'], 1)
        self.assertEqual(verdict['checks'], [])
        self.assertIn('round 2 · ' + cause, verdict['missing'])
        self.assertNotIn('inconsistent scroll_pane', verdict['missing'])
        trial['scroll_pane'][4] += 1
        self.assertIn('inconsistent scroll_pane', leaderboard(doc)['missing'])

    def test_short_pacing_is_opt_in_and_requires_fixed_travel(self):
        for flags, total, unit in (([], 8, '--line-wheel'), (['--kasm'], 12, '--pixel-notch')):
            for mode in ([], ['--scroll-clock', 'raf'], ['--scroll-clock', 'paced']):
                out = io.StringIO()
                with redirect_stdout(out):
                    self.assertEqual(cli.main(['bench', 'peers', *flags, *mode, '--dry-run']), 0)
                commands = out.getvalue().splitlines()
                self.assertEqual(len(commands), total)
                for command in commands:
                    self.assertEqual('--scroll-clock paced' in command, 'paced' in mode)
                    self.assertIn(unit, command)
                    self.assertIn('--disable-smooth-scrolling', command)
                    self.assertIn('--trace-reversals', command)
                    self.assertNotIn('--scroll-cycles', command)
        for args in (['ci'], ['all'], ['pair'], ['kasm'], ['x11vnc'], ['peers', '--native-scroll']):
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                cli.main(['bench', *args, '--scroll-clock', 'paced', '--dry-run'])

    def test_both_x11_suites_validate_all_paced_timestamps_and_refuse_mixed_baselines(self):
        timing = dict(target_ms=40, intervals=119, min_ms=40, p95_ms=40, max_ms=40,
                      active_ms=4760, sample_after_release_ms=640, reversals=5, reversal_min_ms=40,
                      early_inputs=0, lateness_p95_ms=0, lateness_max_ms=0, dispatch_ms=[40*i for i in range(120)])
        for names in [('TigerVNC', 'x11vnc'), ('TigerVNC', 'x11vnc', 'KasmVNC')]:
            raf = peers(names)
            for r in raf['reports']:
                r.update(scroll_cycles=1, fixed_travel=True, command=cli.probe_command(
                    r['probe'], fixed_travel=True, luma_first=r['luma_order'] == 1, pixel_notch='KasmVNC' in names))
                r['release_clock'] = {name: dict(input_tick_ms=4760, visible_tick_ms=t, last_dispatch_ms=4760,
                                                last_visible_ms=t, tail_ms=4760-t)
                                      for name, t in [('Luma', 4720), (r['peer'], 4550)]}
            paced = deepcopy(raf)
            for r in paced['reports']:
                r['command'] += ['--scroll-clock', 'paced']
                r.update(scroll_clock='paced', wheel_timing={side: deepcopy(timing) for side in ('Luma', r['peer'])})
            paced['leaderboard'] = leaderboard(paced)
            self.assertEqual(paced['leaderboard']['code'], 0, paced['leaderboard'])
            html = ''.join(decisions(paced))
            self.assertIn('25 Hz', html)
            self.assertIn('4,760 至 4,998', html)
            self.assertNotIn('19,160', html)
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'report.json'
                path.write_text(json.dumps(paced))
                restored = read_baseline(path)
                self.assertEqual(leaderboard(restored)['code'], 0)
                same = deepcopy(paced)
                compare(same, restored)
                self.assertEqual(gate(same, restored)['code'], 0)
                mixed = deepcopy(paced)
                compare(mixed, raf, exploratory=True)
                self.assertFalse(any('delta' in row for row in mixed['summary']))
                self.assertEqual(gate(mixed, raf)['code'], 2)
                for fault in ('command', 'missing', 'end', 'release', 'turn', 'count', 'summary', 'length',
                              'observation', 'clock', 'native', 'late', 'overload'):
                    with self.subTest(names=names, fault=fault):
                        bad = deepcopy(paced)
                        trial = bad['reports'][-1]
                        side = trial['peer']
                        row = trial['wheel_timing'][side]
                        if fault == 'command':
                            trial['command'] = trial['command'][:-2]
                        elif fault == 'missing':
                            trial['wheel_timing'].pop(side)
                        elif fault == 'end':
                            row['dispatch_ms'] = [t+1 for t in row['dispatch_ms']]
                        elif fault == 'release':
                            trial.pop('release_clock')
                        elif fault == 'turn':
                            row['dispatch_ms'][59] += 6.8
                        elif fault == 'count':
                            row['dispatch_ms'].pop()
                        elif fault == 'summary':
                            row['max_ms'] += 1
                            row['lateness_max_ms'] += 1
                        elif fault == 'length':
                            row.update(intervals=479, reversals=23)
                        elif fault == 'observation':
                            row['sample_after_release_ms'] = 639
                        elif fault == 'clock':
                            trial['scroll_clock'] = 'raf'
                        elif fault == 'native':
                            trial['fixed_travel'] = False
                        elif fault == 'late':
                            row.update(lateness_max_ms=41, lateness_p95_ms=41)
                        elif fault == 'overload':
                            row['lateness_max_ms'] = 151
                        path.write_text(json.dumps(bad))
                        with self.assertRaises(ValueError):
                            read_baseline(path)
                        self.assertEqual(leaderboard(bad)['code'], 2)

    def test_timer_driven_trials_are_separate_from_frame_driven_trials(self):
        for selection in ('ci', 'peers', 'all'):
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                cli.main(['bench', selection, '--scroll-clock', 'timer', '--dry-run'])
        for options in ([], ['--scroll-clock', 'raf'], ['--scroll-clock', 'timer'], ['--scroll-clock', 'paced']):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(cli.main(['bench', 'wayvnc', *options, '--dry-run']), 0)
            self.assertEqual(out.getvalue().count('--scroll-clock timer'), 4 if 'timer' in options else 0)
            self.assertEqual(out.getvalue().count('--scroll-clock paced'), 4 if 'paced' in options else 0)
        raf = peers(('WayVNC',))
        raf['selection'] = 'wayvnc'
        timer = deepcopy(raf)
        timing = dict(target_ms=40, intervals=479, min_ms=40, p95_ms=40, max_ms=40,
                      active_ms=19160, sample_after_release_ms=640)
        for r in timer['reports']:
            r['command'] = cli.probe_command('wayvnc', fixed_travel=True, scroll_clock='timer',
                                             novnc_quality=6, luma_first=r['luma_order'] == 1)
            r.update(scroll_clock='timer', wheel_timing={'Luma': timing, 'WayVNC': timing})
        timer['summary'] = summarize(timer['reports'])
        self.assertEqual(leaderboard(timer)['code'], 0)
        paced = deepcopy(timer)
        for r in paced['reports']:
            r['command'] = [v if v != 'timer' else 'paced' for v in r['command']]
            r['scroll_clock'] = 'paced'
            for values in r['wheel_timing'].values():
                values.update(reversals=23, reversal_min_ms=40, early_inputs=0, lateness_p95_ms=0, lateness_max_ms=0)
        paced['leaderboard'] = leaderboard(paced)
        self.assertEqual(paced['leaderboard']['code'], 0)
        self.assertIn('最短换向间隔', ''.join(decisions(paced)))
        compare(paced, timer, exploratory=True)
        self.assertFalse(any('delta' in row for row in paced['summary']))
        paced['reports'][0]['scroll_clock'] = 'timer'
        self.assertIn('inconsistent scroll clock', leaderboard(paced)['missing'])
        partial = deepcopy(timer)
        partial['reports'][0] = dict(probe('wayvnc', 'pair'), execution='failed', exit_code=1)
        partial['leaderboard'] = leaderboard(partial)
        self.assertEqual(partial['leaderboard']['code'], 2)
        html = ''.join(decisions(partial))
        self.assertIn('40 ms 定时器输入', html)
        self.assertIn('检查实际输入节奏', html)
        self.assertNotIn('原生平滑滚动', html)
        compare(timer, raf, exploratory=True)
        self.assertFalse(any('delta' in row for row in timer['summary']))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'report.json'
            path.write_text(json.dumps(timer))
            self.assertEqual(read_baseline(path)['reports'][0]['wheel_timing']['Luma'], timing)
            for fault in ('missing clock evidence', 'wrong command', 'Luma', 'WayVNC'):
                with self.subTest(fault=fault):
                    bad = deepcopy(timer)
                    trial = bad['reports'][0]
                    if fault == 'missing clock evidence':
                        trial.pop('scroll_clock')
                        trial.pop('wheel_timing')
                    elif fault == 'wrong command':
                        trial['command'].remove('--scroll-clock')
                        trial['command'].remove('timer')
                    else:
                        stalls = next(m for m in trial['metrics'] if m['key'] == 'stalls'
                                      and m['scope'] == 'WayVNC · ' + fault)
                        stalls['total'] = .1 / 60
                    path.write_text(json.dumps(bad))
                    with self.assertRaises(ValueError):
                        read_baseline(path)
                    self.assertEqual(leaderboard(bad)['code'], 2)
            timer['reports'][0].pop('wheel_timing')
            path.write_text(json.dumps(timer))
            with self.assertRaises(ValueError):
                read_baseline(path)
        timer['reports'][0].pop('scroll_clock')
        self.assertIn('inconsistent scroll clock', leaderboard(timer)['missing'])

    def test_low_bandwidth_novnc_setting_skips_kasm_and_must_agree_across_peers(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(['bench', 'peers', '--kasm', '--novnc-quality', '0', '--dry-run']), 0)
        for command in out.getvalue().splitlines():
            self.assertEqual('--novnc-quality 0' in command, '--peer kasm' not in command)
        data = peers()
        for report in data['reports']:
            report['novnc_quality'] = 0
        self.assertEqual(leaderboard(data)['code'], 0)
        data['reports'][2]['novnc_quality'] = 6
        self.assertEqual(leaderboard(data)['code'], 2)

    def test_optional_kasm_uses_the_same_notch_on_every_display(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(['bench', 'peers', '--kasm', '--dry-run']), 0)
        commands = out.getvalue().splitlines()
        self.assertEqual(len(commands), 12)
        self.assertEqual(sum('--peer kasm' in c for c in commands), 4)
        self.assertEqual(sum('--luma-first' in c for c in commands if '--peer kasm' in c), 2)
        for command in commands:
            self.assertIn('--pixel-notch', command)
            self.assertNotIn('--line-wheel', command)
        self.assertNotIn('kasm', cli.SUITES['all'])
        self.assertNotIn('kasm', cli.SUITES['ci'])
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            cli.main(['bench', 'ci', '--kasm', '--dry-run'])

    def test_resource_progress_counts_ties_before_rounding(self):
        rows = [dict(gap=v) for v in (-0.0001, 0, 0.0001)]
        self.assertEqual(resource_progress(rows), '2/3')

    def test_whole_desktop_footprint_is_descriptive_and_requires_complete_proof(self):
        data = peers()
        for r in data['reports']:
            r.update(peer_resources=True, peer_desktop='Xfce')
            for endpoint in ('Luma', r['peer']):
                scope = r['peer'] + ' · ' + endpoint
                observe(r, 'cpu', scope, [4 if endpoint == 'Luma' else 2], '% core')
                observe(r, 'pss', scope, [172], 'MiB')
                observe(r, 'downlink', scope, [101], 'B/s')
        board = leaderboard(data)
        self.assertEqual((board['code'], board['resources'][0]['gap']), (0, 2))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            publish(path, '2026', data['reports'], host=data['environment'], selection='peers')
            with (path / 'targets.csv').open(encoding='utf-8-sig', newline='') as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len([r for r in rows if r['kind'] == 'peer' and r['code'] == '0']), 7)
            cpu, = [r for r in rows if r['kind'] == 'resource' and r['key'] == 'cpu']
            self.assertEqual([cpu[k] for k in ('stat', 'gap', 'best', 'passed', 'code')],
                             ['mean', '2', '2', '', ''])
            self.assertEqual(set(cpu['best_peers'].split(' / ')), {'TigerVNC', 'x11vnc'})
        data['leaderboard'] = board
        self.assertNotIn('采样开始时客体 Chrome', ''.join(decisions(data)))
        for report in data['reports']:
            report['guest_age_s'] = {'Luma': 55.25, report['peer']: 61.75}
        page = ''.join(decisions(data))
        self.assertIn('采样开始时客体 Chrome', page)
        self.assertIn('同机交互对标 · 目标达成', page)
        self.assertIn('空闲资源对照 · 2/3 项达到同组最低水平', page)
        self.assertIn('资源目标', page)
        self.assertIn('55.25', page)
        self.assertIn('61.75', page)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'report.json'
            data['reports'][0]['guest_age_s'].pop('Luma')
            path.write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                read_baseline(path)
        data['reports'][0]['metrics'].pop()
        self.assertEqual(leaderboard(data)['code'], 2)

    def test_order_is_balanced_for_each_peer(self):
        for peer in cli.SUITES['peers']:
            self.assertEqual([first for name, first in cli.schedule('peers', 4) if name == peer],
                             [False, True, False, True])

    def test_xfce_and_matched_geometry_are_limited_to_the_vnc_probes(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(['bench', 'all', '--xfce', '--native-scroll', '--dry-run']), 0)
        commands = out.getvalue().splitlines()
        self.assertEqual(sum('--xfce' in line for line in commands), 2)
        for line in commands:
            self.assertEqual('--xfce' in line, 'measure-preview-scroll.py' in line)
            self.assertEqual('--matched-pane' in line, '--xfce' in line)
            self.assertEqual('--local-guest' in line, '--xfce' in line)
            self.assertNotIn('--disable-smooth-scrolling', line)
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            cli.main(['bench', 'ci', '--xfce', '--dry-run'])

    def test_cross_build_pairs_require_identical_measured_setup(self):
        previous = peers()
        for field, value in [('scroll_pane', [848, 436, 848, 436, 101000]),
                             ('fixed_travel', True), ('peer_desktop', 'Xfce'),
                             ('wheel_unit', 'pixel'), ('wheel_delta', 50),
                             ('motion_detection', 'other'), ('peer_resources', True)]:
            with self.subTest(field=field):
                current = peers()
                for report in current['reports']:
                    report[field] = value
                compare(current, previous, exploratory=True)
                self.assertFalse(any('delta' in row for row in current['summary']))
                self.assertEqual(gate(current, previous)['code'], 2)

    def test_background_browser_policy_is_explicit_and_incomparable(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(['bench', 'peers', '--kasm', '--peer-resources',
                                       '--guest-background', '--dry-run']), 0)
        self.assertEqual(out.getvalue().count('--peer-resources'), 12)
        self.assertNotIn('--local-guest', out.getvalue())
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            cli.main(['bench', 'peers', '--guest-background', '--dry-run'])
        previous, current = peers(), peers()
        for row in previous['reports']:
            row['guest_background'] = 'default'
        for row in current['reports']:
            row['guest_background'] = 'disabled'
        compare(current, previous, exploratory=True)
        self.assertFalse(any('delta' in row for row in current['summary']))

    def test_partial_repetitions_cannot_look_like_an_improvement(self):
        baseline, faster = ci(), ci(35)
        for change in ({'execution': 'failed', 'metrics': []}, {'core': 'different'},
                       {'runtime_sha256': 'other'}, {'checkout_after': dict(head='other', dirty=False)}):
            extra = deepcopy(faster['reports'][0])
            extra.update(change)
            mixed = document([*faster['reports'], extra])
            compare(mixed, baseline, exploratory=True)
            self.assertNotIn('delta', mixed['summary'][0])

    def test_replay_checks_end_of_paired_scroll_without_pooling_the_partial_gap(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'report.json'
            data = peers()
            report = data['reports'][0]
            motion = report['metrics'][0]['values']
            # Remove only the last second of Luma paints. Input and the
            # recovered pixels are unchanged, as are all adjacent intervals.
            del motion[-20:]
            path.write_text(json.dumps(data))
            replay = read_baseline(path)
            self.assertEqual(leaderboard(replay)['code'], 1)
            self.assertEqual(len(replay['reports'][0]['issues']), 1)
            self.assertEqual(replay['summary'][0]['maximum'], 50)
            path.write_text(json.dumps(replay))
            self.assertEqual(len(read_baseline(path)['reports'][0]['issues']), 1)
            motion.extend([50] * 17 + [40])
            path.write_text(json.dumps(data))
            ambiguous = read_baseline(path)
            self.assertEqual(leaderboard(ambiguous)['code'], 2)
            motion[-1] += .1
            path.write_text(json.dumps(data))
            self.assertEqual(leaderboard(read_baseline(path))['code'], 0)
            motion.pop()
            report['metrics'].pop(2)
            path.write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                read_baseline(path)

    def test_saved_paired_clocks_override_rounded_response_and_reject_inconsistent_timestamps(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'report.json'
            data = peers()
            report = data['reports'][0]
            report['release_clock'] = {
                'Luma': dict(input_tick_ms=4761, visible_tick_ms=4721, last_dispatch_ms=4762,
                             last_visible_ms=4722, tail_ms=40),
                'TigerVNC': dict(input_tick_ms=4761, visible_tick_ms=4551, last_dispatch_ms=4761,
                                 last_visible_ms=4551, tail_ms=210),
            }
            path.write_text(json.dumps(data))
            baseline = read_baseline(path)
            self.assertEqual(leaderboard(baseline)['code'], 0)
            clock = report['release_clock']['Luma']
            clock.update(last_dispatch_ms=4873, tail_ms=151)
            path.write_text(json.dumps(data))
            current = read_baseline(path)
            compare(current, baseline)
            self.assertEqual(leaderboard(current)['code'], 1)
            self.assertEqual(gate(current, baseline)['code'], 1)
            for invalid in (dict(tail_ms=149), dict(visible_tick_ms=4719), dict(last_visible_ms=4800, tail_ms=73)):
                with self.subTest(invalid=invalid):
                    report['release_clock']['Luma'] = dict(clock, **invalid)
                    path.write_text(json.dumps(data))
                    with self.assertRaises(ValueError):
                        read_baseline(path)

    def test_replay_rechecks_submillisecond_stalls_in_a_single_pair(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'report.json'
            report = peers()['reports'][0]
            data = document([report], 'pair')
            path.write_text(json.dumps(data))
            baseline = read_baseline(path)
            motion, _, stalls = report['metrics'][:3]
            motion['values'][:5] = [150.4] + [24.9] * 4
            stalls['count'] = 1
            path.write_text(json.dumps(data))
            current = read_baseline(path)
            compare(current, baseline)
            self.assertEqual(gate(current, baseline)['code'], 1)
            self.assertEqual(current['reports'][0]['issues'], ['Luma scroll gap > 150 ms'])

    def test_replay_rechecks_the_final_active_grid_interval(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'report.json'
            data = ci()
            grid = data['reports'][2]
            grid['command'].append('--settle-grid')
            for m in grid['metrics']:
                if m['key'] == 'motion':
                    m['values'] = [55] * 70
            first, motion, stalls = grid['metrics'][:3]
            stalls['total'] = (120 + 70 * 55 + 150) / 60000
            path.write_text(json.dumps(data))
            self.assertEqual(gate(read_baseline(path), ci=True)['code'], 0)
            motion['values'].pop()
            path.write_text(json.dumps(data))
            replay = read_baseline(path)
            self.assertEqual(gate(replay, ci=True)['code'], 1)
            path.write_text(json.dumps(replay))
            self.assertEqual(len(read_baseline(path)['reports'][2]['issues']), 1)
            for item, key, bad in ((first, 'values', [88]), (stalls, 'count', 1), (stalls, 'total', .01)):
                original = item[key]
                item[key] = bad
                path.write_text(json.dumps(data))
                with self.assertRaises(ValueError):
                    read_baseline(path)
                item[key] = original
            grid['metrics'].remove(stalls)
            path.write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                read_baseline(path)

    def test_replay_rejects_incomplete_peer_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'report.json'
            for key, bad in (('selection', []), ('novnc_quality', []), ('novnc_quality', 10),
                             ('scroll_cycles', 4), ('scroll_cycles', True), ('scroll_clock', []),
                             ('scroll_clock', 'timer'), ('scroll_clock', 'unknown'),
                             ('scroll_pane', [1]), ('scroll_pane', [848, 436, 799, 436, 101000])):
                with self.subTest(key=key, bad=bad):
                    data = peers()
                    if key == 'selection':
                        data[key] = bad
                    else:
                        for report in data['reports']:
                            report[key] = bad
                    path.write_text(json.dumps(data))
                    with self.assertRaises(ValueError):
                        read_baseline(path)

    def test_reject_malformed_units_counts_and_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'report.json'
            for key in ('probe', 'scenario', 'command', 'checkout_before', 'unit', 'count', 'duplicate',
                        'peer', 'luma_order'):
                with self.subTest(key=key):
                    current = ci()
                    first = current['reports'][0]
                    if key == 'unit':
                        first['metrics'][0]['unit'] = 's'
                        self.assertEqual(gate(current, ci=True)['code'], 2)
                    elif key == 'count':
                        current['reports'][-1]['metrics'][0]['count'] = .5
                    elif key == 'duplicate':
                        first['metrics'].append(first['metrics'][0])
                    elif key in ('peer', 'luma_order'):
                        first[key] = []
                    else:
                        del first[key]
                    path.write_text(json.dumps(current))
                    with self.assertRaises(ValueError):
                        read_baseline(path)

    def test_gate_recomputes_from_observations_and_public_summary_is_bounded(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()):
            root = Path(directory)
            baseline, updated, public = (root / name for name in ('baseline', 'updated', 'public'))
            first = ci()
            baseline.write_text(json.dumps(first))
            second = ci(70)
            second['summary'] = first['summary']
            updated.write_text(json.dumps(second))
            self.assertEqual(read_baseline(updated)['summary'][0]['value'], 70)
            with patch.object(cli, 'ROOT', root), patch.object(cli, 'run_identity', return_value={}), \
                    patch.object(cli, 'launch', side_effect=first['reports']):
                self.assertEqual(cli.main(['gate', str(baseline), str(updated)]), 1)
                self.assertEqual(cli.main(['compare', str(baseline), str(updated)]), 0)
                self.assertEqual(cli.main(['bench', 'ci', '--summary', str(public)]), 0)
            output = json.loads(public.read_text())
            self.assertEqual(output['code'], 0)
            self.assertNotIn('private', public.read_text())
            self.assertTrue(all(set(r) == {'probe', 'key', 'scope', 'stat', 'value', 'n', 'limit', 'unit', 'passed'}
                                for r in output['checks']))


class RankCommand(unittest.TestCase):
    def group(self, tag, key_ms=120):
        data = peers()
        for row in data['reports']:
            row['sha256'] = f"{tag}-{row['sha256']}"
            row['guest_background'] = 'disabled'
            for metric in row['metrics']:
                if metric['scope'] == 'TigerVNC · Luma' and metric['key'] == 'web_key':
                    metric['values'] = [key_ms] * 24
        return data

    def rank(self, *groups):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(out):
            paths = []
            for index, data in enumerate(groups):
                folder = Path(directory) / str(index)
                folder.mkdir()
                path = folder / 'report.json'
                path.write_text(json.dumps(data))
                paths.append(str(path if index % 2 else folder))
            code = cli.main(['rank', *paths, '--json'])
        return code, json.loads(out.getvalue())

    def reject(self, *groups):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            self.rank(*groups)
        self.assertEqual(error.exception.code, 2)

    @patch('harness.peer_matrix.GROUPS', (('one', 'peers'), ('two', 'peers')))
    def test_matrix_matches_standalone_rank_and_keeps_slow_groups(self):
        for ms, expected in [(121, 0), (171, 1)]:
            with self.subTest(ms=ms), tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()), \
                    redirect_stderr(io.StringIO()):
                a, b = self.group('first'), self.group('second', ms)
                root = Path(directory)
                with patch.object(cli, 'ROOT', root), patch.object(cli, 'run_identity', return_value={}), \
                        patch.object(cli, 'launch', side_effect=a['reports'] + b['reports']):
                    self.assertEqual(cli.main(['peer-matrix']), expected)
                folder, = (root / '.local/harness').glob('bench-*')
                result = json.loads((folder / 'matrix.json').read_text())
                self.assertEqual([r['code'] for r in result['groups']], [0, expected])
                self.assertEqual(result['code'], expected)
                self.assertEqual(result['rank'], self.rank(a, b)[1])
                self.assertEqual(result['rank']['ranked'], [1, 2])
                self.assertNotIn('private', json.dumps(result))
                for name in ('01-one', '02-two'):
                    for file in ('index.html', 'metrics.csv', 'targets.csv', 'report.json'):
                        self.assertTrue((folder / name / file).is_file())

    @patch('harness.peer_matrix.GROUPS', (('one', 'peers'), ('two', 'peers')))
    def test_matrix_preserves_failed_clock_evidence_that_cannot_be_a_baseline(self):
        a, b = self.group('drift'), self.group('ok')
        clock = dict(target_ms=40, intervals=119, min_ms=40, p95_ms=42, max_ms=90,
                     sample_after_release_ms=800, active_ms=5023.5)
        a['reports'][0].update(scroll_clock='paced', fixed_travel=True, scroll_cycles=1,
                               wheel_timing={'Luma': clock, 'TigerVNC': {}}, execution='failed',
                               exit_code=1, metrics=[], missing=['invalid timer duration'])
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()), \
                patch.object(cli, 'ROOT', Path(directory)), patch.object(cli, 'run_identity', return_value={}), \
                patch.object(cli, 'launch', side_effect=a['reports'] + b['reports']):
            self.assertEqual(cli.main(['peer-matrix']), 1)
            folder, = (Path(directory) / '.local/harness').glob('bench-*')
            result = json.loads((folder / 'matrix.json').read_text())
            self.assertEqual(result['code'], 1)
            self.assertEqual(result['rank']['excluded'], [1])
            self.assertEqual(result['rank']['ranked'], [2])
            with self.assertRaisesRegex(ValueError, 'drift'):
                read_baseline(folder / '01-one')

    @patch('harness.peer_matrix.GROUPS', (('one', 'peers'), ('two', 'peers')))
    def test_matrix_rejects_replacing_an_already_measured_group(self):
        def measurements():
            yield from self.group('original')['reports']
            folder, = (root / '.local/harness').glob('bench-*')
            path = folder / '01-one/report.json'
            path.write_text(json.dumps(self.group('swapped', 172)))
            yield from self.group('last')['reports']

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            root = Path(directory)
            with patch.object(cli, 'ROOT', root), patch.object(cli, 'run_identity', return_value={}), \
                    patch.object(cli, 'launch', side_effect=measurements()):
                self.assertEqual(cli.main(['peer-matrix']), 2)
            folder, = (root / '.local/harness').glob('bench-*')
            result = json.loads((folder / 'matrix.json').read_text())
            self.assertEqual(result['code'], 2)
            self.assertIsNone(result['rank'])
            self.assertIn('changed before ranking', result['error'])

    def test_rank_recomputes_ties_from_raw_samples(self):
        tied = self.group('tie', 145)
        tied['leaderboard'] = leaderboard(peers())
        code, output = self.rank(self.group('lead'), tied)
        self.assertEqual((code, output['ranked'], output['excluded']), (0, [1, 2], []))
        key, = [m for m in output['metrics'] if m['key'] == 'web_key']
        self.assertEqual((key['stat'], key['unit']), ('p95', 'ms'))
        self.assertEqual((key['leading'], key['tied'], key['behind']), (1, 1, 0))
        self.assertEqual((key['groups'], key['met']), (2, 2))
        worst = key['worst']
        self.assertEqual((worst['run'], worst['value'], worst['best'], worst['margin']),
                         (2, 145, 145, 0))
        self.assertCountEqual(worst['peers'], ['TigerVNC', 'x11vnc'])
        self.assertNotIn('cpu', {m['key'] for m in output['metrics']})

    def test_rank_keeps_slow_runs_and_minimizes_signed_margin(self):
        slow = self.group('slow', 170)
        metrics = {m['key']: m for m in slow['reports'][0]['metrics'] if m['scope'] == 'TigerVNC · Luma'}
        # Preserve the measured duration while introducing one over-budget gap.
        metrics['motion']['values'][:4] = [160, 40]
        metrics['stalls']['count'] = 1
        code, output = self.rank(self.group('near', 146), slow)
        self.assertEqual((code, output['ranked']), (0, [1, 2]))
        rows = {(r['key'], r['stat']): r for r in output['metrics']}
        key = rows['web_key', 'p95']
        self.assertEqual((key['behind'], key['met']), (2, 0))
        self.assertEqual((key['worst']['run'], key['worst']['margin']), (2, -25))
        motion = rows['motion', 'maximum']
        self.assertEqual((motion['leading'], motion['met'], motion['worst']['margin']), (2, 1, 240))

    def test_rank_excludes_whole_groups_but_retains_original_run_numbers(self):
        short, dirty, wrong, mixed = [self.group(tag) for tag in ('short', 'dirty', 'wrong', 'mixed')]
        next(m for m in short['reports'][0]['metrics'] if m['key'] == 'web_key')['values'].pop()
        for row in dirty['reports']:
            row['checkout_before']['dirty'] = row['checkout_after']['dirty'] = True
            row['missing'].append(DIRTY)
        next(m for m in wrong['reports'][0]['metrics']
             if m['key'] == 'exact' and m['scope'].endswith('Luma'))['count'] = 0
        timing_issue(mixed['reports'][0], 'slow scrolling')
        mixed['reports'][0]['issues'].append('incorrect final image')
        code, output = self.rank(short, self.group('valid'), dirty, wrong, mixed)
        self.assertEqual((code, output['ranked'], output['excluded']), (2, [2], [1, 3, 4, 5]))
        self.assertTrue(output['metrics'])
        for metric in output['metrics']:
            self.assertEqual((metric['groups'], metric['worst']['run']), (1, 2))

    def test_rank_counts_resources_only_where_measured(self):
        sway = peers(('WayVNC',))
        sway['selection'] = 'wayvnc'
        for row in sway['reports']:
            row.update(peer_resources=True, guest_background='disabled', guest_age_s={'Luma': 80, 'WayVNC': 89})
            for name in ('Luma', 'WayVNC'):
                scope = 'WayVNC · ' + name
                observe(row, 'cpu', scope, [3 if name == 'Luma' else 1], '% core')
                observe(row, 'pss', scope, [725], 'MiB')
                observe(row, 'downlink', scope, [50 if name == 'Luma' else 52], 'B/s')
        code, output = self.rank(self.group('interactive'), sway)
        self.assertEqual((code, output['ranked']), (0, [1, 2]))
        rows = {m['key']: m for m in output['metrics']}
        self.assertEqual(rows['web_key']['groups'], 2)
        for key, result in [('cpu', 'behind'), ('pss', 'tied'), ('downlink', 'leading')]:
            metric = rows[key]
            self.assertEqual((metric['groups'], metric[result], metric['worst']['run']), (1, 1, 2))
        self.assertEqual(rows['pss']['met'], 1)

    def test_rank_rejects_reused_measurements_and_unrelated_suites(self):
        first, second = self.group('first'), self.group('second')
        second['reports'][0]['sha256'] = first['reports'][0]['sha256']
        self.reject(first, second)
        self.reject(ci())

    def test_rank_rejects_mixed_revision_or_environment(self):
        first, other = self.group('first'), self.group('other')
        for row in other['reports']:
            row['checkout_before']['head'] = row['checkout_after']['head'] = 'another'
        self.reject(first, other)
        other = self.group('other')
        other['environment']['cpu'] = 'different'
        self.reject(first, other)

    def test_rank_rejects_changed_observer_across_peer_suites(self):
        sway = peers(('WayVNC',))
        sway['selection'] = 'wayvnc'
        for row in sway['reports']:
            row['verifier_sha256'] = 'different'
        self.reject(self.group('x11'), sway)

    def test_rank_checks_common_packages_with_or_without_a_desktop(self):
        bare, xfce = self.group('bare'), self.group('xfce')
        for row in xfce['reports']:
            row['peer_desktop'] = 'Xfce'
            row['packages']['xfwm4'] = '4'
        self.assertEqual(self.rank(bare, xfce)[0], 0)
        for row in xfce['reports']:
            if row['peer'] == 'TigerVNC':
                row['packages']['TigerVNC'] = '2'
        self.reject(bare, xfce)

    def test_rank_excludes_a_run_without_valid_pairs(self):
        dirty = self.group('dirty')
        dirty['reports'][0]['missing'].append('partial wheel travel')
        code, output = self.rank(dirty)
        self.assertEqual((code, output['ranked'], output['excluded'], output['metrics']), (2, [], [1], []))

    def test_rank_rejects_invalid_peer_metadata(self):
        for field in ('sha256', 'packages', 'peer_desktop'):
            with self.subTest(field=field):
                invalid = self.group('bad')
                invalid['reports'][0][field] = ['invalid']
                self.reject(invalid)
