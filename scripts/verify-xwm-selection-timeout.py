#!/usr/bin/env python3
"""Check unresponsive X11 clipboard owners and valid INCR backpressure."""

import argparse
from contextlib import closing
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


def exercise(desk, receiver, record, evidence):
    session, control, run = desk.session, desk.control, desk.run

    def x11():
        return X11Selection(session['xwayland_display'], session['xwayland_authority'])

    def activate(pid):
        window = wait(lambda: next((w for w in desk.state()['windows'] if w['pid'] == pid
                                    and w['mapped'] and w['visible'] and w['buffer']), None),
                      f'mapped window for {pid}')
        activate_window_menu(control, run, window['id'], desk.send)

    def request(peer, owner, target):
        return wait(lambda: peer.take(30, lambda e: e.owner == owner
                                      and e.selection == peer.atom('CLIPBOARD') and e.target == peer.atom(target)),
                    f'{target} conversion sent to owner {owner}')

    def publish(peer, owner):
        activate(session['x11_pid'])
        generation = control.request('metrics')['clipboard_generation']
        marker = f'application/x-luma-owner-{owner}'
        peer.own(owner)
        peer.targets(request(peer, owner, 'TARGETS'), [MIME, marker])
        wait(lambda: control.request('metrics')['clipboard_generation'] > generation, 'published X11 clipboard')
        activate(receiver.process.pid)
        receiver.wait(lambda state: state['active'] and {MIME, marker} <= set(state['mimes']),
                      'received the new X11 clipboard offer')

    def read(peer, owner, name, *, paused=False):
        path = run/(name+'.bin')
        receiver.command('receive', MIME, path, int(paused))
        return path, request(peer, owner, MIME)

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
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='xwm-selection-timeout-', dir=ROOT/'.local/verification'))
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
                  checks=[], evidence={})

    def record(label):
        result['checks'].append(label)
        print(label, flush=True)

    try:
        binary = build_client(base/'build')
        with SESSION['launch'](run, home, None, remote=args.remote_input, demo=False,
                               extra_args=('--with-x11',), **options) as (_, session):
            assert session['display'] not in (':0', ':1')
            result['compositor_build'] = session['compositor_build']
            with ControlClient(session['runtime']) as control, SelectionFixture(binary, session, run) as receiver:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = SESSION['Desktop'](run, session, control, remote)
                    exercise(desk, receiver, record, result['evidence'])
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
