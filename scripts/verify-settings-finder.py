#!/usr/bin/env python3
"""Find Settings pages and controls through real input or native accessibility."""
import argparse
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
import time

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from validation import path_identity, upstream_qt_mappings, wait
from validation_orca import OrcaSpeech
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))
APP_ID = 'org.luma.Settings'


def exercise_file_type_actions(desk, actor, record):
    def state():
        return SESSION['read'](desk.run / 'display-settings.json')

    def type_query(mime):
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', mime)

    field_name = 'Search default application types'
    # The preceding action leaves one settings result, Web links, in this field.
    # Let its pending description arrive before observing edits to the new query.
    one_match = '1 matching type.'
    field = wait(lambda: search if (search := actor.find(field_name, 'text', focused=True))
                 and search['description'] == one_match else None,
                 'the previous MIME filter finishes announcing before the next edit')
    previous_events = actor.request('events')
    checkpoint = previous_events[-1]['sequence'] if previous_events else 0
    type_query('image/jpeg')
    wait(lambda: state()['defaults']['query'] == 'image/jpeg', 'MIME query is committed before leaving')
    desk.send('key', 'ctrl+f')
    wait(lambda: (report := state())['defaults']['query'] == 'image/jpeg'
         and report['ui']['finder']['field']['focused'], 'leaving the MIME filter after editing the query')
    time.sleep(1.4)  # Longer than the result description debounce.
    changed = [event for event in actor.request('events', after=checkpoint)
               if event['sender'] == field['service'] and event['path'] == field['path']
               and event['member'] == 'PropertyChange' and event['args'][0] == 'accessible-description'
               and event['args'][3]]
    assert not changed, changed
    record('leaving the file type field cancels a pending AT-SPI description')

    desk.send('type', '--clearmodifiers', '--', 'mime handler')
    wait(lambda: state()['ui']['finder']['names'] == ['Default Applications'], 'returning to Default Applications')
    desk.send('key', 'Return')
    wait(lambda: (search := actor.find(field_name, 'text', focused=True))
         and search['description'] == one_match,
         'the original query is described again after returning to the field')
    record('returning to the file type field restores the description for the current query')

    type_query('image/png')
    entries = wait(lambda: model['filtered_types'] if (model := state()['defaults'])['query'] == 'image/png'
                   and len(model['filtered_types']) == 1 else None, 'one PNG file type result')
    name = f"{entries[0]['label']}, {entries[0]['mime_type']}"
    previous = state()['defaults']['generation']
    actor.press(name, 'list item')
    wait(lambda: (report := state())['defaults']['mime_type'] == 'image/png'
         and report['defaults']['generation'] > previous and report['defaults']['last']['command'] == 'describe'
         and report['ui']['defaults']['list']['focused'],
         'AT-SPI Press selects the PNG result and focuses the list')
    actor.node(name, 'list item', selected=True)
    record('AT-SPI Press activates a MIME result from the search field')


def exercise_file_types(desk, orca, record):
    report = desk.run / 'display-settings.json'

    def current():
        return SESSION['read'](report)

    desk.send('key', 'ctrl+f')
    wait(lambda: current()['ui']['finder']['field']['focused'], 'global Settings search is focused')
    desk.send('type', '--clearmodifiers', '--', 'file type association')
    wait(lambda: current()['ui']['finder']['names'] == ['Default Applications'], 'default applications result')
    desk.send('key', 'Return')
    wait(lambda: (state := current())['ui']['section'] == 'applications'
         and state['ui']['defaults']['search']['focused'], 'file type search is focused')

    def results(query, populated):
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', query)
        model = wait(lambda: model if (model := current()['defaults'])['query'] == query
                     and bool(model['filtered_types']) == populated else None,
                     'file type filter reflects ' + query)
        return model['filtered_types']

    checkpoint = orca.checkpoint()
    entries = results('image/', populated=True)
    assert len(entries) > 1
    assert current()['ui']['defaults']['search']['focused']
    summary = f'{len(entries)} matching types.'
    record('Orca speaks the number of matching file types without moving focus',
           speech=orca.hear(checkpoint, summary))

    accessible = runpy.run_path(str(ROOT / 'scripts/verify-shell-accessibility.py'))['Accessibility']
    actor = accessible(desk.session, desk.run)
    try:
        settings = desk.window(APP_ID)
        wait(lambda: actor.request('retarget', pid=settings['pid']), 'accessible Settings process')
        search = actor.node('Search default application types', 'text', focused=True)
        assert search['description'] == summary
        record('the original focused search field exposes the result count on AT-SPI', count=len(entries))
    finally:
        actor.close()

    for position, entry in enumerate(entries[:2], start=1):
        checkpoint = orca.checkpoint()
        desk.send('key', 'Down')
        wait(lambda: (state := current())['defaults']['mime_type'] == entry['mime_type']
             and state['ui']['defaults']['type_index'] == position - 1
             and state['ui']['defaults']['list']['focused'], 'keyboard selects the actual MIME type')
        name = f"{entry['label']}, {entry['mime_type']}"
        record('Orca reads the selected type and its position',
               speech=orca.hear(checkpoint, f'{name}. {position} of {len(entries)}'))

    checkpoint = orca.checkpoint()
    desk.send('key', 'shift+Tab')
    wait(lambda: current()['ui']['defaults']['search']['focused'], 'Shift+Tab returns to the file type filter')
    orca.hear(checkpoint, 'Search default application types')
    checkpoint = orca.checkpoint()
    results('zzzz-no-luma-file-type', populated=False)
    record('Orca speaks when no file types match', speech=orca.hear(checkpoint, 'No matching types.'))


