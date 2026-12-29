#!/usr/bin/env python3
"""Test external focus loss in a standalone Firefox over one isolated direct HD lease."""
import argparse
from contextlib import closing, contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import runpy
import secrets
import subprocess
import tempfile
import traceback
from urllib.parse import urlsplit

from PIL import ImageChops

from capture import capture
from control_client import ControlClient
from display_lease import DisplayLease, wait_xserver
from network_fault import FaultProxy
from remote_measurement import check_capture, link_mode
from validation import DesktopTarget, owned_process, verification_root, wait
from validation_remote import _transport, wait_for_frame_encoding


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT/'scripts'
CANCEL = runpy.run_path(str(SCRIPTS/'verify-direct-cancel.py'))
READ = CANCEL['SESSION']['read']
MANAGED = runpy.run_path(str(SCRIPTS/'verify-remote-firefox.py'))['owned_process']


def sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def desktop_bottom(image, desktop_height=None):
    if image.width < 10:
        return None

    # The direct viewer centers the framebuffer below a 44 CSS pixel
    # toolbar. At 2x, aligning to four logical pixels leaves 0..7 spare
    # device pixels. Find both painted edges, independent of Firefox chrome.
    if desktop_height is not None and desktop_height > 0:
        toolbar, border = (249, 250, 252), (220, 225, 234)
        for gap in range(8):
            end = image.height - desktop_height - gap
            if end < 88:
                break
            if all(image.getpixel((x, end - offset)) == (border if offset <= 2 else toolbar)
                   for x in (4, image.width - 5) for offset in range(1, 89)):
                return image.height - gap // 2

    # Older installed bundles have a status footer instead. Its CSS
    # height can be fractional, so measure the actual padding at each edge.
    background = (238, 241, 247)

    def edge(x):
        for offset in range(1, min(192, image.height)):
            if image.getpixel((x, image.height - offset)) != background:
                return image.height - offset + 1

    left, right = edge(4), edge(image.width - 5)
    if left and left == right and image.height - left >= 24:
        return left
    return None


