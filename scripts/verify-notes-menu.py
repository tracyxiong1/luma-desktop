#!/usr/bin/env python3
"""Exercise Notes' native exported actions across two logins."""
import argparse
from collections import Counter
import json
import os
import signal
from pathlib import Path
import runpy
import tempfile
import time

from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
NOTES = runpy.run_path(str(ROOT/'scripts/verify-notes-recovery.py'))
SESSION = NOTES['helpers']


def exercise(desk, first, *, contrast_save=None, chinese=False, reduced=False):
    note = desk.open_app('Luma Notes', NOTES['APP'], desktop_id=NOTES['DESKTOP'])

    def menu():
        return SESSION.read(desk.run/'shell-state.json')['top_panel']['application_menu']

    def chrome():
        return NOTES['diagnostic'](desk.run, note)[1].get('chrome', {})

    pitch = 32 if contrast_save is not None else 28
    padding = 6
    titles = ['文件', '编辑', '显示'] if chinese else ['File', 'Edit', 'View']

    def ready():
        current = menu()
        if current.get('window') == str(note['id']) and [h['label'] for h in current['headers']] == titles:
            return current

    exported = wait(ready, 'Notes exports File, Edit and View for the active surface')
    assert desk.window(NOTES['APP'])['dbus_menu']['menu']
    assert not exported['entries'][1]['children'][0]['enabled']
    assert not any(row["enabled"] for row in exported["entries"][1]["children"][-2:])
    shortcuts = [[row.get('shortcut') for row in group['children']] for group in exported['entries']]
    assert shortcuts == [
        ['Ctrl+N', 'Ctrl+Shift+N', 'Ctrl+O', 'Ctrl+S', 'Ctrl+Shift+S', 'Ctrl+P', 'Ctrl+W'],
        ['Ctrl+Z', 'Ctrl+Shift+Z', 'Ctrl+X', 'Ctrl+C', 'Ctrl+V', 'Ctrl+A', 'Ctrl+F', 'Ctrl+H', 'F3', 'Shift+F3'],
        ['Ctrl+=', 'Ctrl+-', 'Ctrl+0'],
    ], shortcuts
    divided = [row['label'] for row in exported['entries'][0]['children'] if row.get('divider_before')]
    assert divided == (['存储', '打印…', '关闭窗口'] if chinese else ['Save', 'Print…', 'Close Window']), divided
    bar = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'menu_bar')

    def check_close(name, marked, *, hovered=False):
        session = desk.session
        cross = hovered or (contrast_save is not None and not marked)
        def painted():
            window = desk.window(NOTES['APP'])
            button = chrome()['chrome']['close']
            x = round(window['x'] + button['x'] + button['width']/2)
            y = round(window['y'] + button['y'] + button['height']/2)
            frame = capture(session['display'], session['xauthority'], None, session['host_window'])
            center = frame.getpixel((x, y))
            rim = frame.getpixel((x+4, y))
            if contrast_save is not None:
                assert not button['symbol']['running']
            if not cross and (button['symbol']['progress'] > 0.01
                              or frame.getpixel((x-3, y-3))[0] < 200):
                return None
            if cross and (button['symbol']['progress'] < 0.99
                            or frame.getpixel((x-3, y-3))[0] > 175):
                return None
            dark_center = marked or cross
            if rim[0] > 200 and rim[1] < 145 and (center[0] < 110 if dark_center else center[0] > 200):
                frame.save(desk.run/(name+'.png'))
                return x, y
        return wait(painted, name)

    def open_menu(title, opening=None):
        header = next(h for h in menu()['headers'] if h['label'] == title)
        if opening:
            desk.send('mousemove', *desk.hit_point(bar, header))
        else:
            desk.click(bar, header)
        wait(lambda: (m := menu())['opened'] and m['title'] == title and m['focused']
             and m['depth'] == 1 and not m['preparing'] and m['selection'] >= 0, 'native '+title+' submenu')
        session = desk.session
        # GtkApplicationMenu caps long menus at 330 px. Ten high-contrast
        # rows reach this cap, but all ten labels and glyphs must still fit.
        expected_height = min(330, 2 * padding + pitch * len(shortcuts[titles.index(title)]))
        if contrast_save is not None:
            colors = SESSION.read(ROOT/'ui/tokens.json')['highContrastColors']['dark']
            accent, ring = (bytes.fromhex(colors[key][1:]) for key in ('accent', 'focusContrast'))

        def painted():
            box = desk.control.request('metrics').get('shell_popup_geometry')
            if not box or box['height'] != expected_height:
                return None
            frame = capture(session['display'], session['xauthority'], None, session['host_window'])
            # Require the enabled selection, not the cached layout shown during preparation.
            selected = menu()['selection']
            x, y = box['x'] + 130, box['y'] + padding + pitch//2 + selected*pitch
            if selected < 0:
                return None
            red, _, blue = frame.getpixel((x, y))[:3]
            if contrast_save is not None:
                def matches(dy, color):
                    pixel = frame.getpixel((x, y+dy))[:3]
                    return all(abs(a-b) <= 8 for a, b in zip(pixel, color))
                # Two inset strokes with a one-pixel accent rim on either side.
                if not all(matches(dy, ring) for dy in (-13, -12, 11, 12)):
                    return None
                if not all(matches(dy, accent) for dy in (-14, -11, 10, 13)):
                    return None
            if contrast_save is not None or blue - red > 80:
                # Dark mode uses dark lettering over a light blue selection.
                def foreground(rgb):
                    return max(rgb) <= 100 if red > 90 else min(rgb) >= 195
                def ink(left, right):
                    patch = frame.crop((box['x']+left, y-9, box['x']+right, y+9)).convert('RGB')
                    return sum(n for n, rgb in patch.getcolors(patch.width * patch.height) if foreground(rgb))
                if ink(10, 28) < 7 or ink(28, 31) or ink(32, 70) < 12:
                    return None
                if title == titles[1]:
                    for index in (7, 8, 9):
                        cy = box["y"] + padding + pitch//2 + index*pitch
                        patch = frame.crop((box["x"]+12, cy-6, box["x"]+26, cy+6)).convert("L")
                        low, high = patch.getextrema()
                        if high - low < 45:
                            return None
                if chinese:
                    current = next(h for h in menu()['headers'] if h['label'] == title)
                    if abs(current['x'] - box['x']) > 1 or menu()['label'] != '备忘录':
                        return None
                    if title == titles[2]:
                        # Before zooming, Zoom Out is available and Actual Size is disabled.
                        right = box['x'] + box['width']
                        contrast = {}
                        for index, minimum in ((1, 4.5), (2, 3)):
                            cy = box['y'] + padding + pitch//2 + index*pitch
                            patch = frame.crop((right-38, cy-8, right-8, cy+8)).convert('RGB')
                            counts = Counter(patch.get_flattened_data())
                            background = counts.most_common(1)[0][0]
                            # Require three ink pixels, excluding isolated outliers.
                            value = sorted(ratio(pixel, background) for pixel in counts.elements())[-3]
                            contrast[labels[2][index]] = value
                            assert value >= minimum, contrast
                        write_private_json(desk.run/'zoom-contrast.json', contrast)
                frame.save(desk.run/(title+'.png'))
                return True
        wait(painted, 'painted '+title+' menu')

    if chinese:
        ratio = runpy.run_path(str(ROOT/'scripts/verify-dock-menu-palette.py'))['ratio']
        labels = [[row['label'] for row in group['children']] for group in exported['entries']]
        assert labels == [['新建', '新建窗口', '打开…', '存储', '存储为…', '打印…', '关闭窗口'],
                          ['撤销', '重做', '剪切', '拷贝', '粘贴', '全选', '查找…', '查找与替换', '查找下一个', '查找上一个'],
                          ['放大', '缩小', '实际大小']], labels
        open_menu(titles[0])
        opening = menu()['opening']
        assert opening
        desk.send('keydown', 'Return')
        open_menu(titles[1], opening)
        desk.send('keyup', 'Return')
        assert menu()['opening'] == opening and menu()['title'] == titles[1]
        for title in (titles[0], titles[2]):
            open_menu(title, opening)
            assert menu()['opening'] == opening
        for key, title in [('Right', titles[0]), ('Right', titles[1]), ('Left', titles[0]), ('Left', titles[2])]:
            desk.send('key', key)
            wait(lambda: (m := menu())['opening'] == opening and m['title'] == title
                 and m['focused'] and not m['preparing'] and m['selection'] >= 0, 'arrow to '+title)
        desk.send('key', 'Return')
        wait(lambda: not menu()['opened'] and desk.window(NOTES['APP'])['active'], 'editor focus')
        wait(lambda: chrome().get('editorPixels') == 20, 'Chinese zoom command')
        def panel():
            return SESSION.read(desk.run/'shell-state.json')['top_panel']

        desk.send('key', 'Super_L+F2')
        wait(lambda: panel()['desktop_focused'], 'keyboard enters the menu bar')
        desk.send('key', 'Left')
        wait(lambda: panel()['selected_menu'] == 'exported-2', 'View header selected')
        desk.send('key', 'Down')
        def ready_page(index):
            current = menu()
            return (current['focused'] and current['title'] == titles[index] and current['depth'] == 1
                    and not current['preparing'] and current['selection'] >= 0)

        wait(lambda: ready_page(2), 'keyboard opens View')
        opening = menu()['opening']
        ready_box = desk.control.request('metrics')['shell_popup_geometry']
        # Delay only the private Notes exporter, below its 3 s AboutToShow timeout.
        os.kill(note['pid'], signal.SIGSTOP)
        try:
            for key, index in [('Left', 1), ('Left', 0), ('Right', 1), ('Right', 2)]:
                desk.send('key', key)
                wait(lambda: (m := menu())['opening'] == opening and m['preparing']
                     and m['title'] == titles[index], 'preview '+titles[index], timeout=.6)
            def notice():
                box = desk.control.request('metrics').get('shell_popup_geometry')
                if not menu()['loading'] or not box or box['height'] != ready_box['height'] + 24:
                    return False
                assert (box['x'], box['y'], box['width']) == (ready_box['x'], ready_box['y'], ready_box['width'])
                session = desk.session
                frame = capture(session['display'], session['xauthority'], None, session['host_window'])
                x, y = box['x'], box['y']
                def dark(left, top, width, height):
                    area = frame.crop((x+left, y+top, x+left+width, y+top+height))
                    return sum(area.convert('L').histogram()[:160])
                # The first three icons stay at their usual centers. The activity
                # indicator and translated notice occupy a separate fourth band.
                if any(dark(11, padding + pitch//2 - 9 + pitch*i, 18, 18) < 12 for i in range(3)):
                    return False
                footer = ready_box['height']
                if dark(14, footer, 16, 16) < 14 or dark(36, footer, 84, 16) < 30:
                    return False
                frame.save(desk.run/'loading.png')
                region = (x+14, y+footer, x+30, y+footer+16)
                time.sleep(.16)
                later = capture(session['display'], session['xauthority'], None, session['host_window'])
                unchanged = frame.crop(region).tobytes() == later.crop(region).tobytes()
                assert unchanged == reduced, (unchanged, reduced)
                return True
            wait(notice, 'loading footer under the final preview', timeout=1)
            # RFB writes are asynchronous. Resume only after the preview itself
            # has consumed the activation keys on this opening.
            keys = ('Return', 'KP_Enter', 'space')
            before = menu()['preview_releases']
            desk.send('key', *keys)
            wait(lambda: (m := menu())['opening'] == opening and m['preparing']
                 and m['preview_releases'] == before + len(keys), 'preview consumes all activation keys', timeout=1)
        finally:
            os.kill(note['pid'], signal.SIGCONT)
        wait(lambda: ready_page(2) and menu()['opening'] == opening, 'only the final menu becomes interactive')
        assert chrome()['editorPixels'] == 20, 'preview activation keys must not zoom the note'
        assert menu()['preview_releases'] == before + len(keys)
        desk.send('key', 'Left')
        wait(lambda: ready_page(1), 'keyboard moves to Edit')
        desk.send('key', 'Escape')
        wait(lambda: panel()['native_focused'] and not menu()['opened'], 'Escape returns to the menu bar')
        def check_return(index):
            assert panel()['selected_menu'] == f'exported-{index}', panel()['selected_menu']
            session = desk.session
            def selected_header():
                frame = capture(session['display'], session['xauthority'], None, session['host_window'])
                # Sample the left padding of all three headers on the default dark sky.
                levels = [frame.getpixel((round(h['x'] + 5), 14))[0] for h in menu()['headers']]
                if len(levels) == 3 and levels[index] > 55 and max(levels[:index] + levels[index+1:]) < 30:
                    frame.save(desk.run/f'return-{index}.png')
                    return True
            wait(selected_header, 'only the last header remains highlighted')
            desk.send('key', 'Down')
            wait(lambda: ready_page(index), 'Down reopens '+titles[index])

        check_return(1)
        open_menu(titles[0], menu()['opening'])
        desk.send('key', 'Escape')
        wait(lambda: panel()['native_focused'] and not menu()['opened'], 'dismiss after pointer switch')
        check_return(0)
        desk.send('key', 'Escape')
        wait(lambda: panel()['native_focused'] and not menu()['opened'], 'dismiss File')
        desk.send('key', 'Escape')
        wait(lambda: desk.window(NOTES['APP'])['active'], 'return to Notes')
        return keys

    if first:
        check_close('clean', False)
        desk.send('type', '--clearmodifiers', '--', 'D')
        NOTES['note_state'](desk.run, note, 'D', dirty=True)
        wait(lambda: ready() and menu()['entries'][1]['children'][0]['enabled'], 'Undo becomes available')
        x, y = check_close('unsaved', True)
        desk.send('mousemove', x, y)
        check_close('hover-cross', True, hovered=True)
        desk.send('mousemove', x+100, y+60)
        check_close('after-hover', True)
        def panel():
            return SESSION.read(desk.run/'shell-state.json')['top_panel']
        desk.click(bar, panel()['control_button'])
        wait(lambda: panel()['control_center']['native_focused'] and chrome()['chrome']['menuBarOwner'],
             'Control Center preserves the menu owner decoration')
        check_close('menu-owner', True)
        desk.send('key', 'Escape')
        wait(lambda: desk.window(NOTES['APP'])['active'], 'Notes regains focus after Control Center')
        desk.open_app('System Settings', 'org.luma.Settings')
        settings = wait(lambda: (w := desk.window('org.luma.Settings')) and w['active']
                        and not w['layout_pending'] and w, 'Settings ready for window actions')
        # Keep the Notes controls exposed during the inactive colour check.
        activate_window_menu(desk.control, desk.run, settings['id'], desk.send, operation='tile_right')
        wait(lambda: (w := desk.window('org.luma.Settings')) and w['tile'] == 'right'
             and not w['layout_pending'] and w['x'] > x+50, 'Settings exposes the Notes traffic lights')
        # The Dock action leaves keyboard focus on the application tile.
        desk.click(desk.window('org.luma.Settings'), dict(x=280, y=12, width=40, height=16))
        def inactive_mark():
            if not desk.window('org.luma.Settings')['active'] or desk.window(NOTES['APP'])['active']:
                return False
            session = desk.session
            frame = capture(session['display'], session['xauthority'], None, session['host_window'])
            center = frame.getpixel((x, y))[:3]
            disc = frame.getpixel((x+4, y))[:3]
            if max(disc) - min(disc) > 40 or max(center) - min(center) > 12:
                return False
            if (min(center) - max(disc) if max(disc) < 120 else min(disc) - max(center)) < 110:
                return False
            frame.save(desk.run/'inactive-unsaved.png')
            return True
        try:
            wait(inactive_mark, 'unsaved dot contrasts with the inactive gray disc')
        except AssertionError:
            session = desk.session
            frame = capture(session['display'], session['xauthority'], None, session['host_window'])
            frame.save(desk.run/'inactive-failure.png')
            print('Close center and disc', (x, y), frame.getpixel((x, y)), frame.getpixel((x+4, y)), flush=True)
            raise
        desk.send('mousemove', x, y)
        check_close('inactive-hover-cross', True, hovered=True)
        desk.send('mousemove', x+21, y)
        wait(lambda: chrome()['chrome']['minimize']['hovered'], 'pointer reaches Minimize')
        check_close('inactive-group-cross', True, hovered=True)
        assert desk.window('org.luma.Settings')['active']
        desk.send('mousemove', x+50, y+60)
        wait(inactive_mark, 'leaving the group restores the neutral unsaved dot')
        desk.click(desk.window('org.luma.Settings'), dict(x=11, y=8, width=21, height=28))
        wait(lambda: desk.window(NOTES['APP'])['active'] and ready(), 'Notes regains focus after Settings')
        check_close('reactivated', True)
        if contrast_save is not None:
            open_menu('File')
            opening = menu()['opening']
            open_menu('Edit', opening)
            open_menu('View', opening)
            desk.send('key', 'Escape')
            wait(lambda: not menu()['opened'], 'dismiss the high contrast menu')
            desk.send('mousemove', x+100, y+60, 'click', 1)
            wait(lambda: desk.window(NOTES['APP'])['active'], 'return to the unsaved note')
            desk.send('key', 'ctrl+s')
            NOTES['save_dialog'](desk, contrast_save)
            NOTES['note_state'](desk.run, note, 'D', name=contrast_save.name, dirty=False)
            assert contrast_save.read_bytes() == b'D'
            desk.send('mousemove', x+100, y+60)
            check_close('saved', False)
            return
        assert not menu()['entries'][2]['children'][2]['enabled']
        desk.send('key', 'ctrl+a')
        wait(lambda: chrome()['editorView']['anchor'] != chrome()['editorView']['cursor'], 'select note text')
        selection = chrome()['editorView']
        open_menu('View')
        desk.send('key', 'Return')
        wait(lambda: chrome().get('editorPixels') == 20, 'View enlarges the current note')
        assert chrome()['editorView'] == selection
        desk.send('key', 'ctrl+equal')
        wait(lambda: chrome().get('editorPixels') == 22, 'keyboard zoom in')
        desk.send('key', 'ctrl+minus')
        wait(lambda: chrome().get('editorPixels') == 20, 'keyboard zoom out')
        desk.send('key', 'ctrl+0')
        wait(lambda: chrome().get('editorPixels') == 18, 'restore original type size')
        NOTES['note_state'](desk.run, note, 'D', dirty=True)
        assert chrome()['editorView'] == selection
        desk.send('key', 'Right')
        open_menu('File')
        desk.send('key', 'Return')
        wait(lambda: chrome().get('cancelDiscard'), 'New prompts before discarding edits')
        NOTES['click_button'](desk, note, 'cancelDiscard')
        wait(lambda: not chrome().get('cancelDiscard'), 'cancel restores the editor')
        NOTES['note_state'](desk.run, note, 'D', dirty=True)
        open_menu('Edit')
        desk.send('key', 'Return')
        wait(lambda: ready() and menu()['entries'][1]['children'][1]['enabled'], 'Undo enables Redo')
        NOTES['note_state'](desk.run, note, '')
        def editor_ready():
            return desk.window(NOTES['APP'])['active'] and NOTES['diagnostic'](desk.run, note)[1].get('focused')
        wait(editor_ready, 'Undo restores the editor focus')
        check_close('after-undo', False)
        desk.send('key', 'ctrl+shift+z')
        NOTES['note_state'](desk.run, note, 'D', dirty=True)
        desk.send('key', 'ctrl+w')
        wait(lambda: chrome().get('cancelDiscard'), 'Close shortcut respects unsaved edits')
        NOTES['click_button'](desk, note, 'cancelDiscard')
        wait(lambda: not chrome().get('cancelDiscard'), 'cancel returns to original window')
        wait(editor_ready, 'Cancel restores the editor focus')
        desk.send('key', 'ctrl+z')
        NOTES['note_state'](desk.run, note, '')
    else:
        desk.send('type', '--clearmodifiers', '--', 'aba')
        NOTES['note_state'](desk.run, note, 'aba', dirty=True)
        open_menu('Edit')
        desk.send('key', 'End', 'Up', 'Return')
        wait(lambda: not menu()['opened'] and desk.window(NOTES['APP'])['active']
             and chrome().get('find', {}).get('focused'), 'Find focuses the search field in the active window')
        desk.send('type', '--clearmodifiers', '--', 'a')
        wait(lambda: ready() and all(row['enabled'] for row in menu()['entries'][1]['children'][-2:]),
             'a nonempty query enables both directions')
        for keys, start in [(('End', 'Up'), 0), (('End', 'Up'), 2), (('End',), 0)]:
            open_menu('Edit')
            desk.send('key', *keys, 'Return')
            def selected_match():
                state = chrome()
                view = state['editorView']
                return (not menu()['opened'] and state.get('find', {}).get('focused')
                        and sorted((view['anchor'], view['cursor'])) == [start, start+1])
            wait(selected_match, f'Edit selects match at {start} and restores Find focus')
        desk.send('key', 'Escape')
        wait(lambda: not chrome().get('find'), 'Escape restores the editor')
        open_menu('Edit')
        desk.send('key', 'End', 'Return')
        wait(lambda: chrome().get('find', {}).get('replacing'), 'Find and Replace expands the search bar')
        desk.send('key', 'Escape')
        wait(lambda: not chrome().get('find'), 'Escape closes both search fields')
        desk.send('key', 'ctrl+f')
        wait(lambda: chrome().get('find', {}).get('focused'), 'Find shortcut still works')
        # Leave no synthetic draft for the following registrar-free login.
        desk.send('key', 'Escape')
        wait(lambda: not chrome().get('find'), 'return from Find before clearing the test note')
        desk.send('key', 'ctrl+a', 'BackSpace')
        NOTES['note_state'](desk.run, note, '')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--chinese', action='store_true')
    parser.add_argument('--reduce-motion', action='store_true')
    args = parser.parse_args()
    if args.reduce_motion and not args.chinese:
        parser.error('--reduce-motion requires the --chinese preview test')
    base = Path(tempfile.mkdtemp(prefix='notes-menu-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home = base/'home'
    home.mkdir(mode=0o700)
    if args.chinese:
        run = base/'chinese'
        with SESSION.launch(run, home, base/'profile', remote=True, demo=False,
                            extra_env={'LC_ALL': 'zh_CN.UTF-8', 'LUMA_VERIFY_NOTE_DIGEST': '1'},
                            extra_args=('--profile', 'release')) as (_, session), ControlClient(session['runtime']) as control:
            client = RemoteInput(session, run, control)
            try:
                if args.reduce_motion:
                    prefs = base/'profile/config/luma/appearance.json'
                    write_private_json(prefs, dict(SESSION.read(prefs), reduce_motion=True))
                consumed = exercise(SESSION.Desktop(run, session, control, client), False, chinese=True, reduced=args.reduce_motion)
            finally:
                client.close(control)
        (base/'result.json').write_text(json.dumps(dict(passed=True, sessions=['chinese'], preview_keys=consumed, reduce_motion=args.reduce_motion))+'\n')
        return
    for name in ('fresh', 'relogin'):
        run = base/name
        remote = name == 'relogin'
        with SESSION.launch(run, home, base/'profile', remote=remote, demo=False, extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1'},
                            extra_args=('--profile', 'release')) as (_, session), ControlClient(session['runtime']) as control:
            client = RemoteInput(session, run, control) if remote else None
            try:
                exercise(SESSION.Desktop(run, session, control, client), not remote)
            finally:
                if client:
                    client.close(control)
        print(name, 'passed', flush=True)
    SessionProfile(base/'legacy-profile').close()
    for name, profile, flags in [('local', 'profile', ('--without-qt-appmenu',)),
                                 ('legacy', 'legacy-profile', ())]:
        run = base/name
        with SESSION.launch(run, home, base/profile, demo=False,
                            extra_args=('--profile', 'release', *flags)) as (_, session), ControlClient(session['runtime']) as control:
            desk = SESSION.Desktop(run, session, control, None)
            note = desk.open_app('Luma Notes', NOTES['APP'], desktop_id=NOTES['DESKTOP'])
            desk.send('key', 'ctrl+f')
            wait(lambda: NOTES['diagnostic'](run, note)[1].get('chrome', {}).get('find', {}).get('focused'),
                 'Find shortcut works without the registrar')
            assert not desk.window(NOTES['APP']).get('dbus_menu')
            assert not (run/'appmenu-registrar.log').exists()
        print(name, 'passed', flush=True)
    assert json.loads((base/'profile/config/luma/qt-appmenu.json').read_text())['enabled'] is True
    for name in ('dark', 'contrast'):
        profile = base/(name+'-profile')
        SessionProfile(profile).close()
        config = profile/'config/luma'
        config.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_private_json(config/'qt-appmenu.json', dict(version=1, enabled=True))
        write_private_json(config/'appearance.json', dict(version=1, scheme='dark', high_contrast=name == 'contrast'))
        run = base/name
        with SESSION.launch(run, home, profile, demo=False, extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1'},
                            extra_args=('--profile', 'release')) as (_, session), ControlClient(session['runtime']) as control:
            exercise(SESSION.Desktop(run, session, control), True, contrast_save=home/'Saved.txt' if name == 'contrast' else None)
        print(name, 'passed', flush=True)
    (base/'result.json').write_text(json.dumps(dict(passed=True, sessions=['fresh', 'relogin', 'local', 'legacy', 'dark', 'contrast']))+'\n')


if __name__ == '__main__':
    main()