def exercise_menu(desk, args, record):
    translations = {'File': '文件', 'View': '显示', 'Close Window': '关闭窗口',
                    'Displays': '显示器', 'Appearance': '外观', 'Find a Setting': '搜索设置',
                    'Wallpaper': '墙纸', 'Battery': '电池', 'Desktop Widgets': '桌面小组件',
                    'Usage Time': '使用时间'}
    def localized(text):
        return translations[text] if args.chinese and text else text

    app = desk.open_app('System Settings', APP_ID)
    bar = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'menu_bar')

    def menu():
        return SESSION['read'](desk.run/'shell-state.json')['top_panel']['application_menu']

    def ui():
        return SESSION['read'](desk.run/'display-settings.json').get('ui', {})

    def exported():
        current = menu()
        if current.get('window') == str(app['id']) and [h['label'] for h in current['headers']] == [localized('File'), localized('View')]:
            return current

    def select(title, label, current):
        title, label, current = map(localized, (title, label, current))
        wait(lambda: ui().get('native_focused') and not menu()['opened'], 'Settings regains native focus')
        # A section change and its exported check mark arrive over different
        # channels. Do not press a menu whose previous revision is still live.
        def current_page():
            page = exported()
            if page and len(page['entries']) == 2:
                checked = [r['label'] for r in page['entries'][1]['children'] if r.get('checked')]
                if checked == ([current] if current else []):
                    return page
        page = wait(current_page, 'Settings exports the current section before opening '+title)
        desk.click(bar, next(h for h in page['headers'] if h['label'] == title))
        try:
            page = wait(lambda: m if (m := menu())['opened'] and m['title'] == title and m['focused']
                        and m['depth'] == 1 and not m['preparing'] and m['selection'] >= 0 else None,
                        title+' opens with native focus')
        except AssertionError:
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'settings-menu-failed.png',
                    desk.session['host_window'])
            (desk.run/'failed-menu.json').write_text(json.dumps(menu(), indent=2))
            raise
        rows = next(group['children'] for group in page['entries'] if group['label'] == title)
        index = next(i for i, row in enumerate(rows) if row['label'] == label)
        desk.send('key', 'Home', *(['Down'] * sum(r['enabled'] for r in rows[:index])))
        wait(lambda: menu()['selection'] == index, label+' receives selection')
        return rows

    if args.chinese:
        wait(lambda: desk.window(APP_ID)['title'] == '系统设置' and ui()['chrome']['displayCaption'] == '显示器'
             and exported(), 'localized window title, section and menu headings')
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'settings-displays.png',
                desk.session['host_window'])
        record('Chinese window title and Displays heading match the localized menu bar')
    rows = select('View', 'Appearance', 'Displays')
    assert rows[0]['shortcut'] == 'Ctrl+F', rows
    assert [r['label'] for r in rows if r.get('checked')] == [localized('Displays')], rows
    assert (localized('Desktop Widgets') in [r['label'] for r in rows]) == args.optionals, rows
    assert (localized('Usage Time') in [r['label'] for r in rows]) == args.optionals, rows
    def painted():
        box = desk.control.request('metrics').get('shell_popup_geometry')
        if not box or box['height'] != len(rows)*28 + 12:
            return None
        frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
        x, y = box['x'], box['y']
        r, _, b = frame.getpixel((x+160, y+76))[:3]
        if b-r < 100:
            return None
        # The magnifier and the current page's check share a column.
        for top in (y+6, y+34):
            icon = frame.crop((x+9, top+4, x+31, top+24)).convert('L')
            if sum(icon.histogram()[:140]) < 6:
                return None
        return frame

    wait(painted, 'all sections fit with current check, search icon and selection').save(desk.run/'settings-view.png')
    desk.send('key', 'Return')
    wait(lambda: ui().get('section') == 'appearance' and not menu()['opened'], 'View opens Appearance')
    if args.chinese:
        for scheme in ('dark', 'light'):
            wait(lambda: ui()['section'] == 'appearance' and ui()['native_focused'] and not menu()['opened'],
                 'Settings has regained input focus before choosing ' + scheme)
            def previews_ready():
                # The remote menu can still cover the previous frame after
                # Settings has already published the new page geometry.
                owner, state = desk.window(APP_ID), ui()
                if not owner or not owner['active'] or not state['native_focused']:
                    return False
                frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
                def center(key):
                    box = state[key]
                    return frame.getpixel((round(owner['x'] + box['x'] + box['width']/2),
                                           round(owner['y'] + box['y'] + box['height']*.4)))[:3]
                return min(center('light')) > 180 and max(center('dark')) < 120
            wait(previews_ready, 'both appearance previews are visible before clicking')
            desk.click(desk.window(APP_ID), ui()[scheme])
            def painted_scheme():
                view = ui()
                if view['scheme'] != scheme or not view['native_focused']:
                    return None
                frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
                box = view['light']
                owner = desk.window(APP_ID)
                pixel = frame.getpixel((round(owner['x'] + box['x'] - 8),
                                        round(owner['y'] + box['y'] + box['height']/2)))
                state = desk.state()
                dock = next(w for w in state['windows'] if w.get('shell_panel') == 'dock' and w['visible'])
                strip = frame.getpixel((dock['x']+8, dock['y']+dock['height']//2))
                bar_pixel = frame.getpixel((frame.width-8, 14))
                if all(max(p[:3]) < 90 if scheme == 'dark' else min(p[:3]) > 215
                       for p in (pixel, strip, bar_pixel)):
                    return frame
            wait(painted_scheme, 'Appearance card follows '+scheme).save(desk.run/('appearance-'+scheme+'.png'))
            if scheme == 'dark' and not args.installed_bundle:
                desk.click(desk.window(APP_ID), ui()['wallpaper_navigation'])
                wait(lambda: ui()['section'] == 'wallpaper' and ui()['wallpaper']['image_ready'],
                     'Wallpaper opens with the dark appearance')
                runpy.run_path(str(ROOT/'scripts/verify-wallpaper.py'))['default_preview'](desk)
                (desk.run/'default-preview.png').replace(desk.run/'wallpaper-dark.png')
                desk.send('key', 'ctrl+bracketleft')
                wait(lambda: ui()['section'] == 'appearance' and ui()['native_focused'],
                     'return to Appearance before restoring light mode')
        record('Chinese Appearance switches to Dark and back to Light')
    rows = select('View', 'Appearance', 'Appearance')
    assert [r['label'] for r in rows if r.get('checked')] == [localized('Appearance')], rows
    desk.send('key', 'Return')
    wait(lambda: not menu()['opened'], 'reselecting the current page closes View')
    rows = select('View', 'Find a Setting', 'Appearance')
    assert [r['label'] for r in rows if r.get('checked')] == [localized('Appearance')], rows
    desk.send('key', 'Return')
    wait(lambda: ui()['finder']['field']['focused'], 'View focuses the native Settings search field')
    desk.send('type', '--clearmodifiers', '--', 'wallpaper')
    wait(lambda: ui()['finder']['query'] == 'wallpaper', 'search accepts real keyboard input')
    wait(lambda: ui()['finder']['names'][0:1] == [localized('Wallpaper')], 'English query finds the localized Wallpaper page')
    rows = select('View', 'Wallpaper', None)
    assert not any(r.get('checked') for r in rows), rows
    desk.send('key', 'Return')
    wait(lambda: ui()['section'] == 'wallpaper' and not ui()['finder']['query'], 'switching pages clears search')
    record('View follows available sections, preserves the selected page and switches from live search')
    wait(lambda: ui()['chrome']['displayCaption'] == localized('Wallpaper') and ui()['native_focused'],
         'Wallpaper heading replaces the search caption')
    if not args.installed_bundle:
        def history_page(key, back, forward):
            return wait(lambda: state if (state := ui())['section'] == key and state['history_visible']
                        and not state['history_open'] and state['history_back']['enabled'] == back
                        and state['history_forward']['enabled'] == forward else None,
                        'Settings history at ' + key)

        state = history_page('wallpaper', True, False)
        desk.send('mousemove', *desk.hit_point(desk.window(APP_ID), state['displays_navigation']))
        # Standard RFB has only eight pointer bits, so Forward travels as a key.
        gestures = [(('click', 8), ('key', 'XF86Forward') if desk.remote else ('click', 9)),
                    (('key', 'alt+Left'), ('key', 'alt+Right'))]
        if not desk.remote:
            gestures.append((('key', 'XF86Back'), ('key', 'XF86Forward')))
        for back, forward in gestures:
            desk.send(*back)
            history_page('appearance', True, True)
            desk.send(*forward)
            state = history_page('wallpaper', True, False)
        record('side buttons, Alt arrows and browser keys traverse the same Settings history')
        desk.click(desk.window(APP_ID), state['history_back'])
        state = history_page('appearance', True, True)
        desk.click(desk.window(APP_ID), state['history_forward'])
        state = history_page('wallpaper', True, False)
        desk.send('mousemove', *desk.hit_point(desk.window(APP_ID), state['history_back']), 'mousedown', 1)
        try:
            wait(lambda: ui()['history_open'], 'holding Back opens the list of recent sections')
            x, y = desk.hit_point(desk.window(APP_ID), state['history_back'])
            desk.send('mousemove', x + 30, y + 68)
            time.sleep(.2)
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'settings-history.png',
                    desk.session['host_window'])
        finally:
            desk.send('mouseup', 1)
        history_page('displays', False, True)
        desk.send('key', 'ctrl+bracketright')
        state = history_page('appearance', True, True)
        desk.click(desk.window(APP_ID), state['displays_navigation'])
        history_page('displays', True, False)
        desk.send('key', 'ctrl+bracketleft')
        history_page('appearance', True, True)
        select('View', 'Wallpaper', 'Appearance')
        desk.send('key', 'Return')
        history_page('wallpaper', True, False)
        record('Settings history supports clicks, hold, direct jumps, keyboard and replacing the forward branch')

    def wallpaper_frame():
        # The exported caption can change before the first frame reaches the host.
        box = ui()['wallpaper']['preview']
        window = desk.window(APP_ID)
        x = round(window['x'] + box['x'])
        y = round(window['y'] + box['y'])
        frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
        preview = frame.crop((x, y, x + round(box['width']), y + round(box['height']))).convert('L')
        # The dark scheme thumbnails on Appearance can meet the same
        # brightness threshold. Wait for the preview bezel as well.
        if (sum(preview.histogram()[:150]) > preview.width * preview.height / 4
                and frame.convert('L').getpixel((x - 3, y + round(box['height']/2))) < 50):
            return frame

    frame = wait(wallpaper_frame, 'Wallpaper preview replaces search results')
    frame.save(desk.run/'settings-heading.png')
    if not args.installed_bundle:
        page = ui()['wallpaper']
        box = page['preview']
        window = desk.window(APP_ID)
        x, y = (round(window[k] + box[k]) for k in ('x', 'y'))
        cx, cy = x + round(box['width']/2), y + round(box['height']/2)
        gray = frame.convert('L')
        for edge, sign in ((x, -1), (x + round(box['width']), 1)):
            assert gray.getpixel((edge + sign*3, cy)) < 50
            assert gray.getpixel((edge + sign*15, cy)) > 210
        foot = y + round(box['height']) + 25
        assert gray.getpixel((cx, foot)) + 25 < gray.getpixel((cx + 48, foot))
        actions = [page[key] for key in ('choose', 'fit_choice', 'clear', 'tide')]
        for left, right in zip(actions, actions[1:]):
            assert left['x'] + left['width'] < right['x'], actions
            assert abs(left['y'] + left['height']/2 - right['y'] - right['height']/2) <= 1, actions
        assert abs(actions[0]['x'] + actions[-1]['x'] + actions[-1]['width']
                   - 2*box['x'] - box['width']) <= 2, page
        record('the preview has a distinct bezel and stand with centered actions')
        assert page['visible_click'] == page['wallpaper_click'], page
        assert page['visible_order'] == page['desktop_item_order'], page
        assert page['visible_fit'] == page['image_fit'], page
        if args.chinese:
            assert page['labels'] == ['选取图像…', '使用默认墙纸', '潮汐', '点按墙纸以显示桌面',
                                      '显示桌面项目', '桌面项目排序方式', '显示日历小组件'], page
            assert page['click_labels'] == ['关闭', '始终', '仅在分组工作时'], page
            assert page['order_labels'] == ['名称', '最新在前', '最大在前', '扩展名'], page
            record('Chinese Wallpaper controls and menu labels accompany the saved values')
        record('Wallpaper displays all three saved choices before any picker opens')
    if desk.remote:
        width, height = 640, 480
        desk.remote.configure_output(width, height, 1)
    else:
        width, height = 960, 360
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']),
                        str(width), str(height)], env=desk.env, check=True, timeout=5)
    def presented():
        out = desk.state()['outputs'][0]
        return ((out['width'], out['height']) == (width, height)
                and out['configuration_id'] == out['presented_configuration_id']
                and SESSION['read'](desk.run/'shell-state.json')['top_panel']['width'] == width)
    wait(presented, 'short desktop settles')
    rows = select('View', 'Battery', 'Wallpaper')
    assert rows[-1]['label'] == localized('Battery')
    def scrolled():
        box = desk.control.request('metrics').get('shell_popup_geometry')
        if not box or box['y']+box['height'] > height or (not desk.remote and box['height'] >= len(rows)*28 + 12):
            return None
        frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
        if desk.remote:
            # At 640px the sidebar is clear of the menu. Opening View should
            # not paint the active section like a background window.
            window = desk.window(APP_ID)
            row = ui()['wallpaper_navigation']
            column = round(window['x'] + row['x'] + row['width'] - 10)
            middle = round(window['y'] + row['y'] + row['height']/2)
            r, _, b = frame.getpixel((column, middle))[:3]
            if b-r < 100:
                return None
        x, y = box['x']+156, box['y']+box['height']-20
        if all(frame.getpixel((x, y+dy))[2] - frame.getpixel((x, y+dy))[0] > 100 for dy in (-8, 0, 8)):
            frame.save(desk.run/'settings-short.png')
            return x, y
    point = wait(scrolled, 'the full selected Battery row scrolls into the short popup')
    desk.send('mousemove', *point, 'click', 1)
    wait(lambda: ui()['section'] == 'battery' and not menu()['opened'], 'pointer opens the scrolled Battery page')
    record('the final View command fits the short desktop and opens with the pointer', size=[width, height])
    rows = select('File', 'Close Window', 'Battery')
    assert rows[0]['shortcut'] == 'Ctrl+W'

    def painted_close():
        box = desk.control.request('metrics').get('shell_popup_geometry')
        if not box or box['height'] != 40 or box['x'] + box['width'] > width:
            return None
        frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
        x, y = box['x'], box['y'] + 20
        def ink(left, right):
            strip = frame.crop((x + left, y - 9, x + right, y + 9)).convert('RGB')
            return sum(n for n, rgb in strip.getcolors(strip.width * strip.height) if min(rgb) >= 195)
        # The symbol, title and shortcut must all be painted on the selected row.
        if (ink(10, 28) >= 7 and not ink(28, 35) and ink(36, 125) >= 40
                and ink(box['width'] - 46, box['width'] - 10) >= 9):
            return frame

    close_frame = wait(painted_close, 'Close Window icon, label gap and shortcut')
    close_frame.save(desk.run/'settings-file.png')
    if not args.installed_bundle:
        box = desk.control.request('metrics')['shell_popup_geometry']
        # Two pixels below each rounded end the fill begins between offsets 8 and 11.
        for edge, direction in ((box['x'], 1), (box['x'] + box['width'] - 1, -1)):
            for y in (box['y'] + 10, box['y'] + box['height'] - 11):
                outer, inner = [close_frame.getpixel((edge + direction * dx, y)) for dx in (8, 11)]
                assert outer[2] - outer[0] < 40 and inner[2] - inner[0] > 140, (outer, inner)
    desk.send('key', 'Return')
    wait(lambda: not desk.window(APP_ID) and not menu()['opened'], 'File closes the Settings window')
    record('File closes Settings through its window close handler')


