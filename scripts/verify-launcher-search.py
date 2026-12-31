#!/usr/bin/env python3
"""Use the real Launcher to rank localized application names and keywords."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import time

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from validation import path_identity, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
APP_ID = 'org.luma.LauncherProbe'
EXACT = APP_ID + '.desktop'
PREFIX = 'org.luma.SearchPrefix.desktop'
KEYWORD = 'org.luma.SearchKeyword.desktop'
COMMENT = 'org.luma.SearchComment.desktop'
HIDDEN = 'org.luma.SearchHidden.desktop'
CHINESE = 'org.luma.SearchChinese.desktop'
MIXED = 'org.luma.SearchMixed.desktop'
LITERAL = 'org.luma.SearchLiteral.desktop'
HAN_NAME = 'org.luma.SearchHanName.desktop'
TRADITIONAL = 'org.luma.SearchTraditional.desktop'

spec = importlib.util.spec_from_file_location('session_validation', ROOT/'scripts/verify-session-profile.py')
helpers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)


def exercise_ime(desk, record, panel_search=False, installed=False):
    def shell():
        return helpers.read(desk.run/'shell-state.json')

    def ready(query, composing=False):
        state = shell()
        ui = state.get('switcher_ui', {}).get('catalog_actions', {})
        if (state.get('catalog_query') == query and ui.get('search_focused')
                and ui.get('search_composing') == composing
                and (ui.get('clear_search') or {}).get('visible') == (bool(query) and not composing)):
            return ui

    def shot(name):
        capture(desk.session['display'], desk.session['xauthority'], desk.run/(name+'.png'), desk.session['host_window'])

    wait(lambda: shell().get('application_service_ready'), 'application directory ready')
    dock = wait(lambda: next((w for w in desk.state()['windows']
                              if w.get('shell_panel') == 'dock' and w['visible'] and w['buffer']), None),
                'Dock has a visible buffer before keyboard entry')
    if panel_search:
        root = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'menu_bar')
        desk.click(root, wait(lambda: shell().get('top_panel', {}).get('search_button'), 'menu bar search'))
    else:
        root = dock
        desk.send('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L')
        wait(lambda: shell()['switcher_ui'].get('dock_focus') == 'launcher', 'Dock Launcher focus')
        desk.send('key', 'space')
    wait(lambda: ready(''), 'empty search field')
    desk.send('type', '--', 'ab')
    wait(lambda: ready('ab'), 'committed prefix shows Clear')
    wait(lambda: desk.state()['input_method_keyboard_grabbed'], 'Launcher IME grab', 4)
    desk.send('key', 'ctrl+space')
    desk.send('type', '--', 'nihao')
    try:
        wait(lambda: (ready('ab', True) or {}).get('preedit_length', 0) >= 5, 'Pinyin composition hides Clear without changing the prefix', 5)
        panel = desk.control.request('metrics')['shell_popup_geometry']
        field = ready('ab', True)['search']
        # Search field geometry is relative to the Shell root, while the
        # candidate and popup geometry use output coordinates.
        bottom = root['y'] - root['geometry_offset']['y'] + field['y'] + field['height']

        def candidate():
            return next((item for window in desk.state()['windows']
                         if window.get('shell_panel') == root['shell_panel']
                         for item in window['input_popups']), None)

        box = wait(candidate, 'visible candidate list in the search popup')
        assert panel['x'] <= box['x'] < panel['x'] + panel['width'], (box, panel)
        gap = box['y'] - bottom
        assert 2 <= gap <= 8, (gap, box, field, panel)
        record(f'Pinyin candidates clear the search field by {gap:g} logical pixels')
    finally:
        shot('composing')
    desk.send('key', 'space')
    try:
        ui = wait(lambda: ready('ab你好'), 'candidate commits once and Clear returns', 4)
    finally:
        shot('committed')
    clear = ui['clear_search']
    popup = desk.control.request('metrics')['shell_popup_geometry']
    desk.send('mousemove', *(round(popup[k]+clear[k]+clear[size]/2)
                             for k, size in (('x', 'width'), ('y', 'height'))), 'click', 1)
    wait(lambda: ready(''), 'Clear restores the empty focused search')
    record('Pinyin composition protects the committed prefix and Clear removes the mixed query')
    desk.send('type', '--', 'ni')
    wait(lambda: (ready('', True) or {}).get('preedit_length') == 2, 'second composition')
    if not installed:
        before = ready('', True)
        desk.send('key', 'ctrl+1')
        during = wait(lambda: ui if (ui := ready('', True)) and not ui['search_scopes'] else None,
                      'Ctrl+1 does not change category during preedit', 4)
        assert during['result_viewport'] == before['result_viewport'], (before['result_viewport'], during['result_viewport'])
        shot('composing-empty')
    desk.send('key', 'Escape')
    wait(lambda: shell()['catalog_popup_visible'] and ready(''), 'Escape cancels only Pinyin')
    if not installed:
        restored = wait(lambda: ui if (ui := ready('')) and len(ui['search_scopes']) == 4 else None,
                        'categories return after preedit')
        assert restored['result_viewport'] == during['result_viewport'], (restored, during)
    record('Escape cancels composition and leaves the search field focused')
    desk.send('key', 'ctrl+space')
    if not installed:
        desk.send('key', 'ctrl+1')
        wait(lambda: shell()['catalog_query'].strip() == '?', 'Ctrl+1 works after composition ends')
        desk.send('key', 'ctrl+a', 'key', 'BackSpace')
        wait(lambda: ready(''), 'clear the category prefix')
        record('Ctrl+1 leaves Pinyin intact and selects file search after cancellation')
    desk.send('type', '--', 'shezhi')
    wait(lambda: ready('shezhi'), 'English input after Chinese composition')
    desk.send('key', 'Return')
    wait(lambda: not shell()['catalog_popup_visible'] and desk.window('org.luma.Settings'),
         'Return opens Settings after switching input methods')
    record('English search and Return launch Settings after switching out of Pinyin')


def exercise(desk, record, menu_bar=False, installed=False, contrast=False, dark=False):
    run = desk.run

    def shell():
        return helpers.read(run/'shell-state.json')

    def install(identity, name, extra, *, visible=True):
        command = [ROOT/'.local/venv/bin/python', ROOT/'tests/clients/launcher_probe.py']
        if identity == CHINESE:
            command.append('pinyin-target')
        is_probe = identity in (EXACT, CHINESE)
        path = install_fixture_entry(run/'data', identity, name, command if is_probe else ['/bin/true'],
                                     visible=visible, app_ids=[APP_ID] if is_probe else ())
        with path.open('a') as entry:
            entry.write(extra)
        return path

    install(EXACT, 'Default label', 'Name[fr_CA]=Café Lumascope\nGenericName[fr]=Classeur Carter\n'
            'Keywords=unlocalizedonly;\nKeywords[fr]=wenjian;zoom\\;plan;viewer;\n')
    install(PREFIX, 'Café Lumascope Viewer', 'GenericName=Photo library\n')
    install(KEYWORD, 'Aardvark', 'Keywords=cafe lumascope;viewer;\n')
    install(COMMENT, 'Aardwolf', 'Comment=Help with cafe lumascope viewer\n')
    install(HIDDEN, 'Hidden', 'Keywords=cafe lumascope;hiddenalias;\n', visible=False)
    chinese_entry = install(CHINESE, 'Atlas Editor', 'Name[zh_CN]=重庆地图\n')
    install(MIXED, 'Studio 绿洲', '')
    install(LITERAL, 'Chongqingditu', '')
    install(HAN_NAME, '音乐播放器', '')
    install(TRADITIONAL, '文件瀏覽器', '')

    def open_launcher():
        wait(lambda: shell().get('application_service_ready'), 'ready application directory')
        wait(lambda: any(w.get('shell_panel') == 'dock' and w.get('buffer') and w['visible']
                         for w in desk.state()['windows']), 'Dock is mapped before keyboard entry')
        desk.send('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L')
        wait(lambda: shell().get('switcher_ui', {}).get('dock_focus') == 'launcher', 'trusted keyboard entry to Launcher')
        desk.send('key', 'space')
        wait(lambda: shell().get('switcher_ui', {}).get('catalog_popup_native_focused'), 'real Launcher popup focus')

    if menu_bar:
        scheme = 'dark' if dark else 'light'
        colors = json.loads((ROOT/'ui/tokens.json').read_text())['highContrastColors' if contrast else 'colors']
        panel_rgb = tuple(bytes.fromhex(colors[scheme]['panel'][1:]))
        def is_divider(pixel):
            if contrast:
                return pixel[:3] == tuple(bytes.fromhex(colors[scheme]['border'][1:]))
            ink = bytes.fromhex(colors[scheme]['text'][1:])
            # Qt rounds premultiplied channels when compositing 18% text over the panel.
            return all(abs(value - round(bg * .82 + fg * .18)) <= 1
                       for value, bg, fg in zip(pixel, panel_rgb, ink))

        selected_rgb = tuple(bytes.fromhex(colors[scheme if contrast else 'light']['accent'][1:]))
        from appearance_preferences import Preferences
        if contrast or dark:
            write_private_json(run/'config/luma/appearance.json', Preferences(mode=scheme, high_contrast=contrast).document())
            state = run/'appearance'/f"{desk.session['shell_pid']}.json"
            wait(lambda: (s := helpers.read(state)).get('scheme') == scheme and s.get('high_contrast') == contrast,
                 'Shell applies the requested menu appearance')
        row_height = 32 if contrast else 26
        menu_width = 276 if contrast else 240
        menu_size = (menu_width, 12 + 3 * row_height + 9)
        divider_y = 6 + 2 * row_height + 4
        first_y, second_y, third_y = [6 + row_height*i + row_height//2 for i in range(3)]
        third_y += 9
        button = wait(lambda: shell().get('top_panel', {}).get('search_button'), 'menu bar search')
        assert button['visible']
        bar = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'menu_bar')
        def icon_spacing():
            ui = shell()['switcher_ui']
            if ui['dock_buttons']:
                return False
            boxes = {row['key']: row['geometry'] for row in ui['dock_controls']}
            controls = [boxes[k] for k in ('launcher', 'apps', 'windows', 'desktops', 'top-menus', 'trash')]
            gaps = [b['x'] - a['x'] - a['width'] for a, b in zip(controls, controls[1:])]
            return min(gaps) > 0 and max(gaps[:-1]) - min(gaps[:-1]) <= 1 and gaps[-1] > max(gaps[:-1])

        if not installed and not contrast:
            wait(icon_spacing, 'only Trash has an extra gap in the empty Dock')

        def labelled_dock(empty):
            ui = shell()['switcher_ui']
            if bool(ui.get('dock_buttons')) == empty:
                return False
            boxes = {row['key']: row['geometry'] for row in ui['dock_controls']}
            tools = [boxes[key] for key in ('apps', 'windows', 'desktops', 'top-menus')]
            if not empty:
                return all(a['y'] + a['height'] <= b['y'] for a, b in (tools[:2], tools[2:]))
            ordered = [boxes['launcher'], *tools, boxes['trash']]
            widths = [box['width'] for box in tools]
            return (ordered[0]['x'] < 32 and min(widths) >= 59 and max(widths)-min(widths) <= 1
                    and all(box['height'] >= 48 for box in tools)
                    and all(a['x'] + a['width'] <= b['x'] for a, b in zip(ordered, ordered[1:])))
        if contrast:
            wait(lambda: labelled_dock(True), 'four equal labelled controls fill the empty Dock')
            def painted_tools():
                dock = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock')
                frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
                boxes = {row['key']: row['geometry'] for row in shell()['switcher_ui']['dock_controls']}
                for key in ('apps', 'windows', 'desktops', 'top-menus'):
                    box = boxes[key]
                    x, y = round(dock['x'] + box['x']), round(dock['y'] + box['y'])
                    right = x + round(box['width'])
                    icon = frame.crop((x+4, y+4, right-4, y+34)).convert('RGB')
                    caption = frame.crop((x+3, y+38, right-3, y+50)).convert('L')
                    low, high = caption.getextrema()
                    if high - low < 130 or sum(max(p)-min(p) > 60 for p in icon.get_flattened_data()) < 100:
                        return None
                return frame
            wait(painted_tools, 'four colored icons above high contrast text').save(run/'contrast-tools.png')
            record('all four contrast controls retain readable captions below their artwork')
        star = shell()['top_panel']['system_button']
        assert star['visible']
        def system_ready(action):
            state = shell()
            ui = state['switcher_ui']
            return (ui['catalog_popup_native_focused'] and ui['catalog_actions']['result_focused']
                    and ui['catalog_actions']['result_desktop_id'] == action)
        desk.click(bar, star)
        wait(lambda: system_ready('system:desktop.show'), 'Luma menu focuses Show Desktop')
        def shortcut_ready(label):
            title = shell()['switcher_ui']['catalog_actions']['result_title']
            return (title and title['shortcut'] == label and not title['truncated']
                    and title['shortcut_text'] == '⌘ ' + label.removeprefix('Super+')
                    and title['action']['visible'] and 18 <= title['action']['width'] < 35)

        def bind_desktop(key):
            shortcuts = desk.state()['shortcuts']
            desk.control.request('set_shortcuts', revision=shortcuts['revision'],
                                 bindings=dict(shortcuts['bindings'], show_desktop=key))
            wait(lambda: desk.state()['shortcuts']['bindings']['show_desktop'] == key,
                 'the private session accepts the new desktop binding')

        def painted():
            box = desk.control.request('metrics').get('shell_popup_geometry')
            if not box:
                return None
            if installed:
                if box['width'] not in (240, 276) or box['height'] < 64:
                    return None
            elif (box['width'], box['height']) != menu_size:
                return None
            frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            sample = frame.getpixel((box['x']+220, box['y']+second_y))[:3]
            if (min(sample) > 140 if installed else sample == panel_rgb):
                if not installed:
                    # Only the open header is highlighted, including after
                    # the pointer crosses Go on the way to the system menu.
                    go = shell()['top_panel']['go_button']
                    if frame.getpixel((round(go['x'])+4, 14)) != frame.getpixel((500, 14)):
                        return None
                    # The hit area extends to x=0, while the symbol stays
                    # centered at x=28 as checked in verify-menu-shadow.
                    cx = 28
                    mark = frame.crop((cx-8, 6, cx+8, 22)).convert('L')
                    # Include the antialiased tips at one third of the
                    # measured contrast between the fill and the center.
                    bg, ink = mark.getpixel((0, 0)), mark.getpixel((8, 8))
                    if abs(bg-ink) < 120:
                        return None
                    mask = mark.point(lambda v: 255 if 3*abs(v-bg) >= abs(ink-bg) else 0)
                    bounds = mask.getbbox()
                    if not bounds or min(bounds[2]-bounds[0], bounds[3]-bounds[1]) < 14:
                        return None
                    if not shortcut_ready('Super+D'):
                        return None
                    right, center = box['x']+menu_width-15, box['y']+first_y
                    hint = frame.crop((right-46, center-8, right, center+8)).convert('L')
                    low, high = hint.getextrema()
                    if high-low < 75:
                        return None
                    divider = (box['x']+menu_width//2, box['y']+divider_y)
                    if not is_divider(frame.getpixel(divider)):
                        return None
                    # The final row is Settings. Require ink on both sides of
                    # the gear so a cropped or blank symbol cannot pass.
                    x, y = box['x'] + 21, box['y'] + box['height'] - first_y
                    for edge in (x-8, x):
                        tile = frame.crop((edge, y-8, edge+8, y+8)).convert('L')
                        bins = tile.histogram()
                        if sum(bins[170:] if dark else bins[:125]) < 16:
                            return None
                frame.save(run/'system-menu.png')
                return box
        popup = wait(painted, 'system actions are painted beneath the Luma button')
        assert (popup['x'], popup['y']) == (10, 28), popup
        def quiet_choices():
            return [row['system_action'] for row in shell()['filtered_catalog']
                    if row.get('system_action', '').startswith('system:dnd.')]
        assert quiet_choices() == ['system:dnd.on']
        if not installed:
            opening = shell()['switcher_ui']['catalog_actions']['opening']
            desk.send('mousemove', popup['x']+menu_width-27, popup['y']+first_y)
            def shortcut_hint():
                image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
                right, center = popup['x'] + menu_width, popup['y'] + first_y
                # The leading letters of Super appear left of the compact symbol.
                low, high = image.crop((right-68, center-6, right-47, center+6)).convert('L').getextrema()
                return image if high-low >= 90 else None
            wait(shortcut_hint, 'full Super key name expands inline').save(run/'shortcut-hover.png')
            assert system_ready('system:desktop.show')
            assert shell()['switcher_ui']['catalog_actions']['opening'] == opening
            record('hovering the compact shortcut preserves popup and action focus')
            desk.send('mousemove', popup['x']+menu_width//2, popup['y']+divider_y, 'click', 1)
            desk.send('key', 'End')
            wait(lambda: system_ready('org.luma.Settings.desktop'), 'End skips the inactive divider')
            desk.send('key', 'Home')
            wait(lambda: system_ready('system:desktop.show'), 'Home returns to Show Desktop')
            assert shell()['switcher_ui']['catalog_actions']['opening'] == opening
            record('the Settings divider leaves the menu open and keyboard order intact')
            desk.send('keydown', 'Return')
            try:
                desk.send('key', 'Right')
                wait(lambda: system_ready('system:desktop.show') and shell()['top_panel']['selected_menu'] == 'desktop',
                     'Right opens the Desktop menu even while confirmation is held')
                assert [row['desktop_id'] for row in shell()['filtered_catalog']] == [
                    'system:desktop.show', 'system:desktop_items.show', 'system:desktop_calendar.show',
                    'org.luma.Settings.desktop']
                desk.send('key', 'Right')
                wait(lambda: system_ready('org.luma.Files.desktop')
                     and shell()['top_panel']['selected_menu'] == 'file', 'Right moves from Desktop to File')
            finally:
                desk.send('keyup', 'Return')
            desk.send('key', 'Left')
            wait(lambda: system_ready('system:desktop.show') and shell()['top_panel']['selected_menu'] == 'desktop',
                 'Left returns to Desktop without applying the cancelled action')
            desk.send('key', 'Left')
            wait(lambda: system_ready('system:desktop.show') and shell()['top_panel']['selected_menu'] == 'system',
                 'Left restores system actions after a cancelled Show Desktop')
            for name, action in [('go', 'org.luma.Files.desktop'), ('system', 'system:desktop.show')]:
                box = shell()['top_panel'][name+'_button']
                desk.send('mousemove', round(box['x'] + box['width']/2), 0)
                wait(lambda: system_ready(action) and shell()['top_panel']['selected_menu'] == name,
                     'pointer moves to '+name)
                assert shell()['switcher_ui']['catalog_actions']['opening'] == opening
            wait(painted, 'system menu repaints after switching from Go')
            assert quiet_choices() == ['system:dnd.on']
            record('Luma shares one popup with File and Go and drops the original held confirmation')
        desk.send('mousemove', popup['x']+100, popup['y']+first_y, 'click', 1)
        wait(lambda: desk.state()['workspaces']['desktop_shown'] and not shell()['catalog_popup_visible'],
             'Luma menu shows the desktop')
        if not installed:
            bind_desktop('j')
        desk.send('key', 'Super_L+F2')
        wait(lambda: shell()['top_panel']['desktop_focused'], 'menu bar keyboard entry')
        if shell()['top_panel'].get('go_button', {}).get('visible'):
            desk.send('key', 'Left')
            wait(lambda: shell()['top_panel']['selected_menu'] == 'go', 'Go precedes Spaces')
        if shell()['top_panel'].get('view_button', {}).get('visible'):
            desk.send('key', 'Left')
            wait(lambda: shell()['top_panel']['selected_menu'] == 'view', 'View precedes Go')
        if shell()['top_panel'].get('file_button', {}).get('visible'):
            desk.send('key', 'Left')
            wait(lambda: shell()['top_panel']['selected_menu'] == 'file', 'File precedes View or Go')
        if shell()['top_panel'].get('desktop_title', {}).get('visible'):
            desk.send('key', 'Left')
            wait(lambda: shell()['top_panel']['selected_menu'] == 'desktop', 'Desktop precedes File')
        desk.send('key', 'Left')
        wait(lambda: shell()['top_panel']['selected_menu'] == 'system', 'arrow keys reach Luma')
        desk.send('key', 'Down')
        wait(lambda: system_ready('system:desktop.restore'), 'Luma menu offers Restore Windows')
        if not installed:
            desk.send('key', 'Left')
            wait(lambda: shell()['top_panel']['selected_menu'] == 'window'
                 and shell()['top_panel']['menu']['visible'], 'Left wraps from Luma to Window')
            wait(lambda: shell()['top_panel']['menu']['window_grid'], 'Window constructs its layout grid')
            desk.send('key', 'Right')
            wait(lambda: system_ready('system:desktop.restore'), 'Right wraps from Window to Luma')
            wait(lambda: shortcut_ready('Super+J'), 'Restore Windows displays the customized binding')
            capture(desk.session['display'], desk.session['xauthority'], run/'system-restore.png', desk.session['host_window'])
        desk.send('key', 'Return')
        wait(lambda: not desk.state()['workspaces']['desktop_shown'] and not shell()['catalog_popup_visible'],
             'Luma menu restores windows')
        if not installed:
            bind_desktop('d')
            record('Show Desktop and Restore Windows display the configured shortcut')
        record('the Luma menu shows and restores the desktop by pointer and keyboard')
        for action in ('system:dnd.on', 'system:dnd.off'):
            desk.click(bar, star)
            wait(lambda: shell()['switcher_ui']['catalog_popup_native_focused']
                 and quiet_choices() == [action], 'Luma offers only the applicable quiet action')
            rows = shell()['filtered_catalog']
            index = next(i for i, row in enumerate(rows) if row.get('system_action') == action)
            desk.send('key', 'Home', *(['Down'] * index))
            wait(lambda: system_ready(action), 'keyboard reaches the quiet action')
            desk.send('key', 'Return')
            def applied():
                last = shell()['system_actions']['last'] or {}
                return (last.get('notification_status') == 'applied'
                        and last['action'] == dict(type='notification_quiet', enabled=action.endswith('.on'))
                        and not shell()['catalog_popup_visible'])
            wait(applied, 'quiet action applies and dismisses its own menu')
        record('the Luma menu turns Do Not Disturb on and back off')
        if not installed:
            desk.click(bar, star)
            wait(lambda: system_ready('system:desktop.show'), 'system menu reopens')
            if desk.remote:
                bounds = wait(lambda: desk.control.request('metrics').get('shell_popup_geometry'),
                              'native system menu placement')
                desk.send('mousemove', bounds['x']+92, bounds['y']+bounds['height']-first_y, 'click', 1)
            else:
                desk.send('key', 'End')
                wait(lambda: system_ready('org.luma.Settings.desktop'), 'Settings is the final menu item')
                desk.send('key', 'Return')
            settings = wait(lambda: not shell()['catalog_popup_visible'] and desk.window('org.luma.Settings'),
                            'system menu launches Settings')
            close = wait(lambda: helpers.read(run/'display-settings.json').get('ui', {}).get('chrome', {}).get('close'),
                         'Settings title bar')
            if contrast:
                wait(lambda: labelled_dock(False), 'Settings gets an app slot beside stacked controls')
            else:
                wait(lambda: any(row['window_count'] and row['geometry']['width'] > 0
                                 for row in shell()['switcher_ui']['dock_buttons']),
                     'the first application has a Dock slot')
            desk.click(settings, close)
            wait(lambda: not desk.window('org.luma.Settings'), 'Settings closes')
            if contrast:
                wait(lambda: labelled_dock(True), 'labelled controls expand after Settings closes')
                record('contrast Dock reflows from four equal controls to pairs and back around Settings')
            else:
                wait(icon_spacing, 'uniform Dock gaps return after Settings closes')
            record('the Luma menu launches the installed System Settings application')
            title = wait(lambda: t if (t := shell()['top_panel']['desktop_title'])['visible'] else None,
                         'Desktop title returns after Settings closes')
            desk.click(bar, title)
            wait(lambda: system_ready('system:desktop.show') and shell()['top_panel']['selected_menu'] == 'desktop',
                 'clicking Desktop opens its own menu')
            # A pointer-opened menu retains keyboard focus but only lights
            # the title until row entry. High contrast always shows focus.
            initial_fill = selected_rgb if contrast else panel_rgb
            def painted_desktop():
                box = desk.control.request('metrics').get('shell_popup_geometry')
                if (not box or abs(box['x'] - title['x']) > 1 or box['y'] != 28
                        or (box['width'], box['height']) != (menu_width, 21 + 4 * row_height)):
                    return None
                frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
                x = box['x'] + 155
                if (frame.getpixel((x, box['y'] + first_y))[:3] == initial_fill
                        and frame.getpixel((x, box['y'] + box['height'] - first_y))[:3] == panel_rgb):
                    return frame
            wait(painted_desktop, 'Desktop paints four actions below its title').save(run/'desktop-title.png')
            desk.send('key', 'Return')
            wait(lambda: desk.state()['workspaces']['desktop_shown'] and not shell()['catalog_popup_visible'],
                 'Desktop displays the workspace')
            desk.click(bar, title)
            wait(lambda: system_ready('system:desktop.restore'), 'Desktop now offers Restore Windows')
            desk.send('key', 'Return')
            wait(lambda: not desk.state()['workspaces']['desktop_shown'] and not shell()['catalog_popup_visible'],
                 'Desktop restores the workspace')
            record('the Desktop title toggles Show Desktop and Restore Windows from its own menu')
            desk.click(bar, title)
            wait(lambda: system_ready('system:desktop.show'), 'Desktop reopens after restoring windows')
            desk.send('key', 'End')
            wait(lambda: system_ready('org.luma.Settings.desktop'), 'Desktop offers System Settings after the divider')
            desk.send('key', 'Return')
            settings = wait(lambda: not shell()['catalog_popup_visible'] and desk.window('org.luma.Settings'),
                            'Desktop launches the installed Settings app')
            wait(lambda: not shell()['top_panel']['desktop_title']['visible'], 'the active app replaces Desktop')
            close = wait(lambda: helpers.read(run/'display-settings.json').get('ui', {}).get('chrome', {}).get('close'),
                         'Settings close control after launch from Desktop')
            desk.click(settings, close)
            wait(lambda: not desk.window('org.luma.Settings'), 'Settings closes after a launch from Desktop')
            record('Desktop launches System Settings and yields the menu bar to it')
            def file_header():
                header = shell()['top_panel']['file_button']
                return header if header['visible'] else None

            go = wait(lambda: (g := shell()['top_panel']['go_button'])['visible'] and g, 'desktop Go header')
            home = run.parent/'home'
            def check_places(expected):
                desk.click(bar, go)
                wait(lambda: system_ready('org.luma.Files.desktop')
                     and [row['desktop_action'] for row in shell()['filtered_catalog']] == expected,
                     'Go reflects current home folders: '+str(expected))
                desk.send('key', 'Escape')
                wait(lambda: not shell()['catalog_popup_visible'], 'Go dismisses before the next folder change')

            check_places(['NewWindow', 'OpenFilesystem', 'OpenTrash'])
            (home/'Downloads').mkdir(mode=0o700)
            (home/'Documents').touch()
            check_places(['NewWindow', 'OpenDownloads', 'OpenFilesystem', 'OpenTrash'])
            (home/'Documents').unlink()
            (home/'Documents').mkdir(mode=0o700)
            (home/'Downloads').rename(home/'Moved')
            check_places(['NewWindow', 'OpenDocuments', 'OpenFilesystem', 'OpenTrash'])
            (home/'Moved').rename(home/'Downloads')
            destinations = {name: home/name for name in ('Desktop', 'Documents', 'Downloads')}
            if desk.remote:
                destinations = dict(Desktop=home/'我的桌面', Documents=home/'我的文稿', Downloads=home/'下载文件')
                config = run/'config/user-dirs.dirs'
                config.write_text('XDG_DOCUMENTS_DIR="$HOME/"\nXDG_DOWNLOAD_DIR="$HOME/"\n')
                check_places(['NewWindow', 'OpenFilesystem', 'OpenTrash'])
                config.write_text('XDG_DESKTOP_DIR="$HOME/我的桌面"\nXDG_DOCUMENTS_DIR="$HOME/我的文稿"\n'
                                  'XDG_DOWNLOAD_DIR="$HOME/下载文件"\n')
                check_places(['NewWindow', 'OpenFilesystem', 'OpenTrash'])
                destinations['Documents'].mkdir(mode=0o700)
                destinations['Downloads'].mkdir(mode=0o700)
            destinations['Desktop'].mkdir(mode=0o700)
            record('Go refreshes after folder creation and rename and ignores a same-name file')
            if desk.remote:
                desk.click(bar, go)
            else:
                desk.send('key', 'Super_L+F2')
                wait(lambda: shell()['top_panel']['desktop_focused'], 'Spaces focus')
                desk.send('key', 'Left', 'Down')
            wait(lambda: system_ready('org.luma.Files.desktop')
                 and shell()['switcher_ui']['catalog_actions']['focused'] == 'NewWindow', 'Go opens on Home')
            places = ['NewWindow', 'OpenDesktop', 'OpenDocuments', 'OpenDownloads', 'OpenFilesystem', 'OpenTrash']
            assert [row['desktop_action'] for row in shell()['filtered_catalog']] == places
            go_size = (menu_width, 12 + len(places) * row_height + 9)
            trash_divider = 6 + (len(places)-1) * row_height + 4
            root_index = places.index('OpenFilesystem')
            root_y = first_y + root_index * row_height
            bounds = wait(lambda: b if (b := desk.control.request('metrics').get('shell_popup_geometry'))
                          and (b['width'], b['height']) == go_size and abs(b['x'] - go['x']) <= 1 else None, 'Go anchors below its header')
            if not installed:
                for keys, target in [(('d', 'o'), 'OpenDocuments'), (('d', 'o', 'w'), 'OpenDownloads'),
                                     (('d',), 'OpenDesktop'), (('Home',), 'NewWindow')]:
                    desk.send('key', *keys)
                    wait(lambda: shell()['switcher_ui']['catalog_actions']['focused'] == target,
                         f'Go selects {target} without launching')
                record('Go refines typed prefixes and cycles initial letters before arrow navigation')
            desk.send('key', *(['Down'] * root_index))
            wait(lambda: shell()['switcher_ui']['catalog_actions']['focused'] == 'OpenFilesystem',
                 'consecutive Down keys select Filesystem')
            def painted_go():
                image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
                if image.getpixel((bounds['x']+204, bounds['y']+root_y))[:3] != selected_rgb:
                    return False
                divider = image.getpixel((bounds['x'] + menu_width//2, bounds['y'] + trash_divider))
                if not is_divider(divider):
                    return False
                image.save(run/'desktop-go-menu.png')
                return True
            wait(painted_go, 'Go paints the Filesystem row and the divider before Trash')
            desk.send('mousemove', bounds['x']+90, bounds['y']+trash_divider, 'click', 1)
            assert system_ready('org.luma.Files.desktop')
            assert shell()['switcher_ui']['catalog_actions']['focused'] == 'OpenFilesystem'
            record('the divider before Trash leaves Filesystem selected without launching either row')
            preference = run/'config/luma/appearance.json'
            state = run/'appearance'/f"{desk.session['shell_pid']}.json"
            def popup_material(enabled):
                write_private_json(preference, Preferences(mode=scheme, high_contrast=contrast,
                                                          translucent_popups=enabled).document())
                wait(lambda: helpers.read(state).get('translucent_popups', False) == enabled,
                     'Shell applies popup transparency')
            popup_material(True)
            def reflected_go():
                image = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
                x, y = bounds['x']+204, bounds['y']
                if image.getpixel((x, y+root_y))[:3] != selected_rgb:
                    return False
                lip, shoulder, body = [image.getpixel((x, y+dy))[:3] for dy in (3, 10, second_y)]
                if contrast:
                    if not lip == shoulder == body == panel_rgb:
                        return False
                elif not lip[0] > shoulder[0] >= body[0] or lip[0]-shoulder[0] < 5:
                    return False
                image.save(run/'desktop-go-material.png')
                return True
            wait(reflected_go, 'six-row Go keeps selection and reflects light only outside high contrast')
            popup_material(False)
            if desk.remote:
                desk.send('mousemove', bounds['x']+90, bounds['y']+root_y, 'click', 1)
            else:
                desk.send('key', 'Return')
            wait(lambda: desk.window('org.luma.Files') and not shell()['top_panel']['go_button']['visible']
                 and helpers.read(run/'files-state.json').get('path') == '/', 'Go opens the filesystem root')
            desk.send('key', 'ctrl+w')
            wait(lambda: not desk.window('org.luma.Files') and file_header(), 'desktop menus return')
            record('Go opens the actual filesystem root and yields to application menus')
            header = wait(file_header, 'desktop File menu after Files closes')
            if desk.remote:
                desk.click(bar, header)
            else:
                desk.send('key', 'Super_L+F2')
                wait(lambda: shell()['top_panel']['desktop_focused'], 'Spaces focus')
                desk.send('key', 'Left', 'Left', 'Left', 'Down')
            wait(lambda: system_ready('org.luma.Files.desktop')
                 and shell()['switcher_ui']['catalog_actions']['focused'] == 'NewWindow', 'File opens on New Window')
            assert [row['desktop_action'] for row in shell()['filtered_catalog']] == [
                'NewWindow', 'OpenTrash', 'ReviewEmptyTrash']
            bounds = wait(lambda: b if (b := desk.control.request('metrics').get('shell_popup_geometry'))
                          and (b['width'], b['height']) == menu_size else None, 'three visible Files actions')
            assert abs(bounds['x'] - header['x']) <= 1 and bounds['y'] == 28, bounds
            if not installed:
                view = shell()['top_panel']['view_button']
                original = shell()['switcher_ui']['catalog_actions']['opening']
                # Reverse direction as soon as the system actions have focus,
                # even if the previous Wayland reposition is still pending.
                for cycle in range(20):
                    desk.send('key', 'Left')
                    def desktop_entry(name):
                        return (system_ready('system:desktop.show') and shortcut_ready('Super+D')
                                and shell()['top_panel']['selected_menu'] == name
                                and shell()['switcher_ui']['catalog_actions']['opening'] == original)
                    wait(lambda: desktop_entry('desktop'), 'File switches to Desktop')
                    if cycle % 2:
                        desk.send('key', 'Left')
                        wait(lambda: desktop_entry('system'), 'Desktop switches to Luma')
                        desk.send('key', 'Right')
                        wait(lambda: desktop_entry('desktop'), 'Luma returns to Desktop')
                    for key, name, anchor, size in [('Right', 'file', header, menu_size),
                                                    ('Right', 'view', view, menu_size),
                                                    ('Right', 'go', go, go_size),
                                                    ('Left', 'view', view, menu_size),
                                                    ('Left', 'file', header, menu_size)]:
                        desk.send('key', key)
                        def moved():
                            state = shell()
                            actions = state['switcher_ui']['catalog_actions']
                            box = desk.control.request('metrics').get('shell_popup_geometry')
                            return (box and abs(box['x'] - anchor['x']) <= 1 and (box['width'], box['height']) == size
                                    and state['top_panel']['selected_menu'] == name and actions['opening'] == original
                                    and (actions['result_desktop_id'].startswith('system:desktop_items.')
                                         if name == 'view' else actions['focused'] == 'NewWindow'))
                        try:
                            wait(moved, f'round {cycle+1}: the same popup resizes and reanchors to {name}')
                        except AssertionError:
                            capture(desk.session['display'], desk.session['xauthority'], run/'menu-failed.png',
                                    desk.session['host_window'])
                            raise
                record('20 rounds of Desktop, File, View and Go switching with alternating Luma visits preserve the popup and action focus')
            def painted_files_menu():
                image = capture(desk.session['display'], desk.session['xauthority'], None,
                                desk.session['host_window'])
                x, y = bounds['x'], bounds['y']
                if image.getpixel((x+204, y+first_y))[:3] != selected_rgb:
                    return False
                for dy in range(second_y, third_y+1):
                    pixel = image.getpixel((x+204, y+dy))[:3]
                    if not (is_divider(pixel) if dy == divider_y else pixel == panel_rgb):
                        return False
                for center in (second_y, third_y):
                    symbol = image.crop((x+13, y+center-8, x+29, y+center+8)).convert('L')
                    histogram = symbol.histogram()
                    threshold = (210 if contrast else 180) if dark else (75 if contrast else 125)
                    strong = sum(histogram[threshold:] if dark else histogram[:threshold])
                    muted = sum(histogram[90:threshold] if dark else histogram[threshold:200])
                    if center == second_y and strong < 20:
                        return False
                    if center == third_y and (strong or muted < 20):
                        return False
                image.save(run/'desktop-file-menu.png')
                return True

            try:
                wait(painted_files_menu, 'File paints the selected row and both Trash symbols')
            except AssertionError:
                capture(desk.session['display'], desk.session['xauthority'], run/'file-failed.png',
                        desk.session['host_window'])
                raise
            if desk.remote:
                desk.send('mousemove', bounds['x']+90, bounds['y']+first_y, 'click', 1)
            else:
                desk.send('key', 'Return')
            wait(lambda: desk.window('org.luma.Files') and not file_header()
                 and not shell()['catalog_popup_visible'], 'Files takes over the menu bar')
            desk.send('key', 'ctrl+w')
            wait(lambda: not desk.window('org.luma.Files') and file_header(), 'desktop File returns')
            record('desktop File menu launches Files and returns after its last window closes')

            def open_files_menu():
                desk.click(bar, wait(file_header, 'desktop File header'))
                wait(lambda: system_ready('org.luma.Files.desktop')
                     and shell()['switcher_ui']['catalog_actions']['focused'] == 'NewWindow', 'Files actions ready')

            def focused_file_action():
                return shell()['switcher_ui']['catalog_actions'].get('focused')

            def trash_state():
                window = desk.window('org.luma.Files')
                if not window or not window.get('showing_trash') or not window['active']:
                    return {}
                return helpers.read(run/'files-state.json')

            def close_trash():
                desk.send('key', 'Escape', 'key', 'ctrl+q')
                wait(lambda: not desk.window('org.luma.Files') and file_header(), 'return from Trash to desktop')

            for index, action in enumerate(places):
                if action == 'OpenFilesystem':
                    continue  # Already exercised above.
                center = first_y + index * row_height + (9 if action == 'OpenTrash' else 0)
                desk.click(bar, go)
                wait(lambda: system_ready('org.luma.Files.desktop') and focused_file_action() == 'NewWindow',
                     'Go returns to Home')
                if desk.remote:
                    box = wait(lambda: b if (b := desk.control.request('metrics').get('shell_popup_geometry'))
                               and b['height'] == go_size[1] and abs(b['x'] - go['x']) <= 1 else None, 'Go is placed')
                    desk.send('mousemove', box['x']+90, box['y']+center, 'click', 1)
                else:
                    if action in ('OpenDesktop', 'OpenDocuments', 'OpenDownloads'):
                        # Start at a visibly selected Home in both pointer and contrast modes.
                        desk.send("key", "Home")
                        for _ in range(index):
                            desk.send('key', 'Down')
                        wait(lambda: focused_file_action() == action, 'Go selects '+action)
                    if action == 'OpenTrash':
                        desk.send('key', 'End')
                        wait(lambda: focused_file_action() == action, 'Go ends on Trash')
                    desk.send('key', 'Return')
                if action == 'OpenTrash':
                    wait(lambda: (ui := trash_state().get('ui', {})).get('trashVisible')
                         and not ui['trashLoading'] and not ui['trashDeleteVisible'], 'Go browses Trash safely')
                    close_trash()
                else:
                    place = 'Home' if action == 'NewWindow' else action.removeprefix('Open')
                    destination = home if place == 'Home' else destinations[place]
                    def opened_place():
                        state = helpers.read(run/'files-state.json')
                        window = desk.window('org.luma.Files')
                        return (window and window['active'] and not window.get('showing_trash')
                                and state.get('path') == str(destination) and not state.get('busy', True)
                                and [row['label'] for row in state.get('places', [])
                                     if row['path'] == str(destination)] == [place])
                    wait(opened_place, 'Go opens a unique sidebar location '+str(destination))
                    desk.send('key', 'ctrl+w')
                    wait(lambda: not desk.window('org.luma.Files') and file_header(), 'return from Home')
            record('Go opens Home, Desktop, Documents, Downloads and browses Trash without a delete prompt')
            wait(lambda: shell()['dock_trash']['contents'] == 'empty', 'empty private Trash')
            open_files_menu()
            desk.send('key', 'End')
            wait(lambda: focused_file_action() == 'OpenTrash', 'End skips disabled Empty Trash')
            desk.send('key', 'Tab')
            wait(lambda: focused_file_action() == 'NewWindow', 'Tab wraps past disabled Empty Trash')
            desk.send('key', 'Up')
            wait(lambda: focused_file_action() == 'OpenTrash', 'Up skips disabled Empty Trash')
            desk.send('key', 'Return')
            wait(lambda: (ui := trash_state().get('ui', {})).get('trashVisible')
                 and not ui['trashLoading'] and not ui['trashDeleteVisible'], 'Trash opens without a review')
            close_trash()
            record('empty Trash disables the review while Open Trash remains available')

            # Keep the popup open as an isolated trash item arrives.
            open_files_menu()
            trash = run/'data/Trash'
            trash.mkdir(mode=0o700, exist_ok=True)
            item, metadata = trash/'files/menu-test.txt', trash/'info/menu-test.txt.trashinfo'
            for path in (item, metadata):
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            metadata.write_text('[Trash Info]\nPath=/menu-test.txt\nDeletionDate=2026-12-01T10:00:00\n')
            item.write_bytes(b'preserve on cancel')
            before = item.read_bytes(), metadata.read_bytes()
            wait(lambda: shell()['dock_trash']['contents'] == 'full', 'private Trash is populated')
            desk.send('key', 'End')
            wait(lambda: focused_file_action() == 'ReviewEmptyTrash', 'live menu enables Empty Trash')
            desk.send('mousemove', bounds['x']+90, bounds['y']+divider_y, 'click', 1)
            desk.send('key', 'Home')
            wait(lambda: focused_file_action() == 'NewWindow', 'divider click leaves the live menu open')
            desk.send('key', 'End')
            wait(lambda: focused_file_action() == 'ReviewEmptyTrash', 'End crosses the divider')
            record('the divider above an enabled Empty Trash cannot start a review')
            parked = run/'menu-test-parked.txt'
            item.rename(parked)
            wait(lambda: shell()['dock_trash']['contents'] == 'empty' and focused_file_action() == 'OpenTrash',
                 'focus leaves the disabled review when the last item disappears')
            parked.rename(item)
            wait(lambda: shell()['dock_trash']['contents'] == 'full', 'review becomes available again')
            desk.send('key', 'End')
            wait(lambda: focused_file_action() == 'ReviewEmptyTrash', 'review receives focus again')
            desk.send('key', 'Return')
            wait(lambda: (ui := trash_state().get('ui', {})).get('trashDeleteVisible')
                 and ui['emptyTrashCount'] == 1 and ui['trashDeleteCancel']['focused'], 'Cancel is the review default')
            capture(desk.session['display'], desk.session['xauthority'], run/'file-trash-review.png',
                    desk.session['host_window'])
            desk.send('key', 'Tab')
            wait(lambda: trash_state()['ui']['trashDeleteAccept']['focused'], 'Tab reaches explicit confirmation')
            desk.send('key', 'Tab')
            wait(lambda: trash_state()['ui']['trashDeleteCancel']['focused'], 'Tab returns to Cancel')
            desk.send('key', 'Return')
            wait(lambda: (ui := trash_state().get('ui', {})).get('trashVisible')
                 and not ui['trashDeleteVisible'], 'Return cancels the deletion review')
            assert not trash_state()['batches']
            close_trash()
            assert (item.read_bytes(), metadata.read_bytes()) == before
            record('live File menu opens a one-item review and default Cancel preserves data and metadata')
        desk.send('key', 'Super_L+F2')
        wait(lambda: shell()['top_panel']['desktop_focused'], 'menu bar keyboard entry')
        desk.send('key', 'Right', 'Right')
        wait(lambda: shell()['top_panel']['selected_menu'] == 'search', 'arrow keys reach Search')
        desk.send('key', 'Down')
        wait(lambda: shell()['switcher_ui']['catalog_popup_native_focused'], 'keyboard Search holds native focus')
        desk.send('key', 'Escape')
        wait(lambda: not shell()['catalog_popup_visible'], 'Escape dismisses Search')
        record('keyboard opens menu bar Search and Escape dismisses it')
        desk.click(bar, button)
        wait(lambda: shell()['switcher_ui']['catalog_popup_native_focused'], 'menu bar search gets native focus')
        record('a real pointer click on menu bar Search opens the application catalog')
    else:
        open_launcher()
    targets = {EXACT, PREFIX, KEYWORD, COMMENT, CHINESE, MIXED, LITERAL, HAN_NAME, TRADITIONAL}
    wait(lambda: targets <= {e['desktop_id'] for e in shell().get('application_catalog', [])}, 'localized fixture catalog')

    if not installed:
        def scope_buttons():
            state = shell()
            ui = state['switcher_ui']['catalog_actions']
            buttons = ui.get('search_scopes', [])
            # Clear can expose the categories one layout pass before the
            # result list moves down. Read both from the same Shell snapshot.
            first = ui.get('result_popup_geometry')
            if menu_bar and (not first or any(b['y'] + b['height'] > first['y'] for b in buttons)):
                return None
            if (state['catalog_query'] == '' and ui['search_focused'] and len(buttons) == 4
                    and all(b['visible'] and b['width'] >= 90 for b in buttons)):
                return buttons

        wait(scope_buttons, 'application search is empty')
        desk.send('type', '--clearmodifiers', 'lumasc')
        def clear_button():
            state = shell()
            button = state['switcher_ui']['catalog_actions'].get('clear_search')
            return button if state['catalog_query'] == 'lumasc' and button and button['visible'] else None
        clear = wait(clear_button, 'the populated search field exposes Clear')
        popup = desk.control.request('metrics')['shell_popup_geometry']
        capture(desk.session['display'], desk.session['xauthority'], run/'clear-search.png', desk.session['host_window'])
        desk.send('mousemove', *(round(popup[k]+clear[k]+clear[size]/2)
                                 for k, size in (('x', 'width'), ('y', 'height'))), 'click', 1)
        wait(scope_buttons, 'Clear returns to the focused search field and restores categories')
        assert not shell()['switcher_ui']['catalog_actions']['clear_search']['visible']
        record('Clear removes the query and keeps the search popup open')

        for index, prefix in enumerate(('?', '??', '>', '>>')):
            buttons = wait(scope_buttons, 'four search categories with an empty query')
            assert all(a['x']+a['width'] < b['x'] for a, b in zip(buttons, buttons[1:]))
            # The QML focus event may arrive before the native popup maps.
            popup = wait(lambda: desk.control.request('metrics').get('shell_popup_geometry'),
                         'the search popup is mapped before clicking a category')
            if not index:
                if menu_bar:
                    dock = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock')
                    assert popup['width'] == 600 and 2*popup['x'] + popup['width'] == bar['width'], popup
                    above = popup['y'] - bar['height']
                    below = dock['y'] - popup['y'] - popup['height']
                    assert 12 < above < below < 2*above, (popup, above, below)
                    record(f'menu bar Search floats above the center of the free desktop {popup}')
                first = wait(lambda: shell()['switcher_ui']['catalog_actions'].get('result_popup_geometry'),
                             'first application result has native geometry')
                if menu_bar:
                    assert all(66 <= b['y'] and b['y'] + b['height'] <= first['y'] for b in buttons), (buttons, first)
                else:
                    assert all(first['y'] + first['height'] <= b['y'] for b in buttons), (buttons, first)
                def categories_frame():
                    frame = capture(desk.session['display'], desk.session['xauthority'], None,
                                    desk.session['host_window'])
                    if menu_bar and not contrast and not installed:
                        x, y = popup['x'] + 300, popup['y']
                        # The field shares the panel background above a hairline.
                        if frame.getpixel((x, y+36))[:3] != panel_rgb:
                            return None
                        if frame.getpixel((x, y+66))[:3] == panel_rgb:
                            return None
                        if frame.getpixel((x, round(y+first['y']+first['height']/2)))[:3] != selected_rgb:
                            return None
                    return frame
                wait(categories_frame, 'search header, divider and selected application are painted').save(
                    run/'search-categories.png')
            button = buttons[index]
            desk.send('mousemove', *(round(popup[k]+button[k]+button[size]/2)
                                     for k, size in (('x', 'width'), ('y', 'height'))), 'click', 1)
            def switched():
                state = shell()
                ui = state['switcher_ui']['catalog_actions']
                return (state['catalog_query'].strip() == prefix and ui['search_focused']
                        and ui['scope_hint'] and not ui['search_scopes'] and state['catalog_popup_visible'])
            wait(switched, 'category focuses the search field for '+prefix)
            if prefix == '?':
                desk.send('key', 'a')
                wait(lambda: (s := shell())['catalog_query'] == '? a'
                     and not s['switcher_ui']['catalog_actions']['scope_hint'],
                     'typing replaces the hint without overwriting the filename prefix')
            if prefix == '??':
                capture(desk.session['display'], desk.session['xauthority'], run/'text-category.png',
                        desk.session['host_window'])
            desk.send('key', 'ctrl+a', 'key', 'BackSpace')
        wait(scope_buttons, 'clearing the last category restores application search')
        record('four clickable categories select files, text, system and plans without closing Search')
        for number, prefix in enumerate(('?', '??', '>', '>>'), 1):
            wait(scope_buttons, 'category shortcuts are available in empty Search')
            desk.send('key', f'ctrl+{number}')
            wait(switched, 'Ctrl+'+str(number)+' selects '+prefix+' without losing focus')
            desk.send('key', 'ctrl+a', 'key', 'BackSpace')
        wait(scope_buttons, 'application search returns after using category shortcuts')
        record('Ctrl+1 through Ctrl+4 choose the visible categories in order')

    def search(query, expected):
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', query)
        view = wait(lambda: (s if (s := shell()).get('catalog_query') == query else None), 'real search edit')
        actual = [entry['desktop_id'] for entry in view['filtered_catalog']]
        assert actual == expected, (query, actual, expected)
        return view['filtered_catalog']

    first = search('CaFe lumascope', [EXACT, PREFIX, KEYWORD, COMMENT])
    assert first[0]['name'] == 'Café Lumascope'
    record('accent-insensitive exact name ranks above prefix, keyword and comment')
    second = search('lumascope cafe', [EXACT, PREFIX, KEYWORD, COMMENT])
    assert [e['id'] for e in first] == [e['id'] for e in second]
    moved = search('viewer cafe lumascope', [PREFIX, EXACT, KEYWORD, COMMENT])
    assert {e['desktop_id']: e['id'] for e in first} == {e['desktop_id']: e['id'] for e in moved}
    record('search terms can be reordered and results can move without changing application identities')
    search('wenjian carter', [EXACT])
    search('zoom;plan', [EXACT])
    record('localized keyword, generic name and escaped semicolon are searchable')
    search('unlocalizedonly', [])
    search('hiddenalias', [])
    record('non-selected locale keyword and NoDisplay entry are absent')
    if not installed:
        def scoped_query(text):
            return ((s := shell())['catalog_query'] == text and s['catalog_popup_visible']
                    and s['switcher_ui']['catalog_actions']['search_focused'])

        wait(lambda: scoped_query('hiddenalias'), 'focus remains in the empty application search')
        if menu_bar and not contrast:
            def fitted():
                box = desk.control.request('metrics').get('shell_popup_geometry')
                return box if box and box['height'] < popup['height'] else None
            contracted = wait(fitted, 'single-row height after filtering the panel')
            assert all(contracted[k] == popup[k] for k in ('x', 'y', 'width')), (contracted, popup)
            record('filtering reduces panel height without moving the search field')
        desk.send('key', 'Tab', 'key', 'Return')
        wait(lambda: scoped_query('? hiddenalias'), 'Search filenames reuses the failed query')
        for number, prefix in ((1, ''), (2, '? '), (3, '> '), (1, '')):
            desk.send('keydown', 'Super_L', 'key', str(number), 'keyup', 'Super_L')
            wait(lambda: scoped_query(prefix+'hiddenalias'), f'Super+{number} preserves the original search text')
        record('empty-result action and Super+1/2/3 switch applications, filenames and actions without retyping')
    search('org.luma.SearchComment.desktop', [COMMENT])
    record('older desktop-ID lookup remains available')
    for query, identity in (('biji', 'Notes'), ('shezhi', 'Settings'), ('wenjian manager', 'Files')):
        search(query, ['org.luma.'+identity+'.desktop'])
    record('built-in Notes, Settings and Files have usable pinyin search aliases')
    results = search('chongqingditu', [LITERAL, CHINESE])
    assert [row['name'] for row in results] == ['Chongqingditu', 'Atlas Editor']
    search('chong qing di tu', [LITERAL, CHINESE])
    record('phrase-aware pinyin finds a localized Chinese name while a literal match ranks first')
    search('cqdt', [CHINESE])
    search('yybfq', [HAN_NAME])
    search('yinyuebofangqi', [HAN_NAME])
    search('wenjianliulanqi', [TRADITIONAL])
    record('initials and full pinyin find installed Simplified and Traditional labels without manual search keywords')
    for query in ('studio lvzhou', 'studio luzhou', 'studio lz'):
        result, = search(query, [MIXED])
        assert result['name'] == 'Studio 绿洲'
    record('mixed Latin and Han names support both v and u input and keep their original label')
    search('cafe lumascope', [EXACT, PREFIX, KEYWORD, COMMENT])
    desk.send('key', 'Return')
    target = wait(lambda: desk.window(APP_ID), 'exact result launches the real Qt client')
    wait(lambda: desk.window(APP_ID)['active'] and not shell()['catalog_popup_visible'], 'exact result receives focus')
    launches = helpers.read(run/'application-service-state.json')['launches']
    expected = ['org.luma.Settings.desktop'] * 2 + ['org.luma.Files.desktop'] * 9 + [EXACT] if menu_bar and not installed else [EXACT]
    assert [item['desktop_id'] for item in launches] == expected, launches
    assert launches[-1]['pid'] == target['pid']
    desk.send('type', '--clearmodifiers', 'ranked-search')
    probe = run/'applications'/launches[-1]['instance']/'probe.json'
    wait(lambda: helpers.read(probe).get('windows', [{}])[0].get('text') == 'ranked-search', 'exact result receives text')
    record('Return launches only the highest-ranked target and the real client receives keyboard input')

    open_launcher()
    if menu_bar:
        wait(lambda: shell()['catalog_query'] == '', 'Dock starts with its own empty query')
    before, = search('cqdt', [CHINESE])
    temporary = chinese_entry.with_suffix('.tmp')
    temporary.write_text(chinese_entry.read_text().replace('Name[zh_CN]=重庆地图', 'Name[zh_CN]=重庆公交'))
    temporary.replace(chinese_entry)
    wait(lambda: shell().get('filtered_catalog') == [] and shell()['catalog_query'] == 'cqdt',
         'an installed translation change removes its old pronunciation from the open query')
    after, = search('cqgj', [CHINESE])
    assert after['id'] == before['id'] and after['entry_fingerprint'] == before['entry_fingerprint']
    record('changing a translated label replaces live aliases without changing the launch identity')
    desk.send('key', 'Return')
    launched = wait(lambda: next((item for item in helpers.read(run/'application-service-state.json').get('launches', [])
                                  if item['desktop_id'] == CHINESE and item['state'] == 'running'), None),
                    'generated alias launches the original desktop-file target')
    wait(lambda: any(w['pid'] == launched['pid'] and w['active'] for w in desk.state()['windows'])
         and not shell()['catalog_popup_visible'], 'the selected application is focused')
    launched_probe = run/'applications'/launched['instance']/'probe.json'
    assert helpers.read(launched_probe)['argv'] == ['pinyin-target']
    record('a pinyin result uses the original desktop-file ID and command arguments')


def exercise_panel_placement(desk, record):
    run = desk.run
    # Same label and description, with identifiers that only differ at the end.
    prefix = 'org.luma.' + 'SharedNamespace.' * 6
    identities = [prefix + suffix + '.desktop' for suffix in ('Personal', 'Work')]
    for identity in identities:
        entry = install_fixture_entry(run/'data', identity, 'Twin Studio',
                                      [ROOT/'.local/venv/bin/python', ROOT/'tests/clients/launcher_probe.py', identity],
                                      visible=True, app_ids=[APP_ID])
        with entry.open('a') as stream:
            stream.write('Comment=Shared description\n')

    def shell():
        return helpers.read(run/'shell-state.json')

    def current():
        return shell()['switcher_ui']['catalog_actions']

    wait(lambda: set(identities) <= {item['desktop_id'] for item in shell()['application_catalog']},
         'two same-name applications enter the catalog')
    appearance = run/'config/luma/appearance.json'
    appearance.parent.mkdir(mode=0o700, exist_ok=True)
    for side in ('left', 'right'):
        write_private_json(appearance, dict(version=1, scheme='light', dock_position=side))
        wait(lambda: desk.state()['dock_position'] == shell()['state']['dock_position'] == side,
             'both processes apply the side Dock')
        bar = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'menu_bar')
        desk.click(bar, shell()['top_panel']['search_button'])
        wait(lambda: shell()['switcher_ui']['catalog_popup_native_focused'], 'Search has native focus')
        desk.send('key', 'ctrl+a', 'type', '--clearmodifiers', 'twin studio')
        rows = wait(lambda: entries if (entries := shell()['filtered_catalog'])
                    and {e['desktop_id'] for e in entries} == set(identities) else None, 'both twins match')
        popup = desk.control.request('metrics')['shell_popup_geometry']
        dock = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock')
        left = dock['x'] + dock['width'] + 8 if side == 'left' else 0
        right = dock['x'] - 8 if side == 'right' else bar['width']
        assert left <= popup['x'] < popup['x'] + popup['width'] <= right
        assert abs(2*popup['x'] + popup['width'] - left - right) <= 1, (side, popup, dock)
        for row in rows:
            desk.send('key', 'Down')
            selected = wait(lambda: ui if (ui := current())['result_focused'] and ui['result_desktop_id'] == row['desktop_id']
                            and ui['result_title']['shows_identifier'] and ui['result_popup_geometry'] else None,
                            'the selected twin displays its own identifier')
        capture(desk.session['display'], desk.session['xauthority'], run/f'search-{side}.png', desk.session['host_window'])
        record(f'{side} Dock leaves Search centered and both identifiers visible {popup}')
        if side == 'left':
            desk.send('key', 'Escape')
            wait(lambda: not shell()['catalog_popup_visible'], 'dismiss the left-side search')
    target = selected['result_popup_geometry']
    desk.send('mousemove', *(round(popup[k]+target[k]+target[size]/2)
                             for k, size in (('x', 'width'), ('y', 'height'))), 'click', 1)
    window = wait(lambda: desk.window(APP_ID), 'second twin opens a real application')
    launch, = helpers.read(run/'application-service-state.json')['launches']
    assert launch['desktop_id'] == rows[1]['desktop_id'] and launch['pid'] == window['pid']
    probe = run/'applications'/launch['instance']/'probe.json'
    wait(lambda: helpers.read(probe)['argv'] == [launch['desktop_id']], 'selected twin receives its own arguments')
    record('the second result starts only the matching process')


def exercise_compact(desk, record, evidence, *, dual_output=False, short_output=False, right_dock=False,
                     check_retry_hint=False):
    run = desk.run
    output_count = 2 if dual_output else 1
    wide = (1600, 800) if dual_output else (1280, 800)
    if dual_output:
        narrow = (1280, 480) if desk.remote and not right_dock else (640, 320)
    else:
        narrow = (640, 480) if desk.remote else (320, 240 if short_output else 280)
    query = 'Compact' if short_output else 'Luma Compact Fixture'
    entries = [f'org.luma.CompactFixture{index:02}.desktop' for index in range(12)]
    for index, identity in enumerate(entries):
        cmd = ([ROOT/'.local/venv/bin/python', ROOT/'tests/clients/launcher_probe.py', 'compact-last']
               if identity == entries[-1] else ['/bin/true'])
        name = f'{query} {index:02}'
        if short_output and index == len(entries) - 1:
            name = f'{query} fixture opens the original document'
        install_fixture_entry(run/'data', identity, name, cmd, visible=True,
                              app_ids=[APP_ID] if identity == entries[-1] else ())

    def shell():
        return helpers.read(run/'shell-state.json')

    def dock():
        return next((window for window in desk.state()['windows'] if window.get('shell_panel') == 'dock'
                     and window['visible'] and window['buffer']), None)

    def popup():
        return desk.control.request('metrics').get('shell_popup_geometry')

    def request_resize(width, height):
        if desk.remote and not right_dock:
            desk.remote.configure_output(width, height, 1)
        else:
            subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), str(width), str(height)],
                           env=desk.env, check=True, timeout=5)

    def wait_for_resize(width, height):
        def resized():
            outputs = desk.state()['outputs']
            primary = outputs[0]
            return (len(outputs) == output_count
                    and (primary['width'], primary['height']) == (width//output_count, height)
                    and primary['configuration_id'] == primary['presented_configuration_id']
                    and shell().get('top_panel', {}).get('width') == width//output_count)

        wait(resized, 'the private output presents the new size')

    def resize(width, height):
        request_resize(width, height)
        wait_for_resize(width, height)

    def output_topology():
        return [(out['name'], out['scale'], out['rotation']) for out in desk.state()['outputs']]

    def open_launcher(*, keyboard=False):
        if keyboard:
            desk.send('key', 'Super_L+F6')
            wait(lambda: (view := shell()['switcher_ui'])['root_focused'] and view['dock_focus'] == 'launcher',
                 'the actual Launcher button receives Dock keyboard focus')
            desk.send('key', 'space')
        else:
            opener = wait(lambda: shell().get('switcher_ui', {}).get('buttons', {}).get('launcher'), 'real Dock Launcher')
            desk.click(wait(dock, 'the Dock is visible'), opener)
        wait(lambda: shell()['switcher_ui']['catalog_popup_native_focused'], 'the actual launcher receives focus')
        return wait(lambda: box if (box := popup()) and box['width'] > 0 and box['height'] > 0 else None,
                    'the actual launcher popup has a nonempty geometry')

    def search():
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', query)
        wait(lambda: [row['desktop_id'] for row in shell()['filtered_catalog']] == entries,
             'all twelve actual catalog results are shown')

    def bounds(label, width, *, size=None):
        def settled():
            box = popup()
            tray = dock()
            if box and tray:
                height = desk.state()['outputs'][0]['height']
                gap = tray['x'] - box['x'] - box['width'] if right_dock else tray['y'] - box['y'] - box['height']
                evidence[label] = dict(popup=box, dock_top=tray['y'], dock_gap=gap)
                below = height if right_dock else tray['y']
                if (0 <= box['x'] < box['x']+box['width'] <= width
                        and 28 <= box['y'] < box['y']+box['height'] <= below
                        and (not right_dock or gap == 8)
                        and (size is None or (box['width'], box['height']) == size)):
                    return box
        return wait(settled, label, 3)

    def focused_result(index, *, opening=None):
        def selected():
            view = shell()['switcher_ui']['catalog_actions']
            if (view['opening'] and (opening is None or view['opening'] == opening)
                    and view['result_desktop_id'] == entries[index] and view['result_focused']
                    and view['result_in_view'] and view['result_popup_geometry']):
                return view

        return wait(selected, f'catalog result {index + 1} has actual focus and is fully visible')

    def capture_selection(box, row, path):
        colors = helpers.read(ROOT/'ui/tokens.json')['colors']['light']
        selection = tuple(bytes.fromhex(colors['selection'].removeprefix('#')))
        point = (round(box['x'] + row['x'] + 4), round(box['y'] + row['y'] + row['height']/2))

        def selected_frame():
            frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            return frame if frame.getpixel(point)[:3] == selection else None

        wait(selected_frame, 'the selected row is painted before capturing the result').save(path)
        return dict(point=point, rgb=selection)

    def visible_heading(text, width, *, with_back=False):
        def ready():
            heading = shell()['switcher_ui']['catalog_actions']['heading']
            if not heading or heading['text'] != text or not heading['geometry']['visible']:
                return None
            evidence.setdefault('headings', {})[text] = heading
            title, close, back = heading['geometry'], heading['close'], heading['back']
            if (not heading['truncated'] and 1 <= heading['lines'] <= 2
                    and close['visible'] and close['enabled'] and back['visible'] == with_back
                    and 0 <= title['x'] < title['x'] + title['width'] <= close['x']
                    and close['x'] + close['width'] <= width
                    and (not with_back or back['x'] + back['width'] <= title['x'])):
                return heading

        return wait(ready, f'{text} fits in the popup without overlapping its controls')

    def press_and_page(expected, opening):
        desk.send('keydown', 'Return')
        try:
            wait(lambda: shell()['launch_actions']['presses'] == 1, 'Return arms exactly one catalog launch')
            desk.send('key', 'Page_Down')
            selected = focused_result(expected, opening=opening)
            wait(lambda: shell()['launch_actions']['presses'] == 0, 'paging revokes the held launch')
        finally:
            desk.send('keyup', 'Return')
        launches = helpers.read(run/'application-service-state.json')['launches']
        assert not any(launch['desktop_id'] in entries for launch in launches)
        return selected

    def resize_with_held_return(size):
        desk.send('keydown', 'Return')
        try:
            wait(lambda: shell()['launch_actions']['presses'] == 1, 'Return arms a launch before resizing')
            resize(*size)
            fitted = bounds('compact_live', size[0]//output_count)
            wait(lambda: shell()['launch_actions']['presses'] == 0,
                 'the resized Launcher revokes held Return before key release', 3)
        finally:
            desk.send('keyup', 'Return')
        launches = helpers.read(run/'application-service-state.json')['launches']
        assert not any(launch['desktop_id'] in entries for launch in launches)
        return fitted

    def resize_with_release_before_shell(size, popup_size):
        key = 'KP_Enter'
        key_released = False
        desk.send('keydown', key)
        try:
            armed = wait(lambda: (actions if (actions := shell()['launch_actions'])['presses'] == 1 else None),
                         'keypad Enter arms a launch before pausing Shell')
            before = desk.control.request('metrics')
            press = before['shell_input']['last']
            assert before['keyboard_pressed_count'] == 1 and (press['kind'], press['code'], press['state']) == ('key', 96, 1)
            shell_pid = desk.session['shell_pid']
            assert before['shell_registration']['pid'] == shell_pid
            shell_stat = Path('/proc', str(shell_pid), 'stat')
            descriptor = os.pidfd_open(shell_pid)
            try:
                pause_started = time.monotonic()
                signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
                wait(lambda: shell_stat.read_text().rsplit(') ', 1)[1].startswith('T '), 'the private Shell stops', 2)
                request_resize(*size)

                def core_resized():
                    outputs = desk.state()['outputs']
                    return (len(outputs), outputs[0]['width'], outputs[0]['height']) == (
                        output_count, size[0]//output_count, size[1])

                wait(core_resized, 'Core applies the size while Shell is stopped', 2)
                resized = desk.control.request('metrics')
                assert resized['shell_popup_geometry'] and resized['keyboard_pressed_count'] == 1
                assert resized['shell_input']['revoked'] > before['shell_input']['revoked']
                assert resized['shell_input']['last'] != press
                desk.send('keyup', key)
                key_released = True

                def released_at_core():
                    metrics = desk.control.request('metrics')
                    if not metrics['keyboard_pressed_count'] and not metrics['shell_input']['held_gestures']:
                        return metrics

                released = wait(released_at_core, 'Core receives the physical release while Shell is stopped', 2)
                assert released['shell_registration'] == before['shell_registration']
                assert shell_stat.read_text().rsplit(') ', 1)[1].startswith('T ')
                assert released['shell_popup_geometry'] and shell()['launch_actions']['presses'] == 1
                assert released['shell_input']['issued'] == resized['shell_input']['issued']
                evidence['release_before_shell'] = dict(
                    shell_pid=shell_pid, registration=before['shell_registration']['generation'], press=press,
                    output=list(size), revoked_before=before['shell_input']['revoked'],
                    revoked_after=resized['shell_input']['revoked'], issued=resized['shell_input']['issued'],
                    issued_after_release=released['shell_input']['issued'],
                    shell_stopped_at_release=True, paused_ms=round((time.monotonic() - pause_started) * 1000),
                    last_launch_before=armed['last'])
            finally:
                try:
                    signal.pidfd_send_signal(descriptor, signal.SIGCONT)
                finally:
                    os.close(descriptor)
        finally:
            if not key_released:
                desk.send('keyup', key)
        wait_for_resize(*size)
        popup_box = bounds('compact_live_again', size[0]//output_count, size=popup_size)
        wait(lambda: shell()['launch_actions']['presses'] == 0, 'the resumed Shell clears the old keypad confirmation')
        launches = helpers.read(run/'application-service-state.json')['launches']
        assert not any(launch['desktop_id'] in entries for launch in launches)
        return popup_box

    resize(*wide)
    note = desk.open_app('Notes', 'org.luma.Probe', desktop_id='org.luma.Notes.desktop')
    if right_dock:
        appearance = run/'config/luma/appearance.json'
        appearance.parent.mkdir(mode=0o700, exist_ok=True)
        write_private_json(appearance, dict(version=1, scheme='light', dock_position='right'))
        wait(lambda: desk.state()['dock_position'] == shell()['state']['dock_position'] == 'right',
             'Core and Shell apply the right Dock preference')
    first = open_launcher(keyboard=right_dock)
    if right_dock:
        first = bounds('right_dock_wide', wide[0]//output_count)
    assert first['width'] == 480, first
    search()
    # The retained Notes query can open a single-row popup. Compare the
    # twelve-result layout before and after resizing, not two different queries.
    first = bounds('wide_results', wide[0]//output_count, size=(480, 484))
    desk.send('key', 'Down')
    first_result = focused_result(0)
    opening = first_result['opening']
    if dual_output:
        original_topology = output_topology()
        desk.send('key', 'End')
        focused_result(len(entries) - 1, opening=opening)
        wait(lambda: desk.control.request('metrics')['keyboard_pressed_count'] == 0,
             'End has reached Core and been released before the ordinary resize')
        resize(*narrow)
        bounds('dual_no_held', narrow[0]//output_count)
        focused_result(len(entries) - 1, opening=opening)
        assert shell()['catalog_query'] == query and output_topology() == original_topology
        resize(*wide)
        bounds('dual_no_held_wide', wide[0]//output_count, size=(first['width'], first['height']))
        focused_result(len(entries) - 1, opening=opening)
        desk.send('key', 'Home')
        first_result = focused_result(0, opening=opening)
        evidence['dual_topology'] = original_topology
        record('the same Launcher follows an ordinary dual-output resize without losing its selection')
    desk.send('key', 'Down')
    second_result = focused_result(1, opening=opening)
    first_row = first_result['result_popup_geometry']
    stride = second_result['result_popup_geometry']['y'] - first_row['y']
    gap = stride - first_row['height']
    wide_step = int((first_result['result_viewport']['height'] + gap) // stride)
    assert gap >= 0 and 1 < wide_step < len(entries), (gap, wide_step)
    desk.send('key', 'Home')
    focused_result(0, opening=opening)
    destination = press_and_page(wide_step, opening)
    desk.send('key', 'Page_Up')
    focused_result(0, opening=opening)
    evidence['wide_paging'] = dict(step=wide_step, start=first_result, end=destination)
    record('wide Launcher pages by the visible results and revokes the held activation')
    desk.send('key', 'End')
    focused_result(len(entries) - 1, opening=opening)
    compact = resize_with_held_return(narrow)
    assert compact['height'] < first['height'] and shell()['catalog_query'] == query
    assert shell()['switcher_ui']['catalog_actions']['opening'] == opening
    if right_dock:
        visible_heading('Applications', compact['width'])
    record('shrinking keeps the result and query and retires its held Return')
    if check_retry_hint:
        wait(lambda: shell()['switcher_ui']['catalog_actions']['search_status'] == 'Press Enter again to open',
             'a cancelled confirmation explains how to retry')
        record('the resized Launcher asks for fresh confirmation without launching')

    def last_result():
        view = shell()['switcher_ui']['catalog_actions']
        row = view['result']
        if (not row or view.get('result_desktop_id') != entries[-1]
                or view['opening'] != opening):
            return None
        evidence['last_result'] = dict(row=row, title=view['result_title'], in_view=view['result_in_view'],
                                       viewport=view.get('result_viewport'), focused=view.get('result_focused'))
        box = view['result_popup_geometry']
        title = view['result_title']
        lines = title['lines']
        title_fits = 1 <= lines <= 2 if right_dock else lines == (1 if desk.remote else 2)
        action, heading = title['action'], title['geometry']
        action_fits = (not right_dock or (action['visible'] and action['y'] >= heading['y'] + heading['height']
                       and row['x'] <= action['x'] and action['x'] + action['width'] <= row['x'] + row['width']
                       and action['y'] + action['height'] <= row['y'] + row['height']))
        if (box and 0 <= box['x'] < box['x'] + box['width'] <= compact['width']
                and 0 <= box['y'] < box['y'] + box['height'] <= compact['height']
                and view['result_in_view'] and title_fits and action_fits
                and not title['truncated'] and view.get('result_focused', True)):
            return box

    row = wait(last_result, 'the last result is fully visible with an untruncated title')
    record('the last result retains its full title and focus in the compact list')
    press_and_page(len(entries) - 1, opening)
    desk.send('key', 'Home')
    compact_first = focused_result(0, opening=opening)
    compact_stride = compact_first['result_popup_geometry']['height'] + gap
    compact_step = max(1, int((compact_first['result_viewport']['height'] + gap) // compact_stride))
    assert compact_step < wide_step, (compact_step, wide_step)
    desk.send('key', 'Page_Down')
    destination = focused_result(compact_step, opening=opening)
    desk.send('key', 'Page_Up')
    focused_result(0, opening=opening)
    evidence['compact_paging'] = dict(step=compact_step, start=compact_first, end=destination)
    desk.send('key', 'End')
    row = wait(last_result, 'the final result remains fully visible after paging')
    record('resized Launcher pages by the compact viewport and revokes held activation at the end')
    if short_output:
        def first_result_with_detail():
            view = shell()['switcher_ui']['catalog_actions']
            if (view['opening'] == opening and view['result_desktop_id'] == entries[0]
                    and view['result_focused'] and view['result_in_view']
                    and view['result_title']['detail']['visible']):
                return view

        desk.send('key', 'Home')
        wait(first_result_with_detail, 'a shorter application result still shows its detail line')
        desk.send('key', 'End')
        row = wait(last_result, 'End brings the original full two-line result back into view')
        desk.send('key', 'Right')
        wait(lambda: (view := shell()['switcher_ui']['catalog_actions'])['opening'] == opening
             and view['desktop_id'] == entries[-1] and view['pin_button']['focused'],
             'the original compact result opens its own Actions page')
        desk.send('key', 'Left')
        row = wait(last_result, 'Back returns to the original visible result on the same short screen')
        assert shell()['catalog_query'] == query
        record('the short app list retains details and returns from Actions to the same selected result')
    resize(*wide)
    bounds('wide_live', wide[0]//output_count, size=(first['width'], first['height']))
    focused_result(len(entries) - 1, opening=opening)
    assert shell()['catalog_query'] == query
    desk.send('key', 'Shift_L+Tab')
    wait(lambda: shell()['switcher_ui']['catalog_actions']['search_focused'],
         'the original search field regains keyboard focus before resizing')
    compact = resize_with_release_before_shell(narrow, (compact['width'], compact['height']))
    assert shell()['switcher_ui']['catalog_actions']['search_focused'] and shell()['catalog_query'] == query
    desk.send('key', 'Tab')
    row = wait(last_result, 'the original result still fits after narrowing again')
    recovered = shell()
    actions = recovered['switcher_ui']['catalog_actions']
    outcome = dict(feedback=actions['error'], stage=actions.get('confirmation_stage'),
                   launch=recovered['launch_actions']['last'])
    evidence['release_before_shell']['outcome'] = outcome
    # A queued release can reach Qt before its resize. In that order Core
    # has already revoked the receipt, so Shell must explain the expiry.
    if outcome['stage'] == 'release_unavailable':
        assert outcome['feedback'] == 'Confirmation expired. Select the result again.', outcome
    else:
        assert not outcome['feedback'], outcome
    assert outcome['launch'] == evidence['release_before_shell']['last_launch_before'], outcome
    record('the queued keypad release cannot launch and the resumed Shell keeps the original selection')
    if not desk.remote:
        shot = run/'compact-launcher.png'
        if right_dock:
            evidence['painted_selection'] = capture_selection(compact, row, shot)
        else:
            capture(desk.session['display'], desk.session['xauthority'], shot, desk.session['host_window'])
        evidence['screenshot'] = str(shot.relative_to(ROOT))
    if desk.remote:
        desk.send('key', 'Return')
    else:
        desk.send('mousemove', round(compact['x'] + row['x'] + row['width']/2),
                  round(compact['y'] + row['y'] + row['height']/2), 'click', 1)
    window = wait(lambda: desk.window(APP_ID), 'the last scrolled launch target maps')
    launches = helpers.read(run/'application-service-state.json')['launches']
    launch, = [item for item in launches if item['desktop_id'] in entries]
    assert launch['desktop_id'] == entries[-1] and launch['pid'] == window['pid']
    wait(lambda: desk.window(APP_ID)['active'] and not popup(), 'the launched app receives focus as the popup closes')
    record('the final result launches its original app through real input')

    if (short_output or right_dock) and not desk.remote:
        open_launcher(keyboard=True)
        desk.send('key', 'ctrl+a')
        typed = query + ' 00'
        desk.send('type', '--clearmodifiers', typed)

        def typed_result():
            state = shell()
            view = state['switcher_ui']['catalog_actions']
            if (state['catalog_query'] == typed and view['search_focused'] and view['result_desktop_id'] == entries[0]
                    and view['result_in_view'] and view['result_popup_geometry'] and view['opening']
                    and view['clear_search'] and view['clear_search']['visible']):
                return view

        view = wait(typed_result, 'the compact search field exposes Clear while typing')
        box = bounds('compact_search', narrow[0]//output_count)
        clear, close = view['clear_search'], view['heading']['close']
        assert close['visible'] and (clear['x'] + clear['width'] <= close['x']
                                     or close['y'] + close['height'] <= clear['y'])
        evidence['typed_selection'] = capture_selection(box, view['result_popup_geometry'], run/'typed-search.png')

        def cleared():
            state = shell()
            current = state['switcher_ui']['catalog_actions']
            return (state['launch_actions']['presses'] == 0 and current['opening'] == view['opening']
                    and current['search_focused'] and not state['catalog_query'] and not current['clear_search']['visible'])

        desk.send('keydown', 'Return')
        try:
            wait(lambda: shell()['launch_actions']['presses'] == 1, 'Return arms the typed result')
            desk.send('mousemove', *(round(box[k] + clear[k] + clear[size]/2)
                                     for k, size in (('x', 'width'), ('y', 'height'))), 'click', 1)
            wait(cleared, 'Clear cancels held Return and empties the same focused field')
        finally:
            desk.send('keyup', 'Return')
        desk.send('key', 'Escape')
        wait(lambda: not popup() and (ui := shell()['switcher_ui'])['root_focused']
             and ui['dock_focus'] == 'launcher', 'Escape returns to the original Dock button')
        desk.send('key', 'Escape')
        wait(lambda: desk.window(APP_ID)['active'], 'leaving the Dock restores the launched app')
        launches = helpers.read(run/'application-service-state.json')['launches']
        assert [item['desktop_id'] for item in launches if item['desktop_id'] in entries] == [entries[-1]]
        record('compact search highlights the typed result and Clear cancels Return without losing focus')

    resize(*wide)
    open_launcher()
    assert bounds('wide_reopened', wide[0]//output_count)['width'] == 480
    desk.send('key', 'Escape')
    wait(lambda: not popup() and desk.window(APP_ID)['id'] == window['id'] and desk.window(APP_ID)['active'],
         'Escape after expansion returns to the launched window')
    assert any(row['id'] == note['id'] for row in desk.state()['windows'])
    record('after expansion the launcher regains its standard width and returns to the original focused window')
    open_launcher()
    desk.send('keydown', 'Shift_L')
    try:
        wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys'] == 1,
             'the modifier is physically held in the Launcher')
        resize(*narrow)
        wait(lambda: not popup() and desk.window(APP_ID)['active'],
             'resizing while holding a modifier closes Launcher and restores the original application')
    finally:
        desk.send('keyup', 'Shift_L')
    assert desk.window(APP_ID)['id'] == window['id']
    record('resizing with an unrelated held key still restores the original application')
    if right_dock:
        open_launcher()
        compact = bounds('right_dock_headings', narrow[0]//output_count, size=(compact['width'], compact['height']))
        opening = wait(lambda: shell()['switcher_ui']['catalog_actions']['opening'], 'the compact Launcher opening')
        for marker, title in (('?', 'Search Files'), ('??', 'Search File Contents'), ('>', 'Desktop Actions')):
            desk.send('key', 'ctrl+a')
            desk.send('type', '--clearmodifiers', marker)
            visible_heading(title, compact['width'])
            view = shell()['switcher_ui']['catalog_actions']
            assert view['opening'] == opening and view['search_focused']
        search()
        desk.send('key', 'Down', 'End')
        focused_result(len(entries) - 1, opening=opening)
        desk.send('key', 'Right')
        actions = visible_heading(f'{query} 11', compact['width'], with_back=True)
        assert shell()['switcher_ui']['catalog_actions']['opening'] == opening
        if desk.remote:
            desk.send('key', 'Left')
        else:
            back = actions['back']
            desk.send('mousemove', round(compact['x'] + back['x'] + back['width']/2),
                      round(compact['y'] + back['y'] + back['height']/2), 'click', 1)
        heading = visible_heading('Applications', compact['width'])
        focused_result(len(entries) - 1, opening=opening)
        close = heading['close']
        desk.send('mousemove', round(compact['x'] + close['x'] + close['width']/2),
                  round(compact['y'] + close['y'] + close['height']/2), 'click', 1)
        wait(lambda: not popup() and desk.window(APP_ID)['active'], 'closing the compact heading restores the app')
        record('compact headings identify file, desktop and application actions in the same popup')
    if dual_output:
        open_launcher()
        desk.send('key', 'Down', 'End')
        focused_result(len(entries) - 1)
        desk.send('keydown', 'Return')
        try:
            wait(lambda: shell()['launch_actions']['presses'] == 1, 'Return is armed before the secondary disconnects')
            reply = (desk.remote.set_secondary_connected(False) if desk.remote else
                     desk.control.request('set_virtual_secondary_connected', connected=False))
            assert reply['status'] == 'accepted'
            wait(lambda: len(desk.state()['outputs']) == 1 and not popup()
                 and shell()['launch_actions']['presses'] == 0 and desk.window(APP_ID)['active'],
                 'disconnecting the secondary while Return is held restores the original app')
        finally:
            desk.send('keyup', 'Return')
        assert desk.window(APP_ID)['id'] == window['id']
        record('a topology change while confirming dismisses the old Launcher and restores the original window')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--dark', action='store_true', help='test dark desktop menus')
    parser.add_argument('--contrast', action='store_true', help='test high-contrast desktop menus')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--ime-panel', action='store_true', help='compose Chinese in menu bar Search')
    modes.add_argument('--ime', action='store_true', help='compose Chinese in the Dock search field')
    modes.add_argument('--panel-placement', action='store_true', help='check same-name apps beside both side Docks')
    modes.add_argument('--menu-bar', action='store_true', help='launch via menu bar Search then reopen via Dock')
    modes.add_argument('--compact', action='store_true', help='keep the focused Launcher through a mixed-scale dual-output resize')
    modes.add_argument('--live-resize', action='store_true')
    modes.add_argument('--short-output', action='store_true', help='resize the live Launcher and return from Actions on a 320x240 native output')
    parser.add_argument('--right-dock', action='store_true', help='check the Launcher beside the right Dock during dual-output resize')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--check-retry-hint', action='store_true',
                        help='require the retry hint when testing a resized installed Launcher')
    args = parser.parse_args()
    if args.check_retry_hint and not (args.compact or args.live_resize or args.short_output):
        parser.error('--check-retry-hint requires a resize scenario')
    if (args.dark or args.contrast) and (not args.menu_bar or args.installed_bundle):
        parser.error('--dark or --contrast requires a worktree --menu-bar run')
    if args.panel_placement and args.installed_bundle:
        parser.error('--panel-placement checks worktree search diagnostics')
    if args.right_dock and not args.compact:
        parser.error('--right-dock requires --compact')
    base = ROOT/'.local/verification'/f'launcher-search-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    sources = [Path(__file__), ROOT/'shell/main.py', ROOT/'shell/popup_authority.py', ROOT/'shell/Shell.qml', ROOT/'scripts/desktop_catalog.py',
               ROOT/'scripts/application_model.py', ROOT/'scripts/application_service.py', ROOT/'scripts/run-session.py',
               ROOT/'scripts/validation_remote.py', ROOT/'scripts/verify-session-profile.py', ROOT/'scripts/capture.py',
               ROOT/'tests/clients/launcher_probe.py', ROOT/'shell/catalog_search.py', ROOT/'scripts/launcher_pinyin.py',
               ROOT/'shell/search-requirements.txt', ROOT/'shell/TopPanel.qml', ROOT/'shell/WorkspaceMenu.qml', ROOT/'shell/PanelSymbol.qml', ROOT/'shell/MenuShortcutLabel.qml', ROOT/'files/Files.qml', ROOT/'files/main.py', ROOT/'files/scan.py', ROOT/'scripts/standard_folders.py',
               ROOT/'ui/Luma/ShortcutLabel.qml', ROOT/'ui/Luma/SubmenuChevron.qml',
               ROOT/'shell/SystemMenuSymbol.qml', ROOT/'shell/WorkspaceSymbol.qml', ROOT/'shell/SymbolShape.qml',
               ROOT/'shell/dock_trash.py', ROOT/'files/trash_monitor.py', ROOT/'src/luma/files/mounts.py', ROOT/'ui/tokens.json']
    hashes = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sources if p.exists()}
    live_resize = args.live_resize or args.short_output
    result = dict(passed=False, checks=[], source_sha256=hashes, high_contrast=args.contrast, dark=args.dark,
                  layout='ime-panel' if args.ime_panel else 'panel-placement' if args.panel_placement else 'menu-bar' if args.menu_bar else 'short-output' if args.short_output else 'live-resize' if args.live_resize
                  else 'compact' if args.compact else 'standard', compact={} if args.compact or live_resize else None,
                  input_mode='authenticated RFB' if args.remote_input else 'native XTEST', right_dock=args.right_dock)
    paths = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in paths]

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        locale = dict(LC_ALL='', LC_MESSAGES='fr_CA.UTF-8', LANG='C.UTF-8', XDG_DATA_DIRS=str(base/'system-data'))
        product, bundle, launch = ROOT, None, helpers.launch
        if args.installed_bundle:
            product, bundle, launch = helpers.installed_launch(*args.installed_bundle)
            result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
        flags = ('--profile', bundle['profile'] if bundle else args.profile)
        if args.ime or args.ime_panel:
            flags += ('--with-ime',)
        if args.compact:
            flags += ('--with-virtual-dual-output', '--virtual-secondary-scale', '1.25')
        with launch(run, home, None, remote=args.remote_input, demo=False, extra_env=locale,
                    extra_args=flags) as (_, session):
            if bundle:
                assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                    product/'target'/bundle['profile']/'luma-compositor')
            result['shell_sha256'] = hashlib.sha256((product/'shell/Shell.qml').read_bytes()).hexdigest()
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = helpers.Desktop(run, session, control, remote)
                    if args.ime or args.ime_panel:
                        exercise_ime(desk, record, args.ime_panel, bool(bundle))
                    elif args.panel_placement:
                        exercise_panel_placement(desk, record)
                    elif args.compact or live_resize:
                        exercise_compact(desk, record, result['compact'], dual_output=args.compact,
                                         short_output=args.short_output, right_dock=args.right_dock,
                                         check_retry_hint=not bundle or args.check_retry_hint)
                    else:
                        exercise(desk, record, args.menu_bar, installed=bool(bundle), contrast=args.contrast, dark=args.dark)
                finally:
                    if remote:
                        remote.close(control)
        assert [path_identity(path) for path in paths] == before
        record('isolated session cleans up and the reference display stays intact')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
