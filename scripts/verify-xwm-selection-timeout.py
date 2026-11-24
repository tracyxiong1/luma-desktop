#!/usr/bin/env python3
"""Check unresponsive X11 clipboard owners and valid INCR backpressure."""

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import runpy
import tempfile
import time

from control_client import ControlClient
from releasectl import Releases
from selection_fixture import SelectionFixture, build_client
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput
from x11_selection_client import X11Selection

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
REFERENCE = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
MIME = 'application/x-luma-paste-timeout'
REPLY_SECONDS = 10


def exercise(desk, receiver, record, evidence, *, offer_identity=False):
    session, control, run = desk.session, desk.control, desk.run

    def x11():
        return X11Selection(session['xwayland_display'], session['xwayland_authority'])

    def activate(pid):
        window = wait(lambda: next((w for w in desk.state()['windows'] if w['pid'] == pid
                                    and w['mapped'] and w['visible'] and w['buffer']), None),
                      f'mapped window for {pid}')
        activate_window_menu(control, run, window['id'], desk.send)

    def request(peer, owner, target, selection='CLIPBOARD'):
        return wait(lambda: peer.take(30, lambda e: e.owner == owner
                                      and e.selection == peer.atom(selection) and e.target == peer.atom(target)),
                    f'{target} conversion sent to owner {owner}')

    def publish(peer, owner, selection='CLIPBOARD'):
        metric = 'primary_generation' if selection == 'PRIMARY' else 'clipboard_generation'
        field = 'primary_mimes' if selection == 'PRIMARY' else 'mimes'
        activate(session['x11_pid'])
        generation = control.request('metrics')[metric]
        marker = f'application/x-luma-owner-{owner}-{generation}'
        peer.own(owner, selection)
        peer.targets(request(peer, owner, 'TARGETS', selection), [MIME, marker])
        wait(lambda: control.request('metrics')[metric] > generation, 'published X11 selection')
        activate(receiver.process.pid)
        receiver.wait(lambda state: state['keyboard_focus'] and {MIME, marker} <= set(state[field]),
                      'received the new X11 selection offer')
        return control.request('metrics')[metric]

    def read(peer, owner, name, *, paused=False, selection='CLIPBOARD'):
        path = run/(name+'.bin')
        receiver.command('receive-primary' if selection == 'PRIMARY' else 'receive', MIME, path, int(paused))
        return path, request(peer, owner, MIME, selection)

    def verify_identity(selection, observations):
        primary = selection == 'PRIMARY'
        hold = 'hold-primary' if primary else 'hold-offer'
        receive = 'receive-primary-held' if primary else 'receive-held'
        prefix = selection.lower()
        with closing(x11()) as old, closing(x11()) as new:
            owner = old.create('Original X11 '+selection+' source')
            replacement = new.create('Replacement X11 '+selection+' source')
            generation = publish(old, owner, selection)
            receiver.command(hold)

            def held_read(label, previous, current):
                destination = run/f'{prefix}-{label}.bin'
                receiver.command(receive, MIME, destination, '0')
                requests = []

                def serve():
                    while pending := new.take(30, lambda event: event.owner == replacement
                                              and event.selection == new.atom(selection)
                                              and event.target == new.atom(MIME)):
                        requests.append(pending.requestor)
                        new.data(pending, b'new clipboard generation')
                    return receiver.state()['receive']['eof']

                wait(serve, 'the held offer pipe closes', 5)
                observations[label] = dict(previous_generation=previous, current_generation=current,
                                           received_bytes=destination.stat().st_size,
                                           conversion_requests=requests)

            next_generation = publish(new, replacement, selection)
            held_read('replacement-owner', generation, next_generation)
            receiver.command(hold)
            generation = publish(new, replacement, selection)
            held_read('same-owner-republish', next_generation, generation)

            generation = publish(old, owner, selection)
            path, pending = read(old, owner, f'{prefix}-reply-after-handoff', selection=selection)
            next_generation = publish(new, replacement, selection)
            old.data(pending, b'late first reply')
            receiver.wait(lambda state: state['receive']['eof'], 'the superseded conversion closes', 5)
            observations['reply-after-handoff'] = dict(previous_generation=generation,
                                                       current_generation=next_generation,
                                                       received_bytes=path.stat().st_size)

            destination, requestor = read(new, replacement, f'{prefix}-current-offer', selection=selection)
            payload = b'current X11 selection from the replacement'
            new.data(requestor, payload)
            receiver.wait(lambda state: state['receive']['eof'], 'the current conversion completes', 5)
            assert destination.read_bytes() == payload
            observations['current-offer'] = dict(generation=next_generation, bytes=len(payload),
                                                 sha256=hashlib.sha256(payload).hexdigest())
            assert not old.errors and not new.errors

    if offer_identity:
        receiver.command('watch-primary')
        for selection in ('CLIPBOARD', 'PRIMARY'):
            evidence[selection] = {}
            verify_identity(selection, evidence[selection])
        for selection, observations in evidence.items():
            for phase in ('replacement-owner', 'same-owner-republish'):
                checked = observations[phase]
                assert checked['current_generation'] > checked['previous_generation']
                assert not (checked['received_bytes'] or checked['conversion_requests']), (selection, phase, checked)
            record(f'a retained {selection} offer cannot access the new selection after handoff or republish')
            checked = observations['reply-after-handoff']
            assert checked['current_generation'] > checked['previous_generation'] and not checked['received_bytes'], checked
            record(f'a {selection} conversion whose first reply arrives after handoff closes without data')
            record(f'the current {selection} offer still reads the complete payload through the same XWayland connection')
        return

    def expires(name, begin, expected, path):
        result = dict(wait_seconds=None, bytes=None)
        evidence[name] = result
        try:
            receiver.wait(lambda state: state['receive']['eof'], name, REPLY_SECONDS+3)
            assert path.read_bytes() == expected
        finally:
            result.update(wait_seconds=time.monotonic()-begin, bytes=path.stat().st_size,
                          receive=receiver.state()['receive'])
        assert REPLY_SECONDS-1 <= result['wait_seconds'] <= REPLY_SECONDS+3

    with closing(x11()) as peer:
        owner = peer.create('X11 source without a reply')
        publish(peer, owner)
        path, _ = read(peer, owner, 'without-notify')
        begin = time.monotonic()
        peer.destroy(owner)
        assert not peer.owner()
        expires('owner disappears before SelectionNotify', begin, b'', path)
    record('a read with no SelectionNotify reaches native EOF after the X11 reply deadline')

    prefix = b'first chunk from the departing owner'
    with closing(x11()) as peer:
        owner = peer.create('X11 source with a partial INCR transfer')
        publish(peer, owner)
        path, transfer = read(peer, owner, 'missing-incr-tail')
        peer.start_incr(transfer, len(prefix)+100)
        wait(lambda: peer.deleted(transfer), 'INCR header acknowledged')
        peer.change(transfer.requestor, transfer.property, transfer.target, prefix)
        wait(lambda: peer.deleted(transfer), 'first INCR chunk delivered')
        wait(lambda: path.read_bytes() == prefix, 'native recipient has the prefix')
        begin = time.monotonic()
    expires('owner disconnects before finishing INCR', begin, prefix, path)
    assert desk.state()['xwayland_display'] is not None
    record('a lost INCR source closes its native pipe without adding bytes or restarting XWayland')

    with closing(x11()) as old, closing(x11()) as new:
        owner = old.create('X11 source that finishes after handoff')
        replacement = new.create('Replacement X11 source')
        publish(old, owner)
        path, transfer = read(old, owner, 'blocked-native-reader', paused=True)
        capacity = receiver.state()['receive']['pipe_capacity']
        assert 0 < capacity < 1024*1024
        prefix = bytes(range(256))*(capacity//128+1)
        suffix = b'final chunk after a timed pause'
        old.start_incr(transfer, len(prefix)+len(suffix))
        wait(lambda: old.deleted(transfer), 'INCR header acknowledged before backpressure')
        old.change(transfer.requestor, transfer.property, transfer.target, prefix)
        publish(new, replacement)
        blocked = time.monotonic()
        time.sleep(REPLY_SECONDS+.5)
        assert not old.deleted(transfer), 'the chunk was acknowledged during pipe backpressure'
        assert receiver.state()['receive']['bytes'] == 0
        receiver.command('read')
        wait(lambda: old.deleted(transfer), 'old owner sees chunk acknowledgement after native pipe drain')
        evidence['blocked_native_reader_seconds'] = time.monotonic()-blocked
        old.change(transfer.requestor, transfer.property, transfer.target, suffix)
        wait(lambda: old.deleted(transfer), 'subsequent chunk delivered within renewed reply deadline')
        old.change(transfer.requestor, transfer.property, transfer.target, b'')
        receiver.wait(lambda state: state['receive']['eof'], 'valid INCR transfer finishes')
        assert path.read_bytes() == prefix+suffix
        record('an in-progress transfer survives a long consumer pause and a live X11 owner handoff')

        path, transfer = read(new, replacement, 'after-recovery')
        value = b'new owner payload after interrupted transfers'
        new.data(transfer, value)
        receiver.wait(lambda state: state['receive']['eof'], 'fresh owner can still deliver data')
        assert path.read_bytes() == value
        record('the replacement X11 clipboard still delivers exact bytes to the same native client')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--offer-identity', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    prefix = 'xwm-offer-identity-' if args.offer_identity else 'xwm-selection-timeout-'
    base = Path(tempfile.mkdtemp(prefix=prefix, dir=ROOT/'.local/verification'))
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
    result = dict(passed=False, remote=args.remote_input, bundle_commit=package.get('commit'),
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), checks=[], evidence={})

    def record(label):
        result['checks'].append(label)
        print(label, flush=True)

    try:
        binary = build_client(base/'build')
        extra_args = ('--with-x11',) if package else ('--with-x11', '--profile', args.profile)
        with SESSION['launch'](run, home, None, remote=args.remote_input, demo=False,
                               extra_args=extra_args, **options) as (_, session):
            assert session['display'] not in (':0', ':1')
            result['compositor_build'] = session['compositor_build']
            with ControlClient(session['runtime']) as control, SelectionFixture(binary, session, run) as receiver:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = SESSION['Desktop'](run, session, control, remote)
                    exercise(desk, receiver, record, result['evidence'], offer_identity=args.offer_identity)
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
