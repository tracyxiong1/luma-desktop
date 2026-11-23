#!/usr/bin/env python3
"""Check independent outgoing selections and formats on XWayland."""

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


def activate(desk, pid):
    window = wait(lambda: next((w for w in desk.state()['windows'] if w['pid'] == pid
                                and w['mapped'] and w['visible'] and w['buffer']), None),
                  f'mapped window for {pid}')
    activate_window(desk.control, desk.run, window['id'], desk.send)


def jobs(source):
    return {job['id']: job for job in source.state()['send']['transfers']}


def property_event(raw, requestor, prop):
    return raw.take(28, lambda event: event.window == requestor and event.atom == prop and event.state == 0)


def notice_for(raw, requestor, target, mime):
    return raw.take(31, lambda event: event.requestor == requestor and event.selection == raw.atom(target)
                    and event.target == raw.atom(mime))


def start_transfer(raw, source, requestor, target, mime, generation, property_name):
    prop = raw.atom(property_name)
    before = set(jobs(source))
    raw.convert(requestor, mime, target, property_name=property_name)
    notice = wait(lambda: notice_for(raw, requestor, target, mime), f'{mime} SelectionNotify')
    assert notice.property == prop
    kind, encoding, _ = raw.property_value(requestor, prop)
    assert (kind, encoding) == (raw.atom('INCR'), 32)
    wait(lambda: property_event(raw, requestor, prop), f'{mime} INCR header delivered to X11')
    job = source.wait(lambda status: next((job for job in status['send']['transfers']
                                           if job['id'] not in before and job['source_generation'] == generation
                                           and job['active'] and job['blocked']), None),
                      f'{mime} writer blocked with an outstanding INCR reply')
    return prop, job['id']


def finish_transfer(raw, requestor, mime, prop, expected):
    raw.delete(requestor, prop)
    output = bytearray()
    while True:
        wait(lambda: property_event(raw, requestor, prop), f'{mime} incremental property')
        kind, encoding, value = raw.property_value(requestor, prop)
        assert (kind, encoding) == (raw.atom(mime), 8)
        raw.delete(requestor, prop)
        if not value:
            break
        output.extend(value)
        assert len(output) <= len(expected)
    assert output == expected
    return {'bytes': len(output), 'sha256': hashlib.sha256(output).hexdigest()}


def selection_serial(desk, source, target):
    previous = source.state()['input_serial']
    desk.send('key', 'a')
    source.wait(lambda status: status['input_serial'] and status['input_serial'] != previous,
                f'real input serial for {target}')


def exercise(desk, source, raw, record, evidence):
    session, run = desk.session, desk.run
    activate(desk, source.process.pid)
    generations = {}
    for target, (command, mime, payload) in OFFERS.items():
        path = run/f'{target}.bin'
        path.write_bytes(payload)
        selection_serial(desk, source, target)
        generations[target] = source.command(command, mime, path)['source']['generation']
    source.command('sync')
    owners = {target: wait(lambda: raw.owner(target), f'X11 sees {target}') for target in OFFERS}
    assert owners['CLIPBOARD'] != owners['PRIMARY']
    activate(desk, session['x11_pid'])

    def start(requestor, target):
        return start_transfer(raw, source, requestor, target, OFFERS[target][1],
                              generations[target], f'_LUMA_{target}_REQUEST')

    def finish(requestor, target, prop):
        mime, expected = OFFERS[target][1:]
        return finish_transfer(raw, requestor, mime, prop, expected)

    departing = raw.create('Closing requestor')
    remaining = raw.create('Remaining requestor')
    departing_jobs = {target: start(departing, target)[1] for target in OFFERS}
    remaining_jobs = {target: start(remaining, target) for target in OFFERS}
    evidence['before_destroy'] = {'requestor': departing, 'jobs': jobs(source)}
    assert source.state()['send']['active'] == 4
    record('two X11 windows each receive both INCR headers and block both native writers')

    def all_departing_writers_closed():
        state = jobs(source)
        return all(not state[job]['active'] for job in departing_jobs.values())

    raw.destroy(departing)
    try:
        wait(all_departing_writers_closed, 'both writes to the closed requestor terminate', 3)
    finally:
        state = jobs(source)
        evidence['after_destroy'] = {'departing': {target: state[job] for target, job in departing_jobs.items()},
                                     'remaining': {target: state[job] for target, (_, job) in remaining_jobs.items()}}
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


