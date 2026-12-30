#!/usr/bin/env python3
"""Drive literal document search through real Notes windows."""
import argparse
from codecs import BOM_UTF16_BE
from hashlib import sha256
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
import time

from appearance_preferences import Preferences
from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from releasectl import Releases
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
ENCODING = runpy.run_path(str(ROOT/'scripts/verify-notes-encoding.py'))
NOTES, HELPERS = ENCODING['NOTES'], ENCODING['HELPERS']


def exercise(desk, note, record, *, bottom_dock):
    term = '[Agenda]'
    first = f'项目 📝 {term}\n'
    body = first + ('Away from the first match\n' * 70) + term.upper() + '\nEnd'
    original = BOM_UTF16_BE + body.encode('utf-16-be')
    note.write_bytes(original)
    window = desk.open_app('Luma Notes', NOTES['APP'], desktop_id=NOTES['DESKTOP'])
    activate_window_menu(desk.control, desk.run, window['id'], desk.send)
    ENCODING['open_note'](desk)
    NOTES['note_state'](desk.run, window, body, name=note.name)

    def state():
        return NOTES['diagnostic'](desk.run, window)[1]

    def find():
        return state().get('chrome', {}).get('find', {})

    def type_query(text):
        wait(lambda: find().get('focused'), 'the search field is focused')
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', text)

    def match(offset):
        start = len(body[:offset].encode('utf-16-le')) // 2
        wait(lambda: state().get('selection') == [start, start + len(term)] and find().get('inView'),
             'the original literal match is selected and inside the editor viewport')

    def check_bar(name):
        bar = find()
        boxes = [bar[key] for key in ('field', 'previous', 'next', 'dismiss')]
        assert all(a['x'] + a['width'] <= b['x'] for a, b in zip(boxes, boxes[1:])), boxes
        target = 26 if desk.window(NOTES['APP'])['width'] < 220 else 32
        assert boxes[0]['width'] >= 72 and boxes[0]['height'] == 32, boxes
        assert all(b['width'] == target and b['height'] == 30 for b in boxes[1:]), boxes
        assert boxes[-1]['x'] + boxes[-1]['width'] <= desk.window(NOTES['APP'])['width'], boxes
        capture(desk.session['display'], desk.session['xauthority'], desk.run/name, desk.session['host_window'])

    desk.send('key', 'ctrl+f')
    type_query(term.lower())
    wait(lambda: find().get('count') == 2 and find().get('current') == 0,
         'typing counts both literal matches before stepping')
    desk.send('key', 'Return')
    match(body.index(term))
    wait(lambda: find().get('current') == 1, 'first match number is visible')
    desk.send('key', 'F3')
    match(body.index(term.upper()))
    wait(lambda: find().get('current') == 2, 'second match number is visible')
    record('live results count both matches before Return and track the current UTF-16 selection')
    desk.send('key', 'F3')
    match(body.index(term))
    desk.send('key', 'shift+Return')
    match(body.index(term.upper()))
    check_bar('find.png')
    desk.click(desk.window(NOTES['APP']), find()['next'])
    match(body.index(term))
    desk.click(desk.window(NOTES['APP']), find()['previous'])
    match(body.index(term.upper()))
    desk.click(desk.window(NOTES['APP']), find()['dismiss'])
    wait(lambda: not find() and state().get('focused'), 'Close find returns to the editor')
    desk.send('key', 'ctrl+f')
    record('literal search preserves UTF-16 offsets, ignores case, scrolls and wraps in both directions')

    missing = '[never appears in the note]'
    type_query(missing)
    wait(lambda: find().get('missing') and not find()['count'], 'no-match feedback before Return')
    desk.send('key', 'Return')
    wait(lambda: find().get('missing'), 'a missing literal query reports no matches')
    assert missing not in json.dumps(state())
    desk.send('key', 'Escape')
    wait(lambda: not find() and state().get('focused'), 'Escape restores editor focus')
    NOTES['note_state'](desk.run, window, body, name=note.name)
    assert note.read_bytes() == original
    record('no-match feedback and Escape leave document bytes, dirty state and private diagnostics intact')

    # Keep the pointer away from the new Dock bounds during both output resizes.
    desk.send("mousemove", 140, 110)
    height = 240
    subprocess.run(['xdotool','windowsize','--sync',str(desk.session['host_window']),'320',str(height)],
                   env=desk.env, check=True, timeout=5)
    def resized():
        output = desk.state()['outputs'][0]
        current = desk.window(NOTES['APP'])
        if ((output['width'], output['height']) != (320, height) or not current
                or current['id'] not in desk.control.request('metrics')['presented_windows']):
            return None
        area = output['work_area']
        if current['buffer']['width'] != current['width'] or current['buffer']['height'] != current['height']:
            return None
        if bottom_dock and height < 240:
            frame = current.get('presentation')
            if frame and current['height'] > area['height'] and 0 < frame['scale'] < 1:
                assert abs(frame['height'] - area['height']) < .01 and frame['y'] == area['y'], frame
                assert frame['width'] < area['width'] and frame['x'] == area['x'], frame
                return current
        elif current['width'] == area['width'] and current['height'] == area['height']:
            return current
        return None
    narrow = wait(resized, 'the original editor is presented at its new output geometry')
    if bottom_dock:
        assert narrow['height'] == 152 and 'presentation' not in narrow
        record('the 320 by 240 output fits the native 152-pixel editor exactly')
        height = 228
        subprocess.run(['xdotool','windowsize','--sync',str(desk.session['host_window']),'320',str(height)],
                       env=desk.env, check=True, timeout=5)
        narrow = wait(resized, 'the shorter work area scales the minimum-height editor')
    activate_window_menu(desk.control, desk.run, narrow['id'], desk.send)
    button = wait(lambda: state().get('chrome', {}).get('compactFind'), 'Notes exposes Find at compact size')
    desk.click(desk.window(NOTES['APP']), button)
    wait(lambda: not HELPERS.read(desk.run/"shell-state.json")["switcher_ui"].get("dock_name_hint"),
         "Dock hint clears the small editor")
    type_query(term)
    desk.send('key', 'Return')
    match(body.index(term.upper()))
    desk.send('key', 'Return')
    match(body.index(term))
    if bottom_dock:
        # A stale Enter can start the 300 ms dwell after the first clear frame.
        desk.send('mousemove', 111, 110)
        wait(lambda: desk.control.request('metrics')['pointer_window'] == window['id'], 'pointer over Notes')
        time.sleep(.6)
        hint = HELPERS.read(desk.run/'shell-state.json')['switcher_ui'].get('dock_name_hint')
        assert not hint, hint
        ui = HELPERS.read(desk.run/"shell-state.json")["switcher_ui"]
        boxes = [b['geometry'] for b in ui['dock_controls']]
        assert len(boxes) == 7 and ui['dock_height'] == 48, ui['dock_controls']
        assert all(0 <= b['y'] and b['y'] + b['height'] <= ui['dock_height']
                   and b['width'] >= 27 and b['height'] >= 30 for b in boxes), boxes
        assert all(a['x'] + a['width'] <= b['x'] for a, b in zip(boxes, boxes[1:])), boxes
        assert boxes[0]['x'] >= 0 and boxes[-1]['x'] + boxes[-1]['width'] <= ui['dock_width'], boxes
        record('all seven targets fit the 48-pixel Dock on one row')
        record('no delayed Dock hint covers the fitted editor after a resize')
    check_bar('compact-find.png')
    assert find()['field']['width'] > 0 and desk.window(NOTES['APP'])['id'] == window['id']
    record('the compact Find button opens search on the original editor and scrolls both matches into view')
    if bottom_dock:
        subprocess.run(['xdotool','windowsize','--sync',str(desk.session['host_window']),'960','640'],
                       env=desk.env, check=True, timeout=5)
        wait(lambda: desk.state()['outputs'][0]['width'] == 960
             and (current := desk.window(NOTES['APP'])) and 'presentation' not in current,
             'widening retires the temporary presentation transform')
        assert desk.window(NOTES['APP'])['id'] == window['id']
        NOTES['note_state'](desk.run, window, body, name=note.name)
        record('widening retires the fit while keeping the same open document and its editor')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--bottom-dock', action='store_true', help='use the default Dock and a fitted Notes window')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='notes-find-', dir=ROOT/'.local/verification'))
    home, profile, run = (base/name for name in ('home','profile','session'))
    home.mkdir()
    SessionProfile(profile).close()
    config = profile/'config/luma'
    config.mkdir(mode=0o700)
    position = 'bottom' if args.bottom_dock else 'right' if args.remote_input else 'left'
    size = 'medium' if args.bottom_dock else 'large'
    write_private_json(config/'appearance.json', Preferences(dock_size=size, dock_position=position).document())
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = list(map(path_identity, refs))
    sources = NOTES['sources']()
    for path in ('scripts/verify-notes-find.py','scripts/verify-notes-encoding.py','scripts/appearance_preferences.py'):
        sources[path] = sha256((ROOT/path).read_bytes()).hexdigest()
    result = dict(passed=False, remote=args.remote_input, dock_position=position, checks=[], source_sha256=sources)

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        launch, bundle, profile_name = HELPERS.launch, None, 'release'
        if args.installed_bundle:
            product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
            proof = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
            profile_name = bundle['profile']
            result['installed_bundle'] = bundle
            paths = ('shell/Probe.qml', 'shell/note_document.py', 'shell/main.py')
            result['installed_sources'] = {path: sha256((product/path).read_bytes()).hexdigest() for path in paths}
            assert all(result['installed_sources'][path] == sources[path] for path in paths)
        with launch(run, home, profile, demo=False, remote=args.remote_input,
                    extra_args=('--profile', profile_name),
                    extra_env={'LUMA_VERIFY_NOTE_DIGEST':'1'}) as (process, session), ControlClient(session['runtime']) as control:
            result['core'] = session['compositor_build']['sha256']
            if bundle:
                proof['verify_compositor'](session, product, bundle)
            remote = RemoteInput(session, run, control) if args.remote_input else None
            try:
                desk = HELPERS.Desktop(run, session, control, remote)
                wait(lambda: desk.state()['dock_position'] == position, 'the Dock preference is applied')
                exercise(desk, home/'Agenda.txt', record, bottom_dock=args.bottom_dock)
                if bundle:
                    proof['verify_qt'](desk.window(NOTES['APP'])['pid'], product, 'shell/main.py')
            finally:
                if remote:
                    remote.close(control)
        assert process.returncode == 0 and list(map(path_identity, refs)) == before
        if bundle:
            assert Releases(Path(args.installed_bundle[0])).validate(bundle['name']) == (product, bundle)
            result['sealed_after_run'] = True
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
