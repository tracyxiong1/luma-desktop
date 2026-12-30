#!/usr/bin/env python3
"""Check wallpaper click policy through Settings and a real desktop seat."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import tempfile
import time

from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))
MODES = ('off', 'always', 'grouped_work')
FRAME = ('workspace', 'x', 'y', 'width', 'height', 'tile', 'fullscreen', 'minimized')
LABEL = 'Click wallpaper to show desktop'


def exercise(desk, preference, phase, record):
    def state():
        return desk.state()

    def metrics():
        return desk.control.request('metrics')

    def grouped_work():
        return state().get('grouped_work')

    def shown():
        return state()['workspaces']['desktop_shown']

    def wait_shown(value):
        return wait(lambda: shown() is value, 'desktop visibility changes to ' + str(value))

    def stays_visible(label):
        end = time.monotonic() + .25
        while time.monotonic() < end:
            assert not shown(), label
            time.sleep(.04)

    def window(identity):
        return next(w for w in state()['windows'] if w['id'] == identity)

    def active(identity):
        return window(identity)['active']

    def geometry(identity):
        return tuple(window(identity)[key] for key in FRAME)

    def blank():
        outputs = state()['outputs']
        offset = sum(o['physical_width'] for o in outputs[:-1])
        x, y = offset + 18, round(64 * outputs[-1]['scale'])
        desk.send('mousemove', x, y)
        wait(lambda: metrics()['pointer_window'] is None, 'the pointer is over an unclaimed output region')
        return x, y

    def press_blank():
        point = blank()
        desk.send('mousedown', 1)
        wait(lambda: metrics()['pointer_buttons_pressed'] == 1, 'the real primary press is held')
        return point

    def release_blank():
        desk.send('mouseup', 1)
        wait(lambda: metrics()['pointer_buttons_pressed'] == 0, 'the real primary press drains')

    def click_blank():
        press_blank()
        release_blank()

    def hotkey(key):
        desk.send('key', 'Super_L+' + key)

    note = wait(lambda: next((w for w in state()['windows'] if w['pid'] == desk.session['demo_pid']
                              and w['visible'] and w['buffer']), None), 'the same real Notes demo window')
    note_id = note['id']
    if phase == 'restart':
        wait(lambda: state().get('wallpaper_click') == 'always', 'Shell reapplies the saved wallpaper click mode')
        click_blank()
        wait_shown(True)
        click_blank()
        wait(lambda: not shown() and note_id in metrics()['presented_windows'],
             'a new session uses the setting to hide and restore the actual window')
        assert SESSION['read'](preference)['reduce_motion'] is True
        record('the next session restores both the saved mode and the click behavior')
        return

    desk.click(window(note_id), dict(x=92, y=170, width=2, height=2))
    wait(lambda: active(note_id), 'the original Notes window receives focus before the empty-desktop click')
    if phase in ('fresh', 'right'):
        toward_right = phase == 'right'
        wait(lambda: state()['wallpaper_click'] == 'always', 'first login enables wallpaper clicks')
        outputs = state()['outputs']
        if len(outputs) == 2:
            # Span the 1x/1.5x seam while leaving the wallpaper click point clear.
            w = window(note_id)
            x, y = w['x']+150, w['y']+15
            seam = outputs[1]['x']
            desk.send('mousemove', x-12, y, 'mousemove', x, y, 'mousedown', 1)
            try:
                for dx in (16, 32, 52, 80):
                    desk.send('sleep', .08, 'mousemove', x+dx, y)
                # Keep the center on the primary so the window does not
                # resize to fit the narrower secondary during the animation.
                target = seam + (255 if toward_right else 130) - w['width']
                desk.send('mousemove', x+target-w['x'], y+40)
                wait(lambda: abs(window(note_id)['x']-target) <= 2, 'the title drag reaches its target')
            finally:
                desk.send('mouseup', 1)
            record(f'dragged Notes from {w["x"]} to {window(note_id)["x"]}')
            wait(lambda: (w := window(note_id))['x'] < seam-100
                 and w['x']+w['width'] > seam+80, 'Notes straddles the output seam')
            center = window(note_id)['x'] + window(note_id)['width']/2
            assert (center > (seam+outputs[1]['width'])/2) == toward_right, center
        original = geometry(note_id)
        def screenshot():
            session = desk.session
            return capture(session['display'], session['xauthority'], None, session['host_window'])

        def edge(shown):
            frame = screenshot()
            # The fixture lays out the physical buffers side by side.
            x = 0
            for output in state()['outputs']:
                scale = output['scale']
                y = output['physical_height']//2
                band = [frame.getpixel((x+i, y))[0] for i in range(round(10*scale))]
                contrast = max(band) - min(band)
                if (shown and contrast < 85) or (not shown and contrast > 10):
                    return None
                x += output['physical_width']
            return frame

        # Follow the white editor across the physical framebuffer. A single
        # window must not pull apart at the seam between different scales.
        scale = state()['outputs'][0]['scale']
        editor = window(note_id)
        row = round((editor['y']+editor['height']*0.65)*scale)
        def remaining(frame):
            # Measure from the exit edge so displacement decreases in both
            # directions. Only the part on the secondary is scaled by 1.5.
            def white(x):
                return min(frame.getpixel((x, row))) > 220
            last = next((x for x in reversed(range(frame.width)) if white(x)), -1)
            if last < 0 or len(outputs) == 1:
                return last
            first = next(x for x in range(last+1) if white(x))
            seam = outputs[0]['physical_width']
            def logical(x):
                return min(x, seam) + max(0, x-seam)/outputs[1]['scale']
            left, right = logical(first), logical(last+1)
            expected = (min(logical(frame.width), left+editor['width']) if toward_right
                        else max(0, right-editor['width']))
            actual = right if toward_right else left
            if abs(actual-expected) > 3:
                frame.save(desk.run/'split.png')
                raise AssertionError((left, right, expected, editor['width']))
            return frame.width-1-first if toward_right else last

        def transition(outgoing, reduced=False):
            press_blank()
            desk.send('mouseup', 1)
            samples = []
            intermediate = None
            deadline = time.monotonic()+3
            while time.monotonic() < deadline:
                frame = screenshot()
                pos = remaining(frame)
                if not samples or samples[-1] != pos:
                    samples.append(pos)
                if 10 < pos < initial-10 and intermediate is None:
                    intermediate = frame
                # A focus change at fractional scale can shift the last
                # antialiased edge pixel without moving the window.
                if (pos == -1 if outgoing else abs(pos-initial) <= 1):
                    break
            assert (samples[-1] == -1 if outgoing else abs(samples[-1]-initial) <= 1), samples
            if reduced:
                assert all(x == -1 or abs(x-initial) <= 1 for x in samples), samples
                return
            assert intermediate is not None, samples
            assert all((a-b if outgoing else b-a) >= -1 for a, b in zip(samples, samples[1:])), samples
            intermediate.save(desk.run/('sliding-out.png' if outgoing else 'sliding-in.png'))
            record(f'editor edge during {"exit" if outgoing else "return"}: {samples}')

        if len(outputs) == 2:
            target = (sum(o['physical_width'] for o in outputs)-editor['x']-1 if toward_right
                      else seam+round((editor['x']+editor['width']-seam)*outputs[1]['scale'])-1)
            wait(lambda: abs(remaining(screenshot())-target) <= 3, 'the editor is painted across both outputs')
        initial = remaining(screenshot())
        transition(True)
        wait_shown(True)
        wait(lambda: note_id not in metrics()['presented_windows'], 'Notes leaves the scene')
        wait(lambda: edge(True), 'Show Desktop frame appears on each output').save(desk.run/'revealed.png')
        # The window can clear the screen before its trailing shadow does.
        # Exercise a complete return separately from an in-flight reversal.
        time.sleep(.25)
        transition(False)
        wait(lambda: not shown() and active(note_id) and note_id in metrics()['presented_windows'],
             'the second click restores the focused Notes window')
        assert geometry(note_id) == original
        wait(lambda: edge(False), 'desktop frame fades away').save(desk.run/'restored.png')
        record('first login reveals the desktop and restores the original focused window')
        if toward_right:
            return
        if len(outputs) == 1:
            saved = SESSION['read'](preference)
            write_private_json(preference, dict(saved, reduce_motion=True))
            appearance = desk.run/'appearance'/f"{desk.session['shell_pid']}.json"
            wait(lambda: SESSION['read'](appearance)['reduce_motion'], 'Shell switches to reduced motion')
            transition(True, reduced=True)
            wait_shown(True)
            transition(False, reduced=True)
            wait(lambda: not shown() and active(note_id), 'reduced motion restores Notes')
            record('reduced motion switches directly between visible and hidden editor edges')
    else:
        click_blank()
        wait(lambda: not any(w['active'] for w in state()['windows']),
             'the empty desktop clears the previous window activation')
        stays_visible('profiles without a wallpaper click setting keep the action off')
        assert note_id in metrics()['presented_windows']
        assert 'wallpaper_click' not in SESSION['read'](preference)
        if phase == 'disabled':
            record('a new user who switches wallpaper clicks off stays opted out after login')
            return
        record('an empty-desktop click clears focus while the original window remains visible')

    settings = desk.open_app('System Settings', 'org.luma.Settings')
    settings_id = settings['id']
    def ui():
        return SESSION['read'](desk.run / 'display-settings.json')['ui']

    def wallpaper():
        return ui()['wallpaper']

    def activate(identity, operation='activate'):
        activate_window_menu(desk.control, desk.run, identity, desk.send, operation=operation)
        if state()['dock_keyboard']['active']:
            desk.send('key', 'Escape')
            wait(lambda: not state()['dock_keyboard']['active'], 'Dock focus is released after the action')

    def choose(mode):
        if not active(settings_id):
            activate(settings_id)
        desk.send('key', 'ctrl+f')
        wait(lambda: ui()['finder']['field']['focused'], 'Settings search receives focus')
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', 'click wallpaper')
        wait(lambda: ui()['finder']['names'][:1] == [LABEL], 'Settings finds the wallpaper click preference')
        desk.send('key', 'Return')
        wait(lambda: ui()['section'] == 'wallpaper' and wallpaper()['wallpaper_click_control']['focused'],
             'the search result focuses the real control')
        desk.send('key', 'space')
        wait(lambda: wallpaper()['wallpaper_click_popup'], 'the real policy popup opens')
        target = MODES.index(mode)
        for _ in MODES:
            previous = wallpaper()['wallpaper_click_highlighted']
            if previous == target:
                break
            desk.send('key', 'Down' if previous < target else 'Up')
            wait(lambda: wallpaper()['wallpaper_click_highlighted'] != previous, 'the keyboard advances the selection')
        assert wallpaper()['wallpaper_click_highlighted'] == target
        if mode == 'grouped_work' and 'click_elided' in wallpaper():
            time.sleep(.2)
            session = desk.session
            capture(session['display'], session['xauthority'], desk.run / 'grouped-menu.png', session['host_window'])
            assert wallpaper()['click_elided'] is False, 'longest policy label is clipped'
        desk.send('key', 'Return')
        wait(lambda: wallpaper()['wallpaper_click'] == mode and state()['wallpaper_click'] == mode,
             'Settings and compositor apply the same saved mode')
        saved = SESSION['read'](preference)
        assert saved.get('wallpaper_click', 'off') == mode
        if phase == 'fresh':
            assert saved['translucent_dock'] and saved['translucent_menu_bar']
        else:
            assert saved['reduce_motion'] is True

    if phase == 'fresh':
        choose('off')
        return

    choose('always')
    assert desk.control.request('set_wallpaper_click', mode='off')['reason'] == 'shell_registration_required'
    activate(note_id)
    wait(lambda: active(note_id), 'the original Notes window has keyboard focus')
    layouts = {identity: geometry(identity) for identity in (note_id, settings_id)}
    press_blank()
    stays_visible('wallpaper press alone must leave the desktop scene')
    release_blank()
    wait_shown(True)
    wait(lambda: not {note_id, settings_id} & set(metrics()['presented_windows']),
         'the displayed frame omits both live app windows')
    click_blank()
    wait(lambda: not shown() and active(note_id), 'a second complete click restores the same Notes focus')
    assert layouts == {identity: geometry(identity) for identity in layouts}
    record('an empty wallpaper release hides both windows and the next click restores their geometry and focus')

    for button in (3, 4):
        desk.send('mousemove', *blank(), 'click', button)
        stays_visible('right click and scroll must preserve the desktop scene')
        if button == 3:
            # The same coordinate is now covered by the desktop menu. Dismiss
            # it before exercising scroll and drag on the bare wallpaper.
            wait(lambda: metrics()['shell_popup_geometry'], 'the desktop menu owns the right click')
            assert {note_id, settings_id} <= set(metrics()['presented_windows'])
            desk.send('key', 'Escape')
            wait(lambda: not metrics()['shell_popup_geometry'] and active(note_id),
                 'Escape restores the original Notes focus')
            assert layouts == {identity: geometry(identity) for identity in layouts}
    x, y = press_blank()
    desk.send('mousemove', x + 50, y, 'sleep', .18, 'mousemove', x, y)
    release_blank()
    stays_visible('a drag that returns to the press coordinate must remain cancelled')
    desk.send('keydown', 'Shift_L')
    click_blank()
    desk.send('keyup', 'Shift_L')
    stays_visible('a modified click must preserve the desktop scene')
    record('the desktop keeps its windows after right click, scroll, drag and a modified primary click')

    desk.click(window(note_id), dict(x=92, y=170, width=2, height=2))
    desk.send('type', '--clearmodifiers', '--', 'paper')
    wait(lambda: SESSION['read'](desk.run / 'qt-ime.json').get('text') == 'paper',
         'the original Notes editor receives a real click and text')
    assert not shown()

    def desktop_item():
        data = SESSION['read'](desk.run / 'shell-state.json').get('desktop_items_ui', {})
        row = next((row for row in data.get('rows', []) if row['name'] == 'Wallpaper Probe.txt'), None)
        panel = next((w for w in state()['windows'] if w['shell_panel'] == 'desktop_items' and w['visible']), None)
        return (panel, row) if row and panel else None

    hotkey('d')
    wait_shown(True)
    panel, row = wait(desktop_item, 'the live desktop item is laid out on the revealed desktop')
    desk.click(panel, row)
    wait(lambda: SESSION['read'](desk.run / 'shell-state.json')['desktop_items_ui']['selected'].endswith('Wallpaper%20Probe.txt'),
         'the desktop item receives the click and is selected')
    assert shown() and metrics()['pointer_window'] == panel['id']
    click_blank()
    wait(lambda: not shown() and active(note_id), 'empty space restores Notes after selecting an item')
    record('application input and real desktop-item selection take priority over the wallpaper')

    desk.send('key', 'F11')
    wait(lambda: window(note_id)['fullscreen'] and not window(note_id)['layout_pending'],
         'Notes presents a fullscreen surface on the primary output')
    desk.send('mousemove', 18, round(64 * state()['outputs'][0]['scale']), 'click', 1)
    stays_visible('clicking the fullscreen output must leave its application visible')
    assert window(note_id)['fullscreen'] and note_id in metrics()['presented_windows']
    desk.send('key', 'F11')
    wait(lambda: not window(note_id)['fullscreen'] and not window(note_id)['layout_pending'],
         'Notes returns to its original layout after fullscreen')
    record('an ordinary click on the fullscreen output preserves the fullscreen window')

    choose('grouped_work')
    click_blank()
    stays_visible('Grouped Work policy is inactive in ordinary desktop mode')
    activate(note_id)
    hotkey('F12')
    wait(lambda: grouped_work() and active(note_id), 'Grouped Work presents the original Notes group')
    click_blank()
    wait_shown(True)
    assert grouped_work()['cards'] == []
    click_blank()
    wait(lambda: not shown() and active(note_id) and grouped_work() and grouped_work()['cards'],
         'the same foreground group and its side rail return')
    hotkey('F12')
    wait(lambda: grouped_work() is None, 'the ordinary window scene returns')
    record('the Grouped Work policy activates only in that mode and restores the same group and rail')

    choose('off')
    click_blank()
    stays_visible('explicitly turning the mode off disables wallpaper clicks')
    record('changing back to Off disables the action immediately')
    choose('always')

    if desk.remote:
        press_blank()
        desk.remote.close(desk.control)
        desk.remote = None
        wait(lambda: metrics()['pointer_buttons_pressed'] == 0, 'retiring the lease clears the captured press')
        assert not shown()
        desk.remote = RemoteInput(desk.session, desk.run, desk.control)
        click_blank()
        wait_shown(True)
        click_blank()
        wait_shown(False)
        record('an input lease can retire mid-click and a fresh authenticated lease starts a new click')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--first-login-only', action='store_true')
    parser.add_argument('--dual-output', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.first_login_only and args.installed_bundle:
        parser.error('first-login defaults are verified against the working tree')
    target = Path(tempfile.mkdtemp(prefix='wallpaper-click-', dir=ROOT / '.local/verification'))
    print(target, flush=True)
    home, profile = target / 'home', target / 'profile'
    home.mkdir(mode=0o700)
    desktop = home / 'Desktop'
    desktop.mkdir()
    (desktop / 'Wallpaper Probe.txt').write_text('desktop item fixture\n')
    SessionProfile(profile).close()
    preference = profile / 'config/luma/appearance.json'
    preference.parent.mkdir(mode=0o700)
    (profile / 'config/show-desktop-items').write_text('1\n')
    write_private_json(preference, dict(version=1, scheme='light', reduce_motion=True))
    product, manifest, launch = ROOT, None, SESSION['launch']
    if args.installed_bundle:
        product, manifest, launch = SESSION['installed_launch'](*args.installed_bundle)
    result = dict(passed=False, remote_input=args.remote_input, dual_output=args.dual_output,
                  bundle=manifest, verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                  compositor_builds=[], checks=[])
    flags = ['--profile', manifest['profile'] if manifest else 'debug']
    if args.dual_output:
        flags += ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.5']

    def record(label):
        result['checks'].append(label)
        print(label, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    try:
        phases = [] if args.first_login_only else ['change', 'restart']
        if not args.installed_bundle:
            if args.dual_output:
                phases.append('right')
            phases.extend(['fresh', 'disabled'])
        for phase in phases:
            if phase in ('fresh', 'right'):
                profile = target / ('right-profile' if phase == 'right' else 'first-profile')
                preference = profile / 'config/luma/appearance.json'
            run = target / phase
            with launch(run, home, profile, remote=args.remote_input, extra_args=flags) as (_, session):
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve().is_relative_to(product)
                result['compositor_builds'].append(session['compositor_build']['sha256'])
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, run, control) if args.remote_input else None
                    desk = SESSION['Desktop'](run, session, control, remote)
                    try:
                        if remote and not args.dual_output:
                            remote.configure_output(1080, 720, 1.5)
                            wait(lambda: desk.state()['outputs'][0]['scale'] == 1.5, 'the primary commits 1.5×')
                        exercise(desk, preference, phase, record)
                    finally:
                        if desk.remote:
                            desk.remote.close(control)
        assert [path_identity(path) for path in references] == before
        if args.installed_bundle:
            assert SESSION['installed_launch'](*args.installed_bundle)[:2] == (product, manifest)
        result['passed'] = True
    finally:
        (target / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