@contextmanager
def standalone(executable, link, report):
    """No installed profile, private X11 authority and no real desktop session bus."""
    with ExitStack() as stack:
        # Use a short private runtime path for the helper processes' Unix sockets.
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='luma-esr-')))
        lease = stack.enter_context(DisplayLease(300, 400))
        env = dict(os.environ, DISPLAY=f':{lease.number}', XAUTHORITY=str(directory/'Xauthority'),
                   MOZ_ENABLE_WAYLAND='0', GDK_BACKEND='x11', HOME=str(directory),
                   XDG_CONFIG_HOME=str(directory/'config'), XDG_CACHE_HOME=str(directory/'cache'),
                   XDG_DATA_HOME=str(directory/'data'), XDG_STATE_HOME=str(directory/'state'),
                   XDG_RUNTIME_DIR=str(directory))
        for key in ('DBUS_SESSION_BUS_ADDRESS', 'DBUS_STARTER_ADDRESS', 'SESSION_MANAGER',
                    'WAYLAND_DISPLAY', 'AT_SPI_BUS_ADDRESS', 'PULSE_SERVER'):
            env.pop(key, None)
        subprocess.run(['xauth', '-f', env['XAUTHORITY'], 'add', env['DISPLAY'], '.', secrets.token_hex(16)],
                       env=env, check=True, timeout=5, capture_output=True)

        def spawn(args, name, **kwargs):
            log = stack.enter_context((directory/(name+'.log')).open('wb'))
            return stack.enter_context(owned_process(args, env=env, stderr=log, stop_timeout=10,
                                                     stdout=kwargs.pop('stdout', log), **kwargs))

        xvfb = spawn(['Xvfb', env['DISPLAY'], '-screen', '0', '3200x2400x24', '-noreset', '-nolisten', 'tcp',
                      '-auth', env['XAUTHORITY']], 'xvfb', pass_fds=(lease.fd,))
        wait_xserver(xvfb, lease.number)
        wait(lambda: subprocess.run(['xprop', '-root'], env=env, timeout=3, capture_output=True).returncode == 0,
             'the private X server accepts authenticated clients')
        # Reserve Super+Tab for the Luma viewer on this display only.
        shortcuts = directory/'config/xfce4/xfconf/xfce-perchannel-xml/xfce4-keyboard-shortcuts.xml'
        shortcuts.parent.mkdir(parents=True, exist_ok=True)
        shortcuts.write_text('''<channel name="xfce4-keyboard-shortcuts" version="1.0">
  <property name="xfwm4" type="empty"><property name="custom" type="empty">
    <property name="override" type="bool" value="true"/>
  </property></property>
</channel>
''')
        manager = stack.enter_context(MANAGED(['dbus-run-session', '--', 'xfwm4', '--compositor=off'], env))

        def managing():
            if manager.poll() is not None:
                report['window_manager_exit'] = manager.returncode
                raise RuntimeError('Private window manager exited')
            return '_NET_SUPPORTING_WM_CHECK(WINDOW)' in subprocess.check_output(
                ['xprop', '-root', '_NET_SUPPORTING_WM_CHECK'], env=env, text=True, timeout=3)

        wait(managing, 'private window manager')
        profile = directory/'profile'
        profile.mkdir(mode=0o700)
        (profile/'user.js').write_text(
            'user_pref("browser.shell.checkDefaultBrowser", false);\n'
            'user_pref("browser.startup.homepage_override.mstone", "ignore");\n'
            'user_pref("browser.aboutwelcome.enabled", false);\n'
            'user_pref("browser.preonboarding.enabled", false);\n'
            'user_pref("browser.translations.automaticallyPopup", false);\n'
            'user_pref("layout.css.devPixelsPerPx", "2.0");\n')
        page = directory/'connect.html'
        page.write_text('<script>location.replace('+json.dumps(link)+')</script>')
        page.chmod(0o600)
        stack.callback(page.unlink, missing_ok=True)
        browser = spawn([str(executable), '--no-remote', '--new-instance', '--profile', str(profile),
                         '--width', '1420', '--height', '1020',
                         page.as_uri()], 'firefox')
        target = spawn(['xmessage', '-title', CANCEL['FOCUS_TARGET'], '-geometry', '190x82+2980+2280',
                        'Separate focus target'], 'outside')

        def send(*args, check=True):
            return subprocess.run(['xdotool', *map(str, args)], env=env, text=True, check=check,
                                  capture_output=True, timeout=4).stdout.strip()

        def find(pid, title):
            matches = send('search', '--all', '--onlyvisible', '--pid', pid, '--name', '^'+title, check=False)
            return next(iter(matches.splitlines()), None)

        def frame():
            # Read the private X11 window pixels without connecting automation
            # to Firefox. A controlled browser may keep the tab focused.
            return capture(env['DISPLAY'], env['XAUTHORITY'], None, wid)

        wid = wait(lambda: find(browser.pid, 'Luma Desktop'), 'standalone Firefox on the private display', 30)
        outside = wait(lambda: send('search', '--onlyvisible', '--name', '^'+CANCEL['FOCUS_TARGET']+'$',
                                    check=False), 'private external focus window')
        assert outside.isdecimal() and wid != outside and target.poll() is None
        running = Path('/proc', str(browser.pid), 'exe')
        assert running.resolve(strict=True) == executable
        report['browser'] = dict(pid=browser.pid, executable=executable.name, sha256=sha256(running),
                                 version=subprocess.check_output([str(executable), '--version'], env=env,
                                                                 text=True, timeout=5).strip())
        assert report['browser']['sha256'] == sha256(executable)
        send('windowactivate', '--sync', wid)
        yield browser.pid, wid, outside, send, frame
        assert browser.poll() is None and target.poll() is None
    assert not Path(f'/tmp/.X11-unix/X{lease.number}').exists()


