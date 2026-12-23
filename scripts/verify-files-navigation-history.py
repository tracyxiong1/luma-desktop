#!/usr/bin/env python3
"""Drive the Files back and forward history popups in a real session."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import traceback

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
APP = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
HELPERS, FILES = APP['helpers'], APP['FILES']


def exercise(desk, home, record, *, worktree, chinese):
    first, second = (home/name/'Shared' for name in ('Source', 'Target'))
    for path in (first, second):
        path.mkdir(parents=True)
    latest = home/'Current'
    latest.mkdir()
    (first/'Keep.txt').write_text('selected file')
    extra = [home/f'Location {index:02d}' for index in range(12)]
    for path in extra:
        path.mkdir()
    branch = home/'New branch'
    branch.mkdir()
    window = desk.open_app('Files', FILES)

    def state():
        return APP['files_state'](desk.run)

    def ui():
        return state().get('ui', {})

    def menu():
        return ui().get('navigationHistory')

    def expect(path, *, active=0, tabs=None):
        return APP['expect_tabs'](desk.run, tabs or [path], active)

    def go(path):
        APP['navigate'](desk, path)
        expect(path)

    def move_to(box):
        current = desk.window(FILES)
        scale = desk.state()['outputs'][0]['scale']
        offset = current['geometry_offset']
        desk.send('mousemove', round((current['x'] - offset['x'] + box['x'] + box['width']/2)*scale),
                  round((current['y'] - offset['y'] + box['y'] + box['height']/2)*scale))

    def back_menu(count):
        button = wait(lambda: ui().get('back', {}).get('enabled') and ui()['back'],
                      'Back button is ready')
        move_to(button)
        desk.send('click', 3)
        return expect_menu(True, count)

    def expect_menu(backwards, count):
        return wait(lambda: (view := menu()) and view['backwards'] is backwards and view['count'] == count and view,
                    f'{count} entries in the appropriate history menu')

    def path_entry(path):
        return wait(lambda: next((row['geometry'] for row in (menu() or {}).get('rows', ())
                                  if row['path'] == str(path)), None), 'visible history entry '+str(path))

    def choose(path):
        desk.click(desk.window(FILES), path_entry(path))
        expect(path)
        wait(lambda: not menu() and ui()['listingFocused'], 'the history closes and Files list regains focus')

    def filter_history(query, *, backwards, count):
        wait(lambda: (view := menu()) and view['filter']['focused'], 'the history filter has focus')
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', query)
        wait(lambda: (view := menu()) and view['query'] == query, 'the history captures the query')
        return expect_menu(backwards, count)

    expect(home)
    go(first)
    row = wait(lambda: next((item['geometry'] for item in ui().get('visibleRows', ())
                            if item['name'] == 'Keep.txt'), None), 'the file to retain is visible')
    desk.click(desk.window(FILES), row)
    wait(lambda: state()['selected_rows'] == [0], 'the file is selected before navigation')
    go(second)
    if worktree:
        desk.send('key', 'ctrl+bracketleft')
        expect(first)
        wait(lambda: ui()['listingFocused'] and state()['selected_rows'] == [0],
             'bracket Back restores selection and focus')
        desk.send('key', 'ctrl+bracketright')
        expect(second)
        wait(lambda: ui()['listingFocused'], 'bracket Forward restores list focus')
        record('Ctrl+[ and Ctrl+] restore folder history and selection')
        for target in ('listing', 'back'):
            move_to(ui()[target])
            desk.send('click', 8)
            expect(first)
            wait(lambda: ui()['listingFocused'] and state()['selected_rows'] == [0], 'Back restores selection and focus')
            if desk.remote:
                desk.send('key', 'XF86Forward')
            else:
                desk.send('click', 9)
            expect(second)
            wait(lambda: ui()['listingFocused'], 'Forward restores list focus')
        record('side buttons navigate both ways and restore selection and focus')
    if worktree:
        desk.send('key', 'ctrl+shift+g')
        wait(lambda: ui()['goVisible'], 'Go to Folder opens')
        assert ui()['goTitle'] == ('前往文件夹' if chinese else 'Go to Folder'), ui()['goTitle']
        desk.send('type', '--clearmodifiers', '--', str(home/'Locat'))
        wait(lambda: ui()['goChoices'] == [str(path)+'/' for path in extra[:6]], 'matching folders')
        if not desk.remote:
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'go-folder.png', desk.session['host_window'])
        desk.send('key', 'Down', 'Down', 'Tab')
        wait(lambda: ui()['addressText'] == str(extra[1])+'/', 'Tab completes the selected folder')
        desk.send('key', 'Escape')
        wait(lambda: not ui()['goVisible'] and ui()['listingFocused'], 'cancel restores focus')
        expect(second)
        desk.send('key', 'ctrl+shift+g')
        wait(lambda: ui()['goFocused'], 'path input receives focus')
        desk.send('type', '--clearmodifiers', '--', str(latest) + 'X')
        desk.send('key', 'Return')
        wait(lambda: ui()['goFocused'] and ('找不到文件夹' if chinese else 'not found') in ui()['goFailure']
             and ui()['addressText'] == str(latest)+'X', 'missing folder keeps editable draft')
        expect(second)
        assert not ui()['backHintVisible']
        if not desk.remote:
            def error_frame():
                # The diagnostic state can precede presentation by a frame.
                view = ui()['goFeedbackBox']
                current = desk.window(FILES)
                offset = current['geometry_offset']
                scale = desk.state()['outputs'][0]['scale']
                x, y = (round((current[k] - offset[k] + view[k])*scale) for k in ('x', 'y'))
                image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
                region = image.crop((x, y, x+round(view['width']*scale), y+round(view['height']*scale)))
                if sum(r > g + 50 and r > b + 30 for r, g, b in region.getdata()) > 10:
                    return image

            wait(error_frame, 'the error message is painted').save(desk.run/'go-folder-error.png')
        desk.send('key', 'BackSpace')
        wait(lambda: ui()['addressText'] == str(latest) and not ui()['goFailure'], 'edit clears the error')
        desk.send('key', 'Return')
        expect(latest)
    else:
        go(latest)
    back_menu(3)
    path_entry(second)
    path_entry(first)
    choose(first)
    assert state()['selected_rows'] == [0] and state()['rows'][0]['name'] == 'Keep.txt'
    record('right click exposes both same-name folders by path and restores selection after a direct jump')

    desk.send('key', 'alt+shift+Right')
    expect_menu(False, 2)
    path_entry(second)
    path_entry(latest)
    desk.send('key', 'Down', 'Return')
    expect(latest)
    wait(lambda: not menu() and ui()['listingFocused'], 'the keyboard jump returns to the file list')
    record('the Forward shortcut and keyboard choose a later entry without truncating history')

    back_menu(3)
    desk.send('key', 'Tab')
    filter_history('missing-history-entry', backwards=True, count=0)
    desk.send('key', 'Return')
    expect(latest)
    assert menu()['count'] == 0 and not ui()['nameFilterOpen']
    filter_history('  TARGET/shared  ', backwards=True, count=1)
    path_entry(second)
    desk.send('key', 'Down')
    wait(lambda: (view := menu()) and any(row['geometry']['focused'] for row in view['rows']),
         'Down moves focus to the matching location')
    desk.send('key', 'Return')
    expect(second)
    wait(lambda: not menu() and ui()['listingFocused'], 'the filtered jump returns to the file list')
    record('Tab searches the full path case-insensitively and activates the original Back entry')

    desk.send('key', 'alt+shift+Right')
    assert expect_menu(False, 1)['query'] == ''
    desk.send('key', 'ctrl+f')
    filter_history('current', backwards=False, count=1)
    assert not ui()['nameFilterOpen']
    desk.send('key', 'Return')
    expect(latest)
    wait(lambda: not menu() and ui()['listingFocused'], 'the filtered Forward jump returns to the file list')
    record('Ctrl+F filters Forward history and Enter selects its first match')

    move_to(ui()['back'])
    desk.send('mousedown', 1)
    try:
        expect_menu(True, 3)
    finally:
        desk.send('mouseup', 1)
    expect_menu(True, 3)
    expect(latest)
    desk.send('key', 'Escape')
    wait(lambda: not menu(), 'Escape closes the held-back popup')
    expect(latest)
    record('holding Back opens history without stepping and Escape leaves navigation unchanged')

    back_menu(3)
    desk.send('key', 'Escape')
    wait(lambda: not menu(), 'the original tab menu closes')
    desk.send('key', 'ctrl+t')
    expect(latest, active=1, tabs=[latest, latest])
    wait(lambda: not ui().get('back', {}).get('enabled', True), 'the fresh tab has no back history')
    desk.send('key', 'ctrl+w')
    expect(latest)
    back_menu(3)
    desk.send('key', 'Escape')
    wait(lambda: not menu(), 'returning to the original tab restores its own history')
    record('tabs with the same current path retain independent history')

    desk.click(desk.window(FILES), ui()['back'])
    expect(second)
    wait(lambda: ui().get('forward', {}).get('enabled'), 'Forward is enabled after one Back step')
    desk.click(desk.window(FILES), ui()['forward'])
    expect(latest)
    record('ordinary toolbar clicks still move by one location in either direction')

    for path in extra:
        go(path)
    count = 3 + len(extra)
    view = back_menu(count)
    assert view['viewport']['height'] < 32 * count
    desk.send('key', 'End')
    wait(lambda: (view := menu()) and view['current'] == count - 1 and view['contentY'] > 0,
         'End scrolls to the actual oldest item')
    path_entry(home)
    desk.send('key', 'Return')
    expect(home)
    record('a scrollable history keeps its oldest location reachable by keyboard')

    # Resize only this test's isolated nested compositor window.
    subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '320', '240'],
                   env=desk.env, check=True, timeout=5)
    wait(lambda: ui().get('shortBrowser') and desk.window(FILES)['id'] == window['id'],
         'the same Files window reaches compact height')
    desk.click(desk.window(FILES), ui()['compactActionsButton'])
    view = wait(lambda: (v := ui()).get('compactActionsOpen') and v, 'compact Actions opens')
    visited = set()
    while view['compactActionsIndex'] not in visited:
        before = view['compactActionsIndex']
        visited.add(before)
        if any(item['name'] == 'forwardHistory' and item['index'] == before
               for item in view['compactActions']):
            # focusMenuFrom schedules revealMenuItem on the next event loop turn.
            wait(lambda: any(item['name'] == 'forwardHistory' and item['geometry']['focused'] and item['inView']
                             for item in ui()['compactActions']), 'Forward History receives focus and scrolls into view')
            break
        desk.send('key', 'Down')
        view = wait(lambda: (v := ui()).get('compactActionsOpen') and v['compactActionsIndex'] != before
                    and v, 'the compact Actions focus moves')
    else:
        raise AssertionError(('Forward History is unreachable', visited, view['compactActions']))
    desk.send('key', 'Return')
    view = expect_menu(False, count)
    desk.click(desk.window(FILES), view['filter'])
    view = filter_history('Source/Shared', backwards=False, count=1)
    matching = path_entry(first)
    assert matching['y'] >= view['viewport']['y']
    assert matching['y'] + matching['height'] <= view['viewport']['y'] + view['viewport']['height']
    choose(first)
    record('compact Actions opens history and the filtered location remains visible and clickable')

    go(branch)
    wait(lambda: not ui().get('forward', {}).get('enabled', True), 'the old forward branch is no longer available')
    assert desk.window(FILES)['id'] == window['id']
    record('new navigation branches from the selected location and drops the former forward path')

    if worktree:
        desk.send('key', 'ctrl+shift+g')
        desk.send('type', '--clearmodifiers', '--', str(home/'sour'))
        desk.send('key', 'Tab')
        wait(lambda: ui()['addressText'] == str(first.parent)+'/', 'immediate Tab completes case-insensitively')
        wait(lambda: ui()['goChoices'] == [str(first)+'/'], 'nested folder appears')
        desk.send('key', 'Down', 'Return')
        expect(first)
        desk.send('key', 'alt+Left')
        expect(branch)
        record('Go to Folder supports cancellation, completion, retry and nested selection')
        denied = home/'Private'
        denied.mkdir(mode=0)
        try:
            for path, reason in [
                    (str(denied)+'/', '没有权限' if chinese else 'permission'),
                    (str(first/'Keep.txt')+'/', '不是文件夹' if chinese else 'not a folder'),
                    ('file://remote.invalid/path', '本地文件网址' if chinese else 'local file URL')]:
                desk.send('key', 'ctrl+shift+g')
                wait(lambda: ui()['goFocused'], 'open compact path input')
                desk.send('type', '--clearmodifiers', '--', path)
                desk.send('key', 'Return')
                wait(lambda: ui()['goFocused'] and reason in ui()['goFailure']
                     and ui()['addressText'] == path, 'explain invalid destination: '+reason)
                desk.send('key', 'Escape')
                wait(lambda: not ui()['goVisible'] and ui()['listingFocused'], 'cancel failed lookup')
                expect(branch)
        finally:
            denied.chmod(0o700)
        record('Denied folders, files with trailing slashes and remote file URLs leave the current folder intact')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--chinese', action='store_true')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='files-navigation-history-', dir=ROOT/'.local/verification'))
    home, run, profile = (base/name for name in ('home', 'session', 'profile'))
    home.mkdir()
    product, bundle, launch = ROOT, None, HELPERS.launch
    if args.installed_bundle:
        product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
    result = dict(passed=False, chinese=args.chinese, remote_input=args.remote_input, checks=[])
    if bundle:
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
    paths = ((product, 'files/main.py'), (product, 'files/Files.qml'), (product, 'files/scan.py'),
             (ROOT, 'scripts/verify-files-navigation-history.py'))
    if not bundle:
        paths += ((ROOT, 'files/menu_translations.py'),)
    result['sources'] = {path: hashlib.sha256((directory/path).read_bytes()).hexdigest()
                         for directory, path in paths}

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        with launch(run, home, profile, remote=args.remote_input, demo=False,
                    extra_env={'LC_ALL': 'zh_CN.UTF-8'} if args.chinese else {},
                    extra_args=('--profile', 'release')) as (_, session), ControlClient(session['runtime']) as control:
            result['core'] = session['compositor_build']['sha256']
            if bundle:
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                    product/'target'/bundle['profile']/'luma-compositor')
            remote = RemoteInput(session, run, control) if args.remote_input else None
            try:
                exercise(HELPERS.Desktop(run, session, control, remote), home, record,
                         worktree=not bundle, chinese=args.chinese)
            finally:
                if remote:
                    remote.close(control)
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False)+'\n')
        print(base, flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
