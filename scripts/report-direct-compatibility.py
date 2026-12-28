#!/usr/bin/env python3
"""Replay HD daily, recovery and rollback evidence from a single release, offline."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy

import validation_profile_roundtrip as profiles

SUITE = runpy.run_path(str(Path(__file__).with_name('verify-direct-compatibility.py')))
DIGEST = SUITE['digest']
GROUPS = {
    'control-channel': ('capture-channel-', 'verify-capture-channel.py'),
    'retire-pull': ('capture-channel-', 'verify-capture-channel.py'),
    't13-hd1': ('t13-', 'verify-direct-recovery.py'),
    't13-hd2': ('t13-', 'verify-direct-recovery.py'),
    't14-back': ('t14-appearance-', 'verify-appearance-rollback.py'),
    't16-headless': ('t16-', 'verify-exporter-recovery.py'),
}


def read(path):
    # Only emit the identity and selected counters. The full reports contain
    # local paths, session details and data from the private test profiles.
    body = path.read_bytes()
    record = json.loads(body)
    assert record['passed'] is True
    return record, dict(run=path.parent.name, sha256=hashlib.sha256(body).hexdigest())


def check_daily(directory, local, seen):
    report, identity = read(directory/'result.json')
    assert report['scope'] == SUITE['SCOPE'] and report['complete_suite'] is True
    assert report['sealed_after_run'] is True and report['inputs_unchanged'] is True
    assert report['recheck_of'] is None and report['failed'] == report['omitted'] == []
    assert report['jobs'] == 1 and report['driver_sha256'] == DIGEST(local.parent/'scripts/verify-direct-compatibility.py')
    assert report['selected'] == list(SUITE['CASES']) == [row['case'] for row in report['cases']]
    bundle, browsers, cases = report['bundle'], {}, []
    assert bundle['profile'] == 'release'
    for row in report['cases']:
        key = row['case']
        browser, task = SUITE['CASES'][key]
        binary = report['inputs'][browser]
        if browser == 'chromium':
            assert binary['source'] == 'system' and Path(binary['path']) == SUITE['CHROMIUM']
        else:
            assert binary['source'] == 'Playwright fixture'
        _, name, flags = SUITE['command'](key, binary['path'])
        cmd = row['command']
        assert Path(cmd[2]).name == name and cmd[3:-3] == list(flags)
        assert cmd[-3] == '--installed-bundle' and cmd[-1] == bundle['name']
        assert row['passed'] is row['child_passed'] is True and row['exit_code'] == 0
        assert row['log'] == key + '.log'
        log = directory/row['log']
        assert not log.is_symlink() and DIGEST(log) == row['log_sha256']
        root = local if task == 'audio' else local/'verification'
        path = SUITE['verified_path'](log, root, SUITE['SCENARIOS'][task][1], seen)
        child, evidence = read(path)
        assert str(path) == row['result'] and evidence['sha256'] == row['result_sha256']
        driver = DIGEST(local.parent/'scripts'/name)
        assert row['verifier_sha256'] == driver
        if task == 'recovery':
            check_helper(child, local.parent/'scripts/validation_browser.py')
        obs = SUITE['observation'](key, child, bundle, driver, binary['sha256'])
        assert obs == row['observed']
        version = dict(version=obs['version'], sha256=obs['browser_sha256'])
        assert browsers.setdefault(browser, version) == version
        cases.append(dict(case=key, **evidence, viewer_records=obs['viewer_records']))
    identity.update(scope=report['scope'], exclusions=report['exclusions'])
    return dict(bundle=bundle, browsers=browsers, daily=identity, cases=cases)


def check_helper(record, helper):
    # Historical drivers predate the shared helper. Their T14 and T16 runs
    # establish versions only. Never silently drop a recorded fingerprint.
    sources = record.get('source_sha256', {})
    if helper.exists() or helper.name in sources:
        assert sources[helper.name] == DIGEST(helper)
        return True
    return False


def rollback(raw, bundle):
    current = bundle['name']
    old, = set(raw['bundles']) - {current}
    candidate = raw['bundles'][current]
    assert candidate['commit'] == bundle['commit'] and candidate['payload'] == bundle['payload']
    assert candidate['remote']['headless_capture_sha256'] == bundle['capture_sha256']
    assert raw['bundles'][old]['commit'] == 'bc8400fdf3e3f2d24f989c766018c9d00955f9b3'
    phases = ('compatibility', 'first', 'readonly', 'return-readonly', 'edited', 'return-edited')
    sessions = raw['sessions']
    extended = raw.get('profile_roundtrip', False)
    assert type(extended) is bool and extended == ('profile_checks' in raw)
    if extended:
        phases = ('legacy', *phases)
        profiles.check_evidence(raw, phases)
        sessions = sessions[1:]
    for phase, session in zip(phases, raw['sessions'], strict=True):
        active, previous = (old, current) if phase in ('readonly', 'edited') else (current, old)
        if phase == 'legacy':
            active, previous = old, None
            assert session['saved'] == dict(version=1, scheme='dark', reduce_motion=False)
        elif extended and phase != 'compatibility':
            assert session['saved']['scheme'] == 'dark'
        assert (session['phase'], session['active'], session['previous']) == (phase, active, previous)
        direct = active == current and phase != 'compatibility'
        assert session['profile_released'] is True and session['hd'] is (True if direct else None)
        expected = ('--direct-desktop', 'headless', 2) if direct else ('--with-remote', 'x11', 1)
        assert (session['mode'], session['backend'], session['dpr']) == expected
        exporter = 'headless_capture_sha256' if direct else 'exporter_sha256'
        assert session['exporter_sha256'] == raw['bundles'][active]['remote'][exporter]
    initial = sessions[1]['saved']
    assert initial['dock_indicators'] is False and initial['reduce_motion'] is False
    assert set(raw['roundtrips']) == {'readonly', 'edited'}
    for key, edited, index in (('readonly', False, 3), ('edited', True, 5)):
        trip = raw['roundtrips'][key]
        assert trip['document_preserved'] is True and trip['merged'] == (['reduce_motion'] if edited else [])
        assert trip['appearance'] == sessions[index]['saved'] == dict(initial, reduce_motion=edited)
    return dict(previous=old, sessions=len(phases), edited_fields=['reduce_motion'])

def exporter(case, capture):
    steps = case['checks']
    if case['browser'] == 'socket_failure':
        assert case['capture'] == capture and steps['socket_preserved'] is True
        failure = steps['socket_identity']
        assert failure['error'] == 'socket_identity_mismatch' and failure['replacements'] == 0
        assert 0 <= failure['blocked_ms'] <= failure['restart_refused_ms']
        return
    limit = steps['restart_limit']
    assert limit['error'] == 'restart_limit' and limit['replacements'] == 2
    assert 0 <= limit['blocked_ms'] <= limit['restart_refused_ms']
    assert steps['original_page']['original_page'] is True
    for index, name in enumerate(('active_replacement', 'locked_replacement'), 1):
        step = steps[name]
        assert step['capture'] == capture and step['replacements'] == index
        assert step['stale_source_rejected'] is True and step['late_write_bytes'] > 0
        assert step['frame_generation'] > 0
    assert (steps['active_replacement']['frame_generation'] < steps['original_page']['frame_generation']
            < steps['gateway']['frame_generation'])
    locked = steps['locked_replacement']
    assert 0 <= locked['protected_frame_ms'] <= locked['locker_frame_ms'] <= locked['unlocked_ms'] <= locked['notes_frame_ms']
    for name in ('active_replacement', 'locked_replacement', 'gateway'):
        assert (steps[name]['old_token_status'], steps[name]['old_cookie_status']) == (403, 401)
    viewers = []
    for name in ('initial', 'active_replacement', 'original_page', 'gateway', 'locked_replacement'):
        step = steps[name]
        assert step['notes'] == steps['initial']['notes']
        assert step['encoding'] == 'tight' and step['viewer']['dpr'] == case['dpr']
        assert 0 <= step['connected_ms'] <= step['notes_frame_ms'] <= step['notes_input_ms']
        viewers.append(step['viewer'])
    return viewers


def browsers(raw, key, suite, binary_proof):
    bundle = suite['bundle']
    opt_in = key == 't16-headless'
    dpr = 1 if key == 't13-hd1' else 2
    expected = {'chromium', 'firefox'}
    if opt_in:
        expected.add('socket_failure')
    assert raw['mode'] == 'hd' and len(raw['cases']) == len(expected)
    assert {c['browser'] for c in raw['cases']} == expected
    capture = dict(backend='headless', kind='headless-capture', sha256=bundle['capture_sha256'])
    out = {}
    for case in raw['cases']:
        assert case['passed'] is True and type(case['dpr']) is int and case['dpr'] == dpr
        views = exporter(case, capture) if opt_in else SUITE['recovery_viewers'](case)
        engine = case['browser']
        if engine == 'socket_failure':
            out[engine] = dict(preserved=True)
            continue
        browser = suite['browsers'][engine]
        assert case['version'] == browser['version']
        if binary_proof or not opt_in or 'browser_sha256' in case:
            assert case['browser_sha256'] == browser['sha256']
        checks = case['checks']
        initial = checks['initial']
        assert initial['core_sha256'] == bundle['core_sha256'] and initial['backend']['kind'] == 'headless'
        assert initial['capture'] == capture
        for view in views:
            state = view.copy()
            assert state.pop('mode') == 'hd'
            SUITE['check_viewer']('hd', state, [state.pop('handshake')])
        out[engine] = dict(dpr=dpr, binary_checked='browser_sha256' in case, checks={
            name: {k: v for k, v in step.items() if k.endswith('_ms') and type(v) in (int, float)}
            for name, step in checks.items()})
    return out


def summarize(directory, local):
    if not __debug__:
        raise ValueError('Assertions required')
    seen = set()
    report = check_daily(directory/'hd-full', local, seen)
    bundle = report['bundle']
    drivers = local.parent/'scripts'
    helper = drivers/'validation_browser.py'
    groups = report['groups'] = {}
    for key, (prefix, driver) in GROUPS.items():
        log = directory/(key + '.log')
        assert not log.is_symlink()
        path = SUITE['verified_path'](log, local/'verification', prefix, seen)
        raw, entry = read(path)
        assert raw['sealed_after_run'] is True
        groups[key] = entry
        if key != 't14-back':
            assert raw['commit'] == bundle['commit'] and raw['payload_sha256'] == bundle['payload']['sha256']
        if key in ('control-channel', 'retire-pull'):
            assert raw['core_sha256'] == bundle['core_sha256'] and raw['recovery_eof_blocked'] is True
            assert raw['retired_pull'] is (key == 'retire-pull') and raw['replacements'] == 2
            entry.update(retired_pull=raw['retired_pull'], replacements=raw['replacements'])
            continue
        assert raw['verifier_sha256'] == DIGEST(drivers/driver)
        binary_proof = check_helper(raw, helper)
        if key == 't14-back':
            chromium = report['browsers']['chromium']
            assert raw['chromium'] == chromium['version']
            if binary_proof or 'browser_sha256' in raw:
                assert raw['browser_sha256'] == chromium['sha256']
            if raw.get('profile_roundtrip') is True:
                assert check_helper(raw, drivers/'validation_profile_roundtrip.py')
            entry.update(rollback(raw, bundle), binary_checked='browser_sha256' in raw)
        else:
            entry.update(browsers(raw, key, report, binary_proof))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path, help='directory containing hd-full/ and the six verification logs')
    parser.add_argument('--local', type=Path, default=Path(__file__).resolve().parents[1]/'.local',
                        help='original driver tree .local directory')
    args = parser.parse_args()
    try:
        report = summarize(args.directory.resolve(), args.local.resolve(strict=True))
        print(json.dumps(report, indent=2, allow_nan=False))
    except (AssertionError, AttributeError, IndexError, KeyError, OSError, TypeError, ValueError) as error:
        parser.error(f'incomplete or inconsistent HD evidence ({type(error).__name__})')


if __name__ == '__main__':
    main()