def exercise(run, session, control, proxy, report, wid, outside, send, frame):
    def state():
        return control.state()['state']

    def metrics():
        return control.request('metrics')

    def neutral():
        m = metrics()
        return (CANCEL['DIRECT']['clean_seat'](m) and not m['pointer_move_window']
                and not any(m['ime_gate'][key] for key in ('pending_keys', 'suppressed_keys'))
                and not any(m['system_keys'][key] for key in ('physical_keys', 'consumed_keys', 'pending_prefix',
                                                              'gesture', 'passthrough')))

    def note():
        return next((w for w in state()['windows'] if w['pid'] == session['demo_pid'] and w['mapped']
                     and w['visible'] and w['buffer'] and not w['layout_pending']), None)

    def editor():
        return READ(run/'qt-ime.json')

    def connection():
        with proxy.lock:
            stream, = [c for c in proxy.connections if c['websocket']]
            assert not stream['closed'] and not any(c['channel'] == '/release' for c in proxy.connections)
            flags = stream['viewer']
            assert flags['interactive'] and flags['receipt'] and flags['images'] in (1, 2, 3)
        output, = state()['outputs']
        assert output['configuration_id'] == output['presented_configuration_id']
        assert output['scale'] == 2
        width, height = output['physical_width'], output['physical_height']
        assert width == 2*output['width'] > 0 and height == 2*output['height'] > 0
        assert frame().size == geometry and width == geometry[0] and height < geometry[1]
        owner = control.request('remote_input_status')['remote_input']
        assert owner['phase'] == 'active' and owner['delivery'] == 'control'
        assert owner['source_epoch'] == session['remote_input_source'] and owner['owner_pid'] == session['remote']['pid']
        assert owner['browser_lease'] and owner['browser_lease'] == lease
        return dict(handshake=flags, width=width, height=height, scale=2, **{key: owner[key] for key in
                    ('owner_generation', 'lease_generation', 'terminal_count', 'expected_terminal')})

    def point(x, y):
        px, py = round(2*x), round(top+2*y)
        assert 0 <= px < geometry[0] and top <= py < bottom
        return '--window', wid, px, py

    def focus(target):
        send('windowactivate', '--sync', target)
        wait(lambda: send('getwindowfocus') == target and send('getactivewindow') == target,
             'window manager and keyboard agree on the focused application')
        assert send('getwindowname', wid).startswith('Luma Desktop')
        assert wid in send('search', '--onlyvisible', '--name', '^Luma Desktop').splitlines()

    def desktop_pixels():
        image = frame()
        assert image.size == geometry and desktop_bottom(image, report['initial']['height']) == bottom
        return image.crop((0, top, image.width, bottom))

    def pixel_difference(reference, area):
        delta = ImageChops.difference(desktop_pixels().crop(area), reference.crop(area)).convert('L')
        return sum(delta.histogram()[24:])

    def visible_change(reference, area):
        count = pixel_difference(reference, area)
        return count if count > 2000 else None

    def reverted(reference, area, changed):
        # Allow local caret and animation noise. Require the majority of the
        # visible effect to disappear on the viewer before releasing input.
        residual = pixel_difference(reference, area)
        return dict(residual_pixels=residual) if 4 * residual < changed else None

    def restored():
        s = state()
        if not s['switcher']['active'] and not any(w.get('shell_panel') == 'switcher_preview' for w in s['windows']):
            return [(w['id'], w['active'], w['minimized']) for w in s['windows']]

    def drag(fraction):
        box = wait(lambda: editor().get('chrome', {}).get('chrome', {}).get('drag'), 'Notes title hit area')
        x = initial[0] + box['x'] + fraction*box['width']
        y = initial[1] + box['y'] + box['height']/2
        send('mousemove', *point(x, y))
        try:
            wait(lambda: metrics()['pointer_window'] == original['id'], 'pointer over Notes')
            send('mousedown', 1)
            wait(lambda: metrics()['pointer_buttons_pressed'] == 1, 'held button at the remote seat')
            send('mousemove', *point(x+20, y+10))
            wait(lambda: metrics()['pointer_move_window'] == original['id'], 'held title drag')
        except AssertionError:
            current = metrics()
            report['pointer'] = {k: current[k] for k in (
                'pointer_window', 'pointer_move_window', 'pointer_buttons_pressed', 'pointer_grabbed')}
            report['start'] = [x, y]
            desktop_pixels().save(run/'viewer-drag.png')
            raise
        send('mousemove', *point(x+68, y+36))
        moved = wait(lambda: new if (new := rect())[0] >= initial[0]+40 else None, 'visible Notes displacement')
        m = metrics()
        assert m['pointer_grabbed'] and m['pointer_buttons_pressed'] == 1 and m['pointer_move_window'] == original['id']
        return moved

    def rect():
        current = note()
        return [current[k] for k in ('x', 'y', 'width', 'height')]

    def preview():
        current = state()
        m = metrics()
        if not (current['switcher']['active'] and m['system_keys']['physical_keys'] == 1):
            return None
        if not any(w.get('shell_panel') == 'switcher_preview' and w['id'] in m['presented_windows']
                   for w in current['windows']):
            return None
        switch = current['switcher']
        assert switch['keyboard'] and note()['active']
        return next(e['window'] for e in switch['entries'] if e['id'] == switch['selected'])

    def blur(name):
        focus(outside)
        wait(neutral, 'remote input clears before local key or button release')
        assert send('getwindowfocus') == outside
        report[name] = connection()
        assert report[name] == report['initial']

    geometry = frame().size
    report['window_size'] = geometry
    wait_for_frame_encoding(run/'remote-exporter-1.log', 'tight')

    def active():
        owner = control.request('remote_input_status')['remote_input']
        return owner['phase'] == 'active' and owner['browser_lease']

    lease = wait(active, 'first direct Firefox input lease')
    wait(lambda: (o := state()['outputs'][0])['scale'] == 2 and
         o['configuration_id'] == o['presented_configuration_id'] and o['physical_width'] == geometry[0],
         'presented 2x output fills the client window')
    report['initial'] = connection()
    height = report['initial']['height']
    bottom = wait(lambda: desktop_bottom(frame(), height), 'visible viewer toolbar or status footer')
    top = bottom-height
    assert top > 0
    report['desktop_bounds'] = [0, top, geometry[0], bottom]
    assert metrics()['system_keys']['remote_cancel_key'] == 202
    original = wait(note, 'mapped Notes')
    gtk = wait(lambda: next((w for w in state()['windows'] if w['pid'] == session['gtk_pid'] and w['mapped']), None),
               'mapped GTK window')
    focus(wid)
    if not original['active']:
        ui = READ(run/'shell-state.json')['switcher_ui']
        button = next(row['geometry'] for row in ui['dock_buttons'] if row['application'] == original['application']
                      and row['geometry']['visible'] and row['geometry']['enabled'])
        dock = next(w for w in state()['windows'] if w.get('shell_panel') == 'dock')
        x = dock['x']+button['x']+button['width']/2
        y = dock['y']+button['y']+button['height']/2
        report['dock_point'] = [x, y]

        def painted():
            area = (int(2*x)-40, int(2*y)-40, int(2*x)+40, int(2*y)+40)
            return desktop_pixels().crop(area).getcolors(64) is None
        try:
            wait(painted, 'client has painted the Notes icon')
            send('mousemove', *point(x, y), 'click', 1)
            wait(lambda: note()['active'], 'original Notes activation')
        except AssertionError:
            desktop_pixels().save(run/'viewer-activation.png')
            raise
    send('mousemove', *point(note()['x']+140, note()['y']+180), 'click', 1, 'key', 'a')
    wait(lambda: editor().get('focused') and editor()['text'] == 'a' and neutral(), 'editable Notes baseline')
    before = wait(restored, 'idle switcher')
    pixels = desktop_pixels()
    send('keydown', 'Super_L', 'key', 'Tab')
    report['selected'] = wait(preview, 'visible preview while Super remains down')
    assert report['selected'] == gtk['id']
    popup = next(w for w in state()['windows'] if w.get('shell_panel') == 'switcher_preview')
    area = tuple(2*v for v in (popup['x'], popup['y'], popup['x']+popup['width'], popup['y']+popup['height']))
    report['changed_preview_pixels'] = wait(lambda: visible_change(pixels, area), 'Firefox displays the preview')
    blur('switcher_blur')
    report['preview_cancelled'] = wait(
        lambda: reverted(pixels, area, report['changed_preview_pixels']), 'Firefox removes the cancelled preview')
    assert wait(restored, 'preview cancelled without confirmation') == before
    assert editor()['focused'] and editor()['text'] == 'a'
    focus(wid)
    send('keyup', 'Super_L', 'key', 'b')
    wait(lambda: editor()['text'] == 'ab' and note()['active'] and neutral(), 'fresh Notes input')
    initial = report['original'] = rect()
    pixels = desktop_pixels()
    area = tuple(2*v for v in (initial[0], initial[1], initial[0]+initial[2], initial[1]+initial[3]))
    report['held'] = drag(.33)
    report['changed_drag_pixels'] = wait(lambda: visible_change(pixels, area), 'Firefox displays title drag')
    blur('drag_blur')
    report['drag_cancelled'] = wait(
        lambda: reverted(pixels, area, report['changed_drag_pixels']), 'Firefox shows Notes back in its old position')
    report['restored'] = rect()
    assert report['restored'] == initial
    focus(wid)
    send('mouseup', 1)
    wait(neutral, 'late mouse release')
    assert rect() == initial
    report['committed'] = drag(.67)
    send('mouseup', 1)
    wait(lambda: neutral() and rect() == report['committed'], 'new drag commits')
    send('key', 'Super_L+Tab')
    wait(lambda: any(w['id'] == gtk['id'] and w['active'] for w in state()['windows']), 'fresh switch to GTK')
    send('key', 'c')
    wait(lambda: READ(run/'gtk-state.json').get('text') == 'c' and neutral(), 'fresh GTK input')
    report['final'] = connection()
    assert report['final'] == report['initial'] and editor()['text'] == 'ab'
    for original_window in (original, gtk):
        assert any(all(w[key] == original_window[key] for key in ('pid', 'id', 'window_generation'))
                   for w in state()['windows'])


