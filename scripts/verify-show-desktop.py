#!/usr/bin/env python3
"""Verify Show Desktop through real native or authenticated RFB input."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import time

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('workspaces', ROOT/'scripts/verify-workspace-profile.py')
workspace = importlib.util.module_from_spec(spec)
spec.loader.exec_module(workspace)
helpers = workspace.helpers
FILES = 'org.luma.Files'


def key(desk, symbol):
    desk.send('keydown', 'Super_L', 'key', symbol, 'keyup', 'Super_L')


def window(desk, identity):
    return next(w for w in desk.state()['windows'] if w['id'] == identity)


def desktop(desk, shown):
    return wait(lambda: workspace.model(desk) if workspace.model(desk)['desktop_shown'] is shown else None,
                f'real desktop visibility becomes {shown}')


def geometry(w):
    return tuple(w[key] for key in ('workspace', 'fullscreen', 'tile', 'minimized', 'x', 'y', 'width', 'height'))


def action(desk, identity, operation='activate'):
    activate_window_menu(desk.control, desk.run, identity, desk.send, operation=operation)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'show-desktop-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home = base/'home'
    home.mkdir(parents=True, mode=0o700)
    run = base/'desktop'
    source_paths = [Path(__file__).resolve(), ROOT/'scripts/capture.py', ROOT/'shell/Probe.qml',
                    ROOT/'files/Files.qml', ROOT/'files/main.py', ROOT/'shell/WallpaperWindow.qml']
    result = dict(passed=False, checks=[], remote=args.remote_input,
                  source_sha256=workspace.sources() | {
                      str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in source_paths
                  })

    def record(name, **evidence):
        result['checks'].append(dict(name=name, passed=True, **evidence))
        print(name, flush=True)

    try:
        with helpers.launch(run, home, base/'profile', remote=args.remote_input) as (_, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = helpers.Desktop(run, session, control, remote)
                    editor = wait(lambda: next((w for w in desk.state()['windows'] if w['pid'] == session['demo_pid']
                                                and w['visible'] and w['buffer']), None), 'original demo editor')
                    files = desk.open_app('Files', FILES)
                    note_id, files_id = editor['id'], files['id']
                    action(desk, files_id, 'tile_left')
                    wait(lambda: (w := window(desk, files_id))['tile'] == 'left' and not w['layout_pending'],
                         'Files commits its tile')
                    action(desk, files_id, 'minimize')
                    wait(lambda: window(desk, files_id)['minimized'], 'Files is already minimized')
                    original_files = geometry(window(desk, files_id))

                    action(desk, note_id, 'fullscreen')
                    wait(lambda: (w := window(desk, note_id))['fullscreen'] and not w['layout_pending'],
                         'the original Notes window is fullscreen')
                    desk.click(window(desk, note_id), dict(x=100, y=205, width=0, height=0))
                    desk.send('type', '--clearmodifiers', '--', 'before')
                    input_log = run/'input.txt'
                    wait(lambda: input_log.exists() and input_log.read_text() == 'before', 'real editor text')
                    fullscreen = geometry(window(desk, note_id))
                    before = capture(session['display'], session['xauthority'], run/'fullscreen.png', session['host_window'])
                    sample = (before.width//2, before.height//2)

                    key(desk, 'd')
                    desktop(desk, True)
                    def rendered():
                        shown = control.request('metrics')['presented_windows']
                        return (shown if note_id not in shown and files_id not in shown
                                and any(w.get('shell_panel') == 'dock' and w['id'] in shown for w in desk.state()['windows'])
                                else None)
                    wait(rendered, 'rendered frame omits both apps and shows Dock')
                    hidden = capture(session['display'], session['xauthority'], run/'desktop.png', session['host_window'])
                    assert before.getpixel(sample) != hidden.getpixel(sample)
                    assert window(desk, note_id)['mapped'] and not window(desk, note_id)['active']
                    assert geometry(window(desk, note_id)) == fullscreen
                    assert geometry(window(desk, files_id)) == original_files
                    record('Super+D reveals desktop pixels and Dock while preserving live fullscreen and minimized windows',
                           fullscreen_pixel=before.getpixel(sample), desktop_pixel=hidden.getpixel(sample))

                    # On first login an unmodified wallpaper click intentionally
                    # restores the editor. A modified click must leave it hidden.
                    assert desk.state()['wallpaper_click'] == 'always'
                    desk.send('keydown', 'Shift_L')
                    desk.click(window(desk, note_id), dict(x=100, y=205, width=0, height=0))
                    desk.send('keyup', 'Shift_L')
                    desktop(desk, True)
                    desk.send('type', '--clearmodifiers', '--', 'hidden')
                    assert input_log.read_text() == 'before'
                    assert not window(desk, note_id)['active']
                    record('modified pointer and text input on exposed desktop reach no hidden editor')
                    desk.click(window(desk, note_id), dict(x=100, y=205, width=0, height=0))
                    desktop(desk, False)
                    wait(lambda: window(desk, note_id)['active'], 'a plain wallpaper click restores the editor')
                    assert geometry(window(desk, note_id)) == fullscreen and input_log.read_text() == 'before'
                    key(desk, 'd')
                    desktop(desk, True)
                    wait(rendered, 'the editor leaves the scene again')
                    record('a plain wallpaper click restores the fullscreen window without forwarding the click')

                    if remote:
                        remote.close(control)
                        remote = None
                        assert desktop(desk, True)
                        assert not window(desk, note_id)['active']
                        remote = RemoteInput(session, run, control)
                        desk = helpers.Desktop(run, session, control, remote)
                        record('authenticated RFB reconnection leaves the shown desktop and hidden focus intact')

                    key(desk, 'd')
                    desktop(desk, False)
                    wait(lambda: (w := window(desk, note_id))['active'] and w['visible'], 'original fullscreen focus returns')
                    assert geometry(window(desk, note_id)) == fullscreen
                    assert geometry(window(desk, files_id)) == original_files
                    desk.send('type', '--clearmodifiers', '--', ' returned')
                    wait(lambda: input_log.read_text() == 'before returned', 'original editor accepts input again')
                    record('toggling back restores original focus and fullscreen geometry and keeps old minimization')

                    action(desk, note_id, 'unfullscreen')
                    wait(lambda: (w := window(desk, note_id))['visible'] and not w['fullscreen']
                         and not w['layout_pending'], 'original Notes exits fullscreen')
                    workspace.choose(desk, 'Show Desktop')
                    desktop(desk, True)
                    workspace.choose(desk, 'Restore Windows')
                    desktop(desk, False)
                    assert window(desk, note_id)['visible']
                    record('real Desktops pointer menu supports both Show Desktop and Restore Windows')

                    key(desk, 'd')
                    desktop(desk, True)
                    action(desk, files_id)
                    desktop(desk, False)
                    shown_files = window(desk, files_id)
                    assert shown_files['active'] and shown_files['visible'] and not shown_files['minimized']
                    assert shown_files['tile'] == 'left'
                    record('real Dock activation exits Show Desktop and restores only the requested minimized window')

                    key(desk, 'd')
                    desktop(desk, True)
                    workspace.choose(desk, 'New Desktop')
                    desktop(desk, False)
                    assert workspace.model(desk)['active'] == '2' and not window(desk, files_id)['visible']
                    key(desk, 'Left')
                    wait(lambda: workspace.model(desk)['active'] == '1' and window(desk, files_id)['active'],
                         'real workspace navigation recovers original scene')
                    assert not workspace.model(desk)['desktop_shown']
                    record('switching workspaces returns to normal presentation with saved independent focus')

                    key(desk, 'd')
                    desktop(desk, True)
                    desk.send('keydown', 'Super_L', 'key', 'Tab')
                    try:
                        switched = wait(lambda: s if (s := desk.state()['switcher'])['active'] and s['selected'] else None,
                                        'real switcher can preview windows while desktop is shown')
                        selected = next(entry['window'] for entry in switched['entries'] if entry['id'] == switched['selected'])
                    finally:
                        desk.send('keyup', 'Super_L')
                    desktop(desk, False)
                    wait(lambda: (w := window(desk, selected))['active'] and w['visible'],
                         'real switcher confirms its original window')
                    record('confirming the keyboard switcher reveals the selected application')

                    key(desk, 'd')
                    desktop(desk, True)
                    settings = desk.open_app('System Settings', 'org.luma.Settings')
                    desktop(desk, False)
                    assert window(desk, settings['id'])['active']
                    record('the actual Launcher opens and reveals a new application from the exposed desktop')
                finally:
                    if remote:
                        remote.close(control)
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
