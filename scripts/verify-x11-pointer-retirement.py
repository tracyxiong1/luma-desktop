#!/usr/bin/env python3
"""Check X11 pointer delivery after RFB cancellation, partial recovery or lease retirement."""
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


BUTTONS = {'left': (1,), 'right': (3,), 'middle': (2,), 'left-right': (1, 3),
           'right-left': (3, 1), 'left-middle': (1, 2), 'middle-left': (2, 1)}


def recover(remote, start, remaining):
    """Match viewer.js reconciliation without an intervening motion."""
    from validation_remote import _transport as rfb

    # Only a lost primary release withdraws a drag.
    left = remote.buttons & 1 and not remaining & 1
    withdraw = rfb.key(0xffd3, True) + rfb.key(0xffd3, False) if left else b''
    remote.send(withdraw + rfb.key(0xffd5, True) + rfb.pointer(remaining, *start)
                + rfb.key(0xffd5, False), 'recover lost pointer release')
    remote.buttons = remaining


def exercise(desk, observer, mode, check, buttons='left', lost_button=None):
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
    mask = 0
    for button in BUTTONS[buttons]:
        desk.send('mousedown', button)
        mask |= 1 << (button - 1)
        wait(lambda: (p := observer.pointer()) and (p['mask'] & 0x1f00) == mask << 8,
             f'X11 holds exactly the requested buttons after button {button}')
    held = snapshot('held')
    old = desk.remote
    if buttons != 'left':
        assert held['pointer']['xy'] == list(start) and held['window'] == probe['id'], held
        assert held['pointer']['mask'] & 0x1f00 == mask << 8 and old.buttons == mask, held
        assert not held['dialog_open'] and held['seat']['pointer_grabbed'], held
        assert held['seat']['pointer_internal_pressed_count'] == held['seat']['pointer_buttons_pressed'] == len(BUTTONS[buttons]), held
    if landing:
        landing.before_close(check['held'])
    elif mode in ('immediate', 'arrived'):
        desk.send('mousemove', *destination)
        if mode == 'arrived':
            wait(lambda: control.request('metrics')['pointer_window'] == dock['id'],
                 'the final motion has actually reached the compositor')
    if mode == 'cancel' or lost_button:
        if lost_button:
            button = next(b for b in BUTTONS[buttons] if b != BUTTONS[lost_button][0])
            remaining = 1 << (button - 1)
            recover(old, start, remaining)
            wait(lambda: (p := observer.pointer()) and p['mask'] & 0x1f00 == remaining << 8,
                 'only the lost button is released in X11')
            time.sleep(.1)
            partial = snapshot('partial')
            assert partial['pointer']['mask'] & 0x1f00 == remaining << 8, partial
            assert partial['window'] == probe['id'] and partial['pointer']['xy'] == list(start), partial
            assert partial['seat']['pointer_grabbed'], partial
            assert partial['seat']['pointer_internal_pressed_count'] == partial['seat']['pointer_buttons_pressed'] == 1
            assert not partial['dialog_open'], ('lost up activated the GTK button', partial)
            if mode == 'release':
                # A real move can reveal a missed up. The remaining physical
                # button must survive the move and drain on its own release.
                desk.send('mousemove', *destination)
                wait(lambda: control.request('metrics')['pointer_window'] == dock['id'], 'move reaches the Dock')
                moved = snapshot('after_motion')
                assert moved['pointer']['mask'] & 0x1f00 == remaining << 8, moved
                assert moved['seat']['pointer_grabbed'] and not moved['dialog_open'], moved
                assert moved['seat']['pointer_internal_pressed_count'] == moved['seat']['pointer_buttons_pressed'] == 1
                desk.send('mouseup', button)
        if mode == 'cancel':
            recover(old, start, 0)
    if mode in ('cancel', 'release'):
        wait(lambda: (p := observer.pointer()) and not p['mask'] & 0x1f00, 'X11 consumes the final up')
        phases = ('idle', 'revisited')
    else:
        retired = old.close(control)
        snapshot('fenced')
        phases = ('fenced', 'idle', 'resumed', 'revisited')
    time.sleep(0.1)
    snapshot('idle')
    if mode not in ('cancel', 'release'):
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


