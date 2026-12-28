#!/usr/bin/env python3
"""Check actual Electron title bar input and the X11 server decoration boundary."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import tempfile

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_dock import activate_window, activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
ELECTRON_PROBE = runpy.run_path(str(ROOT/'scripts/verify-electron-ime.py'))


def rect(window):
    return [window[key] for key in ('x', 'y', 'width', 'height')]


def x11_properties(session, window):
    env = dict(os.environ, DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'])
    return subprocess.check_output(
        ['xprop', '-id', str(window['x11_id']), '_MOTIF_WM_HINTS',
         '_NET_WM_WINDOW_TYPE', '_NET_FRAME_EXTENTS'], env=env, text=True, timeout=5)


def top_extent(properties):
    extents = re.search(r'_NET_FRAME_EXTENTS\(CARDINAL\) = (\d+), (\d+), (\d+), (\d+)', properties)
    return int(extents[3]) if extents else None


def configure_scale(desk, scale):
    width, height = 1280, 800
    if desk.remote:
        reply = desk.remote.configure_output(width, height, scale)
    else:
        reply = desk.control.request('configure_output', width=width, height=height, scale=scale)
    assert reply['status'] == 'accepted', reply
    output = wait(lambda: (output if (output := desk.state()['outputs'][0])['presented_configuration_id']
                           == reply['configuration_id'] and output['scale'] == scale else None),
                  'requested Electron test scale is presented')
    assert [output['width'], output['height']] == [width, height]
    assert [output['physical_width'], output['physical_height']] == [round(width * scale), round(height * scale)]
    return output


def caption_pixels(image, window, inset, scale, legacy):
    x = round((window['x'] + (4 if legacy else 12)) * scale)
    top = round(window['y'] * scale)
    content = round((window['y'] + inset) * scale)
    color = (219, 225, 233) if legacy else (250, 250, 252)
    rows = [y for y in range(top-2, content+2) if image.getpixel((x, y)) == color]
    assert rows and rows == list(range(rows[0], rows[-1]+1)), (top, content, rows)
    assert abs(rows[0]-top) <= 2 and abs(rows[-1]+1-content) <= 2, (top, content, rows)
    assert image.getpixel((x, content+3)) == (255, 255, 255)
    return len(rows)


def unicode_caption(desk, window, scale, inset, current, directory, legacy):
    session = desk.session
    env = dict(os.environ, DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'])
    left, top = round(window['x']*scale), round(window['y']*scale)
    right = round((window['x']+window['width'])*scale)
    bottom = round((window['y']+inset)*scale)
    button_left = round((window['x']+window['width']-3*inset)*scale)
    if legacy:
        controls = (button_left-left+2, 2, right-left-2, bottom-top-2)
    else:
        controls = (round(12*scale), 2, round(72*scale), bottom-top-2)

    def snapshot():
        image = capture(session['display'], session['xauthority'], None, session['host_window'])
        return image.crop((left, top, right, bottom))

    def painted_caption():
        image = snapshot()
        strip = image.crop(controls)
        if not legacy:
            colors = dict((color, n) for n, color in strip.getcolors(strip.width*strip.height))
            if all(colors.get(rgb, 0) >= 8 for rgb in ((255, 95, 87), (254, 188, 46), (40, 200, 64))):
                return image
            return None
        background = (219, 225, 233)
        if image.getpixel((4, 3)) == background and strip.getpixel((0, 0)) == background:
            if any(max(strip.getpixel((x, y))) <= 180 for y in range(strip.height) for x in range(strip.width)):
                return image
        return None

    def set_title(title, previous):
        subprocess.run(['xprop', '-id', str(window['x11_id']), '-f', '_NET_WM_NAME', '8u',
                        '-set', '_NET_WM_NAME', title], env=env, check=True, capture_output=True, timeout=5)
        wait(lambda: current()['title'] == title[:512], 'the current X11 window publishes its UTF-8 title')
        candidate = previous

        def settled():
            nonlocal candidate
            image = snapshot()
            pixels = image.tobytes()
            ready = pixels != previous and pixels == candidate
            candidate = pixels
            return image if ready else None

        try:
            return wait(settled, 'the title pixels change and settle', 2)
        except AssertionError:
            return snapshot()

    original = wait(painted_caption, 'the caption and control glyphs have reached the framebuffer')
    first = set_title('中文标题', original.tobytes())
    second = set_title('窗口文件', first.tobytes())
    mixed = '中文标题 — Ελληνικά — مرحبا — 📝'
    mixed_image = set_title(mixed, second.tobytes())
    mixed_image.save(directory/'unicode-title.png')
    long_image = set_title(mixed * 48, mixed_image.tobytes())
    long_image.save(directory/'unicode-long-title.png')
    original_buttons = original.crop(controls).tobytes()
    return {
        'distinct_ideographs': first.tobytes() != second.tobytes(),
        'mixed_title_repainted': mixed_image.tobytes() != second.tobytes(),
        'long_title_repainted': long_image.tobytes() != mixed_image.tobytes(),
        'button_pixels_preserved': all(image.crop(controls).tobytes() == original_buttons
                                       for image in (first, second, mixed_image, long_image)),
        'title_sha256': [hashlib.sha256(image.tobytes()).hexdigest()
                         for image in (first, second, mixed_image, long_image)],
    }


def exercise(desk, electron, backend, report, directory, *, legacy=False, cycle_scales=False, verify_unicode=False):
    original, state = ELECTRON_PROBE['open_probe'](
        desk, electron, backend, 'org.luma.ElectronFrame.' + backend)
    identity = original['id']

    def current():
        return next((window for window in desk.state()['windows'] if window['id'] == identity), None)

    def check(name, *, passed=True, **evidence):
        report['checks'].append(dict(name=name, passed=passed, **evidence))
        print(backend, name, 'pass' if passed else 'fail', flush=True)

    if not current()['active']:
        activate_window(desk.control, desk.run, identity, desk.send, overflow='keyboard')
    original = wait(lambda: current() if current()['active'] else None, 'original Electron window active')
    initial = state()
    inset = initial['content']['y'] - initial['frame']['y']
    output = desk.state()['outputs'][0]
    work_area = rect(output['work_area'])
    scale = output['scale']
    report.update(window=rect(original), app_frame=initial['frame'], app_content=initial['content'],
                  scale=scale, physical_output=[output['physical_width'], output['physical_height']],
                  versions={key: initial['versions'][key] for key in ('electron', 'chrome', 'node')})
    session = desk.session
    image = capture(session['display'], session['xauthority'], directory/(backend+'.png'), session['host_window'])

    def point(x, y):
        return ('mousemove', round(x*scale), round(y*scale))

    def double_click(x, y):
        desk.send(*point(x, y))
        wait(lambda: desk.control.request('metrics')['pointer_window'] == identity, 'pointer enters the caption')
        desk.send('sleep', .12, 'click', 1, 'sleep', .12, 'click', 1)

    drag_offset = 100 if backend == 'x11' else 72

    def drag_caption():
        x, y = original['x'] + drag_offset, original['y'] + inset//2
        desk.send(*point(x, y), 'sleep', .12, 'mousedown', 1)
        try:
            for dx in (12, 28, 48, 64, 82, 96):
                desk.send('sleep', .08, *point(x+dx, y+dx//2))
        finally:
            desk.send('mouseup', 1)

        def settled_drag():
            window = current()
            if not window or abs(window['x']-original['x']-96) > 1 or abs(window['y']-original['y']-48) > 1:
                return None
            metrics = desk.control.request('metrics')
            if metrics['pointer_buttons_pressed'] or metrics['pointer_grabbed']:
                return None
            if backend == 'x11':
                content = state()['content']
                if content['x'] != window['x'] or content['y'] != window['y'] + inset:
                    return None
            return window

        floating = wait(settled_drag, 'the original window and its client settle after the final drag motion')
        assert rect(floating)[2:] == rect(original)[2:]
        check('caption drag keeps the original size', rect=rect(floating))
        return floating

    def caption_click(window, action):
        # Electron's native Wayland caption follows the session's
        # close,minimize,maximize: preference. X11 uses the server frame.
        offset = {'close': .5, 'minimize': 2.5}[action] * inset
        if backend == 'x11':
            offset = window['width'] - offset if legacy else {'close': 22, 'minimize': 42}[action]
        x = round(window['x'] + offset)
        y = window['y'] + inset//2
        desk.send(*point(x, y), 'sleep', .12, 'click', 1)

    def resize_outer_corner(window, dx, dy):
        x, y, width, height = rect(window)
        corner = (x+width+2, y+height+2)
        desk.send(*point(*corner), 'mousedown', 1)
        try:
            wait(lambda: desk.control.request('metrics')['pointer_grabbed'],
                 'the server frame owns the pointer at its outer corner')
            desk.send(*point(corner[0]+dx, corner[1]+dy))
            expected = [x, y, width+dx, height+dy]
            resized = wait(lambda: (w if rect(w := current()) == expected else None),
                           'the server frame resizes from its outer corner')
        finally:
            desk.send('mouseup', 1)
        wait(lambda: not desk.control.request('metrics')['pointer_grabbed'], 'the resize grab releases')
        wait(lambda: ((content := state()['content'])['width'], content['height'])
             == (expected[2], expected[3]-inset), 'Electron reports the resized content dimensions')
        return resized

    if backend == 'wayland':
        assert 20 <= inset <= 64, inset
        check('client caption above WebContents', inset=inset)
        floating = drag_caption()
        double_click(floating['x']+drag_offset, floating['y']+inset//2)
    else:
        props = x11_properties(session, original)
        assert '_NET_WM_WINDOW_TYPE_NORMAL' in props
        hints = re.search(r'_MOTIF_WM_HINTS\([^)]*\) = (.+)', props)
        assert hints, props
        flags, _, decorations, *_ = [int(word, 0) for word in hints[1].split(', ')]
        assert flags & 2 and decorations != 0, props
        inset = top_extent(props) or 0
        check('server frame extents for requested normal decorations', passed=inset > 0, properties=props)
        if inset:
            assert initial['content']['y'] == original['y'] + inset
            assert initial['content']['height'] + inset == original['height']
            report['presented_caption_pixels'] = caption_pixels(image, original, inset, scale, legacy)
            if verify_unicode:
                text = unicode_caption(desk, original, scale, inset, current, directory, legacy)
                check('multilingual caption repaints and fits before the original buttons',
                      passed=all(value for key, value in text.items() if key != 'title_sha256'), **text)
            floating = drag_caption()
            enlarged = resize_outer_corner(floating, 40, 32)
            assert rect(resize_outer_corner(enlarged, -40, -32)) == rect(floating)
            check('the server frame corner resizes and restores the original Electron content',
                  enlarged=rect(enlarged), restored=rect(floating))
            double_click(floating['x']+drag_offset, floating['y']+inset//2)
        else:
            floating = original
            activate_window_menu(desk.control, desk.run, identity, desk.send, operation='maximize')

    filled = wait(lambda: (w if (w:=current())['maximized'] and not w['layout_pending']
                            and rect(w)==work_area else None), 'original window fills the work area')
    check('caption or Window menu fills the work area', rect=rect(filled))
    if backend == 'wayland':
        filled_app = wait(lambda: (s if (s:=state())['frame']['width']==filled['width'] else None),
                          'Electron reports the filled frame')
        filled_inset = filled_app['content']['y'] - filled_app['frame']['y']
        double_click(filled['x']+drag_offset, filled['y']+filled_inset//2)
    elif inset:
        double_click(filled['x']+drag_offset, filled['y']+inset//2)
    else:
        activate_window_menu(desk.control, desk.run, identity, desk.send, operation='unmaximize')
    restored = wait(lambda: (w if not (w:=current())['maximized'] and not w['layout_pending']
                               and rect(w)==rect(floating) else None), 'original floating frame restored')
    check('caption or Window menu restores the original floating bounds', rect=rect(restored))
    if backend == 'x11' and inset:
        activate_window_menu(desk.control, desk.run, identity, desk.send, operation='fullscreen')
        wait(lambda: current()['fullscreen'] and not current()['layout_pending'], 'fullscreen layout commits')
        assert top_extent(x11_properties(session, current())) == 0
        activate_window_menu(desk.control, desk.run, identity, desk.send, operation='unfullscreen')
        wait(lambda: not current()['fullscreen'] and not current()['layout_pending'] and rect(current()) == rect(restored),
             'fullscreen exit restores the floating frame')
        assert top_extent(x11_properties(session, current())) == inset
        check('fullscreen removes the caption and restores its original extents')
        caption_click(restored, 'minimize')
        wait(lambda: current()['minimized'], 'caption minimizes the original window')
        activate_window(desk.control, desk.run, identity, desk.send, overflow='keyboard')
        wait(lambda: current()['active'] and not current()['minimized'], 'Dock restores the original window')
        check('caption minimizes the window and Dock restores it')
    editor = wait(lambda: (s if (s:=state())['frame']['width']==restored['width'] else None),
                  'Electron reports the restored frame')
    box, frame, content = (editor[key] for key in ('box', 'frame', 'content'))
    x = round(restored['x'] + content['x'] - frame['x'] + box['x'] + box['width']/2)
    inner_top = content['y'] if backend == 'x11' else restored['y'] + content['y'] - frame['y']
    y = round(inner_top + box['y'] + box['height']/2)
    desk.send(*point(x, y))
    wait(lambda: desk.control.request('metrics')['pointer_window'] == identity, 'pointer enters the restored window')
    desk.send('click', 1)
    wait(lambda: state()['focused'], 'the original Electron editor receives focus')
    desk.send('type', 'restored')
    typed = wait(lambda: (s if (s:=state())['text']=='restored' else None),
                 'original Electron editor receives typing')
    assert any(event['trusted'] and event['type']=='input' for event in typed['events'])
    check('restored editor receives trusted input', text=typed['text'])
    if backend == 'x11' and inset and cycle_scales:
        expected_text = typed['text']
        for scale, suffix in zip((1.25, 1.5, 2, 1), 'abcd'):
            changed = configure_scale(desk, scale)
            same = wait(lambda: (w if (w:=current()) and w['active'] and not w['layout_pending']
                                 and rect(w)==rect(restored) else None), 'same floating window at the new scale')
            assert same['pid'] == original['pid'] and same['x11_id'] == original['x11_id']
            assert top_extent(x11_properties(session, same)) == inset
            assert state()['text'] == expected_text
            snapshot = capture(session['display'], session['xauthority'], None, session['host_window'])
            rows = caption_pixels(snapshot, same, inset, scale, legacy)
            desk.send(*point(x, y), 'click', 1, 'key', 'ctrl+End', suffix)
            expected_text += suffix
            wait(lambda: state()['text']==expected_text, 'original editor accepts typing at the new scale')
            check('live scale keeps the original caption and editor',
                  scale=scale, physical_output=[changed['physical_width'], changed['physical_height']],
                  caption_pixels=rows, text=expected_text)
    if inset:
        if backend == 'x11':
            x, y = restored['x']+(restored['width']-inset//2 if legacy else 22), restored['y']+inset//2
            desk.send(*point(x, y), 'sleep', .12, 'mousedown', 1,
                      *point(x, y+2*inset), 'sleep', .12, 'mouseup', 1, 'sleep', .12)
            assert current() is not None
            check('releasing outside Close keeps the original window')
        caption_click(restored, 'close')
        wait(lambda: current() is None, 'caption close removes the original window')
        check('pointer closes the original window from its caption')
        # The next probe uses the launcher on a recentered Dock.
        def released():
            shell = ELECTRON_PROBE['SUPPORT']['read'](desk.run/'shell-state.json')
            buttons = shell.get('switcher_ui', {}).get('dock_buttons')
            return buttons is not None and all(b.get('desktop_id') != 'org.luma.ElectronFrame.' + backend + '.desktop'
                                               for b in buttons)
        wait(released, 'closed Electron application leaves the Dock')
    if backend == 'x11':
        custom, state = ELECTRON_PROBE['open_probe'](
            desk, electron, backend, 'org.luma.ElectronFrame.frameless', frameless=True)
        check('explicitly frameless X11 window keeps its original content height',
              passed=top_extent(x11_properties(session, custom)) in (None, 0)
              and state()['content']['height'] == custom['height'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('electron', type=Path, help='path to the Electron binary')
    parser.add_argument('--profile', choices=('debug', 'release'), default='release')
    parser.add_argument('--legacy-caption', action='store_true', help='check historical right-side X11 glyphs')
    parser.add_argument('--remote', action='store_true', help='send input over authenticated RFB')
    parser.add_argument('--backend', choices=('wayland', 'x11', 'both'), default='both')
    parser.add_argument('--scale', type=float, choices=(1, 1.25, 1.5, 2), default=1,
                        help='output scale for the isolated session')
    parser.add_argument('--cycle-scales', action='store_true', help='exercise live scale changes on the same X11 window')
    parser.add_argument('--verify-unicode', action='store_true', help='check live multilingual X11 titles')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--report-dir', type=Path, help='new directory for evidence and the isolated session')
    args = parser.parse_args()
    if args.cycle_scales and (args.scale != 1 or args.backend == 'wayland'):
        parser.error('--cycle-scales requires the X11 backend at an initial scale of 1')
    if args.verify_unicode and args.backend == 'wayland':
        parser.error('--verify-unicode requires the X11 backend')
    electron = args.electron.resolve(strict=True)
    if args.report_dir is None:
        directory = Path(tempfile.mkdtemp(dir=ROOT/'.local', prefix='electron-window-frame-'))
    else:
        directory = args.report_dir.resolve()
        directory.mkdir(mode=0o700, parents=True)
    print(directory, flush=True)
    home = directory/'home'
    home.mkdir(mode=0o700)
    run = directory/'session'
    with electron.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    result = dict(passed=False, legacy_caption=args.legacy_caption, input='RFB' if args.remote else 'XTEST', electron_sha256=digest, backends={})
    support = ELECTRON_PROBE['SUPPORT']
    launch = support['launch']
    product = ROOT
    profile = args.profile
    if args.installed_bundle:
        product, manifest, launch = support['installed_launch'](*args.installed_bundle)
        profile = manifest['profile']
        result['installed_bundle'] = {key: manifest[key] for key in ('name', 'commit', 'profile', 'payload')}
    # Keep the drag path clear of unrelated GTK probe alignment guides.
    flags = ('--profile', profile, '--with-xwayland')
    if (args.scale != 1 or args.cycle_scales) and not args.remote:
        flags += ('--max-output-size', '3200x2400')
    try:
        with launch(run, home, None, remote=args.remote, demo=False, extra_args=flags) as (process, session):
            result['core_sha256'] = session['compositor_build']['sha256']
            if args.installed_bundle:
                executable = Path('/proc', str(session['compositor_pid']), 'exe')
                assert executable.resolve() == product/'target'/profile/'luma-compositor'
                with executable.open('rb') as stream:
                    assert hashlib.file_digest(stream, 'sha256').hexdigest() == result['core_sha256']
            with ControlClient(session['runtime']) as control:
                peer = RemoteInput(session, run, control) if args.remote else None
                try:
                    desk = ELECTRON_PROBE['Desktop'](run, session, control, peer)
                    if args.scale != 1:
                        configure_scale(desk, args.scale)
                    for backend in ('wayland', 'x11') if args.backend == 'both' else (args.backend,):
                        report = result['backends'][backend] = {'checks': []}
                        exercise(desk, electron, backend, report, directory, cycle_scales=args.cycle_scales,
                                 legacy=args.legacy_caption, verify_unicode=args.verify_unicode)
                finally:
                    if peer:
                        assert peer.close(control)['phase'] == 'fenced'
        assert process.returncode == 0
        result['passed'] = all(check['passed'] for report in result['backends'].values() for check in report['checks'])
    finally:
        (directory/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