def parallel_formats(desk, source, raw, record, evidence, *, baseline):
    activate(desk, source.process.pid)
    mime_a, mime_b = 'text/html', 'text/markdown'
    payload_a = b'<p>Wayland HTML clipboard</p>\n' * 18000
    payload_b = b'## Wayland Markdown clipboard\n' * 17000
    path_a, path_b = desk.run/'html.bin', desk.run/'markdown.bin'
    path_a.write_bytes(payload_a)
    path_b.write_bytes(payload_b)
    selection_serial(desk, source, 'two-format clipboard')
    generation = source.command('offer', mime_a, path_a, mime_b, path_b)['source']['generation']
    source.command('sync')
    owner = wait(raw.owner, 'X11 sees the Wayland two-format clipboard')
    activate(desk, desk.session['x11_pid'])
    requestor = raw.create('Two-format clipboard requestor')
    evidence['requestor'] = requestor

    def start(mime, suffix):
        return start_transfer(raw, source, requestor, 'CLIPBOARD', mime, generation, '_LUMA_' + suffix)

    prop_a, job_a = start(mime_a, 'HTML')
    prop_b, job_b = start(mime_b, 'MARKDOWN')
    evidence['properties'] = [prop_a, prop_b]
    assert prop_a != prop_b
    if baseline:
        canceled = wait(lambda: notice_for(raw, requestor, 'CLIPBOARD', mime_a), 'first conversion is canceled')
        assert canceled.property == 0
        job = source.wait(lambda status: next((job for job in status['send']['transfers']
                                               if job['id'] == job_a and not job['active']), None),
                          'first Wayland writer closes before the property is acknowledged')
        assert job['error'] and not job['done']
        evidence['canceled_first_writer'] = job
        evidence['markdown'] = finish_transfer(raw, requestor, mime_b, prop_b, payload_b)
        record('the second format cancels the first despite the separate properties')
        return

    live = jobs(source)
    assert all(live[job]['active'] and live[job]['blocked'] for job in (job_a, job_b))
    evidence['pending'] = [live[job_a], live[job_b]]
    record('one X11 window holds two live incremental clipboard formats')
    evidence['markdown'] = finish_transfer(raw, requestor, mime_b, prop_b, payload_b)
    assert jobs(source)[job_a]['active']
    record('finishing the second property preserves the first writer')
    reused, _ = start(mime_b, 'MARKDOWN')
    assert reused == prop_b and jobs(source)[job_a]['active']
    evidence['reused_markdown'] = finish_transfer(raw, requestor, mime_b, reused, payload_b)
    evidence['html'] = finish_transfer(raw, requestor, mime_a, prop_a, payload_a)
    assert not notice_for(raw, requestor, 'CLIPBOARD', mime_a)
    assert not notice_for(raw, requestor, 'CLIPBOARD', mime_b)
    assert raw.owner() == owner and not raw.errors
    record('the completed property can be reused and both formats keep their exact data')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--parallel-formats', action='store_true')
    parser.add_argument('--expect-canceled-format', action='store_true')
    parser.add_argument('--profile', choices=['debug', 'release'], default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.expect_canceled_format and not args.parallel_formats:
        parser.error('--expect-canceled-format requires --parallel-formats')
    scope = 'selection-parallel-formats' if args.parallel_formats else 'selection-requestor-close'
    base = Path(tempfile.mkdtemp(prefix=scope+'-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run, home = base/'session', base/'home'
    home.mkdir(mode=0o700)
    options, package = {'extra_args': ('--with-x11', '--profile', args.profile)}, {}
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, package = releases.validate(name)
        options = dict(session_root=product, extra_args=('--with-x11',),
                       launcher=['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'),
                                 '--store', str(releases.store), 'launch', '--bundle', name, '--'])
    before = tuple(map(path_identity, REFERENCE))
    result = dict(passed=False, remote=args.remote_input, baseline=args.expect_canceled_format,
                  bundle_commit=package.get('commit'), checks=[], evidence={})

    def record(check):
        result['checks'].append(check)
        print(check, flush=True)

    try:
        binary = build_client(base/'build')
        with SESSION['launch'](run, home, None, remote=args.remote_input, demo=False,
                               **options) as (_, session):
            assert session['display'] not in (':0', ':1')
            result['compositor_build'] = session['compositor_build']
            with ControlClient(session['runtime']) as control, SelectionFixture(binary, session, run) as source, \
                    closing(X11Selection(session['xwayland_display'], session['xwayland_authority'])) as raw:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desktop = SESSION['Desktop'](run, session, control, remote)
                    if args.parallel_formats:
                        parallel_formats(desktop, source, raw, record, result['evidence'],
                                         baseline=args.expect_canceled_format)
                    else:
                        exercise(desktop, source, raw, record, result['evidence'])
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
