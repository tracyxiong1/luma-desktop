"""Time three fresh Files processes opened from the Dock in one isolated HD desktop."""
import argparse
from contextlib import closing, ExitStack
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import time
from urllib.parse import parse_qs, urlsplit

from application_model import process_start
from control_client import ControlClient
from remote_measurement import ViewerMeasurement, check_capture, launch_flags, link_mode
from validation import DesktopTarget, source_digests, verification_root, wait

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
APP = 'org.luma.Files'
ENTRY = APP + '.desktop'
SIZE = (1120, 800)
ATTEMPTS = 3
# Observe the existing viewer. Do not replace its drawing or input functions.
WATCH = """c => {
    const ctx = c.getContext('2d');
    const sample = () => ctx.getImageData(c.width/2-16, c.height/2-16, 32, 32).data;
    let frame, clicks = [], paint = null;
    function pressed(e) {
        const start = performance.now(), box = c.getBoundingClientRect();
        clicks.push({trusted:e.isTrusted, primary:e.isPrimary, button:e.button, canvas:e.target===c,
            x:(e.clientX-box.x)*c.width/box.width, y:(e.clientY-box.y)*c.height/box.height});
        if (clicks.length !== 1) return;
        const before = sample();
        function check() {
            const pixels = sample();
            let changed = 0;
            for (let i=0; i<pixels.length; i+=4) {
                const delta = Math.abs(pixels[i]-before[i])
                    + Math.abs(pixels[i+1]-before[i+1])
                    + Math.abs(pixels[i+2]-before[i+2]);
                if (delta > 60) changed++;
            }
            const elapsed = performance.now()-start;
            if (changed >= 768) paint = Math.round(elapsed);
            else if (elapsed < 12000) frame = requestAnimationFrame(check);
        }
        frame = requestAnimationFrame(check);
    }
    window.addEventListener('pointerdown', pressed, {capture:true, passive:true});
    return {clicks, get paint() {return paint;}, stop() {
        window.removeEventListener('pointerdown', pressed, true);
        cancelAnimationFrame(frame);
    }};
}"""


def sources(product):
    drivers = ('measure-files-launch.py', 'verify-session-profile.py', 'verify-remote-input.py',
               'verify-remote-input-integration.py',
               'verify-release-bundle.py', 'verify-registrar-application-menu.py', 'application_model.py',
               'validation.py', 'validation_remote.py', 'remote_measurement.py', 'measurement_window.py',
               'control_client.py', 'control_frames.py', 'capture.py', 'display_lease.py', 'browser_fixture.py',
               'releasectl.py')
    runtime = ['scripts/run-session.py', 'scripts/appearance.py', 'scripts/application_service.py',
               'ui/tokens.json', 'files/main.py', 'files/Files.qml', 'shell/Shell.qml', 'shell/main.py',
               'remote/viewer.js', 'remote/gateway.py']
    runtime.extend('ui/Luma/'+name+'.qml' for name in ('ControlPalette', 'ActionButton', 'WindowTitleBar'))
    runtime += [name+'c' for name in runtime if name.endswith('.qml') and (product/(name+'c')).is_file()]
    return source_digests(ROOT, product, drivers=['scripts/'+name for name in drivers], runtime=runtime)


def windows(state):
    return [w for w in state['windows'] if w['app_id'] == APP and w['role'] == 'application']


def launches(run):
    return {(a['pid'], a['start_ticks']) for a in SESSION['read'](run/'application-launches.json')
            if a['desktop_id'] == ENTRY}


def observe(row, new, visible, previous, elapsed):
    if new:
        (pid, ticks), = new
        assert (pid, ticks) == (row.get('pid', pid), row.get('start_ticks', ticks))
        row.update(pid=pid, start_ticks=ticks)
        row.setdefault('launch_ms', elapsed)
    if not visible:
        return False
    window, = visible
    assert window['backend'] == 'wayland' and window['id'] not in previous
    assert row.setdefault('window_id', window['id']) == window['id']
    assert row.setdefault('window_pid', window['pid']) == window['pid']
    row.setdefault('window_ms', elapsed)
    if 'pid' in row:
        assert row['pid'] == window['pid']
    if window['active']:
        row.setdefault('focus_ms', elapsed)
    if window['buffer']:
        row.setdefault('buffer_ms', elapsed)
    if window['mapped'] and window['visible'] and window['buffer']:
        row.setdefault('visible_ms', elapsed)
        return bool(window['active'] and new)
    return False


