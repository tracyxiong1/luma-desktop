#!/usr/bin/env python3
"""Verify Files drags into a real browser file input in an isolated Luma session."""
import argparse
from contextlib import contextmanager, suppress
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile

from playwright.sync_api import Error, sync_playwright

from application_model import install_fixture_entry
from control_client import ControlClient
from releasectl import Releases
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
DESKTOP_ID = 'org.luma.ChromeFileDrop.desktop'
FILES = 'org.luma.Files'
HTML = '''<!doctype html>
<meta charset="utf-8">
<title>Luma file upload check</title>
<input id="upload" type="file" multiple aria-label="Choose or drop files"
       style="position:fixed;inset:0;width:100%;height:100%;background:#ecf1fb">
<script>
const state = {enters: 0, overs: 0, leaves: 0, drops: 0, changes: 0, types: [], effectAllowed: null, hoverFileCount: 0,
               droppedNames: [], files: [], error: null};
const field = document.getElementById('upload');
field.addEventListener('dragenter', event => {
    if (event.isTrusted) {
        state.enters++;
        state.types = [...event.dataTransfer.types];
        state.hoverFileCount = event.dataTransfer.files.length;
    }
});
field.addEventListener('dragover', event => {
    if (event.isTrusted) {
        state.overs++;
        state.types = [...event.dataTransfer.types];
        state.effectAllowed = event.dataTransfer.effectAllowed;
        state.hoverFileCount = Math.max(state.hoverFileCount, event.dataTransfer.files.length);
        event.dataTransfer.dropEffect = 'copy';
        event.preventDefault();
    }
});
field.addEventListener('dragleave', event => {
    if (event.isTrusted) state.leaves++;
});
field.addEventListener('drop', event => {
    if (event.isTrusted) {
        state.drops++;
        state.droppedNames = [...event.dataTransfer.files].map(file => file.name);
    }
});
field.addEventListener('change', async event => {
    if (!event.isTrusted) return;
    try {
        state.files = await Promise.all([...field.files].map(async file => ({
            name: file.name,
            bytes: [...new Uint8Array(await file.arrayBuffer())]
        })));
        state.changes++;
    } catch (error) {
        state.error = String(error);
    }
});
</script>
'''


