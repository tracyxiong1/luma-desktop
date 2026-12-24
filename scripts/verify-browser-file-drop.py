#!/usr/bin/env python3
"""Verify file drops or portal selections in a real browser in an isolated Luma session."""
import argparse
from contextlib import contextmanager, suppress
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import signal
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
const state = {cancels: 0, enters: 0, overs: 0, leaves: 0, drops: 0, changes: 0, types: [], effectAllowed: null, hoverFileCount: 0,
               droppedNames: [], files: [], error: null};
const field = document.getElementById('upload');
field.addEventListener('cancel', event => {
    if (event.isTrusted) state.cancels++;
});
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
def browser_page(desk, playwright, browser_dir, *, firefox, firefox_executable, backend, html=HTML):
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
            page.set_content(html)
            yield page, f'Firefox {browser.version}'
        return

    desk.request_app(DESKTOP_ID)
    debug = browser_dir/'DevToolsActivePort'
    wait(debug.is_file, 'owned Chrome debug endpoint')
    port = int(debug.read_text().splitlines()[0])
    browser = playwright.chromium.connect_over_cdp(f'http://127.0.0.1:{port}', no_defaults=True)
    page = browser.contexts[0].pages[0]
    page.set_content(html)
    yield page, f'Chrome {browser.version}'


def picker_state(desk, picker):
    portal = json.loads((desk.run/'portal-state.json').read_text())
    request = next((r for r in portal['requests'] if r['pid'] == picker['pid']), None)
    if not request:
        return {}
    path = desk.run/(request['handle'].split('/')[-1] + '-chooser.json')
    return json.loads(path.read_text()) if path.exists() else {}


def exercise_chooser(desk, page, sources, record, backend, expected_id):
    def active(app):
        return next((w for w in desk.state()['windows'] if w['active'] and w['buffer']
                     and (w['app_id'] == app if app else w['title'].startswith('Luma file upload check'))), None)

    def open_picker():
        browser = wait(lambda: active(None), 'active upload page')
        assert browser['backend'] == backend
        desk.click(browser, dict(x=0, y=0, width=browser['width'], height=browser['height']))
        try:
            return wait(lambda: active('org.luma.FileChooser'), 'Luma portal file picker', 8)
        except AssertionError:
            print([(w['app_id'], w['title'], w['active']) for w in desk.state()['windows']], flush=True)
            raise

    open_picker()
    desk.send('key', 'Escape')
    wait(lambda: active(None), 'focus returns to upload page')
    page.wait_for_function('state.cancels === 1', timeout=8000)
    assert page.evaluate('state.changes === 0 && field.files.length === 0')
    record('cancel returns to the browser without submitting any files')
    picker = open_picker()

    def chooser_state():
        return picker_state(desk, picker)

    folder = next(iter(sources)).parent
    for index in range(40):
        (folder/f'other-{index:02}.txt').touch()
    desk.send('key', 'ctrl+l')
    wait(lambda: chooser_state().get('ui', {}).get('addressFocused'), 'chooser address focus')
    desk.send('type', '--clearmodifiers', '--', str(folder))
    wait(lambda: chooser_state()['ui']['addressText'] == str(folder), 'typed folder')
    desk.send('key', 'Return')
    view = wait(lambda: (v := chooser_state()).get('path') == str(folder)
                and len(v['rows']) == len(sources) + 40 and not v['browser_busy']
                and v['ui']['generation'] == v['generation'] and v, 'test files loaded')
    assert view['mode'] == 'open'
    if expected_id:
        assert view['app_id'] == expected_id, (view['app_id'], expected_id)
        assert not view['ui']['editingAllowed']
        record('portal identifies the requester with editing unchecked', app_id=view['app_id'])
    desk.click(picker, view['ui']['listing'])
    names = {path.name for path in sources}
    indices = [i for i, row in enumerate(view['rows']) if row['name'] in names]
    assert len(indices) == 2, indices
    desk.send('key', 'Home')
    wait(lambda: chooser_state()['selected'] == 0, 'first row focused')
    if desk.remote:
        def first_y():
            return next((r['geometry']['y'] for r in chooser_state()['ui']['rows'] if r['index'] == 0), None)

        start = wait(first_y, 'first row visible')
        for delta in (12, -12):
            desk.remote.scroll_pixels(delta)
            expected = start - (12 if delta > 0 else 0)
            wait(lambda: (y := first_y()) is not None and abs(y - expected) <= 1, 'pixel scroll in browser chooser')
            assert chooser_state()['selected'] == 0
        record('small scroll and reversal keep the first row selected')
    for _ in range(indices[0]):
        desk.send('key', 'Down')
    for _ in range(indices[1] - indices[0]):
        desk.send('key', 'ctrl+Down')
    wait(lambda: chooser_state()['selected'] == indices[1], 'focus reaches second file')
    desk.send('key', 'ctrl+space')
    wait(lambda: [i for i, row in enumerate(chooser_state()['rows']) if row['selected']] == indices,
         'only the two requested files selected')
    desk.send('key', 'Return')
    wait(lambda: active(None), 'browser focus after selection')
    page.wait_for_function('state.changes === 1 || state.error', timeout=8000)
    observed = page.evaluate('state')
    assert not observed['error'] and observed['drops'] == 0, observed
    expected = [{'name': path.name, 'bytes': list(data)} for path, (_, data) in sources.items()]
    assert sorted(observed['files'], key=lambda f: f['name']) == sorted(expected, key=lambda f: f['name']), observed
    record('portal selection returns exact Unicode names and bytes to the page', app_id=view['app_id'])
    open_picker()
    desk.send('key', 'Escape')
    wait(lambda: active(None), 'browser focus after canceling a replacement')
    page.wait_for_function('state.cancels === 2', timeout=8000)
    assert page.evaluate('state.changes === 1 && field.files.length === 2')
    assert page.evaluate('Array.from(field.files, file => file.name)') == [f['name'] for f in observed['files']]
    record('canceling a replacement keeps the previous selection')