def exercise(desk, args, record, orca, qt_libraries=None):
    run, session = desk.run, desk.session
    if desk.remote:
        resize = desk.remote.configure_output(640, 480, 1.25)
    else:
        resize = desk.control.request('configure_output', width=640, height=480, scale=1.25)
    assert resize['status'] == 'accepted'
    wait(lambda: desk.state()['outputs'][0]['configuration_id'] == resize['configuration_id'], 'narrow fractional output')
    window = desk.open_app('System Settings', APP_ID)
    if args.expect_stock_qt:
        record('Settings maps wheel Qt Gui, Wayland client and xdg-shell',
               mappings=upstream_qt_mappings(window['pid'], qt_libraries))

    def view():
        return SESSION['read'](run / 'display-settings.json').get('ui', {})

    def finder():
        return view().get('finder', {})

    def query(text, expected):
        desk.send('key', 'ctrl+f')
        wait(lambda: finder().get('field', {}).get('focused'), 'Ctrl+F focuses Find a setting')
        desk.send('type', '--clearmodifiers', '--', text)
        return wait(lambda: find if (find := finder()).get('query') == text and find['names'] == expected else None,
                    'visible settings results match ' + text)

    def page(section, control=None):
        def current():
            ui = view()
            if ui.get('section') != section or ui.get('finder', {}).get('visible'):
                return None
            if control is not None:
                box, viewport = ui[control], ui['viewport']
                if not box['focused'] or not viewport['y'] <= box['y'] <= box['y'] + box['height'] <= viewport['y'] + viewport['height']:
                    return None
            return ui
        return wait(current, 'the result opens the real ' + section + ' page')

    initial = page('displays')
    if not args.installed_bundle:
        assert initial['history_visible'] == (not initial['compact_width'])
        assert not initial['history_back']['enabled'] and not initial['history_forward']['enabled']
    # The first page snapshot can arrive before the Wayland keyboard enter.
    wait(lambda: view().get('native_focused'), 'Settings has native keyboard focus before search')
    if orca:
        record('Orca starts private speech synthesis', speech=orca.start())
        accessible = runpy.run_path(str(ROOT / 'scripts/verify-shell-accessibility.py'))['Accessibility']
        with ExitStack() as stack:
            actor = accessible(session, run)
            stack.callback(actor.close)
            wait(lambda: actor.request('retarget', pid=window['pid']), 'accessible Settings process')
            standard = any(value.casefold().rstrip(':') == 'object:announcement'
                           for value in actor.request('registered_event_types'))
            checkpoint = orca.checkpoint()
            desk.send('key', 'ctrl+f')
            wait(lambda: finder()['field']['focused'], 'Ctrl+F focuses the actual search field')
            orca.hear(checkpoint, 'Find a setting')
            events = actor.request('events')
            first = events[-1]['sequence'] if events else 0
            checkpoint = orca.checkpoint()
            desk.send('type', '--clearmodifiers', '--', 'translucent')
            wait(lambda: len(finder().get('names', [])) == 3, 'three settings results')
            label = '3 matching settings. Translucent menu bar, Appearance'
            speech = orca.hear(checkpoint, label)
            status = actor.node(label, 'label' if standard else 'notification')
            assert 'focused' not in status['states']
            dispatched = [event for event in actor.request('events', after=first)
                          if event['sender'] == status['service'] and event['path'] == status['path']]
            announcements = [event for event in dispatched if event['member'] == 'Announcement']
            if standard:
                assert len(announcements) == 1 and announcements[0]['args'][1:4] == [1, 0, label], dispatched
                assert not actor.find(label, 'notification')
            else:
                assert not announcements and any(event['member'] == 'StateChanged'
                                                 and event['args'][:2] == ['showing', 1] for event in dispatched)
            record('Orca speaks the result count and the first selected control',
                   speech=speech, standard_announcement=standard, atspi_role=status['role'])

        checkpoint = orca.checkpoint()
        desk.send('key', 'Down')
        wait(lambda: finder()['current'] == 1 and finder()['field']['focused'], 'next result with editable focus')
        record('the search field keeps focus while Orca reads the next control',
               speech=orca.hear(checkpoint, 'Translucent Dock, Appearance. 2 of 3'))
        desk.send('key', 'Tab')
        wait(lambda: finder()['list_focused'], 'Tab reaches the result list')
        checkpoint = orca.checkpoint()
        desk.send('key', 'Down')
        wait(lambda: finder()['current'] == 2, 'third result in the focused list')
        record('Orca reads the next item from the focused result list',
               speech=orca.hear(checkpoint, 'Translucent popups, Appearance. 3 of 3'))
        desk.send('key', 'Return')
        assert page('appearance', 'popup_material_control')['translucent_popups'] == initial['translucent_popups']

        desk.send('key', 'ctrl+f')
        wait(lambda: finder()['field']['focused'], 'search focus before cancellation')
        checkpoint = orca.checkpoint()
        desk.send('key', 'z', 'Escape')
        page('appearance')
        assert finder()['query'] == ''
        query('charging', ['Battery'])
        orca.hear(checkpoint, '1 matching setting. Battery')
        assert not any('No matching settings.' in text for text, _ in orca.utterances_since(checkpoint))
        record('a cleared query leaves no stale empty announcement')

        checkpoint = orca.checkpoint()
        query('zzzz-no-setting', [])
        record('Orca speaks the empty result',
               speech=orca.hear(checkpoint, 'No matching settings.'))
        desk.send('key', 'Escape')
        page('appearance')
        assert finder()['field']['focused']
        checkpoint = orca.checkpoint()
        query('charging', ['Battery'])
        speech = orca.hear(checkpoint, '1 matching setting. Battery')
        desk.send('key', 'Return')
        wait(lambda: page('battery')['battery_navigation']['focused'], 'Battery navigation receives focus')
        record('Escape restores search and a battery keyword opens the Battery page', speech=speech)
        last = ('usage_navigation', 'Usage Time') if args.optionals else ('battery_navigation', 'Battery')
        for key, control, label in (('Home', 'displays_navigation', 'Displays'), ('Down', 'appearance', 'Appearance'),
                                    ('End', *last)):
            checkpoint = orca.checkpoint()
            desk.send('key', key)
            wait(lambda: (ui := view())['section'] == 'battery' and ui[control]['focused'],
                 f'{key} focuses {label} without changing the current page')
            record(f'Orca reads the focused {label} category', speech=orca.hear(checkpoint, label))
        exercise_file_types(desk, orca, record)
        return

    query('  DaRK MoDe  ', ['Dark appearance'])
    desk.send('key', 'Return')
    applied = page('appearance', 'dark')
    assert applied['mode'] == initial['mode']
    record('Ctrl+F and Return focus the actual Dark control without changing appearance')

    if not args.installed_bundle:
        query('graphite', ['Accent color'])
        desk.send('key', 'Return')
        accent = page('appearance', 'accent_choice')
        assert accent['accent'] == initial['accent'] and not accent['accent_popup']
        record('Graphite search focuses the accent picker without applying a color')

        desk.send('key', 'Super_L+f')
        recent = wait(lambda: f if (f := finder()).get('recent') and f['field']['focused'] else None,
                      'Meta+F shows recently visited settings')
        assert recent['query'] == '' and recent['names'] == ['Accent color', 'Dark appearance']
        desk.send('key', 'Down', 'Return')
        assert page('appearance', 'dark')['mode'] == initial['mode']
        desk.send('key', 'ctrl+f')
        recent = wait(lambda: f if (f := finder()).get('recent') and f.get('clear') else None,
                      'the recently reopened setting moves to the top')
        assert recent['names'] == ['Dark appearance', 'Accent color']
        desk.click(desk.window(APP_ID), recent['clear'])
        page('appearance')
        assert finder()['query'] == '' and finder()['field']['focused']
        record('recent settings reopen a control without applying it, duplicating visits or retaining search phrases')

        query('dock size', ['Dock size'])
        desk.send('key', 'Return')
        hit = page('appearance', 'dock_size_control')
        control, viewport = hit['dock_size_control'], hit['viewport']
        middle = lambda box: box['y'] + box['height'] / 2
        assert abs(middle(control) - middle(viewport)) < 2, (control, viewport)
        assert hit['dock_size'] == initial['dock_size'] and not hit['dock_size_popup']
        record('a search reveals Dock size with surrounding controls without opening or changing it')

    ui = query('translucent', ['Translucent menu bar', 'Translucent Dock', 'Translucent popups'])
    assert ui['current'] == 0
    desk.send('key', 'Tab')
    wait(lambda: finder()['list_focused'], 'Tab reaches the actual result list')
    if not args.installed_bundle:
        desk.send('key', 'shift+Tab')
        wait(lambda: finder()['field']['focused'], 'Backtab returns to the same search field')
        assert finder()['query'] == 'translucent'
        desk.send('key', 'Tab')
        wait(lambda: finder()['list_focused'], 'Tab returns to the unchanged results')
    desk.send('key', 'Down')
    wait(lambda: finder()['current'] == 1, 'Down highlights next matching control')
    if args.resize_results:
        # Change only the width, keeping every target and the output topology.
        for width in (672, 640):
            resized = (desk.remote.configure_output(width, 480, 1.25) if desk.remote else
                       desk.control.request('configure_output', width=width, height=480, scale=1.25))
            assert resized['status'] == 'accepted'
            def presented():
                output = SESSION['read'](run/'display-settings.json')['model']['output']
                return (output['configuration_id'] == resized['configuration_id']
                        == output['presented_configuration_id'] and output['width'] == width)
            wait(presented, 'Settings observes the presented output width')
        # Force a new UI observation after the snapshots, without changing the selection.
        desk.send('key', 'shift+Tab')
        refreshed = wait(lambda: f if (f := finder())['field']['focused'] else None,
                         'Backtab returns to the same search field after resizing')
        assert refreshed['query'] == ui['query'] and refreshed['names'] == ui['names']
        assert refreshed['current'] == 1, refreshed
        desk.send('key', 'Tab')
        wait(lambda: finder()['list_focused'] and finder()['current'] == 1,
             'the result list still highlights Translucent Dock')
        record('changing the output width preserves the selected search result')
    desk.send('key', 'Return')
    focused = page('appearance', 'dock_material_control')
    assert focused['translucent_dock'] == initial['translucent_dock']
    record('Tab, Down and Return reveal the offscreen Dock material option without toggling it')

    result = query('desktop background', ['Wallpaper'])
    row = wait(lambda: next((r['box'] for r in finder()['rows'] if r['title'] == 'Wallpaper'), None),
               'the Wallpaper result has a rendered row')
    assert result['current'] == 0
    desk.click(desk.window(APP_ID), row)
    page('wallpaper')
    wait(lambda: view()['wallpaper']['choose']['focused'], 'pointer result focuses Choose Image')
    assert not view()['wallpaper']['chooser_visible']
    record('mouse selection for a keyword opens Wallpaper and focuses the original button')

    empty = query('zzzz-no-setting', [])
    assert empty['empty']
    desk.send('key', 'Return')
    assert view()['section'] == 'wallpaper' and finder()['visible']
    desk.send('key', 'Escape')
    page('wallpaper')
    assert finder()['field']['focused'] and finder()['query'] == ''
    record('an empty result cannot navigate and Escape returns to the original page')

    if not args.installed_bundle:
        shown = view()['wallpaper']['items_shown']
        query('desktop files', ['Desktop items'])
        desk.send('key', 'Super_L+a', 'Super_L+p', 'Right', 'x')
        wait(lambda: finder()['query'] == 'desktop filesx', 'an unsupported Command chord preserves selected text')
        for key, text in (('Super_L+a', 'show desktop files'), ('Super_L+f', 'hide desktop icons')):
            desk.send('key', key)
            desk.send('type', '--clearmodifiers', '--', text)
            wait(lambda: finder()['query'] == text and finder()['names'] == ['Desktop items'],
                 key + ' selects the query for replacement')
        desk.send('key', 'Return')
        page('wallpaper')
        wait(lambda: view()['wallpaper']['desktop_items']['focused'], 'desktop items receives focus')
        assert view()['wallpaper']['items_shown'] == shown
        record('Command+A and Find replace the query safely and reveal the desktop switch without toggling it')

    order = view()['wallpaper']['desktop_item_order']
    expected = ['Sort Desktop Items']
    if args.optionals:
        expected.append('Desktop Widgets')
    assert query('extension', expected)['current'] == 0
    desk.send('key', 'Return')
    page('wallpaper')
    wait(lambda: view()['wallpaper']['desktop_item_order_control']['focused'],
         'the first extension result focuses Sort Desktop Items')
    wallpaper = view()['wallpaper']
    assert wallpaper['desktop_item_order'] == order and not wallpaper['desktop_item_order_popup']
    record('extension finds desktop sorting without opening the menu or changing the order')
    if args.optionals:
        query('extension', expected)
        desk.send('key', 'Tab')
        wait(lambda: finder()['list_focused'], 'Tab reaches both extension results')
        desk.send('key', 'Down')
        wait(lambda: finder()['current'] == 1, 'Down selects Desktop Widgets')
        desk.send('key', 'Return')
        page('widgets')
    expected = ['Usage Time'] if args.optionals else []
    query('foreground app', expected)
    if args.optionals:
        desk.send('key', 'Return')
        page('usage')
    else:
        desk.send('key', 'Escape')
        page('wallpaper')
    record('optional pages are searchable only when their original navigation is available', enabled=args.optionals)
    query('rotation', [])
    desk.send('key', 'Escape')

    applications = run / 'data/applications'
    applications.mkdir(parents=True, exist_ok=True)
    mailto = 'x-scheme-handler/mailto'
    web_schemes = ('x-scheme-handler/http', 'x-scheme-handler/https')
    defaults = {}
    for name, schemes in [('Mail', (mailto,)), ('Browser', web_schemes)]:
        desktop_id = f'org.luma.Finder{name}.desktop'
        (applications / desktop_id).write_text(
            f'[Desktop Entry]\nType=Application\nName=Finder {name}\nExec=/usr/bin/true %u\n'
            f'MimeType={";".join(schemes)};\n')
        defaults.update({scheme: desktop_id for scheme in schemes})
    preferences = run / 'config/mimeapps.list'
    original = '[Default Applications]\n' + ''.join(f'{scheme}={app};\n' for scheme, app in defaults.items())
    preferences.write_text(original)

    def selected_type(mime, desktop_id):
        page('applications')

        def ready():
            state = SESSION['read'](run / 'display-settings.json')
            model, controls = state['defaults'], state['ui']['defaults']
            return (not model['busy'] and not model['error'] and model['last']['command'] == 'describe'
                    and model['mime_type'] == mime and model['default'] == desktop_id
                    and [entry['mime_type'] for entry in model['filtered_types']] == [mime]
                    and controls['search']['focused'] and controls['application']['enabled'])

        wait(ready, 'the matching type and its current application are selected')
        assert preferences.read_text() == original

    assert SESSION['read'](run / 'display-settings.json')['defaults']['type_count'] == 0
    query('default mail client', ['Email links (mailto)'])
    desk.send('key', 'Return')
    selected_type(mailto, defaults[mailto])
    record('a keyboard result opens the email type before the first catalog load without editing defaults')

    title = 'Web links (HTTP and HTTPS)'
    query('default browser', [title])
    row = wait(lambda: next((r['box'] for r in finder()['rows'] if r['title'] == title), None),
               'the browser result has a rendered row')
    desk.click(desk.window(APP_ID), row)
    selected_type('web-links', defaults[web_schemes[0]])
    record('a pointer result replaces the email filter and selects both web schemes without editing defaults')

    query('mime handler', ['Default Applications'])
    desk.send('key', 'Return')
    page('applications')
    wait(lambda: (defaults := view()['defaults'])['search']['focused'] and defaults['type_count'] > 0,
         'the existing Default Apps entry loads file types and focuses its search')
    record('a MIME keyword opens the original Default Apps route and loads file types')

    accessible = runpy.run_path(str(ROOT / 'scripts/verify-shell-accessibility.py'))['Accessibility']
    actor = accessible(session, run)
    try:
        wait(lambda: actor.request('retarget', pid=window['pid']), 'accessible Settings process')
        actor.node('Default Applications', 'heading')
        record('AT-SPI exposes the full page name as a heading above Default Apps')
        exercise_file_type_actions(desk, actor, record)
        if not desk.remote:
            desk.send('key', 'ctrl+f')
            field = actor.node('Find a setting', 'text', focused=True)
            if not args.installed_bundle:
                for phrase in ('显示桌面文件', '隐藏桌面图标'):
                    assert actor.request('set_text', path=field['path'], text=phrase) is True
                    wait(lambda: finder()['query'] == phrase and finder()['names'] == ['Desktop items'],
                         'Chinese desktop search resolves without opening the page')
                record('Chinese show-files and hide-icons queries locate the same desktop toggle')
            assert actor.request('set_text', path=field['path'], text='深色') is True
            wait(lambda: finder()['names'] == ['Dark appearance'], 'Chinese keyword resolves to Dark')
            actor.press('Dark appearance, Appearance', 'list item')
            assert page('appearance', 'dark')['mode'] == initial['mode']
            record('native AT-SPI enters a Chinese keyword and activates the named result without toggling it')
            desk.send('key', 'ctrl+f')
            field = actor.node('Find a setting', 'text', focused=True)
            assert actor.request('set_text', path=field['path'], text='界面语言') is True
            wait(lambda: finder()['names'] == ['Display language'], 'Chinese query finds the language setting in English')
            actor.press('Display language, Appearance', 'list item')
            language = page('appearance', 'language_choice')
            assert language['language'] == initial['language'] and not language['language_popup']
            record('the Chinese display language query focuses the picker without changing the preference')
    finally:
        actor.close()

    query('search', ['Launcher Search'])
    desk.send('key', 'Return')
    page('search')
    record('settings search also reaches the independent Launcher Search page')
    query('theme', ['Appearance', 'Light appearance', 'Dark appearance', 'Auto appearance', 'Accent color'])
    capture(session['display'], session['xauthority'], run / 'settings-finder.png', session['host_window'])

    if not args.installed_bundle and not desk.remote:
        # Resize the nested host below the minimum selectable display mode.
        desk.send('windowsize', '--sync', session['host_window'], 600, 450)
        wait(lambda: desk.state()['outputs'][0]['width'] == 480
             and view()['window_height'] < 300, 'short Settings window')
        query('dark mode', ['Dark appearance'])
        desk.send('key', 'Return')
        compact = page('appearance', 'dark')
        assert not compact['history_visible']
        assert compact['mode'] == initial['mode']
        buttons = [compact[name] for name in ('light', 'dark', 'automatic')]
        assert all(button['height'] == 32 for button in buttons), buttons
        assert all(a['x'] + a['width'] <= b['x'] for a, b in zip(buttons, buttons[1:])), buttons
        # The accessibility snapshot can precede presentation of the new page.
        window = desk.window(APP_ID)
        scale = desk.state()['outputs'][0]['scale']
        def labels_visible():
            frame = capture(session['display'], session['xauthority'], run / 'short-appearance.png',
                            session['host_window'])
            current = view()
            for name in ("light", "dark", "automatic"):
                button = current[name]
                x = round((window['x'] + button['x'] + button['width']/2) * scale)
                y = round((window['y'] + button['y'] + button['height']/2) * scale)
                low, high = frame.crop((x-25, y-9, x+25, y+9)).convert('L').getextrema()
                if high - low < 80:
                    return False
            return True
        wait(labels_visible, 'all three labels are painted after leaving search')
        record('short windows keep all three appearance choices without changing the saved mode')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--resize-results', action='store_true',
                        help='resize the output with the second search result selected')
    parser.add_argument('--chinese', action='store_true')
    parser.add_argument('--menu-bar', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--optionals', action='store_true', help='enable Widgets and Usage Time')
    parser.add_argument('--orca-runtime', type=Path, help='verify actual Orca speech in the isolated session')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--expect-stock-qt', action='store_true')
    args = parser.parse_args()
    if args.resize_results and (args.menu_bar or args.orca_runtime):
        parser.error('--resize-results requires the regular search flow')
    if args.chinese and not args.menu_bar:
        parser.error('--chinese requires --menu-bar')
    base = Path(tempfile.mkdtemp(prefix='settings-finder-', dir=ROOT / '.local/verification'))
    print(base, flush=True)
    home, run = base / 'home', base / 'live'
    home.mkdir(mode=0o700)
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identities = [path_identity(path) for path in refs]
    sources = [Path(__file__), ROOT/'scripts/verify-wallpaper.py', ROOT/'scripts/validation_wallpaper.py',
               ROOT/'shell/panel_translations.py', ROOT/'shell/GtkApplicationMenu.qml', *sorted((ROOT/'settings').glob('*.qml')),
               ROOT/'settings/default_applications.py', ROOT/'settings/main.py',
               ROOT/'scripts/verify-session-profile.py', ROOT/'scripts/validation_remote.py', ROOT/'ui/Luma/WindowTitleBar.qml',
               ROOT/'scripts/validation_orca.py', ROOT/'scripts/verify-shell-accessibility.py',
               ROOT/'scripts/atspi_announcements.py', ROOT/'scripts/validation.py', ROOT/'scripts/run-session.py',
               ROOT/'tests/clients/atspi_probe.py']
    result = dict(passed=False, remote_input=args.remote_input, menu_bar=args.menu_bar, chinese=args.chinese, optionals=args.optionals, checks=[],
                  orca=bool(args.orca_runtime),
                  source_sha256={str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sources})
    product, bundle, launch = ROOT, None, SESSION['launch']
    qt_libraries = None
    if args.installed_bundle:
        product, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile', 'payload')}
        if args.expect_stock_qt:
            qt_libraries, = product.glob('.local/venv/lib/python*/site-packages/PySide6/Qt/lib')
    product_sources = [p.relative_to(product) for p in sorted((product/'settings').glob('*.qml'))]
    product_sources.extend(p.relative_to(ROOT) for p in sources if p.parent == ROOT/'settings' and p.suffix == '.py')
    if args.expect_stock_qt:
        product_sources.extend(Path(p) for p in ('scripts/atspi_announcements.py', 'scripts/run-session.py'))
    result['product_sha256'] = {str(p): hashlib.sha256((product/p).read_bytes()).hexdigest() for p in product_sources}

    def record(name, **detail):
        result['checks'].append(dict(name=name, **detail))
        print(name, flush=True)

    flags = ['--profile', bundle['profile'] if bundle else args.profile]
    if args.menu_bar:
        flags.append('--with-qt-appmenu')
    if not args.remote_input:
        flags += ['--max-output-size', '3200x2400']
    if args.optionals:
        flags += ['--with-widget-manager', '--with-usage-time']
    try:
        with launch(run, home, None, demo=False, remote=args.remote_input, extra_args=flags,
                    extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1', **({'LC_ALL': 'zh_CN.UTF-8'} if args.chinese else {})}) as (process, session):
            result['compositor_build'] = session['compositor_build']
            with ControlClient(session['runtime']) as control, ExitStack() as stack:
                remote = None
                if args.remote_input:
                    remote = RemoteInput(session, run, control)
                    stack.callback(remote.close, control)
                orca = OrcaSpeech(args.orca_runtime, session, run) if args.orca_runtime else None
                try:
                    desk = SESSION['Desktop'](run, session, control, remote)
                    if args.menu_bar:
                        exercise_menu(desk, args, record)
                    else:
                        exercise(desk, args, record, orca, qt_libraries)
                finally:
                    if orca:
                        result['orca_cleanup'] = orca.close()
                assert not orca or result['orca_cleanup']
        assert process.returncode == 0 and [path_identity(path) for path in refs] == identities
        record('private session cleans up and preserves the reference display')
        if args.installed_bundle:
            store, name = args.installed_bundle
            result['sealed_after_run'] = Releases(Path(store)).validate(name) == (product, bundle)
            assert result['sealed_after_run']
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error) or repr(error)
        raise
    finally:
        (base / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
