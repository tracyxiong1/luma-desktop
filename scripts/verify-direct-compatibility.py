#!/usr/bin/env python3
"""Run the serial Headless HD compatibility checks on one named devbox release."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import tempfile

from releasectl import Releases
from remote_measurement import check_viewer
from validation import record_bundle_seal, run_bundle_cases, verification_root

ROOT = Path(__file__).resolve().parents[1]
CHROMIUM = Path('/usr/lib/chromium/chromium')
SCOPE = 'Headless HD daily compatibility only'
# The audio verifier predates the verification/ directory.
SCENARIOS = {
    'recovery': ('verify-direct-recovery.py', 't13-', ()),
    'transfer': ('verify-direct-transfer.py', 'direct-transfer-', ()),
    'files': ('verify-direct-files.py', 'direct-files-', ()),
    'cancel': ('verify-direct-cancel.py', 'direct-cancel-', ()),
    'ime': ('verify-ime-focus.py', 'ime-focus-', ('--profile', 'release', '--direct-desktop',
                                                '--cycles', '32', '--reconnect-preedit')),
    'audio': ('verify-remote-audio.py', 'remote-audio-', ('--direct-desktop',)),
    'microphone': ('verify-remote-microphone.py', 'remote-microphone-', ('--direct-desktop', '--dpr', '2')),
}
CASES = {f'{browser}-{task}': (browser, task) for task in SCENARIOS
         for browser in ('chromium', 'firefox') if task != 'cancel' or browser == 'chromium'}


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def command(key, binary):
    browser, task = CASES[key]
    script, _, flags = SCENARIOS[task]
    if task == 'recovery':
        flags += ('--browser', browser)
    if browser == 'firefox' or task in ('recovery', 'ime'):
        flags += (f'--{browser}-executable', str(binary))
    return key, script, flags


def result_path(log, task, seen):
    parent = ROOT/'.local' if task == 'audio' else ROOT/'.local/verification'
    return verified_path(log, parent, SCENARIOS[task][1], seen)


def verified_path(log, parent, prefix, seen):
    root = parent.resolve(strict=True)
    locations = set()
    for line in log.read_text(errors='replace').splitlines():
        if line.startswith('/') and len(line) <= 1024 and '\0' not in line:
            path = Path(line)
            if path.parent in (parent, root) and path.name.startswith(prefix):
                locations.add(root/path.name)
    if len(locations) != 1:
        raise ValueError('missing or ambiguous report')
    run, = locations
    if run in seen or run.is_symlink() or (run/'result.json').is_symlink():
        raise ValueError('unexpected report path')
    seen.add(run)
    return run/'result.json'


def recovery_viewers(case):
    """Replay the complete recovery path, including the second compositor generation."""
    assert not case.get('held_key_recovery'), 'held-key diagnostics change the recovery workload'
    checks = case['checks']
    steps = ('initial', 'original_page', 'gateway', 'shell', 'stalled_lock', 'core')
    assert set(checks) == {*steps, 'exporter_blocked'}
    assert 'held_key_events' not in checks['original_page']
    initial = checks['initial']
    assert initial['core_sha256'] == checks['core']['core_sha256']
    assert initial['capture'] == checks['core']['capture']
    assert initial['backend']['kind'] == checks['core']['backend']['kind'] == 'headless'

    def ordered(step, *keys):
        previous = 0
        for key in keys:
            value = step[key + '_ms']
            assert type(value) in (int, float) and previous <= value < float('inf')
            previous = value

    viewers = []
    prior = None
    for name in steps:
        step = checks[name]
        assert {'pid', 'id', 'window_generation'} <= step['notes'].keys()
        if name != 'core':
            assert step['notes'] == initial['notes']
        if name == 'shell':
            # The Shell restarts inside the same viewer connection.
            ordered(step, 'detected', 'ready', 'notes_frame', 'notes_input')
            continue
        assert step['viewer']['dpr'] == case['dpr'] and step['encoding'] == 'tight'
        viewers.append(step['viewer'])
        lease = step['lease']
        for key in ('owner_generation', 'lease_generation', 'terminal_count'):
            assert type(lease[key]) is int and lease[key] >= (0 if key == 'terminal_count' else 1)
        if name in ('original_page', 'stalled_lock'):
            assert step['original_page'] is True
        if name in ('gateway', 'core'):
            assert step['old_token_status'] == 403 and step['old_cookie_status'] == 401
        # A fresh compositor owns a new counter sequence.
        if prior and name != 'core':
            assert lease['lease_generation'] > prior['lease_generation']
            assert lease['terminal_count'] == prior['terminal_count'] + 1
            if name == 'gateway':
                assert lease['owner_generation'] > prior['owner_generation']
            else:
                assert lease['owner_generation'] == prior['owner_generation']
        prior = lease
        locked = ('protected_frame', 'locker_frame', 'unlocked') if name in ('stalled_lock', 'core') else ()
        ordered(step, 'connected', *locked, 'notes_frame', 'notes_input')

    blocked = checks['exporter_blocked']
    assert blocked['status'] == 'source_blocked'
    ordered(blocked, 'blocked', 'restart_refused')
    return viewers


def observation(key, raw, bundle, driver_sha, browser_sha):
    browser, task = CASES[key]
    script = SCENARIOS[task][0]
    assert raw['passed'] is True
    reported_sha = raw['driver_sha256'][script] if task == 'files' else raw['verifier_sha256']
    assert reported_sha == driver_sha
    installed = raw.get('installed_bundle') or raw.get('bundle') or raw
    assert installed.get('sealed_after_run', raw.get('sealed_after_run')) is True
    if task != 'recovery':
        assert installed['name'] == bundle['name']
    assert installed['commit'] == bundle['commit']
    payload = installed.get('payload_sha256', installed.get('payload', {}).get('sha256'))
    assert payload == bundle['payload']['sha256']

    data = raw
    if task == 'recovery':
        case, = raw['cases']
        assert case['passed'] is True and case['dpr'] == 2 and raw['mode'] == 'hd'
        kind, version, binary = case['browser'], case['version'], case['browser_sha256']
        viewers = recovery_viewers(case)
        data = case['checks']['initial']
    elif task == 'ime':
        assert raw['mode'] == 'hd' and raw['reconnect_preedit'] is True
        assert len(raw['cycles']) == 32
        kind, version, binary = raw['browser_engine'], raw['browser'], raw['browser_executable_sha256']
        viewers = [raw['viewer']]
        generation = 0
        for index, cycle in enumerate(raw['cycles']):
            assert cycle['passed'] is True and cycle['cycle'] == index
            step = cycle['preedit_reconnect']
            assert step['method'] == ('reload' if index % 4 in (1, 2) else 'disconnect')
            assert type(step['lease_generation']) is int and step['lease_generation'] > generation
            generation = step['lease_generation']
            assert step['viewer']['dpr'] == cycle['dpr'] == (1 if index % 2 else 2)
            viewers.append(step['viewer'])
    elif task in ('audio', 'microphone'):
        data = raw['direct_desktop']
        info = data['browser']
        kind, version, binary = info['kind'], info['version'], info['sha256']
        viewers = [c['viewer'] for c in data['connections']]
    elif task == 'files':
        info = raw['browser']
        assert info['kind'] == ('system-chromium' if browser == 'chromium' else 'firefox-fixture')
        assert raw['same_window'] is True and raw['stale_lease_denied'] is True
        kind, version, binary = browser, info['version'], info['sha256']
        viewers = [raw[k]['viewer'] for k in ('initial', 'reconnected')]
    elif task == 'cancel':
        info = raw['browser']
        kind, version, binary = info['name'], info['version'], info['sha256']
        viewers = [raw[k]['viewer'] for k in ('connection', 'final_connection')]
    else:
        kind, version, binary = raw['browser'], raw['version'], raw['browser_sha256']
        viewers = [raw['connection']['viewer']]

    assert kind == browser and version
    assert binary == browser_sha
    core = data.get('core_sha256', raw.get('running_core_sha256', raw.get('compositor_sha256')))
    assert core == bundle['core_sha256']
    backend = data.get('host_backend') or (data.get('render_backend') or data['backend'])['kind']
    capture = data['capture']
    assert backend == capture['backend'] == 'headless' and capture['kind'] == 'headless-capture'
    assert capture['sha256'] == bundle['capture_sha256']
    assert viewers
    for view in viewers:
        state = view.copy()
        assert state.pop('mode') == 'hd'
        handshake = state.pop('handshake')
        check_viewer('hd', state, [handshake])
    return dict(browser=kind, version=version, browser_sha256=binary, backend=backend, mode='hd',
                viewer_records=len(viewers), capture_sha256=capture['sha256'], core_sha256=core)


def inspect_case(row, report, bundle, inputs, seen):
    key = row['case']
    browser, task = CASES[key]
    row['passed'] = False
    try:
        log = report/row['log']
        row['log_sha256'] = digest(log)
        child = result_path(log, task, seen)
        row['result'] = str(child)
        body = child.read_bytes()
        row['result_sha256'] = hashlib.sha256(body).hexdigest()
        raw = json.loads(body)
        row['child_passed'] = raw['passed'] is True
        if not row['child_passed']:
            return
        if task == 'recovery':
            assert raw['source_sha256']['validation_browser.py'] == digest(ROOT/'scripts/validation_browser.py')
        row['observed'] = observation(key, raw, bundle, row['verifier_sha256'], inputs[browser]['sha256'])
        row['passed'] = row['exit_code'] == 0
    except (OSError, ValueError, KeyError, TypeError, AssertionError, AttributeError) as error:
        # Do not mirror raw browser diagnostics, service URLs or input into the index.
        row['evidence_error'] = type(error).__name__


def selection(requested, previous, bundle):
    if previous is None:
        return set(requested or CASES), None
    path = previous.resolve(strict=True)/'result.json'
    body = path.read_bytes()
    prior = json.loads(body)
    if prior['scope'] != SCOPE or prior['bundle'] != bundle:
        raise ValueError('the prior report must describe the same named HD release')
    available = {row['case']: row['passed'] for row in prior['cases']}
    selected = set(requested or [k for k, passed in available.items() if not passed])
    if not selected or not selected <= available.keys() or not selected <= CASES.keys():
        raise ValueError('select at least one case present in the prior report')
    return selected, dict(report=str(path), sha256=hashlib.sha256(body).hexdigest())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', required=True, nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--firefox-executable', type=Path, help='Playwright Firefox fixture, required for Firefox cases')
    parser.add_argument('--case', choices=CASES, action='append')
    parser.add_argument('--report', type=Path, help='new report directory')
    parser.add_argument('--recheck-of', type=Path, help='prior report directory, defaults to its failed cases')
    args = parser.parse_args()
    if not __debug__:
        parser.error('assertions required')
    store, name = args.installed_bundle
    releases = Releases(Path(store))
    with releases.use_bundle(name) as (_, product, manifest, _):
        capture = manifest.get('remote', {}).get('headless_capture_sha256')
        if manifest['profile'] != 'release' or not capture:
            parser.error('a release with the Headless capture runtime is required')
        bundle = dict(name=name, commit=manifest['commit'], profile='release', payload=manifest['payload'],
                      capture_sha256=capture, core_sha256=digest(product/'target/release/luma-compositor'))
        try:
            selected, prior = selection(args.case, args.recheck_of, bundle)
        except (ValueError, OSError, KeyError) as error:
            parser.error(str(error))
        inputs = {}
        for kind in sorted({CASES[key][0] for key in selected}):
            file = args.firefox_executable if kind == 'firefox' else CHROMIUM
            if not file or not file.is_file() or not os.access(file, os.X_OK):
                parser.error(f'expected an executable for {kind}')
            inputs[kind] = dict(path=str(file.resolve()), sha256=digest(file),
                                source='system' if kind == 'chromium' else 'Playwright fixture')
        root = verification_root(ROOT)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if args.report:
            report = args.report.resolve()
            report.mkdir(mode=0o700, parents=True)
        else:
            report = Path(tempfile.mkdtemp(prefix='hd-compatibility-', dir=root))
        print(report, flush=True)
        seen = {path for parent in (root, (ROOT/'.local').resolve()) for path in parent.iterdir()}
        result = dict(scope=SCOPE, passed=False, complete_suite=False, jobs=1,
                      selected=[k for k in CASES if k in selected], omitted=[k for k in CASES if k not in selected],
                      bundle=bundle, inputs=inputs, recheck_of=prior, driver_sha256=digest(Path(__file__)),
                      cases=[], exclusions=['M1–M5 matrix', 'click budget', 'default switch', 'Orca',
                                            'system Firefox', 'Firefox focus cancellation', 'shaped microphone'])
        for key, (kind, _) in CASES.items():
            if key not in selected:
                continue
            case = command(key, inputs[kind]['path'])
            row, = run_bundle_cases(report, ('--installed-bundle', str(releases.store), name), [case])
            inspect_case(row, report, bundle, inputs, seen)
            result['cases'].append(row)
            (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        record_bundle_seal(result, releases.store, name, product, manifest)
        result['complete_suite'] = selected == CASES.keys()
        result['failed'] = [row['case'] for row in result['cases'] if not row['passed']]
        try:
            result['inputs_unchanged'] = all(digest(Path(item['path'])) == item['sha256'] for item in inputs.values())
        except OSError:
            result['inputs_unchanged'] = False
        result['passed'] = (result['sealed_after_run'] and result['inputs_unchanged']
                            and not result['failed'])
        (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
