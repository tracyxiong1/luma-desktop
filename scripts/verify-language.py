#!/usr/bin/env python3
"""Change display language using Settings with Files and Notes still open."""
from pathlib import Path
import runpy
import tempfile

from capture import capture
from control_client import ControlClient
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
SETTINGS, FILES, NOTES = 'org.luma.Settings', 'org.luma.Files', 'org.luma.Probe'


def exercise(desk, saved):
    def ui():
        return SESSION['read'](desk.run/'display-settings.json').get('ui', {})

    files = desk.open_app('Files', FILES)
    notes = desk.open_app('Notes', NOTES, desktop_id='org.luma.Notes.desktop')
    settings = desk.open_app('Settings', SETTINGS)

    def check(language, chinese):
        choice = {'system': '跟随系统' if chinese else 'System default', 'zh-CN': '简体中文', 'en': 'English'}

        def translated():
            opened = [desk.window(name) for name in (FILES, NOTES, SETTINGS)]
            if not all(opened):
                return False
            assert [w['id'] for w in opened] == [files['id'], notes['id'], settings['id']]
            settings_ui = ui()
            dock = SESSION['read'](desk.run/'shell-state.json').get('dock_applications', [])
            return (settings_ui.get('language') == language
                    and settings_ui.get('language_displayed') == choice[language]
                    and any(item['desktop_id'] == SETTINGS+'.desktop' and item['name'] == opened[2]['title']
                            for item in dock)
                    and opened[0]['title'].endswith(' — 文件管理器' if chinese else ' — Files')
                    and opened[1]['title'] == ('备忘录' if chinese else 'Luma Notes')
                    and opened[2]['title'] == ('系统设置' if chinese else 'System Settings'))
        wait(translated, f'{language} applied to all three open windows')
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
        with SESSION['launch'](run, home, base/'profile', demo=False,
                               extra_env={'LC_ALL': locale}) as (_, session):
            with ControlClient(session['runtime']) as control:
                exercise(SESSION['Desktop'](run, session, control), saved)


if __name__ == '__main__':
    main()
