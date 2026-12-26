#!/usr/bin/env python3
"""Retire an RFB lease while a real GTK X11 button is held, then revisit it."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import runpy
import tempfile
import time

from control_client import ControlClient
from validation import DesktopTarget, source_digests, verification_root, wait
from validation_remote import RemoteInput
from validation_x11_landing import LANDING_MODES, X11Landing
from xdnd_order import XdndOrder


ROOT = Path(__file__).resolve().parents[1]
HELPERS = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
DRIVERS = ('scripts/verify-x11-pointer-retirement.py', 'scripts/verify-session-profile.py',
           'scripts/validation.py', 'scripts/validation_remote.py', 'scripts/xdnd_order.py',
           'scripts/verify-remote-input-integration.py', 'scripts/verify-headless.py', 'scripts/remote_measurement.py',
           'scripts/x11_test_client.py', 'scripts/control_client.py', 'scripts/validation_x11_landing.py')
SEAT = ('pointer_grabbed', 'pointer_buttons_pressed', 'pointer_internal_pressed_count',
        'keyboard_pressed_count', 'keyboard_forwarded_pressed_count')


def exercise(desk, observer, mode, check):
    control = desk.control

    def gtk():
        return HELPERS['read'](desk.run/'x11-state.json')

    def window():
        return next((w for w in desk.state()['windows'] if w['backend'] == 'x11'
                     and w['pid'] == desk.session['x11_pid'] and w['title'] == 'Luma X11 Probe'
                     and w['visible'] and w['buffer']), None)

    def snapshot(phase):
        metrics = control.request('metrics')
        values = dict(pointer=observer.pointer(), dialog_open=gtk()['dialog_open'],
                      window=metrics['pointer_window'], seat={key: metrics[key] for key in SEAT},
                      modifiers=metrics['keyboard_modifiers']['serialized'])
        check[phase] = values
        return values

    probe = wait(window, 'the X11 GTK application')
    landing = X11Landing(desk, observer, probe, mode, check) if mode in LANDING_MODES else None
    geometry = wait(lambda: (g := HELPERS['read'](desk.run/'x11-geometry.json'))
                    and 'dialog_button' in g and g, 'actual GTK button geometry')
    wait(lambda: 'dialog_open' in gtk(), 'GTK state')

    def point(name):
        return desk.hit_point(window(), dict(zip(('x', 'y', 'width', 'height'), geometry[name])))

    entry = point('entry')
    desk.send('mousemove', *entry, 'click', 1)
    wait(lambda: window()['active'] and control.request('metrics')['pointer_window'] == probe['id'],
         'active X11 application')
    initial = gtk()
    assert not initial['dialog_open']
    dock = wait(lambda: next((w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock'
                              and w['visible'] and w['buffer']), None), 'visible Dock')
    destination = desk.hit_point(dock, dict(x=0, y=0, width=dock['width'], height=dock['height']))
    start = point('dialog_button')
    check.update(start=start, destination=destination, probe=probe['id'], dock=dock['id'])
    desk.send('mousemove', *start)
    wait(lambda: (p := observer.pointer()) and p['xy'] == list(start) and not p['mask'] & 0x1f00,
         'X11 sees the pointer over the button')
    desk.send('mousedown', 1)
    wait(lambda: (p := observer.pointer()) and p['mask'] & 0x100, 'GTK button is held')
    snapshot('held')
    old = desk.remote
    if landing:
        landing.before_close(check['held'])
    elif mode in ('immediate', 'arrived'):
        desk.send('mousemove', *destination)
        if mode == 'arrived':
            wait(lambda: control.request('metrics')['pointer_window'] == dock['id'],
                 'the final motion has actually reached the compositor')
    if mode == 'cancel':
        # Send the same F22 and F24 sequence as viewer.js without a motion.
        from validation_remote import _transport as rfb
        old.send(rfb.key(0xffd3, True) + rfb.key(0xffd3, False) + rfb.key(0xffd5, True)
                 + rfb.pointer(0, *start) + rfb.key(0xffd5, False), 'cancel the held button')
        old.buttons = 0
        wait(lambda: (p := observer.pointer()) and not p['mask'] & 0x1f00, 'X11 consumes the cleanup up')
        phases = ('idle', 'revisited')
    else:
        retired = old.close(control)
        snapshot('fenced')
        phases = ('fenced', 'idle', 'resumed', 'revisited')
    time.sleep(0.1)
    snapshot('idle')
    if mode != 'cancel':
        desk.remote = RemoteInput(desk.session, desk.run, control)
        check['generation'] = [old.active['lease_generation'], desk.remote.active['lease_generation']]
        assert check['generation'][1] > check['generation'][0]
        assert desk.remote.active['terminal_count'] == retired['terminal_count'] == old.active['expected_terminal']
        snapshot('resumed')
    if landing:
        landing.first_motion(check, snapshot)
        phases += ('landed',)
    # Revisit the original widget before sending any new down/up pair.
    revisit = [start[0] + 1, start[1]]
    desk.send('mousemove', *revisit)
    time.sleep(0.1)
    snapshot('revisited')
    for phase in phases:
        sample = check[phase]
        assert not any(sample['seat'].values()) and not any(sample['modifiers'].values()), sample
        assert not sample['dialog_open'], phase
    assert not check['idle']['pointer']['mask'] & 0x1f00, 'X11 button still held after retirement'
    assert not check['revisited']['pointer']['mask'] & 0x1f00
    assert check['revisited']['pointer']['xy'] == revisit, 'first X11 position after cancellation was stale'
    if mode == 'arrived':
        assert check['idle']['window'] == dock['id']
    desk.send('mousemove', *entry, 'click', 1, 'key', 'End', 'x')
    wait(lambda: gtk()['text'] == initial['text'] + 'x', 'same GTK client processes a fresh edit')
    assert not gtk()['dialog_open']
    desk.send('mousemove', *start, 'click', 1)
    wait(lambda: gtk()['dialog_open'] and any(w['title'] == 'Luma X11 Probe Dialog'
         and w['parent'] == probe['id'] and w['active'] for w in desk.state()['windows']),
         'a fresh click opens the dialog')
    desk.send('key', 'Escape')
    wait(lambda: not gtk()['dialog_open'] and (w := window()) and w['id'] == probe['id'] and w['active'],
         'the original window regains focus')
    if landing:
        landing.finish()
    check['passed'] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--mode', choices=('stationary', 'immediate', 'arrived', 'cancel', *LANDING_MODES),
                        default='stationary')
    parser.add_argument('--repeat', type=int, default=1)
    parser.add_argument('--direct-desktop', action='store_true',
                        help='drive the Headless HD gateway with the same RFB input client')
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error('--repeat must be positive')
    target = DesktopTarget(HELPERS, args.installed_bundle)
    base = Path(tempfile.mkdtemp(prefix='x11-pointer-retirement-', dir=verification_root(ROOT)))
    print(base, flush=True)
    home, run = base/'home', base/'session'
    home.mkdir(mode=0o700)

    def hashes():
        return source_digests(ROOT, target.root, drivers=DRIVERS, runtime=('tests/clients/gtk_probe.py',))

    flags = ['--profile', args.profile, '--with-x11']
    if args.direct_desktop:
        flags.append('--direct-desktop')
    result = dict(passed=False, mode=args.mode, direct_desktop=args.direct_desktop, checks=[], sources=hashes())
    try:
        with target.launch(run, home, base/'profile', remote=not args.direct_desktop, demo=False,
                           extra_args=flags) as (_, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                result['host_backend'] = session['host_backend']
                if args.direct_desktop:
                    from remote_measurement import link_mode
                    check_backend = runpy.run_path(str(ROOT/'scripts/verify-headless.py'))['check_backend']
                    result['render_backend'] = check_backend(run, session, control)
                    assert Path(session['remote_exporter']['binary']).name == 'headless-capture'
                    assert link_mode((run/'remote-url').read_text().strip()) == 'hd'
                else:
                    assert session['display'] and session['host_window']
                desk = HELPERS['Desktop'](run, session, control, RemoteInput(session, run, control))
                try:
                    for iteration in range(args.repeat):
                        check = dict(iteration=iteration + 1, passed=False)
                        result['checks'].append(check)
                        with closing(XdndOrder(session)) as observer:
                            try:
                                exercise(desk, observer, args.mode, check)
                            except Exception:
                                check['windows'] = [{k: w.get(k) for k in
                                    ('title', 'id', 'pid', 'buffer', 'active', 'visible', 'mapped')}
                                    for w in desk.state()['windows'] if w['backend'] == 'x11']
                                raise
                        print('passed', iteration + 1, flush=True)
                finally:
                    desk.remote.close(control)
        result['passed'] = True
    except Exception as error:
        # Connection failures may include an authenticated URL.
        result['error'] = type(error).__name__
        if isinstance(error, AssertionError):
            result['error'] += ' ' + str(error)
        raise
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
