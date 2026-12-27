#!/usr/bin/env python3
"""Cross-check the five devbox reports. Selected reruns never replace the full run."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import runpy


MILESTONES = ('m1', 'm2', 'm3', 'm4', 'm5')
DRIVERS = {stage: runpy.run_path(str(Path(__file__).with_name(f'verify-{stage}-software.py')))
           for stage in MILESTONES}
M4 = DRIVERS['m4']


def expected_cases(stage, bundle, *, inputs=None, fixture=None, store=None):
    """Rebuild the driver's plan offline. Selected reruns only need the names and scripts."""
    driver = DRIVERS[stage]

    def input_path(name, digest='sha256'):
        if inputs is None:
            return ''
        record = inputs.get(name)
        if (not isinstance(record, dict) or not isinstance(record.get('path'), str)
                or not Path(record['path']).is_absolute() or not valid_digest(record.get(digest))):
            raise ValueError(f'{stage} has an invalid {name} input')
        return record['path']

    bundled = 'chromium' in bundle
    if bundled and store is not None:
        chromium = str(Path(store)/'versions'/bundle['name']/M4['CHROMIUM_RUNTIME']/'chrome')
    else:
        chromium = None
    if stage == 'm1':
        lanes = driver['case_lanes'](bundle, chromium=chromium if bundled else input_path('chromium'),
                                     electron=input_path('electron'), firefox=input_path('firefox'),
                                     gesture_host=input_path('gesture_host'), interactions=True, xwayland_drag=True)
    elif stage == 'm2':
        lanes = (driver['IDLE_CASES'], *driver['case_lanes'](fixture), driver['overview_cases']())
    elif stage == 'm3':
        lanes = driver['case_lanes'](fixture)
    elif stage == 'm4':
        firefox = ('--firefox-executable', input_path('firefox'))
        if inputs is not None and 'firefox_system' in inputs:
            native = (*firefox, '--system-firefox-executable', input_path('firefox_system'))
        else:
            native = ('--firefox-executable', input_path('firefox_native'), '--native-tab-visibility')
        orca = ('--bundled-orca',)
        if inputs is not None:
            path = input_path('orca', 'entry_sha256')
            origin = inputs['orca']['source']
            if origin == 'external':
                orca = ('--orca-runtime', path)
            elif origin != 'bundle':
                raise ValueError('Unknown Orca runtime')
        browser = ('--chromium-executable', chromium) if bundled else ()
        lanes = driver['case_lanes'](firefox, native, browser, orca)
    else:
        lanes = driver['case_lanes']()
    expected = {}
    for lane in lanes:
        for key, verifier, options in lane:
            if key in expected:
                raise ValueError(f'{stage} has a duplicate case in the driver: {key}')
            expected[key] = verifier, tuple(options)
    return expected


def full_plan(stage, bundle, report):
    # M2/M3 optionally repeat the same resolved fixture path across cases.
    # Recreate the lane with that value so that even a single omitted flag fails.
    fixture = None
    commands = [row['command'] for row in report['cases']]
    if any(not isinstance(cmd, list) or len(cmd) < 6 for cmd in commands):
        raise ValueError(f'{stage} has an incomplete command')
    if stage in ('m2', 'm3'):
        for command in commands:
            if '--flatpak-fixture' in command:
                fixture = command[command.index('--flatpak-fixture') + 1]
                if not Path(fixture).is_absolute():
                    raise ValueError(f'{stage} has an invalid Flatpak fixture path')
                break
    inputs = None
    if stage in ('m1', 'm4'):
        inputs = report.get('inputs')
        if not isinstance(inputs, dict):
            raise ValueError(f'{stage} is missing executable inputs')
    store = commands[0][-2] if commands else None
    return expected_cases(stage, bundle, inputs=inputs, fixture=fixture, store=store)


def valid_digest(value):
    return isinstance(value, str) and len(value) == 64 and all(c in '0123456789abcdef' for c in value)