def exercise_drain(desk, observer, source, check, args):
    """Observe two real X11 clients across cancellation, recovery and destruction."""
    from validation_x11_landing import edges

    control = desk.control
    wait(lambda: any(w['pid'] == desk.session['x11_pid'] and w['visible'] and w['buffer']
                     for w in desk.state()['windows']), 'the managed GTK application')

    # After the peer closes, GTK can be stacked above the next test
    # window. Expose the lower calibration point below its 416 px content.
    xid = source.create('Luma X11 Drain', size=(450, 510))
    source.x.XSelectInput(source.display, xid, sum(1 << bit for bit in range(2, 7)))
    source.map(xid)
    probe = wait(lambda: next((w for w in desk.state()['windows'] if w.get('x11_id') == xid
                                and w['visible'] and w['buffer']), None), 'the controlled X11 source')
    peer = X11Landing(desk, observer, probe, 'x11-landing', check)
    start = [probe['x'] + probe['width']//2, probe['y'] + probe['height']//2]
    check.update(source=probe['id'], xid=xid, start=start, destination=peer.tail,
                 destroy=args.drain_source == 'destroy', repress=args.repress)
    desk.send('mousemove', *start)
    wait(lambda: observer.pointer()['xy'] == start and control.request('metrics')['pointer_window'] == probe['id'],
         'inside the controlled source')
    peer.collect('setup')
    source.x.XSync(source.display, 1)

    def sample(phase, held):
        def expected():
            m = control.request('metrics')
            return m if (m['pointer_grabbed'] == bool(held)
                         and m['pointer_internal_pressed_count'] == m['pointer_buttons_pressed'] == held) else None
        metrics = wait(expected, 'seat after ' + phase, 3)
        time.sleep(.08)
        source.x.XSync(source.display, 0)
        sent = []
        for event in source.events():
            if event.type in (4, 5) and event.key.window == xid:
                assert not event.key.send_event
                sent.append([event.type, event.key.keycode])
        receiver = peer.collect(phase)
        check[phase] = row = dict(pointer=observer.pointer(), window=metrics['pointer_window'],
                                  seat={key: metrics[key] for key in SEAT}, source_edges=sent)
        assert not edges(receiver), (phase, receiver)
        if phase != 'landed':
            assert not any(e['kind'] in ('enter', 'motion') for e in receiver), (phase, receiver)
        return row

    old = desk.remote
    lost = BUTTONS[args.lost_button][0]
    kept = next(b for b in BUTTONS[args.buttons] if b != lost)
    mask = 1 << (kept - 1)
    for button in BUTTONS[args.buttons]:
        desk.send('mousedown', button)
        wait(lambda: observer.pointer()['mask'] & 0x1f00 == old.buttons << 8, 'requested X11 buttons')
    held = sample('held', 2)
    assert held['source_edges'] == [[4, b] for b in BUTTONS[args.buttons]], held
    recover(old, start, mask)
    partial = sample('partial', 1)
    assert partial['pointer']['mask'] & 0x1f00 == mask << 8, partial
    assert partial['source_edges'] == [[5, lost]], partial
    if check['destroy']:
        source.destroy(xid)
        wait(lambda: all(w['id'] != probe['id'] for w in desk.state()['windows']), 'removed the source')
        sample('destroyed', 1)
    desk.send('mousemove', *peer.tail)
    wait(lambda: control.request('metrics')['pointer_window'] == peer.window, 'Core points at the second window')
    moved = sample('moved', 1)
    assert moved['pointer']['mask'] & 0x1f00 == mask << 8, moved
    final = kept
    if args.repress:
        # This down belongs to the cancelled sequence. No client received it.
        desk.send('mousedown', lost)
        added = sample('added', 2)
        assert added['pointer']['mask'] & 0x1f00 == mask << 8, added
        assert not any(e[0] == 4 for e in added['source_edges']), added
        desk.send('mouseup', kept)
        old_released = sample('old_released', 1)
        assert not old_released['pointer']['mask'] & 0x1f00, old_released
        final = lost
    if args.mode == 'release':
        desk.send('mouseup', final)
        idle = sample('idle', 0)
    else:
        retired = old.close(control)
        idle = sample('idle', 0)
        desk.remote = RemoteInput(desk.session, desk.run, control)
        check['generation'] = [old.active['lease_generation'], desk.remote.active['lease_generation']]
        assert check['generation'][1] > check['generation'][0]
        assert desk.remote.active['terminal_count'] == retired['terminal_count'] == old.active['expected_terminal']
        sample('resumed', 0)
    tail = [event for phase in ('destroyed', 'moved', 'added', 'old_released', 'idle', 'resumed')
            if phase in check for event in check[phase]['source_edges']]
    assert tail == ([] if check['destroy'] else [[5, kept]]), tail
    desk.send('mousemove', *peer.target)
    wait(lambda: control.request('metrics')['pointer_window'] == peer.window, 'new input reaches the second X11 client')
    first = sample('landed', 0)
    assert not idle['pointer']['mask'] & 0x1f00, ('old X11 button remained down', idle)
    assert not first['pointer']['mask'] & 0x1f00 and first['pointer']['xy'] == peer.target, first
    assert first['pointer']['child'] == peer.info['child'], first
    moves = [e for e in peer.events['landed'] if e['kind'] in ('enter', 'motion')]
    assert moves and all(e['xy'] == peer.target for e in moves), peer.events
    desk.send('click', 1)
    wait(lambda: len(edges(peer.collect('fresh'))) >= 2, 'new click reaches the receiver')
    assert [(e['kind'], e['button'], e['xy']) for e in edges(peer.events['fresh'])] == [
        ('press', 1, peer.target), ('release', 1, peer.target)]
    peer.finish()
    check['passed'] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--mode', choices=('stationary', 'immediate', 'arrived', 'cancel', 'release', *LANDING_MODES),
                        default='stationary')
    parser.add_argument('--buttons', choices=BUTTONS, default='left',
                        help='hold these real X11 buttons in order before retirement or explicit cancellation')
    parser.add_argument('--lost-button', choices=('left', 'middle', 'right'),
                        help='recover one missing release, then cancel, disconnect (stationary) or release the other')
    parser.add_argument('--drain-source', choices=('live', 'destroy'),
                        help='observe the original and next X11 client while the remaining button drains')
    parser.add_argument('--repress', action='store_true', help='add a new button while the original one drains')
    parser.add_argument('--repeat', type=int, default=1)
    parser.add_argument('--direct-desktop', action='store_true',
                        help='drive the Headless HD gateway with the same RFB input client')
    args = parser.parse_args()
    if args.buttons != 'left' and args.mode in LANDING_MODES:
        parser.error('the second X11 window fixture requires a primary-button grab')
    if args.mode == 'release' and not args.lost_button:
        parser.error('--mode release requires --lost-button')
    if args.lost_button and (args.mode not in ('cancel', 'stationary', 'release')
                             or len(BUTTONS[args.buttons]) != 2
                             or BUTTONS[args.lost_button][0] not in BUTTONS[args.buttons]):
        parser.error('--lost-button requires cancel, stationary or release with two buttons including the lost one')
    if args.drain_source and (not args.lost_button or args.mode not in ('stationary', 'release')):
        parser.error('--drain-source requires --lost-button and stationary or release')
    if args.repress and not args.drain_source:
        parser.error('--repress requires --drain-source')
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
    if args.buttons != 'left':
        result['button_order'] = BUTTONS[args.buttons]
    if args.lost_button:
        result['lost_button'] = args.lost_button
    if args.drain_source:
        result.update(drain_source=args.drain_source, repress=args.repress)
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
                                if args.drain_source:
                                    with closing(XdndOrder(session)) as source:
                                        exercise_drain(desk, observer, source, check, args)
                                else:
                                    exercise(desk, observer, args.mode, check, args.buttons, args.lost_button)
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
