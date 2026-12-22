#!/usr/bin/env python3
"""Verify remote control input through the normal Luma session launcher."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import runpy
import secrets
import subprocess
import tempfile

from control_client import ControlClient
from validation import path_identity, wait

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def key(code, pressed):
    return dict(kind='key', keycode=code, pressed=pressed)


def pointer(point, mask=0):
    x, y = point
    return dict(kind='pointer', x=x, y=y, mask=mask)


def verify(run, session, record):
    source = {'source_epoch': session['remote_input_source']}
    assert session['remote_supervisor']['registered']
    enter = dict(
        key=r'wl_keyboard[@#]\d+\.key\(\d+, \d+, (\d+), (\d+)\)',
        button=r'wl_pointer[@#]\d+\.button\(\d+, \d+, (\d+), (\d+)\)',
        motion=r'wl_pointer[@#]\d+\.motion\(\d+, ([\d.]+), ([\d.]+)\)',
        stop=r'wl_pointer[@#]\d+\.axis_stop\(\d+, (\d+)\)',
        axis=r'wl_pointer[@#]\d+\.axis\(\d+, (\d+), (-?[\d.]+)\)',
    )
    wire = run/'gtk.log'

    def observed(name, offset):
        return re.findall(enter[name], wire.read_text()[offset:])

    def register(peer):
        reply = peer.request('register_remote_owner', **source)
        assert reply['status'] == 'accepted', reply
        return reply['remote_input']['owner_generation']

    def acquire(peer, generation, previous, browser):
        identity = dict(source, owner_generation=generation, browser_lease=browser)
        reply = peer.request('remote_input_acquire', **identity, previous_terminal=previous)
        assert reply['status'] == 'accepted' and reply['remote_input']['delivery'] == 'control', reply
        return dict(identity, lease_generation=reply['remote_input']['lease_generation'])

    def send(peer, lease, events, *, reason=None):
        reply = peer.request('remote_seat_input', **lease, events=events)
        if reason:
            assert (reply['status'], reply.get('reason')) == ('rejected', reason), reply
        else:
            assert reply['status'] == 'accepted', reply

    def remote_phase(phase, count):
        def accept():
            state = observer.request('remote_input_status')['remote_input']
            return state if (state['phase'], state['terminal_count']) == (phase, count) else None
        return wait(accept, f'remote lease {phase} at {count}')

    def clean():
        def idle():
            metrics = observer.request('metrics')
            modifiers = metrics['keyboard_modifiers']
            return (not any(metrics[name] for name in
                            ('keyboard_pressed_count', 'keyboard_forwarded_pressed_count',
                             'pointer_internal_pressed_count', 'pointer_buttons_pressed', 'pointer_grabbed'))
                    and not any(modifiers[name] for name in ('shift', 'ctrl', 'alt', 'logo', 'caps_lock', 'num_lock'))
                    and not any(modifiers['serialized'].values()))
        wait(idle, 'released keyboard and pointer')

    def window(pid):
        return wait(lambda: next((w for w in observer.state()['state']['windows']
                                 if w['pid'] == pid and w['visible'] and w['buffer']), None),
                    'managed fixture window is visible')

    def click(peer, lease, point):
        send(peer, lease, [pointer(point), pointer(point, 1), pointer(point)])

    runtime = session['runtime']
    with ControlClient(runtime) as observer, ControlClient(runtime) as owner, ControlClient(runtime) as foreign:
        lease = acquire(owner, register(owner), 0, 'first')
        gtk = window(session['gtk_pid'])
        x, y, width, height = json.loads((run/'gtk-geometry.json').read_text())['entry']
        point = (gtk['x'] - gtk['geometry_offset']['x'] + x + width//2,
                 gtk['y'] - gtk['geometry_offset']['y'] + y + height//2)
        click(owner, lease, point)
        wait(lambda: window(session['gtk_pid'])['active'], 'remote pointer focuses the admitted GTK client')

        def text():
            return json.loads((run/'gtk-state.json').read_text())['text']

        offset = len(wire.read_text())
        send(foreign, lease, [key(56, True)], reason='remote_owner_mismatch')
        send(owner, lease, [key(56, True), key(201, True)], reason='invalid_remote_seat_keycode')
        send(owner, lease, [key(56, True)] * 65, reason='invalid_remote_seat_batch')
        subprocess.run(['xdotool', 'windowfocus', '--sync', str(session['host_window']),
                        'key', 'z', 'F23', 'mousemove', str(point[0]), str(point[1]), 'click', '1'],
                       env=dict(DISPLAY=session['display'], XAUTHORITY=session['xauthority']),
                       capture_output=True, check=True, timeout=5)
        remote_phase('active', 0)
        assert text() == '' and not observed('key', offset) and not observed('button', offset)
        record('another control socket, invalid batches and the X host cannot write the leased seat')

        send(owner, lease, [key(38, True), key(38, False), pointer(point, 1), pointer(point),
                            pointer(point, 16), pointer(point), pointer(point, 64), pointer(point)])
        wait(lambda: text() == 'a' and len(observed('axis', offset)) == 2, 'GTK key and both wheel axes')
        assert observed('key', offset) == [('30', '1'), ('30', '0')]
        assert observed('button', offset) == [('272', '1'), ('272', '0')]
        assert [axis for axis, _ in observed('axis', offset)] == ['0', '1']
        record('GTK receives the ordered key, click and both wheel axes',
               keys=observed('key', offset), buttons=observed('button', offset), axes=observed('axis', offset))

        scroll = dict(kind='scroll', x=point[0], y=point[1], dx=24, dy=-36)
        offset = len(wire.read_text())
        send(owner, lease, [scroll, dict(scroll, dx=-801)], reason='invalid_remote_seat_event')
        send(owner, lease, [scroll])
        wait(lambda: len(observed('stop', offset)) == 2, 'both gesture axes stop after idle')
        axes = {int(k): float(v) for k, v in observed('axis', offset)}
        assert axes == {0: -2.25, 1: 1.5} and len(observed('axis', offset)) == 2, axes
        assert sorted(observed('stop', offset)) == ['0', '1']
        record('fractional finger axes reach GTK and stop once each', axes=axes)
        offset = len(wire.read_text())
        moved = dict(scroll, x=point[0]+4)
        send(owner, lease, [scroll, scroll, scroll, moved, moved])
        wait(lambda: len(observed('stop', offset)) == 2, 'stationary gesture stops')
        motions = observed('motion', offset)
        assert len(motions) == 2 and float(motions[1][0])-float(motions[0][0]) == 4, motions
        assert len(observed('axis', offset)) == 10, observed('axis', offset)
        record('five scroll samples preserve both axes and only two pointer positions', motions=motions)
        send(owner, lease, [key(50, True), pointer(point, 1)])
        held = observer.request('metrics')
        assert held['keyboard_pressed_count'] == 1 and held['pointer_internal_pressed_count'] == 1, held
        offset = len(wire.read_text())
        send(owner, lease, [scroll])
        reply = owner.request('remote_input_begin_retire', **lease)
        assert reply['status'] == 'accepted' and reply['remote_input']['terminal_count'] == 1
        remote_phase('fenced', 1)
        wait(lambda: sorted(observed('stop', offset)) == ['0', '1'], 'retirement stops scroll')
        clean()
        send(owner, lease, [key(38, True)], reason='remote_input_not_active')
        record('explicit retirement releases held keys and buttons without a host marker')

        replacement = acquire(owner, lease['owner_generation'], 1, 'second')
        click(owner, replacement, point)
        send(owner, lease, [key(56, True), key(56, False)], reason='remote_lease_mismatch')
        send(owner, replacement, [key(54, True), key(54, False), key(50, True), pointer(point, 1)])
        wait(lambda: text() == 'ac', 'only replacement input reaches GTK')
        owner.close()
        assert remote_phase('fenced', 2)['owner_peer_id'] is None
        clean()
        record('a retired lease cannot write into the replacement and owner EOF releases held input')

        reconnect = acquire(foreign, register(foreign), 2, 'third')
        click(foreign, reconnect, point)
        send(foreign, reconnect, [key(40, True), key(40, False)])
        wait(lambda: text() == 'acd', 'new owner receives usable focus and delivery')
        record('a fresh owner reconnects after EOF', terminal=remote_phase('active', 2)['terminal_count'])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='remote-seat-control-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    result = dict(passed=False, scope=__doc__, checks=[])
    run, home = base/'desktop', base/'home'
    home.mkdir(mode=0o700)
    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identities = [path_identity(path) for path in reference]

    def record(name, **details):
        result['checks'].append(dict(name=name, **details))
        print(name, flush=True)

    try:
        with SESSION['launch'](run, home, None, demo=False,
                               extra_args=['--profile', args.profile, '--with-gtk', '--remote-input-source', secrets.token_hex(16)],
                               extra_env={'LUMA_REMOTE_INPUT_DELIVERY': 'control',
                                          'LUMA_CLIENT_WAYLAND_DEBUG': 'client'}) as (process, session):
            result['core_sha256'] = hashlib.sha256(
                Path(f"/proc/{session['compositor_pid']}/exe").read_bytes()).hexdigest()
            assert result['core_sha256'] == session['compositor_build']['sha256']
            verify(run, session, record)
        result['cleanup'] = process.returncode == 0 and identities == [path_identity(path) for path in reference]
        result['passed'] = result['cleanup']
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
