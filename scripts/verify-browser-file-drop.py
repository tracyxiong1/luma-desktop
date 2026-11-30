#!/usr/bin/env python3
"""Verify Files drags into a real Chrome file input in an isolated Luma session."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import tempfile

from playwright.sync_api import sync_playwright

from application_model import install_fixture_entry
from control_client import ControlClient
from releasectl import Releases
from session_profile import SessionProfile
from validation import wait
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
const state = {enters: 0, leaves: 0, drops: 0, changes: 0, types: [], hoverFileCount: 0, files: [], error: null};
const field = document.getElementById('upload');
field.addEventListener('dragenter', event => {
    if (event.isTrusted) {
        state.enters++;
        state.types = [...event.dataTransfer.types];
        state.hoverFileCount = event.dataTransfer.files.length;
    }
});
field.addEventListener('dragleave', event => {
    if (event.isTrusted) state.leaves++;
});
field.addEventListener('drop', event => {
    if (event.isTrusted) state.drops++;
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


def exercise(desk, browser_dir, sources, record, *, backend):
    files = desk.open_app('Files', FILES)
    desk.request_app(DESKTOP_ID)

    def chrome_window():
        return next((window for window in desk.state()['windows']
                     if ((window['app_id'] or '').casefold() == 'google-chrome' and window['backend'] == backend
                         and window['mapped'] and window['visible'] and window['buffer'])), None)

    try:
        chrome = wait(chrome_window, 'Chrome file upload check mapped')
    except AssertionError:
        windows = [{key: w[key] for key in ('id', 'pid', 'title', 'app_id', 'backend', 'mapped', 'visible')}
                   for w in desk.state()['windows']]
        (desk.run.parent/'failed-chrome-map.json').write_text(json.dumps(windows, indent=2)+'\n')
        raise
    assert files['backend'] == 'wayland' and chrome['backend'] == backend

    def tile(window, side):
        activate_window_menu(desk.control, desk.run, window['id'], desk.send, operation='tile_' + side)
        return wait(lambda: live if (live := desk.window(window['app_id'])) and live['tile'] == side
                    and not live['layout_pending'] else None, 'present tiled ' + window['app_id'])

    files, chrome = tile(files, 'left'), tile(chrome, 'right')
    debug = browser_dir/'DevToolsActivePort'
    wait(debug.is_file, 'owned Chrome debug endpoint')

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
    destination = point(chrome, chrome['width'] / 2, chrome['height'] * .65)
    contents = sorted(({'name': path.name, 'bytes': list(payload)} for path, (_, payload) in sources.items()),
                      key=lambda file: file['name'])

    port = int(debug.read_text().splitlines()[0])
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(f'http://127.0.0.1:{port}', no_defaults=True)
        page = browser.contexts[0].pages[0]
        page.set_content(HTML)

        def chrome_state():
            state = page.evaluate('state')
            assert state['error'] is None, state['error']
            return state

        def start_drag():
            before = chrome_state()['enters']
            desk.send('mousemove', *origin)
            wait(lambda: metrics()['pointer_window'] == files['id'], 'pointer reaches Files')
            desk.send('mousedown', 1, 'sleep', .06, 'mousemove', origin[0]+25, origin[1])
            wait(lambda: files_state()['ui']['fileDragActive'], 'Files starts a real drag')
            desk.send('mousemove', *destination, 'sleep', .08, 'mousemove', destination[0]+2, destination[1])
            entered = wait(lambda: state if (state := chrome_state())['enters'] > before else None,
                           'Chrome sees a trusted dragenter')
            assert 'Files' in entered['types'] and entered['hoverFileCount'] == 0, entered

        def no_grab():
            status = metrics()
            return not (status['pointer_grabbed'] or status['pointer_buttons_pressed']
                        or status['pointer_internal_pressed_count'])

        def expect_files(changes):
            observed = wait(lambda: state if (state := chrome_state())['changes'] == changes else None,
                            'Chrome reads both files from the trusted input change')
            assert observed['drops'] == changes, observed
            assert sorted(observed['files'], key=lambda file: file['name']) == contents, observed
            wait(no_grab, 'drop ends the pointer grab')
            assert files_state()['selected_rows'] == selection
            assert metrics()['clipboard_generation'] == generation
            for path, (identity, payload) in sources.items():
                assert (path.stat().st_ino, path.read_bytes()) == (identity, payload)
            return observed

        start_drag()
        desk.send('mouseup', 1)
        record('Chrome receives both selected filenames and exact file bytes', contents=expect_files(1))

        activate_files()
        start_drag()
        previous = chrome_state()
        desk.send('key', 'Escape', 'mouseup', 1)
        wait(no_grab, 'Escape cancels the drag and releases its button')
        canceled = wait(lambda: state if (state := chrome_state())['leaves'] > previous['leaves'] else None,
                        'Chrome observes that Escape retracts the offer')
        assert canceled['changes'] == canceled['drops'] == 1
        record('Escape cancels the offer without selecting another file')

        if desk.remote:
            activate_files()
            start_drag()
            previous = chrome_state()
            terminal = desk.remote.close(desk.control)
            wait(no_grab, 'RFB retirement releases the drag and button')
            canceled = wait(lambda: state if (state := chrome_state())['leaves'] > previous['leaves'] else None,
                            'Chrome observes that RFB retirement retracts the offer')
            assert canceled['changes'] == canceled['drops'] == 1
            desk.remote = RemoteInput(desk.session, desk.run, desk.control)
            record('RFB retirement cancels the offer before releasing its held button', terminal=terminal)

        # Reset the control so Chrome signals a new selection even for the same files.
        page.locator('#upload').evaluate('(field) => { field.value = ""; }')
        activate_files()
        start_drag()
        desk.send('mouseup', 1)
        original = chrome_window()
        assert (original['id'], original['pid']) == (chrome['id'], chrome['pid'])
        record('a fresh drag in the original Chrome window works after cancellation', contents=expect_files(2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--chrome', type=Path, default=Path('/usr/bin/google-chrome-stable'))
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
    base = Path(tempfile.mkdtemp(prefix='chrome-file-drop-', dir=output))
    print(base, flush=True)
    result = dict(passed=False, checks=[], remote_input=args.remote_input, backend=args.backend,
                  chrome=subprocess.check_output([args.chrome, '--version'], text=True).strip(),
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    if bundle:
        result['installed_bundle'] = {'name': name, 'commit': bundle['commit']}

    def record(label, **details):
        result['checks'].append(dict(name=label, **details))
        print(label, flush=True)

    try:
        with tempfile.TemporaryDirectory(prefix='luma-chrome-drop-') as temporary:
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
                        exercise(desk, browser_dir, sources, record, backend=args.backend)
                    finally:
                        if desk.remote:
                            desk.remote.close(control)
            assert process.returncode == 0
            if bundle:
                assert releases.validate(name) == (product, bundle)
        record('the private session exits and releases its runtime')
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')


if __name__ == '__main__':
    main()