def check_click(clicks, point):
    event, = clicks
    assert event['trusted'] and event['primary'] and event['canvas'] and event['button'] == 0
    assert all(abs(event[key]-coord) <= 4 for key, coord in zip(('x', 'y'), point)), (event, point)
    return event


def presented(state, row):
    matches = windows(state)
    if not matches:
        return None
    window, = matches
    assert window['id'] == row['window_id'] and window['pid'] == row['pid']
    if (window['active'] and window['mapped'] and window['visible'] and window['buffer']
            and not window['layout_pending'] and any(a['id'] == window['application']
            and a['desktop_id'] == ENTRY and a['identity_source'] == 'session_launch'
            for a in state['applications'])):
        return window


def dock_target(shell):
    dock = next(w for w in shell['state']['windows'] if w['shell_panel'] == 'dock' and w['visible'] and w['buffer'])
    icon, = [b for b in shell['switcher_ui']['dock_buttons'] if b['desktop_id'] == ENTRY]
    button, = [b for b in shell['switcher_ui']['dock_controls'] if b['key'] == icon['key']]
    assert button['in_view'] and button['geometry']['visible'] and not icon['window_count']
    return dock, button['geometry']


def outside(browser, desk, view, stack, report):
    """XTest only on the private browser display. Confirm the final pixels independently."""
    from capture import capture
    from measurement_window import browser_pixel, calibrate_browser_window
    Input = runpy.run_path(str(ROOT/'scripts/verify-remote-input.py'))['Input']
    window, calibration = calibrate_browser_window(browser)
    report['calibration'] = calibration
    display, authority = browser.env['DISPLAY'], browser.env['XAUTHORITY']
    assert display == f':{browser.display_lease.number}' and Path(authority) == desk.run/'browser-Xauthority'
    mouse = stack.enter_context(closing(Input(display, authority, lambda *a, **kw: None)))

    def prepare(box, point, dock_id):
        def pixel(x, y):
            return browser_pixel(box, view, calibration, x, y)

        subprocess.run(['xdotool', 'mousemove', '--window', str(window), *map(str, pixel(*point))],
                       env=browser.env, timeout=5, check=True)
        wait(lambda: desk.control.request('metrics')['pointer_window'] == dock_id, 'pointer over the Dock')
        region = (*pixel(view['width']//2-16, view['height']//2-16),
                  *pixel(view['width']//2+16, view['height']//2+16))

        def sample():
            image = capture(display, authority, None, window)
            assert 0 <= region[0] < region[2] <= image.width and 0 <= region[1] < region[3] <= image.height
            return image.crop(region)

        before = sample()

        def confirm():
            from PIL import ImageChops
            diff = ImageChops.difference(sample(), before)
            changed = sum(sum(rgb) > 60 for rgb in diff.get_flattened_data())
            total = diff.width * diff.height
            if changed * 4 >= total * 3:
                return dict(changed=changed, total=total, region=region)

        return mouse.button, confirm

    return prepare


def check_listing(state, home):
    """Confirm a focused listing after timing. A mapped rectangle can still be empty."""
    assert state['window_slot'] == 1 and Path(state['path']) == home
    assert not state['busy'] and not state['error']
    ui = state['ui']
    assert ui['rootActive'] and ui['nativeFocused'] and ui['listingFocused']
    row, = [r for r in ui['visibleRows'] if r['name'] == 'Documents']
    index = row['index']
    assert 0 <= index < len(state['rows'])
    entry = state['rows'][index]
    assert entry['name'] == row['name'] and entry['directory'] and entry['readable'] and not entry['unavailable']
    listing, box = ui['listing'], row['geometry']
    assert listing['enabled'] and box['enabled'] and listing.get('visible', True) and box.get('visible', True)
    for axis, size in (('x', 'width'), ('y', 'height')):
        middle = box[axis] + box[size]/2
        assert box[size] > 0 and listing[axis] <= middle < listing[axis]+listing[size]
    return dict(generation=state['generation'], index=index, visible_rows=len(ui['visibleRows']))


def click_listing(desk, row, snapshot, home, read):
    """Prove the final listing accepts a viewer click, even if Files preselected Documents."""
    listing = row['listing']
    index = listing['index']

    def selection(expected):
        state = read()
        if state['selected_rows'] == expected:
            assert check_listing(state, home) == listing
            return state

    if snapshot['selected_rows']:
        desk.send('key', 'Escape')
        snapshot = wait(lambda: selection([]), 'Files clears its preselection before the row click', 4)
    window = presented(desk.state(), row)
    assert window is not None
    box, = [item['geometry'] for item in snapshot['ui']['visibleRows'] if item['index'] == index]
    desk.click(window, box)
    selected = wait(lambda: selection([index]), 'the viewer click selects Documents in the same listing', 4)
    assert selected['selected'] == index and presented(desk.state(), row) is not None
    return dict(input='Playwright', before=snapshot['selected_rows'], after=selected['selected_rows'])


def exercise(desk, page, prepare, base, report, verify):
    canvas = desk.remote.canvas
    seen = set()
    previous = set()
    for attempt in range(ATTEMPTS):
        row = dict(attempt=attempt+1, phase='first' if not attempt else 'repeat')
        report['samples'].append(row)
        report['stage'] = 'prepare'
        page.wait_for_timeout(800)
        shell = SESSION['read'](desk.run/'shell-state.json')
        assert not windows(shell['state'])
        dock, icon = dock_target(shell)
        point = desk.hit_point(dock, icon)
        box = canvas.bounding_box()
        row.update(dock_id=dock['id'], target=ENTRY, target_px=point)
        if prepare:
            click, confirm = prepare(box, point, dock['id'])
        else:
            view = report['connection']['viewer']
            def click():
                page.mouse.click(box['x']+point[0]*box['width']/view['width'],
                                 box['y']+point[1]*box['height']/view['height'])
        seen.update(launches(desk.run))
        trace = canvas.evaluate_handle(WATCH)
        try:
            report['stage'] = 'launch'
            start = time.monotonic_ns()
            click()
            while time.monotonic_ns()-start < 12_000_000_000:
                new = launches(desk.run) - seen
                visible = windows(SESSION['read'](desk.run/'shell-state.json')['state'])
                if observe(row, new, visible, previous, round((time.monotonic_ns()-start)/1e6)):
                    break
                page.wait_for_timeout(15)
            else:
                raise AssertionError('Timed out waiting for an active new Files window')
            report['stage'] = 'canvas'
            row['pointerdown'] = check_click(trace.evaluate('t => t.clicks'), point)
            page.wait_for_function('t => t.paint !== null', arg=trace, timeout=12000)
            row['canvas_ms'] = trace.evaluate('t => t.paint')
            assert row['canvas_ms'] > 0
        finally:
            trace.evaluate('t => t.stop()')
            trace.dispose()
        report['stage'] = 'window'
        if prepare:
            row['x11_confirmation'] = wait(confirm, 'Files changed the corresponding X11 window pixels', 4)
            row['x11_confirm_ms'] = round((time.monotonic_ns()-start)/1e6)
        assert canvas.bounding_box() == box
        window = wait(lambda: presented(desk.state(), row), 'session-owned Files window')
        assert process_start(row['pid']) == row['start_ticks']
        assert row['window_id'] in desk.control.request('metrics')['presented_windows']
        row.update({k: window[k] for k in ('client_generation', 'window_generation', 'application')})
        output, = desk.state()['outputs']
        for axis, size in (('x', 'width'), ('y', 'height')):
            center = output[axis] + output[size]/2
            assert window[axis]+8 <= center <= window[axis]+window[size]-8
        if verify:
            verify(row['pid'])
        previous.add(window['id'])
        seen.update(new)
        page.wait_for_timeout(400)
        if report.get('check_listing'):
            # One sample at the existing pre-close boundary, never during the timed launch.
            report['stage'] = 'listing'
            assert all(prior['pid'] != row['pid'] for prior in report['samples'][:-1])
            def read_listing():
                return SESSION['read'](desk.run/f"files-state-{row['pid']}.json")

            snapshot = read_listing()
            row['listing'] = check_listing(snapshot, base/'home')
            # Keep every timed launch independent of the optional row interaction.
            if report.get('click_listing') and attempt == ATTEMPTS - 1:
                report['stage'] = 'selection'
                row['selection'] = click_listing(desk, row, snapshot, base/'home', read_listing)
            assert process_start(row['pid']) == row['start_ticks']
        report['stage'] = 'close'
        page.keyboard.press('Control+w')
        wait(lambda: not windows(SESSION['read'](desk.run/'shell-state.json')['state'])
             and process_start(row['pid']) != row['start_ticks'], 'the measured Files process and window close', 4)
        row['closed'] = True
        print(row, flush=True)
        (base/'samples.json').write_text(json.dumps(report['samples'], indent=2)+'\n')


def measure(args, base, report):
    from playwright.sync_api import sync_playwright
    from browser_fixture import BrowserFixture
    from measurement_window import browser_window_pid
    from validation_remote import ViewerInput

    home, run = base/'home', base/'live'
    (home/'Documents').mkdir(parents=True, mode=0o700)
    target = DesktopTarget(SESSION, args.installed_bundle)
    flags = launch_flags('headless', 'hd') if args.direct_desktop else ['--with-remote', '--headless', '--desktop-preview']
    report['sources'] = sources(target.root)
    verify = None
    if target.manifest:
        report['bundle'] = {k: target.manifest[k] for k in ('name', 'commit', 'payload')}
        report['sealed_before_run'] = True
        verify_qt = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))['verify_qt']
        verify = lambda pid: verify_qt(pid, target.root, 'files/main.py')
    live = None
    try:
        report['stage'] = 'desktop'
        env = {'LUMA_FILES_STATE_PER_PROCESS': '1'} if report.get('check_listing') else {}
        with (target.launch(run, home, None, demo=False, extra_env=env,
                            extra_args=[*flags, '--profile', 'release']) as (proc, live),
              ControlClient(live['runtime']) as control, sync_playwright() as driver, ExitStack() as stack):
            assert proc.pid == live['session_pid']
            report['capture'] = check_capture(live, 'headless', target.root, target.manifest)
            report['compositor'] = live['compositor_build']
            report['render_backend'] = control.request('metrics')['render_backend']
            assert report['render_backend']['kind'] == 'headless'
            report['stage'] = 'browser'
            firefox = args.firefox_executable
            browser = None
            if args.direct_desktop or firefox:
                private = base/'browser-home'
                private.mkdir(mode=0o700)
                environment = dict(HOME=str(private), XDG_CONFIG_HOME=str(private/'config'),
                                   XDG_CACHE_HOME=str(private/'cache'), XDG_DATA_HOME=str(private/'data'))
                browser = stack.enter_context(closing(BrowserFixture(
                    run, driver, SIZE if firefox else (1320, 1000), environment=environment,
                    firefox=bool(firefox), firefox_executable=firefox, device_scale_factor=2 if firefox else 1)))
                page = browser.page
                if not firefox:
                    cdp = page.context.new_cdp_session(page)
                    cdp.send('Emulation.setDeviceMetricsOverride',
                             dict(width=SIZE[0], height=SIZE[1], deviceScaleFactor=2, mobile=False))
                pid = browser_window_pid(browser)
                executable = Path('/proc', str(pid), 'exe').resolve(strict=True)
                if firefox:
                    assert executable in (firefox, firefox.with_name('firefox-bin'))
                else:
                    assert pid == browser.children[-1].pid and executable.name == 'chromium'
                with executable.open('rb') as binary:
                    sha = hashlib.file_digest(binary, 'sha256').hexdigest()
                if firefox:
                    with firefox.open('rb') as binary:
                        assert hashlib.file_digest(binary, 'sha256').hexdigest() == sha
                assert browser.browser.browser_type.name == ('firefox' if firefox else 'chromium')
                report['browser'] = dict(kind=browser.browser.browser_type.name, version=browser.browser.version,
                                         pid=pid, sha256=sha, executable=str(executable), input='XTest')
            else:
                legacy = stack.enter_context(closing(driver.chromium.launch(
                    executable_path='/usr/bin/chromium', chromium_sandbox=True)))
                page = legacy.new_page(viewport=dict(width=SIZE[0], height=SIZE[1]), device_scale_factor=2)
                report['browser'] = dict(kind='chromium', version=legacy.version, input='Playwright')
            link = (run/'remote-url').read_text().strip()
            assert link_mode(link) == 'hd' and urlsplit(link).port == live['remote']['port']
            leases = []
            def opened(socket):
                url = urlsplit(socket.url)
                if url.path == '/websocket':
                    leases.extend(parse_qs(url.query).get('lease', ()))
            page.on('websocket', opened)
            stack.callback(page.remove_listener, 'websocket', opened)
            observation = stack.enter_context(closing(ViewerMeasurement(page)))
            report['stage'] = 'viewer'
            page.goto(link)
            page.locator('body.interactive-preview[data-state=connected]').wait_for(timeout=25000)
            page.wait_for_function('() => document.querySelector("#desktop canvas")?.width === 2240')
            if browser:
                browser.focus()
            desk = SESSION['Desktop'](run, live, control, ViewerInput(page))
            def connection():
                lease, = leases
                owner = control.request('remote_input_status')['remote_input']
                return observation.hd_connection(live, control, owner, lease, scale=2)
            verified = report['connection'] = connection()
            prepare = outside(browser, desk, verified['viewer'], stack, report) if browser else None
            exercise(desk, page, prepare, base, report, verify)
            assert connection() == verified
            report['stage'] = 'cleanup'
        assert proc.returncode == 0
    finally:
        report['cleanup'] = not (run/'remote-url').exists() and (live is None or not Path(live['runtime']).exists())
        target.check_seal(report)
        report['sources_unchanged'] = report['sources'] == sources(target.root)
    assert report['cleanup'] and report['sources_unchanged']


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--direct-desktop', action='store_true', help='use a headed browser on an isolated Xvfb')
    parser.add_argument('--check-listing', action='store_true',
                        help='Also require a focused Files listing with Documents before closing')
    parser.add_argument('--click-listing', action='store_true',
                        help='Include --check-listing and verify a real Documents selection after the final launch')
    parser.add_argument('--firefox-executable', type=Path, help='optional Playwright-compatible Firefox')
    args = parser.parse_args(argv)
    if not __debug__:
        parser.error('assertions are required')
    if args.firefox_executable:
        args.firefox_executable = args.firefox_executable.resolve(strict=True)
    root = verification_root(ROOT)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    base = Path(tempfile.mkdtemp(prefix='files-launch-', dir=root))
    print(base, flush=True)
    report = dict(passed=False, stage='setup', samples=[], started_ns=time.monotonic_ns(),
                  direct_desktop=args.direct_desktop,
                  check_listing=args.check_listing or args.click_listing, click_listing=args.click_listing,
                  load_average_before=os.getloadavg(), viewport_css=SIZE, poll_ms=15,
                  status_origin='host click dispatch; includes publication and polling',
                  canvas_origin='trusted pointerdown; 75% of center 32x32 RGB differences >60 on animation frame',
                  x11_endpoint='post-canvas verification of the same area, upper bound only')
    try:
        measure(args, base, report)
        report.update(passed=True, stage='done')
    except Exception as error:
        # Browser exceptions can contain the authenticated URL.
        report['failure'] = type(error).__name__
        raise SystemExit(f"Failed at {report['stage']} ({type(error).__name__})") from None
    finally:
        report['ended_ns'] = time.monotonic_ns()
        (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')


if __name__ == '__main__':
    main()
