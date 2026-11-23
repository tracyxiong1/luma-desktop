#!/usr/bin/env python3
"""Check both outgoing selections when one X11 requestor closes mid-transfer."""

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import runpy
import tempfile

from control_client import ControlClient
from releasectl import Releases
from selection_fixture import SelectionFixture, build_client
from validation import path_identity, wait
from validation_dock import activate_window
from validation_remote import RemoteInput
from x11_selection_client import X11Selection

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
REFERENCE = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
OFFERS = {
    'CLIPBOARD': ('offer', 'application/x-luma-requestor-clipboard', bytes(range(256))*2048),
    'PRIMARY': ('offer-primary', 'application/x-luma-requestor-primary', bytes(reversed(range(256)))*2048),
}


def exercise(desk, source, raw, record, evidence):
    session, control, run = desk.session, desk.control, desk.run

    def activate(pid):
        window = wait(lambda: next((w for w in desk.state()['windows'] if w['pid'] == pid
                                    and w['mapped'] and w['visible'] and w['buffer']), None),
                      f'mapped window for {pid}')
        activate_window(control, run, window['id'], desk.send)

    activate(source.process.pid)
    generations = {}
    for target, (command, mime, payload) in OFFERS.items():
        path = run/f'{target}.bin'
        path.write_bytes(payload)
        previous = source.state()['input_serial']
        desk.send('key', 'a')
        source.wait(lambda status: status['input_serial'] and status['input_serial'] != previous,
                    f'real input serial for {target}')
        generations[target] = source.command(command, mime, path)['source']['generation']
    source.command('sync')
    owners = {target: wait(lambda: raw.owner(target), f'X11 sees {target}') for target in OFFERS}
    assert owners['CLIPBOARD'] != owners['PRIMARY']
    activate(session['x11_pid'])

    def jobs():
        return {job['id']: job for job in source.state()['send']['transfers']}

    def start(requestor, target):
        mime = OFFERS[target][1]
        property_name = f'_LUMA_{target}_REQUEST'
        prop = raw.atom(property_name)
        before = set(jobs())
        raw.convert(requestor, mime, target, property_name=property_name)
        notice = wait(lambda: raw.take(31, lambda event: event.requestor == requestor
                                       and event.selection == raw.atom(target)
                                       and event.target == raw.atom(mime)), f'{target} SelectionNotify')
        assert notice.property == prop
        kind, encoding, _ = raw.property_value(requestor, prop)
        assert (kind, encoding) == (raw.atom('INCR'), 32)
        wait(lambda: raw.take(28, lambda event: event.window == requestor and event.atom == prop
                              and event.state == 0), f'{target} INCR header delivered to X11')
        job = wait(lambda: next((job for job in jobs().values() if job['id'] not in before
                                 and job['source_generation'] == generations[target]
                                 and job['active'] and job['blocked']), None),
                   f'{target} writer blocked with an outstanding INCR reply')
        return prop, job['id']

    def finish(requestor, target, prop):
        mime, expected = OFFERS[target][1:]
        raw.delete(requestor, prop)
        output = bytearray()
        while True:
            wait(lambda: raw.take(28, lambda event: event.window == requestor and event.atom == prop
                                  and event.state == 0), f'{target} incremental property')
            kind, encoding, value = raw.property_value(requestor, prop)
            assert (kind, encoding) == (raw.atom(mime), 8)
            raw.delete(requestor, prop)
            if not value:
                break
            output.extend(value)
            assert len(output) <= len(expected)
        assert output == expected
        return {'bytes': len(output), 'sha256': hashlib.sha256(output).hexdigest()}

    departing = raw.create('Closing requestor')
    remaining = raw.create('Remaining requestor')
    departing_jobs = {target: start(departing, target)[1] for target in OFFERS}
    remaining_jobs = {target: start(remaining, target) for target in OFFERS}
    evidence['before_destroy'] = {'requestor': departing, 'jobs': jobs()}
    assert source.state()['send']['active'] == 4
    record('two X11 windows each receive both INCR headers and block both native writers')

    def all_departing_writers_closed():
        state = jobs()
        return all(not state[job]['active'] for job in departing_jobs.values())

    raw.destroy(departing)
    try:
        wait(all_departing_writers_closed, 'both writes to the closed requestor terminate', 3)
    finally:
        evidence['after_destroy'] = {'departing': {target: jobs()[job] for target, job in departing_jobs.items()},
                                     'remaining': {target: jobs()[job] for target, (_, job) in remaining_jobs.items()}}
    assert all(job['error'] and not job['done'] for job in evidence['after_destroy']['departing'].values())
    assert all(job['active'] and job['blocked'] for job in evidence['after_destroy']['remaining'].values())
    record('closing one requestor cancels both of its transfers')

    evidence['surviving_transfers'] = {target: finish(remaining, target, prop)
                                       for target, (prop, _) in remaining_jobs.items()}
    record('the other requestor completes both original transfers on the same X11 connection')

    assert {target: raw.owner(target) for target in OFFERS} == owners
    fresh = raw.create('New requestor after the close')
    evidence['new_transfers'] = {target: finish(fresh, target, start(fresh, target)[0]) for target in OFFERS}
    record('the same two selections remain available for a new X11 requestor')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='selection-requestor-close-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run, home = base/'session', base/'home'
    home.mkdir(mode=0o700)
    options, package = {}, {}
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, package = releases.validate(name)
        options = dict(session_root=product, launcher=['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'),
                                                       '--store', str(releases.store), 'launch', '--bundle', name, '--'])
    before = tuple(map(path_identity, REFERENCE))
    result = dict(passed=False, remote=args.remote_input, bundle_commit=package.get('commit'), checks=[], evidence={})

    def record(check):
        result['checks'].append(check)
        print(check, flush=True)

    try:
        binary = build_client(base/'build')
        with SESSION['launch'](run, home, None, remote=args.remote_input, demo=False,
                               extra_args=('--with-x11',), **options) as (_, session):
            assert session['display'] not in (':0', ':1')
            result['compositor_build'] = session['compositor_build']
            with ControlClient(session['runtime']) as control, SelectionFixture(binary, session, run) as source, \
                    closing(X11Selection(session['xwayland_display'], session['xwayland_authority'])) as raw:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(SESSION['Desktop'](run, session, control, remote), source, raw, record, result['evidence'])
                finally:
                    if remote:
                        remote.close(control)
        assert before == tuple(map(path_identity, REFERENCE))
        if args.installed_bundle:
            assert releases.validate(name)[1] == package
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
