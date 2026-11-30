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


def exercise(desk, electron, backend, report, directory):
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
    assert output['scale'] == 1
    report.update(window=rect(original), app_frame=initial['frame'], app_content=initial['content'],
                  versions={key: initial['versions'][key] for key in ('electron', 'chrome', 'node')})
    session = desk.session
    capture(session['display'], session['xauthority'], directory/(backend+'.png'), session['host_window'])

    def double_click(x, y):
        desk.send('mousemove', x, y)
        wait(lambda: desk.control.request('metrics')['pointer_window'] == identity, 'pointer enters the caption')
        desk.send('sleep', .12, 'click', 1, 'sleep', .12, 'click', 1)

    def drag_caption():
        x, y = original['x'] + 72, original['y'] + inset//2
        desk.send('mousemove', x, y, 'sleep', .12, 'mousedown', 1)
        try:
            for dx in (12, 28, 48, 64, 82, 96):
                desk.send('sleep', .08, 'mousemove', x+dx, y+dx//2)
        finally:
            desk.send('mouseup', 1)
        floating = wait(lambda: (w if (w:=current())['x'] >= original['x']+60 and
                                 w['y'] >= original['y']+25 else None), 'caption drag moves the original window')
        assert rect(floating)[2:] == rect(original)[2:]
        check('caption drag keeps the original size', rect=rect(floating))
        return floating

    def caption_click(window, slots):
        x = round(window['x'] + window['width'] - slots*inset)
        y = window['y'] + inset//2
        desk.send('mousemove', x, y, 'sleep', .12, 'click', 1)

    if backend == 'wayland':
        assert 20 <= inset <= 64, inset
        check('client caption above WebContents', inset=inset)
        floating = drag_caption()
        double_click(floating['x']+72, floating['y']+inset//2)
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
            floating = drag_caption()
            caption_click(floating, 1.5)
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
        double_click(filled['x']+72, filled['y']+filled_inset//2)
    elif inset:
        caption_click(filled, 1.5)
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
        caption_click(restored, 2.5)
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
    desk.send('mousemove', x, y, 'click', 1, 'type', 'restored')
    typed = wait(lambda: (s if (s:=state())['text']=='restored' else None),
                 'original Electron editor receives typing')
    assert any(event['trusted'] and event['type']=='input' for event in typed['events'])
    check('restored editor receives trusted input', text=typed['text'])
    if inset:
        if backend == 'x11':
            x, y = restored['x']+restored['width']-inset//2, restored['y']+inset//2
            desk.send('mousemove', x, y, 'sleep', .12, 'mousedown', 1,
                      'mousemove', x, y+2*inset, 'sleep', .12, 'mouseup', 1, 'sleep', .12)
            assert current() is not None
            check('releasing outside Close keeps the original window')
        caption_click(restored, .5)
        wait(lambda: current() is None, 'caption close removes the original window')
        check('pointer closes the original window from its caption')
    if backend == 'x11':
        custom, state = ELECTRON_PROBE['open_probe'](
            desk, electron, backend, 'org.luma.ElectronFrame.frameless', frameless=True)
        check('explicitly frameless X11 window keeps its original content height',
              passed=top_extent(x11_properties(session, custom)) in (None, 0)
              and state()['content']['height'] == custom['height'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('electron', type=Path, help='path to the Electron binary')
    parser.add_argument('--remote', action='store_true', help='send input over authenticated RFB')
    parser.add_argument('--backend', choices=('wayland', 'x11', 'both'), default='both')
    parser.add_argument('--report-dir', type=Path, help='new directory for evidence and the isolated session')
    args = parser.parse_args()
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
    result = dict(passed=False, input='RFB' if args.remote else 'XTEST', electron_sha256=digest, backends={})
    try:
        with ELECTRON_PROBE['SUPPORT']['launch'](run, home, None, remote=args.remote, demo=False,
                                                extra_args=('--profile', 'release', '--with-x11')) as (process, session):
            result['core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                peer = RemoteInput(session, run, control) if args.remote else None
                try:
                    desk = ELECTRON_PROBE['Desktop'](run, session, control, peer)
                    for backend in ('wayland', 'x11') if args.backend == 'both' else (args.backend,):
                        report = result['backends'][backend] = {'checks': []}
                        exercise(desk, electron, backend, report, directory)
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
