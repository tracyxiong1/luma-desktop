#!/usr/bin/env python3
"""Pair an ordinary GTK/X11 button with the last motion when its Wayland destination exits."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import runpy
import signal
import subprocess
import tempfile
import time

from control_client import ControlClient
from validation import DesktopTarget, paused_process, source_digests, verification_root, wait
from validation_remote import _transport
from xdnd_order import XdndOrder


ROOT = Path(__file__).resolve().parents[1]
HELPERS = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
DRIVERS = ('scripts/verify-x11-target-retract.py', 'scripts/verify-session-profile.py', 'scripts/validation.py',
           'scripts/validation_remote.py', 'scripts/verify-remote-input-integration.py', 'scripts/control_client.py',
           'scripts/x11_test_client.py', 'scripts/xdnd_order.py', 'scripts/qt_runtime.py',
           'tests/clients/frame_probe.py', 'tests/clients/RenderProbe.qml', 'tests/clients/qt_bootstrap.py')
SEAT = ('pointer_buttons_pressed', 'pointer_internal_pressed_count', 'pointer_grabbed')
RESUMED = 'resuming ordinary X11 motion after target changed'


def overlap(probe, peer, target):
    left = max(peer['x'], target['x'], probe['x'] + probe['width'])
    right = min(w['x'] + w['width'] for w in (peer, target))
    top = max(w['y'] for w in (peer, target))
    bottom = min(w['y'] + w['height'] for w in (peer, target))
    assert right - left > 60 and bottom - top > 60, (probe, peer, target)
    return [(left + right) // 2, (top + bottom) // 2]


def traces(path, offset):
    with path.open('rb') as stream:
        stream.seek(offset)
        log = re.sub(r'\x1b\[[0-9;]*m', '', stream.read().decode(errors='replace'))
    return [line for line in log.splitlines() if 'X11 drag' in line or RESUMED in line]


def check_sample(sample, destination, retract, expire=False):
    before, after = sample['before_release'], sample['after_release']
    assert before['pointer']['mask'] & 0x1f00 == 0x100 and all(before[k] == 1 for k in SEAT), before
    assert not after['pointer']['mask'] & 0x1f00 and not any(after[k] for k in SEAT), after
    lines = sample['trace']
    starts = [line for line in lines if 'tracking X11 drag crossing' in line]
    ends = [line for line in lines if 'finished X11 drag barrier' in line]
    assert len(starts) == 1 and 'published=false' in starts[0] and 'waiting=true' in starts[0], lines
    confirmed = 'confirmed=false' if expire else 'confirmed=true'
    assert len(ends) == 1 and 'motion=true' in ends[0] and confirmed in ends[0], lines
    assert before['pointer']['xy'] == destination, ('X11 lost the last held motion', sample)
    assert not before['dialog'] and not after['dialog'], ('spurious GTK click', sample)
    # Require a positive witness on a fixed build. A successful motion which beat
    # the target's exit only proves the ordinary control case.
    assert sum(RESUMED in line for line in lines) == int(retract), ('no target change witness', sample)


def exercise(desk, observer, host, record):
    control = desk.control
    log = desk.run/'compositor.log'

    def find(**attrs):
        return next((w for w in desk.state()['windows'] if all(w.get(k) == v for k, v in attrs.items())
                     and w['visible'] and w['mapped'] and w['buffer']), None)

    def sample():
        metrics = control.request('metrics')
        gtk = HELPERS['read'](desk.run/'x11-state.json')
        return dict(pointer=observer.pointer(), dialog=gtk['dialog_open'], window=metrics['pointer_window'],
                    **{k: metrics[k] for k in SEAT})

    probe = wait(lambda: find(pid=desk.session['x11_pid'], title='Luma X11 Probe'), 'GTK source')
    assert desk.state()['outputs'][0]['scale'] == 1
    xid = observer.create('X11 underlay', size=(1040, 256))
    observer.map(xid)
    peer = wait(lambda: find(x11_id=xid), 'X11 underlay')
    target_env = dict(HOME=str(desk.run.parent/'home'), PATH=os.defpath, LANG='C.UTF-8',
                      XDG_RUNTIME_DIR=desk.session['runtime'], WAYLAND_DISPLAY=desk.session['wayland_display'],
                      DBUS_SESSION_BUS_ADDRESS=desk.session['dbus_address'], QT_QPA_PLATFORM='wayland',
                      QT_QUICK_BACKEND='software', QT_IM_MODULE='none', LUMA_FRAME_FIXTURE_SIZE='1040x218',
                      LUMA_FRAME_FIXTURE_LOG=str(desk.run/'target.json'))
    with (desk.run/'target.log').open('wb') as out:
        client = subprocess.Popen([ROOT/'.local/venv/bin/python', '-B', ROOT/'tests/clients/frame_probe.py'],
                                  stdin=subprocess.PIPE, stdout=out, stderr=out, env=target_env)
    try:
        native = wait(lambda: find(pid=client.pid, app_id='org.luma.FrameProbe'), 'Wayland target')
        destination = overlap(probe, peer, native)
        record['windows'] = {w['id']: {k: w[k] for k in ('title', 'x', 'y', 'width', 'height', 'backend')}
                             for w in (probe, peer, native)}
        record.update(destination=destination, source=probe['id'], underlay=peer['id'], target=native['id'])
        # Leave the Wayland target in front of a second X11 window. If the target
        # exits before motion arrives, there is no native crossing and the check fails.
        lower = [probe['x'] + 40, probe['y'] + probe['height'] - 32]
        assert all(lower[0] < w['x'] or lower[1] >= w['y'] + w['height'] for w in (peer, native))
        desk.send('mousemove', *lower)
        wait(lambda: control.request('metrics')['pointer_window'] == probe['id'], 'exposed GTK point')
        desk.send('click', 1)
        wait(lambda: find(id=probe['id'], active=True), 'exposed GTK application')
        geometry = wait(lambda: (g := HELPERS['read'](desk.run/'x11-geometry.json')) and g.get('dialog_button'),
                        'GTK button')
        start = desk.hit_point(find(id=probe['id']), dict(zip(('x', 'y', 'width', 'height'), geometry)))
        record.update(start=start)
        desk.send('mousemove', *destination)
        wait(lambda: control.request('metrics')['pointer_window'] == native['id'], 'destination is really native')
        for phase in ('stable', 'retracted'):
            row = record[phase] = {}
            desk.send('mousemove', *start)
            wait(lambda: observer.pointer()['xy'] == list(start) and
                 control.request('metrics')['pointer_window'] == probe['id'], 'GTK pointer')
            desk.send('mousedown', 1)
            wait(lambda: observer.pointer()['mask'] & 0x100, 'held left button')
            row['held'] = sample()
            offset = log.stat().st_size
            try:
                assert row['held']['window'] == probe['id'] and not row['held']['dialog'], row
                assert row['held']['pointer']['xy'] == list(start) and row['held']['pointer_grabbed'], row
                if phase == 'stable':
                    desk.send('mousemove', *destination)
                else:
                    # Order the exit after the crossing starts and before
                    # its XWM reply. Hold only this private server, leaving
                    # Luma, the host display and the Wayland client running.
                    assert desk.session['display'] != desk.session['xwayland_display']
                    server = desk.session['xwayland_pid']
                    proc = Path('/proc', str(server))
                    assert (proc/'exe').resolve().name == 'Xwayland'
                    assert int((proc/'stat').read_text().rsplit(') ', 1)[1].split()[1]) == desk.session['compositor_pid']
                    with paused_process(server):
                        started = time.monotonic()
                        desk.send('mousemove', *destination)
                        row['host'] = host.read()
                        assert row['host']['position'] == destination and row['host']['buttons'] == 0x100, row
                        while not any('tracking X11 drag crossing' in line for line in traces(log, offset)):
                            assert time.monotonic() < started + 1, 'crossing not observed'
                            time.sleep(.001)
                        client.terminate()
                        row['exit'] = client.wait(timeout=1)
                        assert row['exit'] == -signal.SIGTERM
                        # In the timeout case keep the X server paused until
                        # the real maintenance deadline completes the crossing.
                        if record['expire_barrier']:
                            while not any('finished X11 drag barrier' in line for line in traces(log, offset)):
                                assert time.monotonic() < started + 2, 'missing barrier timeout'
                                time.sleep(.002)
                        row['held_ms'] = round((time.monotonic()-started)*1000, 3)
                    wait(lambda: all(w['id'] != native['id'] for w in desk.state()['windows']), 'native target left')
                expect = native if phase == 'stable' else peer
                wait(lambda: control.request('metrics')['pointer_window'] == expect['id'], 'physical pointer hit', 2)
                wait(lambda: any('finished X11 drag barrier' in line for line in traces(log, offset)),
                     'XWM returned before release', 2)
                time.sleep(.1)
                row['before_release'] = sample()
                assert row['before_release']['window'] == expect['id'], row
            finally:
                row['trace'] = traces(log, offset)
                desk.send('mouseup', 1)
                time.sleep(.18)
                row['after_release'] = sample()
            check_sample(row, destination, phase == 'retracted',
                         phase == 'retracted' and record['expire_barrier'])
        desk.send('mousemove', *start)
        wait(lambda: observer.pointer()['xy'] == list(start) and not sample()['dialog'], 'first return to GTK')
        desk.send('click', 1)
        wait(lambda: sample()['dialog'] and find(parent=probe['id'], title='Luma X11 Probe Dialog'),
             'a new genuine click still works')
        record['fresh_click'] = True
    finally:
        if client.poll() is None:
            client.kill()
            client.wait(timeout=3)
        client.stdin.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--profile', choices=('debug', 'release'), default='release')
    parser.add_argument('--expire-barrier', action='store_true',
                        help='require an XWM timeout after the target exits, keeping the control case confirmed')
    args = parser.parse_args()
    target = DesktopTarget(HELPERS, args.installed_bundle)
    base = Path(tempfile.mkdtemp(prefix='x11-target-retract-', dir=verification_root(ROOT)))
    print(base, flush=True)
    run, home = base/'session', base/'home'
    home.mkdir(mode=0o700)

    def hashes():
        return source_digests(ROOT, target.root, drivers=DRIVERS, runtime=('tests/clients/gtk_probe.py',))

    result = dict(passed=False, sources=hashes(), expire_barrier=args.expire_barrier)
    flags = ['--profile', args.profile, '--with-x11']
    env = {'LUMA_COMPOSITOR_LOG': 'info,luma_compositor::xwayland::drop_site=debug'}
    try:
        with target.launch(run, home, base/'profile', demo=False, extra_args=flags, extra_env=env) as (proc, session):
            assert session['host_backend'] == 'x11' and session['session_pid'] == proc.pid
            pid = session['compositor_pid']
            assert int(Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()[1]) == proc.pid
            assert Path(f'/proc/{pid}/exe').resolve().name == 'luma-compositor'
            result.update(running_core_sha256=session['compositor_build']['sha256'], backend=session['host_backend'])
            with ControlClient(session['runtime']) as ctl, closing(XdndOrder(session)) as observer, \
                    closing(_transport.HostState(session['display'], session['xauthority'])) as host:
                exercise(HELPERS['Desktop'](run, session, ctl), observer, host, result)
        result['passed'] = True
    finally:
        try:
            target.check_seal(result)
            result['sources_unchanged'] = hashes() == result['sources']
            assert result['sources_unchanged']
        except Exception:
            result['passed'] = False
            raise
        finally:
            (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
