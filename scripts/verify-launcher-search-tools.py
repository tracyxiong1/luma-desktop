#!/usr/bin/env python3
"""Exercise search scope, explicit calculation copy and switching back to Notes."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import tempfile
import time

from application_model import process_start
from validation import verification_root, wait
from validation_apps import ROOT, SESSION, desktop, foreground


SEARCH = runpy.run_path(str(ROOT/'scripts/verify-search-locations.py'))
NOTES = runpy.run_path(str(ROOT/'scripts/verify-notes-recovery.py'))
SETTINGS = SEARCH['SETTINGS']
LOCATIONS = ['desktop', 'documents', 'downloads']


def exercise(desk, page, home, out, evidence):
    def record(name):
        evidence['checks'].append(name)
        print(name, flush=True)

    def shot(name):
        page.wait_for_timeout(450)
        assert page.locator('body').get_attribute('data-state') == 'connected'
        evidence['screenshots'][name] = hashlib.sha256(page.screenshot(path=out/name)).hexdigest()

    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    def ui():
        return shell()['switcher_ui'].get('catalog_actions', {})

    def launcher_focused():
        state = shell()
        return (state['catalog_popup_visible'] and state['switcher_ui']['catalog_popup_native_focused']
                and state['switcher_ui']['catalog_actions']['search_focused'])

    def launch_search():
        key('Meta+Space')
        wait(launcher_focused, 'menu bar Search receives focus')

    def query(text):
        assert launcher_focused()
        key('Control+a')
        key('Backspace')
        wait(lambda: not shell()['catalog_query'], 'old query cleared')
        page.keyboard.type(text, delay=25)
        wait(lambda: shell()['catalog_query'] == text and launcher_focused(), 'full query reached the popup')

    def close_search():
        key('Escape')
        wait(lambda: not shell()['catalog_popup_visible'] and not shell()['file_search']['worker_pid'],
             'Search closes and releases the index')

    def click_popup(name, *, enabled=True):
        previous = None

        def target():
            nonlocal previous
            bounds = desk.control.request('metrics').get('shell_popup_geometry')
            box = ui().get(name)
            if not bounds or not box or box['enabled'] != enabled or not box['visible']:
                return None
            if not all(0 <= box[axis] < box[axis]+box[size] <= bounds[size]
                       for axis, size in (('x', 'width'), ('y', 'height'))):
                return None
            point = tuple(round(bounds[key] + box[key] + box[size] / 2) for key, size in (('x', 'width'), ('y', 'height')))
            if previous == point:
                return point
            previous = point
        desk.send('mousemove', *wait(target, name + ' visible and settled inside the popup'), 'click', 1)

    def settings():
        return SEARCH['read_settings'](desk.run)

    def active_settings():
        return foreground(desk, lambda w: w['app_id'] == SETTINGS)

    def on_page(section):
        return (active_settings() and not shell()['catalog_popup_visible'] and settings().get('section') == section
                and not shell()['file_search']['worker_pid'])

    def close_settings():
        win = active_settings()
        desk.click(win, settings()['close'])
        wait(lambda: not desk.window(SETTINGS) and not process_start(win['pid']), 'Settings closes')

    def generation():
        return desk.control.request('metrics')['clipboard_generation']

    def copied(before):
        wait(lambda: generation() > before and ui().get('calculation_feedback') in ('Result copied', '已复制结果'),
             'explicit result copy updates the Wayland clipboard')

    key = page.keyboard.press
    policy = desk.run/'config/file-search.json'
    docs = home/'Documents'
    docs.mkdir(exist_ok=True)
    (home/'Briefs').mkdir()
    for relative in ('Briefs/Budget.txt', 'Budget.txt'):
        (home/relative).write_text(relative)
    launch_search()
    query('Notes')
    key('Meta+a')
    key('b')
    wait(lambda: shell()['catalog_query'] == 'b', 'Command+A replaces the entire search')
    key('Home')
    key('a')
    wait(lambda: shell()['catalog_query'] == 'ab', 'Home moves to the first position')
    key('Shift+End')
    key('Meta+x')
    wait(lambda: shell()['catalog_query'] == 'a', 'Command+X cuts only the selected suffix')
    key('Meta+v')
    wait(lambda: shell()['catalog_query'] == 'ab', 'Command+V pastes the selected suffix')
    key('Meta+Backspace')
    wait(lambda: not shell()['catalog_query'], 'Command+Backspace deletes to the beginning')
    key('Meta+z')
    wait(lambda: shell()['catalog_query'] == 'ab', 'Command+Z restores the deleted text')
    key('Meta+Shift+z')
    wait(lambda: not shell()['catalog_query'] and launcher_focused(), 'redo keeps search focused')
    query('abc')
    key('Home')
    key('ArrowRight')
    key('Shift+ArrowRight')
    for attempt in range(2):
        if attempt:
            key('Meta+z')
            wait(lambda: shell()['catalog_query'] == 'abc', 'undo restores the selected middle letter')
        key('Meta+Backspace')
        wait(lambda: shell()['catalog_query'] == 'ac', 'delete only the selection, including after undo')
    query('')
    record('Search edits stay in the field and do not insert shortcut letters')
    service = SESSION['read'](desk.run/'application-service-state.json')
    settings_row, = [row for row in service['catalog'] if row['desktop_id'] == SETTINGS+'.desktop']
    public, = [row for row in shell()['application_catalog'] if row['desktop_id'] == SETTINGS+'.desktop']
    assert not public.get('actions'), 'the dedicated page shortcuts must not leak into the Dock or Launcher actions'
    assert not any(row.get('desktop_actions') for row in shell()['dock_applications']
                   if row.get('pin_id') == SETTINGS+'.desktop')
    actions = settings_row['actions']
    assert [row['desktop_action'] for row in actions] == ['OpenSearch', 'OpenDisplays']
    assert all(not row['launch_blocked'] for row in actions)
    assert len({row['entry_fingerprint'] for row in [settings_row, *actions]}) == 3
    query('Budget')
    folders = '范围：桌面、文稿、下载' if evidence['chinese'] else 'Folders: Desktop, Documents, Downloads'
    wait(lambda: ui().get('file_scope') == folders and not shell()['filtered_catalog'], 'discoverable scope')
    assert not shell()['file_search']['worker_pid'] and not policy.exists()
    shot('01-application.png')
    record('An ordinary miss advertises the three configured folders without starting a file scan')
    key('Meta+2')
    wait(lambda: shell()['catalog_query'] == '? Budget' and ui().get('file_settings'), 'scope keeps Budget')
    worker = SEARCH['search_view'](desk, LOCATIONS, [])['worker_pid']
    assert ui()['file_scope'] == folders
    shot('02-no-files.png')
    record('The two out-of-scope files are not returned. The popup explains where it looked')
    key('Tab')
    wait(lambda: ui().get('file_settings_focused'), 'the shortcut gets focus when no files match')
    page.keyboard.down('Enter')
    try:
        wait(lambda: shell()['launch_actions']['presses'] == 1, 'an actual held Settings press')
        close_search()
    finally:
        page.keyboard.up('Enter')
    wait(lambda: shell()['launch_actions']['presses'] == 0 and not process_start(worker), 'opening retired')
    assert not desk.window(SETTINGS)
    assert not any(row['desktop_id'] == SETTINGS+'.desktop' for row in shell()['launches'])
    record('Dismissing a held Settings shortcut cancels the old launch and index before key release')
    launch_search()
    query('? Budget')
    SEARCH['search_view'](desk, LOCATIONS, [])
    key('Tab')
    wait(lambda: ui().get('file_settings_focused'), 'focus the shortcut again')
    entry = desk.run/'data/applications/org.luma.Settings.desktop'
    original = entry.read_text()
    reduced = original.replace('Actions=OpenSearch;OpenDisplays;', 'Actions=OpenDisplays;')
    assert reduced != original
    temporary = entry.with_suffix('.next')
    page.keyboard.down('Enter')
    try:
        wait(lambda: shell()['launch_actions']['presses'] == 1, 'original action captured before withdrawal')
        temporary.write_text(reduced)
        temporary.replace(entry)
        wait(lambda: shell()['launch_actions']['presses'] == 0 and not ui()['file_settings']['enabled'],
             'removing the action invalidates its held key and the button')
    finally:
        page.keyboard.up('Enter')
        temporary.write_text(original)
        temporary.replace(entry)
    wait(lambda: ui()['file_settings']['enabled'], 'the original shortcut is available to a fresh input')
    assert not any(row['desktop_id'] == SETTINGS+'.desktop' for row in shell()['launches'])
    record('Withdrawing the Settings action revokes a held key. Restoring it cannot replay that key')
    # An unavailable page command must disable only that shortcut. The
    # ordinary Settings entry and Displays action remain valid.
    command, = [line for line in original.splitlines() if line.startswith('Exec=') and '--section=search' in line]
    try:
        temporary.write_text(original.replace(command, f'Exec="{desk.run}/missing-settings-action"'))
        temporary.replace(entry)
        wait(lambda: not ui()['file_settings']['enabled'], 'blocked shortcut is visibly disabled')
        service = SESSION['read'](desk.run/'application-service-state.json')
        row, = [item for item in service['catalog'] if item['desktop_id'] == SETTINGS+'.desktop']
        assert not row['launch_blocked']
        assert {item['desktop_action']: item['launch_blocked'] for item in row['actions']} == {
            'OpenSearch': True, 'OpenDisplays': False}
        click_popup('file_settings', enabled=False)
        assert shell()['catalog_popup_visible'] and not shell()['launch_actions']['presses']
    finally:
        temporary.write_text(original)
        temporary.replace(entry)
    wait(lambda: ui()['file_settings']['enabled'], 'restoring the shortcut re-enables the button')
    assert not any(row['desktop_id'] == SETTINGS+'.desktop' for row in shell()['launches'])
    close_search()
    record('An unavailable search action cannot launch, while Settings and Displays remain available')
    (docs/'Budget.txt').write_text('In scope')
    launch_search()
    query('? Budget')
    SEARCH['search_view'](desk, LOCATIONS, ['Budget.txt'])
    row, = shell()['filtered_catalog']
    assert row['detail'] == 'Documents'
    shot('03-document.png')
    key('Tab')
    wait(lambda: ui()['result_focused'], 'Tab first reaches the one file result')
    key('Tab')
    wait(lambda: ui()['file_settings_focused'], 'Tab then reaches File Search Settings')
    key('Enter')
    wait(lambda: on_page('search'), 'keyboard launch opens the Search page')
    assert settings()['search']['locations'] == LOCATIONS and not policy.exists()
    shot('04-settings.png')
    record('The only result is Documents/Budget.txt. Tab and Enter open Search settings without editing them')
    for index, location in enumerate(LOCATIONS):
        SEARCH['change'](desk, policy, location, LOCATIONS[index + 1:])
    close_settings()
    launch_search()
    query('? Budget')
    SEARCH['search_view'](desk, [], [], worker=False)
    empty = '尚未选择搜索文件夹' if evidence['chinese'] else 'No search folders selected'
    wait(lambda: ui()['file_scope'] == empty, 'explicitly disabled scope')
    shot('05-disabled.png')
    click_popup('file_settings')
    wait(lambda: on_page('search') and settings()['search']['locations'] == [], 'mouse opens the Search page')
    SEARCH['change'](desk, policy, 'documents', ['documents'])
    close_settings()
    launch_search()
    query('? Budget')
    SEARCH['search_view'](desk, ['documents'], ['Budget.txt'])
    assert ui()['file_scope'] == ('范围：文稿' if evidence['chinese'] else 'Folders: Documents')
    record('No selected folders means no worker. A pointer launch restores only the explicitly chosen folder')
    before = generation()
    query('? 24*7')
    SEARCH['search_view'](desk, ['documents'], [])
    assert not ui().get('calculation_copy')
    for text in ('> 24*7', '2**3', '1/0'):
        query(text)
        assert not ui().get('calculation_copy')
    query('24*7')
    wait(lambda: ui().get('calculation_copy') and not shell()['file_search']['worker_pid'], 'plain expression only')
    assert generation() == before
    shot('06-math.png')
    click_popup('calculation_copy')
    copied(before)
    shot('07-copied.png')
    close_search()
    note = desk.open_app('Notes', NOTES['APP'], desktop_id=NOTES['DESKTOP'])

    def editor():
        return (foreground(desk, lambda w: w['id'] == note['id'] and w['pid'] == note['pid'])
                and NOTES['diagnostic'](desk.run, note)[1].get('focused'))

    wait(editor, 'Notes owns focus')
    key('Meta+v')
    NOTES['note_state'](desk.run, note, '168', dirty=True)
    key('Meta+s')
    wait(lambda: foreground(desk, lambda w: w['pid'] == note['pid'] and w['id'] != note['id']), 'Save Note is focused')
    key('Meta+a')
    page.keyboard.type('Shortcut.txt', delay=20)
    key('Enter')
    document = home/'Shortcut.txt'

    def saved(text):
        wait(lambda: editor() and document.is_file() and document.read_bytes() == text.encode(), 'exact saved text')
        NOTES['note_state'](desk.run, note, text, name=document.name)
        evidence['saved'].append(text)

    saved('168')
    record('Only explicit Copy Result writes the clipboard. Pasting the answer into Notes saves the exact bytes 168')
    launch_search()
    query('24*7')
    wait(lambda: ui().get('calculation_copy'), 'calculator returns')
    key('Meta+a')
    before = generation()
    key('Meta+c')
    wait(lambda: generation() > before, 'selected expression copied as text')
    assert not ui()['calculation_feedback']
    close_search()
    wait(editor, 'Notes regains focus')
    key('Meta+a')
    key('Meta+v')
    NOTES['note_state'](desk.run, note, '24*7', dirty=True)
    key('Meta+s')
    saved('24*7')
    record('Command-C preserves text selection semantics when the expression is selected')
    launch_search()
    query('24*7')
    wait(lambda: ui().get('calculation_copy'), 'unselected expression')
    before = generation()
    key('Meta+c')
    copied(before)
    close_search()
    wait(editor, 'Notes regains focus for the result')
    key('Control+End')
    page.keyboard.type(' = ')
    key('Meta+v')
    NOTES['note_state'](desk.run, note, '24*7 = 168', dirty=True)
    key('Meta+s')
    saved('24*7 = 168')
    record('With no selection Command-C copies only the numeric answer')
    key('Meta+m')
    wait(lambda: not editor(), 'the Notes editor minimizes')
    desk.open_launcher()
    query('Notes')
    wait(lambda: ui().get('result_desktop_id') == NOTES['DESKTOP']
         and shell()['filtered_catalog'][0].get('state') == 'running', 'Dock search identifies the running Notes')
    shot('08-running.png')
    key('Enter')
    wait(lambda: editor() and not shell()['catalog_popup_visible'], 'same Notes window and PID are restored')
    NOTES['note_state'](desk.run, note, '24*7 = 168', name=document.name)
    assert document.read_bytes() == b'24*7 = 168'
    assert len([row for row in shell()['launches'] if row['desktop_id'] == NOTES['DESKTOP']]) == 1
    shot('09-returned.png')
    record('Dock search restores the same running Notes window, PID and saved file without launching a duplicate')
    key('Meta+w')
    wait(lambda: not desk.window(NOTES['APP']), 'the note closes cleanly')
    desk.open_app('System Settings', SETTINGS)
    wait(lambda: on_page('displays'), 'ordinary launch preserves the default Settings page')
    close_settings()
    log = (desk.run/'shell.log').read_text()
    assert not any(word in log for word in ('Traceback', 'SettingsLaunchButton.qml', 'SearchCalculation.qml', 'Shell.qml:'))
    record('Opening System Settings normally still shows Displays and the Shell has no QML errors')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, help='new evidence directory')
    parser.add_argument('--chinese', action='store_true')
    args = parser.parse_args()
    out = (args.output or verification_root(ROOT)/f'launcher-tools-{time.time_ns()}').resolve()
    out.mkdir(mode=0o700, parents=True)

    def digests():
        files = ['scripts/verify-launcher-search-tools.py', 'scripts/run-session.py', 'scripts/settings_sections.py',
                 'shell/Shell.qml', 'shell/main.py', 'shell/launch_owners.py', 'shell/SettingsLaunchButton.qml',
                 'shell/file_search.py', 'shell/panel_translations.py', 'shell/search_calculation.py',
                 'shell/SearchCalculation.qml', 'ui/Luma/TextCommands.qml', 'settings/main.py', 'settings/Search.qml']
        return {name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in files}

    result = dict(passed=False, checks=[], saved=[], screenshots={}, sources=digests(), chinese=args.chinese)
    try:
        with tempfile.TemporaryDirectory(dir=out) as base:
            env = dict(XDG_DATA_DIRS=str(Path(base)/'empty'), LC_ALL='zh_CN.UTF-8' if args.chinese else 'C.UTF-8',
                       LUMA_VERIFY_NOTE_DIGEST='1')
            with desktop(Path(base), extra_env=env) as (desk, page):
                result['core'] = desk.session['compositor_build']['sha256']
                result['chromium'] = page.context.browser.version
                exercise(desk, page, Path(base)/'home', out, result)
        assert result['sources'] == digests(), 'Launcher sources changed during verification'
        result['passed'] = True
    finally:
        (out/'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(out, flush=True)


if __name__ == '__main__':
    main()
