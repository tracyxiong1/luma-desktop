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


def expected_drivers(stage, bundle):
    """Rebuild case identities from this release's lanes, without opening any executables."""
    driver = DRIVERS[stage]
    if stage == 'm1':
        lanes = driver['case_lanes'](bundle, chromium=None, electron=None, firefox=None, gesture_host=None,
                                     interactions=True, xwayland_drag=True)
    elif stage == 'm2':
        lanes = (driver['IDLE_CASES'], *driver['case_lanes'](), driver['overview_cases']())
    elif stage == 'm4':
        lanes = driver['case_lanes']((), (), (), ())
    else:
        lanes = driver['case_lanes']()
    expected = {}
    for lane in lanes:
        for key, verifier, _ in lane:
            if key in expected:
                raise ValueError(f'{stage} has a duplicate case in the driver: {key}')
            expected[key] = verifier
    return expected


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
    expected = expected_drivers(stage, bundle)
    cases = {}
    for case in report['cases']:
        name = case['case']
        if (not name or Path(name).name != name or name in cases or case['log'] != name + '.log'
                or type(case['exit_code']) is not int):
            raise ValueError(f'{stage} has an invalid or duplicate case')
        command = case['command']
        if (not isinstance(command, list) or len(command) < 6 or Path(command[2]).name != expected.get(name)
                or command[-3] != '--installed-bundle' or command[-1] != bundle['name']):
            raise ValueError(f'{stage}/{name} has an unexpected verifier or release')
        digest = case.get('verifier_sha256')
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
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
    for path in rechecks:
        report = json.loads((path/'result.json').read_bytes())
        stage = report['scope'].split()[0].lower()
        current = stages[stage]
        for name, case in checked_cases(report, stage, bundle, full=False).items():
            if name not in current['hosts']:
                raise ValueError(f'Recheck outside original scope: {stage}/{name}')
            first = first_runs[stage][name]
            run = dict(report=path.name, exit_code=case['exit_code'], verifier_sha256=case['verifier_sha256'])
            changes = []
            if first['verifier_sha256'] != case['verifier_sha256']:
                changes.append('verifier')
            # Native and remote cases often share a script. Compare its options
            # independently of interpreter, script and installation locations.
            if first['command'][3:-3] != case['command'][3:-3]:
                changes.append('options')
            if changes:
                run['changes'] = changes
            current['rechecks'].setdefault(name, []).append(run)
    for group in stages.values():
        group['without_passing_recheck'] = [
            key for key in group['failed'] if not any(
                item['exit_code'] == 0 and not item.get('changes') for item in group['rechecks'].get(key, ()))]
    summary['clicks'] = replay_clicks(directory/'m4', original['m4'])
    summary['functional_cases'] = sum(s['total'] for s in stages.values())
    summary['functional_failures'] = sum(len(s['failed']) for s in stages.values())
    summary['passed'] = all(s['passed'] for s in stages.values()) and summary['clicks']['devbox_budget_met']
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path, help='parent of the m1 through m5 report directories')
    parser.add_argument('--local', type=Path, default=Path(__file__).resolve().parents[1]/'.local',
                        help='harness .local directory containing the original session records')
    parser.add_argument('--recheck', type=Path, action='append', default=[], help='selected case report directory')
    args = parser.parse_args()
    try:
        report = summarize(args.directory, args.local.resolve(), args.recheck)
    except (KeyError, IndexError, TypeError, ValueError, OSError) as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2))
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