def checked_cases(report, stage, bundle, *, full):
    if not report['scope'].startswith(stage.upper() + ' ') or report['bundle'] != bundle:
        raise ValueError(f'{stage} report belongs to another milestone or bundle')
    if report['sealed_after_run'] is not True:
        raise ValueError(f'{stage} bundle did not pass its final seal check')
    if full:
        flag = 'complete_software_matrix' if stage == 'm4' else 'complete_matrix'
        extras = {'m1': ('interaction_regressions', 'xwayland_drag_regressions'),
                  'm2': ('overview_regressions',)}
        if any(report.get(key) is not True for key in (flag, *extras.get(stage, ()))):
            raise ValueError(f'{stage} has incomplete devbox coverage')
    expected = full_plan(stage, bundle, report) if full else expected_cases(stage, bundle)
    cases = {}
    for case in report['cases']:
        name = case['case']
        if (not name or Path(name).name != name or name in cases or case['log'] != name + '.log'
                or type(case['exit_code']) is not int):
            raise ValueError(f'{stage} has an invalid or duplicate case')
        command = case['command']
        if (not isinstance(command, list) or len(command) < 6 or command[1] != '-B' or name not in expected
                or Path(command[2]).name != expected[name][0]
                or command[-3] != '--installed-bundle' or command[-1] != bundle['name']):
            raise ValueError(f'{stage}/{name} has an unexpected verifier or release')
        if full and tuple(command[3:-3]) != expected[name][1]:
            raise ValueError(f'{stage}/{name} does not match the required options')
        if not valid_digest(case.get('verifier_sha256')):
            raise ValueError(f'{stage}/{name} has an invalid verifier digest')
        cases[name] = case
    if not cases:
        raise ValueError(f'{stage} has no functional cases')
    if full and (missing := expected.keys() - cases.keys()):
        raise ValueError(f'{stage} is missing cases: {", ".join(sorted(missing))}')
    return cases


def observed_hosts(log, local, bundle):
    """Only count observed backends. A browser, client or verifier name is insufficient."""
    hosts = set()
    verification = (local/'verification').resolve()
    for line in log.read_text(errors='replace').splitlines():
        if line.startswith('{') and '"host_backend"' in line:
            try:
                summary = json.loads(line)
            except ValueError:
                continue
            observed = summary.get('bundle') or {}
            if all(observed.get(key) == bundle[key] for key in ('name', 'commit', 'payload')):
                hosts.add(summary['host_backend'])
        if not line.startswith('/') or len(line) > 512 or '\0' in line:
            continue
        run = Path(line)
        if run.name == 'result.json':
            run = run.parent
        if not run.name or not (run.parent.name == 'verification' or
                                (run.parent.name == '.local' and run.name.startswith('remote-'))):
            continue
        run = run.resolve()
        if run.parent not in (verification, local):
            continue
        for pattern in ('session.json', '*/session.json', '*/*/session.json'):
            for path in run.glob(pattern):
                if path.resolve().is_relative_to(run) and path.is_file():
                    hosts.add(json.loads(path.read_bytes()).get('host_backend'))
    return sorted(hosts & {'x11', 'wayland', 'headless'})


def replay_clicks(directory, report):
    """Replay both browsers and both loss levels against the original window-pixel samples."""
    records = report['latency']
    expected = {(browser, loss) for browser in ('chromium', 'firefox') for loss in (0, 1)}
    if (len(records) != len(expected) or report['latency_mode'] != 'hd'
            or report['devbox_budget_ms'] != M4['LATENCY_BUDGET_MS']):
        raise ValueError('Expected the full HD latency matrix')
    result = {}
    for record in records:
        browser, loss = record['browser'], record['tcp_loss_percent']
        if type(loss) is not int or (browser, loss) not in expected:
            raise ValueError('Unexpected or duplicate latency measurement')
        expected.remove((browser, loss))
        key = f'{browser}-latency-loss-{loss}'
        path = directory/key/'result.json'
        data = path.read_bytes()
        if (record['case'] != key or record['latency_mode'] != 'hd' or record['exit_code'] != 0
                or hashlib.sha256(data).hexdigest() != record['report_sha256']):
            raise ValueError(f'{key} report mismatch')
        valid, samples = M4['latency_result'](json.loads(data), report['bundle'], loss, browser, 'hd')
        if not valid or record['valid'] is not True or record['observations'] != samples:
            raise ValueError(f'{key} does not match its raw observations')
        result[key] = {row['link']: row['p95_ms'] for row in samples}
        if not loss and record['devbox_budget_met'] is not (result[key]['rtt20-50mbps'] <= M4['LATENCY_BUDGET_MS']):
            raise ValueError(f'{key} budget mismatch')
    budget = M4['click_budget'](records)
    if budget is None or report['devbox_budget_met'] is not budget:
        raise ValueError('HD click budget differs from the browser results')
    return dict(devbox_budget_met=budget, p95_ms=result)


def case_changes(first, case):
    # Native and remote cases often share a script. Compare their options
    # independently of interpreter, script and installation locations.
    changes = []
    if first['verifier_sha256'] != case['verifier_sha256']:
        changes.append('verifier')
    if first['command'][3:-3] != case['command'][3:-3]:
        changes.append('options')
    return changes