def verify(target, base, executable, report):
    run, home = base/'session', base/'home'
    home.mkdir(mode=0o700)
    with target.launch(run, home, base/'profile', extra_args=['--direct-desktop', '--with-gtk']) as (process, session):
        assert process.pid == session['session_pid']
        with ControlClient(session['runtime']) as control, closing(FaultProxy(
                session['remote']['port'], observe_viewer=True)) as proxy:
            report['backend'] = CANCEL['DIRECT']['HEADLESS']['check_backend'](run, session, control)
            report['capture'] = check_capture(session, 'headless', target.root, target.manifest)
            report['core_sha256'] = session['compositor_build']['sha256']
            link = (run/'remote-url').read_text().strip()
            assert link_mode(link) == 'hd' and urlsplit(link).port == session['remote']['port']
            with standalone(executable, proxy.url(link), report) as (pid, *browser):
                original = CANCEL['process_identities'](session, pid)
                exercise(run, session, control, proxy, report, *browser)
                current = READ(run/'session.json')
                assert session['remote_exporter'] == current['remote_exporter']
                assert original == CANCEL['process_identities'](current, pid)
    assert process.returncode == 0 and not (run/'remote-url').exists()
    assert all(not (item := _transport.identity(pid)) or item['start_ticks'] != start for pid, start in original.items())
    report['cleanup'] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, required=True, metavar=('STORE', 'NAME'))
    parser.add_argument('--firefox-executable', type=Path, required=True)
    args = parser.parse_args()
    if not __debug__:
        parser.error('assertions required')
    root = verification_root(ROOT)
    root.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='direct-firefox-', dir=root))
    print(base, flush=True)
    target = DesktopTarget(CANCEL['SESSION'], args.installed_bundle)
    sources = [Path(__file__), *(SCRIPTS/name for name in (
        'verify-direct-cancel.py', 'verify-direct-recovery.py', 'verify-remote-firefox.py',
        'network_fault.py', 'remote_measurement.py', 'capture.py',
        'validation.py', 'validation_remote.py', 'display_lease.py', 'control_client.py', 'control_frames.py'))]
    report = dict(passed=False, scope='standalone Firefox, native external blur, visible HD viewer window, XTest, no WebDriver',
                  sources={p.name: sha256(p) for p in sources})
    try:
        try:
            verify(target, base, args.firefox_executable.resolve(strict=True), report)
        finally:
            target.check_seal(report)
            report['sources_unchanged'] = all(sha256(p) == report['sources'][p.name] for p in sources)
            assert report['sources_unchanged']
        report['passed'] = True
    except Exception as error:
        report['failure'] = dict(kind=type(error).__name__, frames=[
            f'{Path(f.filename).name}:{f.lineno}' for f in traceback.extract_tb(error.__traceback__)])
        if isinstance(error, AssertionError) and str(error).startswith('Timed out: ') and len(str(error)) < 120:
            report['failure']['timeout'] = str(error)
    (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