def protocol_time(trace, message):
    # wayland-backend prints Unix microseconds modulo 2**32 in milliseconds.
    line = next(line for line in trace.splitlines() if message in line)
    return int(line[1:line.index(']')].replace('.', ''))


def protocol_delta(later, earlier):
    return (later - earlier + 2**31) % 2**32 - 2**31


def record_uri_write(path, trace, source, target, record):
    write = re.search(r'^(\d+)\.(\d{6}) write\(\d+<pipe:\[\d+\]>, "file:///.*", (\d+)\) = (\d+)',
                      path.read_text(), re.MULTILINE)
    assert write and write[3] == write[4], 'missing or incomplete Files URI pipe write'
    written = int(write[1]) * 1_000_000 + int(write[2])
    requested = protocol_time(trace, f'{source}.send(Some("text/uri-list")')
    dropped = protocol_time(trace, f'{target}.drop()')
    record('Files URI pipe write', size=int(write[4]), request_to_write_us=protocol_delta(written, requested),
           write_to_drop_us=protocol_delta(dropped, written))


def exercise(desk, page, sources, record, *, backend, label, single_motion, delayed_start, quick_release_ms, trace_source_write, quiet_protocol):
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
        if delayed_start:
            # Freeze only the isolated source. Chrome must discover the offer
            # without any motion after Files sends start_drag.
            desk.send('mousedown', 1)
            pid = files['pid']
            with os.fdopen(os.pidfd_open(pid), 'rb', buffering=0) as process:
                signal.pidfd_send_signal(process.fileno(), signal.SIGSTOP)
                try:
                    wait(lambda: '\nState:\tT' in Path(f'/proc/{pid}/status').read_text(),
                         'the private Files client pauses')
                    desk.send('mousemove', origin[0]+25, origin[1], 'mousemove', *destination)
                    wait(lambda: metrics()['pointer_window'] == receiver['id'],
                         f'pointer reaches {label} before Files starts the drag')
                finally:
                    signal.pidfd_send_signal(process.fileno(), signal.SIGCONT)
        else:
            desk.send('mousedown', 1, 'sleep', .06, 'mousemove', origin[0]+25, origin[1])
            wait(lambda: files_state()['ui']['fileDragActive'], 'Files starts a real drag')
            if single_motion:
                desk.send('mousemove', *destination)
            else:
                desk.send('mousemove', *destination, 'sleep', .08, 'mousemove', destination[0]+2, destination[1])
        entered = wait(lambda: state if ((state := page_state())['enters'] > before['enters']
                                         and state['overs'] > before['overs']) else None,
                       f'{label} sees trusted dragenter and dragover')
        over = entered
        if not single_motion:
            # Exercise another motion after the receiver has read the URI list.
            desk.send('mousemove', destination[0]+9, destination[1])
            over = wait(lambda: state if (state := page_state())['overs'] > entered['overs'] else None,
                        f'{label} processes a further motion inside the file input')
        assert (over['hoverFileCount'], over['drops'], over['changes']) == (0, before['drops'], before['changes']), over

    def no_grab():
        status = metrics()
        if status['pointer_grabbed'] or status['pointer_buttons_pressed'] or status['pointer_internal_pressed_count']:
            return False
        # Fail on the first observation after release. Waiting out a
        # leftover 50 ms motion timer would hide a cleanup regression.
        assert not status.get('file_drag_motion_pending', False), 'file motion timer outlived its grab'
        return True

    failures = []

    def drop_and_verify(description, before=None):
        if before is None:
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

    if quick_release_ms is not None:
        # Deliberately avoid any page round trip between entry and release.
        before = page_state()
        sequence = metrics().get('file_drag_outcome', {}).get('sequence', 0)
        log = desk.run/'compositor.log'
        offset = log.stat().st_size
        tracer = None
        if trace_source_write:
            pid = files['pid']
            tracer = subprocess.Popen(['strace', '-ttt', '-T', '-yy', '-s', '256', '-e', 'trace=write,writev',
                                       '-o', str(desk.run/'files-writes.log'), '-p', str(pid)])
        try:
            if tracer:
                wait(lambda: f'\nTracerPid:\t{tracer.pid}\n' in Path(f'/proc/{pid}/status').read_text(),
                     'tracer attaches to the private Files client')
            desk.send('mousemove', *origin)
            wait(lambda: metrics()['pointer_window'] == files['id'], 'pointer reaches Files')
            desk.send('mousedown', 1, 'sleep', .06, 'mousemove', origin[0]+25, origin[1])
            wait(lambda: files_state()['ui']['fileDragActive'], 'Files starts the quick drag')
            hold = ('sleep', quick_release_ms / 1000) if quick_release_ms else ()
            desk.send('mousemove', *destination, *hold, 'mouseup', 1)
            wait(no_grab, 'quick release ends the pointer grab')
            wait(lambda: not files_state()['ui']['fileDragActive'], 'Files ends the quick drag')
        finally:
            if tracer:
                tracer.terminate()
                tracer.wait(timeout=5)
        outcome = metrics().get('file_drag_outcome')
        if outcome:
            record('compositor quick release outcome', **outcome)
            assert outcome['sequence'] == sequence + 1 and outcome['since_entry_us'] is not None, outcome
        if quiet_protocol:
            assert outcome, 'missing compositor file drag result'
            canceled = not outcome['validated']
        else:
            with log.open('rb') as stream:
                stream.seek(offset)
                trace = stream.read().decode(errors='replace')
            match = re.search(r'wl_data_device@\d+\.start_drag, \((\d+),', trace)
            assert match, 'missing Wayland file drag'
            source = f'wl_data_source@{match[1]}'
            canceled = f'{source}.cancelled()' in trace
            performed = f'{source}.dnd_drop_performed()' in trace
            assert canceled != performed, 'missing or ambiguous outcome for the quick drag'
            terminal = f'{source}.cancelled()' if canceled else f'{source}.dnd_drop_performed()'
            negotiation = trace.split(terminal, 1)[0]
            entries = list(re.finditer(r'(wl_data_device@\d+)\.enter\((\d+), .*?, (wl_data_offer@\d+)', negotiation))
            assert entries, 'pointer missed the receiver'
            target, serial, offer = entries[-1].groups()
            replies = negotiation[entries[-1].end():].split(f'{target}.drop()', 1)[0]
            accepted = f'{offer}.accept, ({serial}, Some("text/uri-list"))' in replies
            copy = f'{offer}.action(1)' in replies
            entered = protocol_time(trace, f'{target}.enter({serial},')
            ended = protocol_time(trace, terminal if canceled else f'{target}.drop()')
            record('Wayland quick release outcome', accepted=accepted, copy=copy, canceled=canceled,
                   serial=int(serial), enter_to_terminal_us=protocol_delta(ended, entered))
            if canceled:
                assert not re.search(r'wl_data_device@\d+\.drop\(', trace)
            else:
                assert accepted and copy and f'{target}.drop()' in negotiation, 'drop without URI acceptance and copy'
                if trace_source_write:
                    record_uri_write(desk.run/'files-writes.log', trace, source, target, record)
            if outcome:
                assert outcome['validated'] == (not canceled), outcome
        if canceled:
            activate_files()
            observed = page_state()
            assert not any(observed[key] for key in ('drops', 'changes', 'hoverFileCount', 'files', 'droppedNames')), observed
            assert metrics()['clipboard_generation'] == generation
            assert files_state()['selected_rows'] == selection
            for path, (identity, payload) in sources.items():
                assert (path.stat().st_ino, path.read_bytes()) == (identity, payload)
            record('quick release canceled without exposing files to the page', contents=observed)
        else:
            drop_and_verify('quick release delivers both files exactly once', before)
            page.locator('#upload').evaluate('(field) => { field.value = ""; }')
            activate_files()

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