@contextmanager
def browser_page(desk, playwright, browser_dir, *, firefox, firefox_executable, backend):
    if firefox:
        browser_dir.mkdir(mode=0o700)
        env = dict(os.environ)
        for key in ('DISPLAY', 'XAUTHORITY', 'WAYLAND_DISPLAY', 'WAYLAND_SOCKET',
                    'DBUS_SESSION_BUS_ADDRESS', 'XDG_SESSION_TYPE'):
            env.pop(key, None)
        session = desk.session
        env.update(HOME=str(browser_dir), XDG_CONFIG_HOME=str(browser_dir/'config'),
                   XDG_DATA_HOME=str(browser_dir/'data'), XDG_CACHE_HOME=str(browser_dir/'cache'),
                   TMPDIR=str(browser_dir), XDG_RUNTIME_DIR=session['runtime'],
                   DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
                   GDK_BACKEND=backend, MOZ_ENABLE_WAYLAND='1' if backend == 'wayland' else '0')
        if backend == 'wayland':
            env['WAYLAND_DISPLAY'] = session['wayland_display']
        else:
            env.update(DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'])
        with playwright.firefox.launch(headless=False, env=env, executable_path=firefox_executable) as browser:
            page = browser.new_context(no_viewport=True).new_page()
            page.set_content(HTML)
            yield page, f'Firefox {browser.version}'
        return

    desk.request_app(DESKTOP_ID)
    debug = browser_dir/'DevToolsActivePort'
    wait(debug.is_file, 'owned Chrome debug endpoint')
    port = int(debug.read_text().splitlines()[0])
    browser = playwright.chromium.connect_over_cdp(f'http://127.0.0.1:{port}', no_defaults=True)
    page = browser.contexts[0].pages[0]
    page.set_content(HTML)
    yield page, f'Chrome {browser.version}'


def exercise(desk, page, sources, record, *, backend, label):
    files = desk.open_app('Files', FILES)

    def browser_window():
        return next((window for window in desk.state()['windows']
                     if (window['title'].startswith('Luma file upload check') and window['backend'] == backend
                         and window['mapped'] and window['visible'] and window['buffer'])), None)

    try:
        receiver = wait(browser_window, f'{label} file upload check mapped')
    except AssertionError:
        windows = [{key: w[key] for key in ('id', 'pid', 'title', 'app_id', 'backend', 'mapped', 'visible')}
                   for w in desk.state()['windows']]
        (desk.run.parent/'failed-browser-map.json').write_text(json.dumps(windows, indent=2)+'\n')
        raise
    assert files['backend'] == 'wayland' and receiver['backend'] == backend

    def tile(window, side):
        activate_window_menu(desk.control, desk.run, window['id'], desk.send, operation='tile_' + side)
        return wait(lambda: next((live for live in desk.state()['windows'] if live['id'] == window['id']
                                 and live['tile'] == side and not live['layout_pending']), None),
                    'present tiled ' + window['title'])

    files, receiver = tile(files, 'left'), tile(receiver, 'right')

    def files_state():
        path = desk.run/'files-state.json'
        return json.loads(path.read_text()) if path.exists() else {}

    def activate_files():
        activate_window_menu(desk.control, desk.run, files['id'], desk.send)

    def metrics():
        return desk.control.request('metrics')

    activate_files()
    parent = str(next(iter(sources)).parent)
    desk.send('key', 'ctrl+l', 'type', '--clearmodifiers', '--', parent)
    wait(lambda: files_state().get('ui', {}).get('addressText') == parent, 'typed folder address')
    desk.send('key', 'Return')
    wait(lambda: (current := files_state()).get('path') == parent and not current['busy'], 'source folder loaded')
    desk.send('key', 'ctrl+a')
    selection = wait(lambda: selected if len(selected := files_state().get('selected_rows', [])) == len(sources)
                     else None, 'both original files selected')
    generation = metrics()['clipboard_generation']
    scale = desk.state()['outputs'][0]['scale']
    file_row = wait(lambda: next((row['geometry'] for row in files_state().get('ui', {}).get('visibleRows', [])
                                 if row['name'] in {path.name for path in sources}), None), 'selected file row geometry')

    def point(window, x, y):
        offset = window['geometry_offset']
        return (round((window['x'] - offset['x'] + x) * scale),
                round((window['y'] - offset['y'] + y) * scale))

    origin = point(files, file_row['x'] + file_row['width'] * .4, file_row['y'] + file_row['height'] / 2)
    destination = point(receiver, receiver['width'] / 2, receiver['height'] * .65)
    contents = sorted(({'name': path.name, 'bytes': list(payload)} for path, (_, payload) in sources.items()),
                      key=lambda file: file['name'])

    def page_state():
        state = page.evaluate('state')
        assert state['error'] is None, state['error']
        return state

    def start_drag():
        before = page_state()
        desk.send('mousemove', *origin)
        wait(lambda: metrics()['pointer_window'] == files['id'], 'pointer reaches Files')
        desk.send('mousedown', 1, 'sleep', .06, 'mousemove', origin[0]+25, origin[1])
        wait(lambda: files_state()['ui']['fileDragActive'], 'Files starts a real drag')
        desk.send('mousemove', *destination, 'sleep', .08, 'mousemove', destination[0]+2, destination[1])
        entered = wait(lambda: state if ((state := page_state())['enters'] > before['enters']
                                         and state['overs'] > before['overs']) else None,
                       f'{label} sees trusted dragenter and dragover')
        # A receiver may read the offered URI list during its first motion.
        # Keep the pointer in the target for a further real motion after that.
        desk.send('mousemove', destination[0]+9, destination[1])
        over = wait(lambda: state if (state := page_state())['overs'] > entered['overs'] else None,
                    f'{label} processes a further motion inside the file input')
        assert (over['hoverFileCount'], over['drops'], over['changes']) == (0, before['drops'], before['changes']), over

    def no_grab():
        status = metrics()
        return not (status['pointer_grabbed'] or status['pointer_buttons_pressed']
                    or status['pointer_internal_pressed_count'])

    failures = []

    def drop_and_verify(description):
        before = page_state()
        desk.send('mouseup', 1)
        observed = wait(lambda: state if (state := page_state())['drops'] > before['drops'] else None,
                        f'{label} receives a trusted drop')
        wait(no_grab, 'drop ends the pointer grab')
        assert files_state()['selected_rows'] == selection
        assert metrics()['clipboard_generation'] == generation
        for path, (identity, payload) in sources.items():
            assert (path.stat().st_ino, path.read_bytes()) == (identity, payload)
        assert observed['drops'] == before['drops'] + 1, observed
        expected_names = [file['name'] for file in contents]
        if sorted(observed['droppedNames']) != expected_names:
            failures.append(dict(name=description, expected_names=expected_names, browser_state=observed))
            return
        observed = wait(lambda: state if (state := page_state())['changes'] > before['changes'] else None,
                        f'{label} reads both files from the trusted input change')
        assert observed['drops'] == before['drops'] + 1, observed
        assert observed['changes'] == before['changes'] + 1, observed
        assert sorted(observed['files'], key=lambda file: file['name']) == contents, observed
        record(description, contents=observed)

    start_drag()
    drop_and_verify(f'{label} receives both selected filenames and exact file bytes')

    activate_files()
    start_drag()
    previous = page_state()
    desk.send('key', 'Escape', 'mouseup', 1)
    wait(no_grab, 'Escape cancels the drag and releases its button')
    canceled = wait(lambda: state if (state := page_state())['leaves'] > previous['leaves'] else None,
                    f'{label} observes that Escape retracts the offer')
    assert (canceled['changes'], canceled['drops']) == (previous['changes'], previous['drops']), canceled
    record('Escape cancels the offer without selecting another file')

    if desk.remote:
        activate_files()
        start_drag()
        previous = page_state()
        terminal = desk.remote.close(desk.control)
        wait(no_grab, 'RFB retirement releases the drag and button')
        canceled = wait(lambda: state if (state := page_state())['leaves'] > previous['leaves'] else None,
                        f'{label} observes that RFB retirement retracts the offer')
        assert (canceled['changes'], canceled['drops']) == (previous['changes'], previous['drops']), canceled
        desk.remote = RemoteInput(desk.session, desk.run, desk.control)
        record('RFB retirement cancels the offer before releasing its held button', terminal=terminal)

    # Reset the control so the browser signals a new selection even for the same files.
    page.locator('#upload').evaluate('(field) => { field.value = ""; }')
    activate_files()
    start_drag()
    drop_and_verify(f'a fresh drag in the original {label} window works after cancellation')
    original = browser_window()
    assert (original['id'], original['pid']) == (receiver['id'], receiver['pid'])
    return failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--browser', choices=('chrome', 'firefox'), default='chrome')
    parser.add_argument('--chrome', type=Path, default=Path('/usr/bin/google-chrome-stable'))
    parser.add_argument('--firefox-executable', type=Path, help='use a specific installed Playwright Firefox')
    parser.add_argument('--backend', choices=('wayland', 'x11'), default='wayland')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    product, launcher, bundle = ROOT, None, None
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(name)
        launcher = ['/usr/bin/python3', '-B', str(product/'scripts/releasectl.py'), '--store',
                    str(releases.store), 'launch', '--bundle', name, '--']
    helpers = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
    output = ROOT/'.local/verification'
    output.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix=f'{args.browser}-file-drop-', dir=output))
    print(base, flush=True)
    label = 'Firefox' if args.browser == 'firefox' else 'Chrome'
    result = dict(passed=False, checks=[], remote_input=args.remote_input, backend=args.backend, browser=args.browser,
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    if args.browser == 'chrome':
        result['chrome'] = subprocess.check_output([args.chrome, '--version'], text=True).strip()
    if bundle:
        result['installed_bundle'] = {'name': name, 'commit': bundle['commit']}

    def record(label, **details):
        result['checks'].append(dict(name=label, **details))
        print(label, flush=True)

    references = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    identities = [path_identity(path) for path in references]
    try:
        with tempfile.TemporaryDirectory(prefix='luma-browser-drop-') as temporary:
            work = Path(temporary)
            profile, home, browser_dir = (work/directory for directory in ('profile', 'home', 'browser'))
            SessionProfile(profile).close()
            folder = home/'selection'
            folder.mkdir(parents=True, mode=0o700)
            sources = {}
            for filename, payload in (('first #%.txt', b'alpha\0omega'), ('图片 样本.bin', bytes(range(32)))):
                path = folder/filename
                path.write_bytes(payload)
                sources[path] = (path.stat().st_ino, payload)
            if args.browser == 'chrome':
                install_fixture_entry(profile/'data', DESKTOP_ID, 'Chrome file upload check',
                                      [args.chrome, '--ozone-platform='+args.backend, '--disable-gpu', '--no-first-run',
                                       '--no-default-browser-check', '--disable-background-networking',
                                       '--disable-component-update', f'--user-data-dir={browser_dir}',
                                       '--remote-debugging-port=0', 'about:blank'],
                                      visible=True, app_ids=('google-chrome',))
            live = base/'live'
            flags = ('--profile', bundle['profile'] if bundle else 'release')
            if args.backend == 'x11':
                flags += ('--with-x11',)
            with helpers['launch'](live, home, profile, remote=args.remote_input, demo=False,
                                   session_root=product, launcher=launcher,
                                   extra_args=flags) as (process, session):
                result['compositor'] = session['compositor_build']
                if bundle:
                    binary = product/'target'/bundle['profile']/'luma-compositor'
                    assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == binary
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, live, control) if args.remote_input else None
                    desk = helpers['Desktop'](live, session, control, remote)
                    try:
                        with sync_playwright() as playwright, browser_page(
                                desk, playwright, browser_dir, firefox=args.browser == 'firefox',
                                firefox_executable=args.firefox_executable,
                                backend=args.backend) as (page, version):
                            result['browser_version'] = version
                            try:
                                failures = exercise(desk, page, sources, record, backend=args.backend, label=label)
                                if failures:
                                    result['failed_checks'] = failures
                            finally:
                                with suppress(Error):
                                    result['browser_state'] = page.evaluate('state')
                    finally:
                        if desk.remote:
                            desk.remote.close(control)
            assert process.returncode == 0
            if bundle:
                assert releases.validate(name) == (product, bundle)
        assert [path_identity(path) for path in references] == identities
        record('the private session exits and releases its runtime')
        assert not failures, f'{label} trusted drop carried unexpected filenames in {len(failures)} case(s)'
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        result['reference_display_unchanged'] = [path_identity(path) for path in references] == identities
        (base/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')


if __name__ == '__main__':
    main()