def measurement_identity(record, bundle):
    """Ignore only the interpreter, tree, report and installation locations."""
    command = record['command']
    if (not valid_digest(record.get('verifier_sha256')) or not isinstance(command, list) or len(command) < 8
            or Path(command[2]).name != 'measure-latency.py'
            or command[-5] != '--report-dir' or Path(command[-4]).name != record['case']
            or command[-3] != '--installed-bundle' or command[-1] != bundle['name']):
        raise ValueError('Unexpected M4 measurement command')
    return record['verifier_sha256'], command[3:-5]


def m4_repeat(path, original, report, cases):
    """The HD gate requires a full, passing M4 run and its own click samples."""
    if (not valid_digest(report.get('matrix_sha256')) or report['matrix_sha256'] != original['matrix_sha256']
            or report['inputs'] != original['inputs']):
        raise ValueError('M4 repeat used a different driver or browser and accessibility inputs')
    clicks = replay_clicks(path, report)
    for row in original['cases']:
        other = cases[row['case']]
        if case_changes(row, other):
            raise ValueError(f"M4 repeat changed {row['case']}")

    def measurements(run):
        return {row['case']: measurement_identity(row, run['bundle']) for row in run['latency']}

    if measurements(original) != measurements(report):
        raise ValueError('M4 repeat changed its latency verifier or measurement options')
    failed = sorted(name for name, row in cases.items() if row['exit_code'])
    passed = report['passed'] is True and not failed
    return dict(report=path.name, total=len(cases), failed=failed, passed=passed, clicks=clicks,
                gate_met=passed and clicks['devbox_budget_met'])


def summarize(directory, local, rechecks):
    original = {stage: json.loads((directory/stage/'result.json').read_bytes()) for stage in MILESTONES}
    bundle = original['m1']['bundle']
    summary = {key: bundle[key] for key in ('name', 'commit', 'profile', 'payload')}
    stages = summary['stages'] = {}
    first_runs = {}
    for stage, report in original.items():
        cases = checked_cases(report, stage, bundle, full=True)
        first_runs[stage] = cases
        failed = sorted(k for k, v in cases.items() if v['exit_code'])
        hosts = {k: observed_hosts(directory/stage/v['log'], local, bundle) for k, v in cases.items()}
        counts = Counter('+'.join(values) or 'unknown' for values in hosts.values())
        stages[stage] = dict(passed=report['passed'] is True and not failed, total=len(cases),
                             failed=failed, host_counts=counts, hosts=hosts, rechecks={})
    seen = {(directory/stage/'result.json').resolve() for stage in MILESTONES}
    for path in rechecks:
        evidence = (path/'result.json').resolve()
        if evidence in seen:
            raise ValueError(f'Repeated report directory: {path}')
        seen.add(evidence)
        report = json.loads(evidence.read_bytes())
        stage = report['scope'].split()[0].lower()
        current = stages[stage]
        full_m4 = stage == 'm4' and report.get('complete_software_matrix') is True
        cases = checked_cases(report, stage, bundle, full=full_m4)
        if full_m4:
            repeat = m4_repeat(path, original[stage], report, cases)
            current.setdefault('full_repeats', []).append(repeat)
        for name, case in cases.items():
            if name not in current['hosts']:
                raise ValueError(f'Recheck outside original scope: {stage}/{name}')
            first = first_runs[stage][name]
            run = dict(report=path.name, exit_code=case['exit_code'], verifier_sha256=case['verifier_sha256'])
            changes = case_changes(first, case)
            if changes:
                run['changes'] = changes
            current['rechecks'].setdefault(name, []).append(run)
    for group in stages.values():
        group['without_passing_recheck'] = [
            key for key in group['failed'] if not any(
                item['exit_code'] == 0 and not item.get('changes') for item in group['rechecks'].get(key, ()))]
    summary['clicks'] = replay_clicks(directory/'m4', original['m4'])
    if 'full_repeats' in stages['m4']:
        summary['first_m4_gate_met'] = stages['m4']['passed'] and summary['clicks']['devbox_budget_met']
    summary['functional_cases'] = sum(s['total'] for s in stages.values())
    summary['functional_failures'] = sum(len(s['failed']) for s in stages.values())
    summary['passed'] = all(s['passed'] for s in stages.values()) and summary['clicks']['devbox_budget_met']
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path, help='parent of the m1 through m5 report directories')
    parser.add_argument('--local', type=Path, default=Path(__file__).resolve().parents[1]/'.local',
                        help='harness .local directory containing the original session records')
    parser.add_argument('--recheck', type=Path, action='append', default=[],
                        help='selected case or complete M4 repeat directory (kept separate from the first run)')
    args = parser.parse_args()
    try:
        report = summarize(args.directory, args.local.resolve(), args.recheck)
    except (KeyError, IndexError, TypeError, ValueError, OSError) as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2))
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