def exercise_download(desk, page, home, record, backend):
    # Let Chrome choose its own download path in the isolated HOME. Do not
    # use Playwright's save_as or an overridden download directory.
    name = 'Luma 下载 #1.txt'
    text = 'Downloaded in Chrome · 在文件管理器中预览'
    target = home/'Downloads'/name
    assert not target.exists()
    page.set_content('''<!doctype html><meta charset="utf-8"><title>Luma download check</title>
        <a style="position:fixed;inset:0" download="Luma 下载 #1.txt">Download text</a>
        <script>
        const link = document.querySelector('a');
        link.href = URL.createObjectURL(new Blob(['Downloaded in Chrome · 在文件管理器中预览'],
                                                {type:'text/plain;charset=utf-8'}));
        link.onclick = event => { window.trustedClick = event.isTrusted; };
        </script>''')
    browser = wait(lambda: next((w for w in desk.state()['windows'] if w['active'] and w['buffer']
                                 and w['title'].startswith('Luma download check')), None),
                   'Chrome download page has focus')
    assert browser['backend'] == backend
    desk.click(browser, dict(x=0, y=0, width=browser['width'], height=browser['height']))
    page.wait_for_function('window.trustedClick === true', timeout=5000)
    wait(lambda: target.is_file() and target.read_bytes() == text.encode(), 'Chrome finishes the UTF-8 download')
    record('a trusted link click saves exact bytes to Downloads', filename=name, size=target.stat().st_size)

    desk.open_app('Files', FILES)

    def state():
        path = desk.run/'files-state.json'
        return json.loads(path.read_text()) if path.exists() else {}

    wait(lambda: (w := desk.window(FILES)) and w['active'], 'Files has focus')
    desk.send('key', 'ctrl+l')
    wait(lambda: state().get('ui', {}).get('address', {}).get('focused'), 'Files location field')
    desk.send('type', '--clearmodifiers', '--', str(target.parent))
    wait(lambda: state()['ui']['addressText'] == str(target.parent), 'Downloads path entered')
    desk.send('key', 'Return')
    row = wait(lambda: next((row['geometry'] for row in state().get('ui', {}).get('visibleRows', [])
                             if row['name'] == name), None), 'Files shows the completed download')
    desk.click(desk.window(FILES), row)
    desk.send('key', 'space')
    wait(lambda: (view := state()).get('preview', {}).get('name') == name
         and view['ui']['previewOpened'] and view['ui']['previewTextPrefix'] == text,
         'Quick Look renders the downloaded text')
    record('Files previews the downloaded Unicode filename and text')
    desk.send('key', 'Escape')
    activate_window_menu(desk.control, desk.run, browser['id'], desk.send)
    desk.send('key', 'ctrl+o')
    picker = wait(lambda: w if (w := desk.window('org.luma.FileChooser')) and w['active'] else None,
                  'Chrome Open File picker')
    desk.send('key', 'ctrl+l')
    wait(lambda: picker_state(desk, picker).get('ui', {}).get('addressFocused'), 'Open File location field')
    desk.send('type', '--clearmodifiers', '--', str(target.parent))
    desk.send('key', 'Return')
    view = wait(lambda: (v := picker_state(desk, picker)).get('path') == str(target.parent)
                and not v['browser_busy'] and v['ui']['generation'] == v['generation']
                and [row['name'] for row in v['rows']] == [name] and v,
                'only the downloaded file appears in the picker')
    assert view['mode'] == 'open' and not view['ui']['editingAllowed']
    desk.click(picker, view['ui']['listing'])
    desk.send('key', 'Home', 'Return')
    page.wait_for_function('expected => document.body?.innerText === expected', arg=text, timeout=10000)
    assert page.url.startswith('file:') and target.read_bytes() == text.encode()
    record('Chrome reopens the downloaded text through the desktop picker', app_id=view['app_id'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--browser', choices=('chrome', 'firefox'), default='chrome')
    parser.add_argument('--chrome', type=Path, default=Path('/usr/bin/google-chrome-stable'))
    parser.add_argument('--firefox-executable', type=Path, help='use a specific installed Playwright Firefox')
    parser.add_argument('--backend', choices=('wayland', 'x11'), default='wayland')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--download', action='store_true', help='download a text file, preview it in Files and reopen in Chrome')
    parser.add_argument('--chooser', action='store_true', help='exercise the portal file picker instead of drag and drop')
    parser.add_argument('--expect-portal-id', help='require this application ID in the real portal chooser')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--single-motion', action='store_true',
                        help='enter the receiving window once without nudging the pointer over the file input')
    parser.add_argument('--delayed-start', action='store_true',
                        help='pause Files until the pointer reaches the receiver, implying --single-motion')
    parser.add_argument('--quick-release-ms', type=int,
                        help='release without waiting for dragover after this many milliseconds')
    parser.add_argument('--quiet-protocol', action='store_true',
                        help='use compositor metrics instead of WAYLAND_DEBUG during quick release')
    parser.add_argument('--trace-source-write', action='store_true',
                        help='trace the private Files URI write during --quick-release-ms using strace')
    args = parser.parse_args()
    if args.quiet_protocol and (args.quick_release_ms is None or args.trace_source_write or args.installed_bundle):
        parser.error('--quiet-protocol requires a source build and --quick-release-ms without strace')
    if args.trace_source_write and args.quick_release_ms is None:
        parser.error('--trace-source-write requires --quick-release-ms')
    if args.quick_release_ms is not None:
        if args.quick_release_ms < 0 or args.backend != 'wayland' or args.delayed_start or args.browser != 'chrome':
            parser.error('quick release requires a nonnegative delay and ordinary Chrome Wayland drag startup')
        if args.quiet_protocol:
            os.environ.pop('WAYLAND_DEBUG', None)
        else:
            os.environ['WAYLAND_DEBUG'] = 'server'
        args.single_motion = True
    if args.delayed_start:
        args.single_motion = True
    if args.single_motion and (args.download or args.chooser):
        parser.error('--single-motion requires file drag and drop')
    if args.download and (args.chooser or args.browser != 'chrome'):
        parser.error('--download is a separate Chrome scenario')
    if args.expect_portal_id and not args.chooser:
        parser.error('--expect-portal-id requires --chooser')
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
    result = dict(passed=False, checks=[], single_motion=args.single_motion, delayed_start=args.delayed_start,
                  quick_release_ms=args.quick_release_ms, quiet_protocol=args.quiet_protocol, chooser=args.chooser,
                  download=args.download, remote_input=args.remote_input, backend=args.backend, browser=args.browser,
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
            if args.chooser or args.download:
                flags += ('--with-portal',)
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
                                if args.download:
                                    exercise_download(desk, page, home, record, args.backend)
                                    failures = []
                                elif args.chooser:
                                    exercise_chooser(desk, page, sources, record, args.backend, args.expect_portal_id)
                                    failures = []
                                else:
                                    failures = exercise(desk, page, sources, record, backend=args.backend, label=label,
                                                        single_motion=args.single_motion, delayed_start=args.delayed_start,
                                                        quick_release_ms=args.quick_release_ms,
                                                        trace_source_write=args.trace_source_write,
                                                        quiet_protocol=args.quiet_protocol)
                                if failures:
                                    result['failed_checks'] = failures
                            finally:
                                if not args.download:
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
