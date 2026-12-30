#!/usr/bin/env python3
"""Change display language using Settings with Files and Notes still open."""
from pathlib import Path
import runpy
import tempfile

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_dock import activate_window_menu

ROOT = Path(__file__).resolve().parents[1]
NOTE_UI = runpy.run_path(str(ROOT/'scripts/verify-notes-recovery.py'))
SESSION = NOTE_UI['helpers']
SETTINGS, FILES, NOTES = 'org.luma.Settings', 'org.luma.Files', 'org.luma.Probe'


def exercise(desk, saved):
    def ui():
        return SESSION.read(desk.run/'display-settings.json').get('ui', {})

    files = desk.open_app('Files', FILES)
    notes = desk.open_app('Notes', NOTES, desktop_id='org.luma.Notes.desktop')
    activate_window_menu(desk.control, desk.run, notes['id'], desk.send)
    wait(lambda: NOTE_UI['diagnostic'](desk.run, notes)[1].get('focused'), 'Notes editor gains focus')
    if saved:
        assert NOTE_UI['note_state'](desk.run, notes, '')['pending']
        NOTE_UI['click_button'](desk, notes, 'recoverNote')
    else:
        desk.send('type', '--clearmodifiers', '--', 'draft')
    NOTE_UI['note_state'](desk.run, notes, 'draft', dirty=True, reopened=saved)
    desk.send('key', 'ctrl+s')
    dialog = wait(lambda: next((w for w in desk.state()['windows']
                               if w['app_id'] == NOTES and w['id'] != notes['id'] and w['active']
                               and w['title'] == '存储备忘录'), None), 'open the Save Note dialog in Chinese')
    settings = desk.open_app('Settings', SETTINGS)

    def check(language, chinese):
        choice = {'system': '跟随系统' if chinese else 'System default', 'zh-CN': '简体中文', 'en': 'English'}

        def translated():
            windows = {w['id']: w for w in desk.state()['windows'] if w['visible'] and w['mapped']}
            opened = [windows.get(w['id']) for w in (files, notes, settings, dialog)]
            if not all(opened):
                return False
            settings_ui = ui()
            dock = SESSION.read(desk.run/'shell-state.json').get('dock_applications', [])
            return (settings_ui.get('language') == language
                    and settings_ui.get('language_displayed') == choice[language]
                    and any(item['desktop_id'] == SETTINGS+'.desktop' and item['name'] == opened[2]['title']
                            for item in dock)
                    and opened[0]['title'].endswith(' — 文件管理器' if chinese else ' — Files')
                    and opened[1]['title'] == ('备忘录' if chinese else 'Luma Notes')
                    and opened[2]['title'] == ('系统设置' if chinese else 'System Settings')
                    and opened[3]['title'] == ('存储备忘录' if chinese else 'Save Note'))
        wait(translated, f'{language} applied to the original windows and their dialog')
        NOTE_UI['note_state'](desk.run, notes, 'draft', dirty=True)
        print('Verified', language, ui()['language_displayed'], flush=True)

    check('zh-CN' if saved else 'system', True)
    desk.send('key', 'ctrl+f')
    wait(lambda: ui()['finder']['field']['focused'], 'focus settings search')
    desk.send('type', '--clearmodifiers', '--', 'display language')
    wait(lambda: ui()['finder']['names'] == ['界面语言'], 'find the translated setting by its English name')
    desk.send('key', 'Return')
    wait(lambda: ui()['language_choice']['focused'], 'Settings reveals the language picker')
    desk.send('key', 'space')
    wait(lambda: ui()['language_popup'], 'open the language picker')

    def painted():
        # The settings model can be updated a few frames before the highlighted row is on screen.
        x, y = desk.hit_point(settings, ui()['language_choice'])
        frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
        popup = frame.crop((x-52, y+22, x+52, y+112))
        if sum(count for count, (r, _, b) in popup.getcolors(popup.width * popup.height) if r < 80 and b > 155) > 500:
            return frame

    wait(painted, 'render the current language in the open picker').save(desk.run/'language.png')
    desk.send('key', 'Escape')
    wait(lambda: not ui()['language_popup'], 'close the language picker without making a change')
    if saved:
        desk.send('key', 'Up')
        check('en', False)
        desk.send('key', 'Up')
        check('system', False)
    else:
        desk.send('key', 'Down')
        check('en', False)
        desk.send('key', 'Down')
        check('zh-CN', True)


def main():
    parent = ROOT/'.local/verification'
    parent.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='language-', dir=parent))
    print(base, flush=True)
    home = base/'home'
    home.mkdir(mode=0o700)
    # Start in Chinese, then reopen the same profile on an English system.
    for saved, locale in [(False, 'zh_CN.UTF-8'), (True, 'C.UTF-8')]:
        run = base/('return' if saved else 'first')
        with SESSION.launch(run, home, base/'profile', demo=False,
                            extra_env={'LC_ALL': locale, 'LUMA_VERIFY_NOTE_DIGEST': '1'}) as (_, session):
            with ControlClient(session['runtime']) as control:
                exercise(SESSION.Desktop(run, session, control), saved)


if __name__ == '__main__':
    main()
