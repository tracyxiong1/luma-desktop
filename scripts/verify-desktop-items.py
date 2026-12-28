#!/usr/bin/env python3
"""Exercise desktop items with native, RFB and Headless HD input."""
import argparse
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import time

from application_content import FOLDER_HANDLER
from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import record_bundle_seal, wait
from validation_dock import activate_window_menu
from validation_remote import HDViewer, RemoteInput, desktop_input


ROOT = Path(__file__).resolve().parents[1]
TYPE_SAMPLES = {0: 'PNG', 1: 'csv', 2: 'pptx', 3: 'mp3', 4: 'mov', 6: 'zip'}
spec = importlib.util.spec_from_file_location('wallpaper_validation', ROOT/'scripts/verify-wallpaper.py')
wallpaper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wallpaper)
helpers = wallpaper.helpers
workspace = wallpaper.workspace
document_spec = importlib.util.spec_from_file_location('document_validation', ROOT/'scripts/verify-document-recovery.py')
documents = importlib.util.module_from_spec(document_spec)
document_spec.loader.exec_module(documents)


def shell(desk):
    return helpers.read(desk.run/'shell-state.json')


def panel(desk, kind):
    return next((window for window in desk.state()['windows'] if window['shell_panel'] == kind
                 and window['visible'] and window['buffer']), None)


def row(desk, name):
    return next((row for row in shell(desk).get('desktop_items_ui', {}).get('rows', [])
                 if row['name'] == name), None)


def click_item(desk, name, repeat=2):
    surface = wait(lambda: panel(desk, 'desktop_items'), 'mapped desktop items')
    box = wait(lambda: row(desk, name), 'visible desktop item '+name)
    desk.click(surface, box)
    if repeat == 2:
        time.sleep(.08)
        desk.send('click', 1)


def toggled(desk, enabled):
    wallpaper.settings_page(desk)
    button = wait(lambda: wallpaper.ui(desk).get('wallpaper', {}).get('desktop_items'),
                  'actual desktop items checkbox')
    assert wallpaper.ui(desk)['wallpaper']['items_shown'] != enabled
    settings = desk.window(wallpaper.SETTINGS)
    started = time.monotonic()
    desk.click(settings, button)
    wait(lambda: wallpaper.ui(desk)['wallpaper']['items_shown'] == enabled, 'checkbox change saved')
    return started


def presented_chooser(desk):
    return next((w for w in desk.state()['windows'] if w['title'] == 'Luma Desktop Open With'
                 and w['visible'] and w['buffer']), None)


def directory_watcher(session, product=ROOT, *, polling=False):
    shell = session['shell_pid']
    children = Path(f'/proc/{shell}/task/{shell}/children').read_text().split()
    scanner = os.fsencode(product/'scripts/desktop_items_scan.py')
    for child in children:
        proc = Path('/proc')/child
        try:
            argv = (proc/'cmdline').read_bytes().split(b'\0')
            if scanner not in argv or (polling and b'--poll' not in argv):
                continue
            start = (proc/'stat').read_text().rsplit(') ', 1)[1].split()[19]
            watched = any(os.readlink(fd) == 'anon_inode:inotify' for fd in (proc/'fd').iterdir())
            if watched != polling:
                return int(child), int(start)
        except FileNotFoundError:
            continue
    return None


def hide_polling_items(desk, product, reader):
    if workspace.model(desk)['desktop_shown']:
        wallpaper.key(desk, 'd')
        wait(lambda: not workspace.model(desk)['desktop_shown'], 'exit Show Desktop')
    toggled(desk, False)
    wait(lambda: not panel(desk, 'desktop_items'), 'the checkbox hides the restored desktop')
    wait(lambda: not Path('/proc', str(reader[0])).exists(), 'polling reader exits')
    assert not directory_watcher(desk.session, product, polling=True)
    assert not directory_watcher(desk.session, product)


def reopened_canvas(desk, surface, document, added):
    viewer = desk.remote
    viewer.check(desk.control)
    # Both TXT badges are opaque. Sample their interiors in the same 1x HD
    # frame, using the actual grid cells and the suffix inset from exercise_captions.
    rows = {r['name']: r for r in shell(desk)['desktop_items_ui']['rows']}
    points = [desk.hit_point(surface, dict(r, y=r['y']+40, height=14))
              for r in (rows[document.name], rows[added.name])]
    (x, y), (u, v) = points
    assert abs(x-u) >= 24 or abs(y-v) >= 10, 'overlapping desktop badges'

    def visible():
        return viewer.canvas.evaluate("""(canvas, points) => {
            if (!canvas.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})) return null;
            const context = canvas.getContext("2d");
            const [a,b] = points.map(([x,y]) => context.getImageData(x-12,y-5,24,10).data);
            if (!a.every((c,i) => c === b[i] && (i%4 !== 3 || c === 255))) return null;
            const red = a.filter((_,i) => i%4 === 0);
            if (Math.max(...red) - Math.min(...red) < 64) return null;
            return canvas.toDataURL("image/png").split(",")[1];
        }""", points)

    try:
        frame = wait(visible, 'both TXT badges reach the connected HD canvas', 3)
    except Exception as error:
        try:
            viewer.canvas.screenshot(path=desk.run/'desktop-items-reopen-timeout.png', timeout=2000)
        except Exception as capture_error:
            error.add_note(f'Could not capture reopened desktop: {capture_error!r}')
        raise
    raw = base64.b64decode(frame, validate=True)
    path = desk.run/'desktop-items-reopened.png'
    path.write_bytes(raw)
    viewer.check(desk.control)
    return dict(file=path.name, sha256=hashlib.sha256(raw).hexdigest(), badge_centers=points)


def exercise_poll_reopen(desk, product, folder, document, previous, record):
    # The previous reader already exited. The separate QtCore test covers
    # showing the icons in the same turn before QProcess.finished.
    wait(lambda: shell(desk).get('desktop_items_ui') == dict(count=0, rows=[]), 'empty hidden desktop grid')
    added = document.with_name('03 New.txt')
    added.write_text('added while hidden', encoding='utf-8')
    started = toggled(desk, True)

    def first_listing():
        ui = shell(desk).get('desktop_items_ui', {})
        return ui if ui.get('count') or ui.get('rows') else None

    first = wait(first_listing, 'first nonempty desktop grid after enabling')
    elapsed = round((time.monotonic()-started)*1000, 2)
    # Never wait past a stale nonempty listing to get the expected names.
    names = sorted(item['name'] for item in first['rows'])
    assert first['count'] == 3 and names == [folder.name, document.name, added.name], first
    reader = directory_watcher(desk.session, product, polling=True)
    assert reader and reader != previous and not directory_watcher(desk.session, product)
    wallpaper.key(desk, 'd')
    wait(lambda: workspace.model(desk)['desktop_shown'], 'Show Desktop after re-enabling icons')
    surface = wait(lambda: panel(desk, 'desktop_items'), 'reopened desktop items surface')
    wait(lambda: surface['id'] in desk.control.request('metrics')['presented_windows'],
         'compositor presents the reopened desktop items')
    frame = reopened_canvas(desk, surface, document, added) if isinstance(desk.remote, HDViewer) else None
    click_item(desk, added.name)
    dialog, ui = chooser(desk, added, documents.DESKTOP)
    assert shell(desk)['content_open']['files'] == str(added)
    desk.click(dialog, ui['cancel'])
    wait(lambda: not presented_chooser(desk), 'Cancel closes the newly added file chooser')
    assert desk.window(documents.APP) is None
    assert directory_watcher(desk.session, product, polling=True) == reader
    hide_polling_items(desk, product, reader)
    record('re-enabling shows the added file in the first observed listing, opens its chooser and retires the reader',
           first_listing=names, toggle_to_first_observed_ms=elapsed, reader=reader, hd_frame=frame)


def exercise_polling(desk, product, directory, folder, document, record, *, check_reuse=False):
    """Exercise the installed retry path on a host without usable inotify watches."""
    def check_reader():
        # A working watch waits for events and exits 0. Require the packaged
        # scanner to publish the exact snapshot and signal polling instead.
        command = [product/'.local/venv/bin/python', '-B', product/'scripts/desktop_items_scan.py',
                   str(os.getpid()), directory, 'name']
        scan = subprocess.run(command, cwd=product, capture_output=True, timeout=6)
        assert scan.returncode == 2, ('expected unavailable directory and parent watches', scan.returncode)
        reply = json.loads(scan.stdout)
        assert not reply['message'] and [r['name'] for r in reply['rows']] == [folder.name, document.name]
        assert not directory_watcher(desk.session, product)

    check_reader()
    elapsed = {}
    readers = {}

    def observe_reader(label):
        if check_reuse:
            readers[label] = directory_watcher(desk.session, product, polling=True)
            assert readers[label] and readers[label] == readers['initial'], ('polling reader changed', readers)

    if check_reuse:
        observe_reader('initial')
        time.sleep(3.1)
        observe_reader('idle')

    def observed(label, action, ready):
        start = time.monotonic()
        action()
        wait(ready, label+' reaches the desktop through the retry path')
        elapsed[label] = round((time.monotonic()-start)*1000, 2)
        assert not directory_watcher(desk.session, product)
        observe_reader(label)

    event = directory/'Polling event.txt'
    renamed = directory/'Renamed event.txt'
    observed('created', lambda: event.write_text('event'), lambda: row(desk, event.name))
    observed('renamed', lambda: event.rename(renamed),
             lambda: row(desk, renamed.name) and not row(desk, event.name))
    observed('deleted', renamed.unlink, lambda: not row(desk, renamed.name))
    saved = directory.with_name('Displaced desktop')
    observed('withdrawn', lambda: directory.rename(saved), lambda: not panel(desk, 'desktop_items'))
    observed('restored', lambda: saved.rename(directory),
             lambda: panel(desk, 'desktop_items') and row(desk, document.name) and row(desk, folder.name))
    check_reader()
    record('the polling fallback follows file changes and the return of the desktop directory',
           reader_status=2, elapsed_ms=elapsed, readers=readers)
    click_item(desk, document.name)
    dialog, ui = chooser(desk, document, documents.DESKTOP)
    desk.click(dialog, ui['cancel'])
    wait(lambda: not presented_chooser(desk), 'Cancel closes the chooser on the restored desktop')
    assert desk.window(documents.APP) is None
    record('the restored desktop opens the selected file chooser and honors Cancel')
    if check_reuse:
        hide_polling_items(desk, product, readers['initial'])
        record('the same reader survives idle and all five changes, then exits on disable')
        exercise_poll_reopen(desk, product, folder, document, readers['initial'], record)


def grid_order(desk):
    rows = shell(desk).get('desktop_items_ui', {}).get('rows', [])
    return [item['name'] for item in sorted(rows, key=lambda item: (item['y'], -item['x']))]


def sort_desktop(desk, order):
    choices = ('name', 'modified', 'size', 'extension')
    label = 'Sort Desktop Items'
    wallpaper.settings_page(desk)
    desk.send('key', 'ctrl+f')
    wait(lambda: wallpaper.ui(desk)['finder']['field']['focused'], 'the actual Settings search has focus')
    desk.send('key', 'ctrl+a')
    desk.send('type', '--clearmodifiers', '--', 'sort desktop items')
    wait(lambda: wallpaper.ui(desk)['finder']['names'][:1] == [label], 'Settings finds the Desktop sort control')
    desk.send('key', 'Return')

    def controls():
        return wallpaper.ui(desk).get('wallpaper', {})

    wait(lambda: controls()['desktop_item_order_control']['focused'], 'the search result focuses the real sort control')
    desk.send('key', 'space')
    wait(lambda: controls()['desktop_item_order_popup'], 'the Desktop sort popup opens')
    target = choices.index(order)
    for _ in range(len(choices) + 1):
        current = controls()['desktop_item_order_highlighted']
        if current == target:
            break
        desk.send('key', 'Down' if current < target else 'Up')
        wait(lambda: controls()['desktop_item_order_highlighted'] != current, 'the selected sort option changes')
    assert controls()['desktop_item_order_highlighted'] == target
    desk.send('key', 'Return')
    wait(lambda: controls()['desktop_item_order'] == order and not controls()['desktop_item_order_popup'],
         'the actual Settings control saves the order')


def exercise_sort(desk, directory, folder, document, preference, record):
    small, image, large = [directory / name for name in ('A-small.log', 'M-sample.png', 'Z-large.log')]
    for path, length, modified in ((small, 3, 1400), (image, 1024, 1100),
                                   (large, 4096, 1500), (document, None, 1000)):
        if length is not None:
            path.write_bytes(b'x' * length)
        os.utime(path, (modified, modified))

    wait(lambda: grid_order(desk) == [folder.name, document.name, small.name, image.name, large.name],
         'the legacy default renders folders first and file names in order')
    if not workspace.model(desk)['desktop_shown']:
        wallpaper.key(desk, 'd')
        wait(lambda: workspace.model(desk)['desktop_shown'], 'the real desktop is shown')
    click_item(desk, document.name, repeat=1)
    expected_uri = document.as_uri()
    wait(lambda: shell(desk)['desktop_items_ui']['selected'] == expected_uri, 'the original file icon is selected')
    panel_identity = panel(desk, 'desktop_items')['id']
    for order, expected in (
        ('modified', [folder.name, large.name, small.name, image.name, document.name]),
        ('extension', [folder.name, small.name, large.name, image.name, document.name]),
        ('size', [folder.name, large.name, image.name, document.name, small.name]),
        ('name', [folder.name, document.name, small.name, image.name, large.name]),
    ):
        sort_desktop(desk, order)
        wait(lambda: grid_order(desk) == expected, 'the painted Desktop icons use ' + order)
        saved = helpers.read(preference)
        assert saved.get('desktop_item_order', 'name') == order
        assert shell(desk)['desktop_items_ui']['selected'] == expected_uri
        assert panel(desk, 'desktop_items')['id'] == panel_identity
    record('Settings changes the actual desktop order and keeps the original selected item and panel')

    sort_desktop(desk, 'size')
    wait(lambda: grid_order(desk)[-1:] == [small.name], 'size sorting places the small file last')
    small.write_bytes(b'grown' * 2000)
    wait(lambda: grid_order(desk) == [folder.name, small.name, large.name, image.name, document.name],
         'an actual file change recomputes the live size order')
    assert shell(desk)['desktop_items_ui']['selected'] == expected_uri
    record('editing an ordinary file updates its desktop position without changing the selected item')
    if not workspace.model(desk)['desktop_shown']:
        wallpaper.key(desk, 'd')
        wait(lambda: workspace.model(desk)['desktop_shown'], 'Show Desktop returns for the remaining tests')
    return [folder.name, small.name, large.name, image.name]


def chooser(desk, path, handler):
    def ready():
        state = shell(desk).get('content_open', {})
        control = state.get('ui', {})
        index = state.get('selected', -1)
        if (str(path) in state.get('files', '') and not state.get('busy', True)
                and control.get('request') == state.get('request') and control.get('open', {}).get('enabled')
                and index >= 0 and state['handlers'][index]['desktop_id'] == handler):
            return state
    state = wait(ready, 'real desktop chooser pins '+path.name, 10)
    window = wait(lambda: presented_chooser(desk), 'rendered desktop chooser')
    return window, state['ui']


def exercise_icon_feedback(desk, folder, document, appearance, record):
    box = row(desk, folder.name)
    x, y = round(box['x'] + box['width']/2), round(box['y'] + 32)

    def sample(name):
        frame = capture(desk.session['display'], desk.session['xauthority'], desk.run/(name+'.png'),
                        desk.session['host_window'])
        band = frame.crop((x-24, y, x+24, y+1)).convert('RGB')
        blue = sum(n for n, (r, g, b) in band.getcolors(48) if b-r > 100 and g > 100)
        return frame.getpixel((x+25, y))[0], frame.getpixel((x+37, y))[0], blue

    desk.send('mousemove', 450, 32)
    idle = sample('folder-idle')
    desk.send('mousemove', x, y)
    hover = wait(lambda: s if (s := sample('folder-hover'))[0] > idle[0]+15 else None,
                 'the folder hover brightens the icon inset')
    assert hover[1:] == idle[1:], (idle, hover)
    desk.send('mousedown', 1)
    try:
        pressed = wait(lambda: s if (s := sample('folder-down'))[2] <= idle[2]-2 else None,
                       'pressing the folder contracts the artwork')
    finally:
        desk.send('mouseup', 1)
    wait(lambda: row(desk, folder.name)['selected'] and sample('folder-up')[2] == idle[2],
         'releasing restores the folder and selects it')

    def ring(name, entry):
        target = row(desk, entry)
        frame = capture(desk.session['display'], desk.session['xauthority'], desk.run/(name+'.png'),
                        desk.session['host_window'])
        r, g, b = frame.getpixel((round(target['x'])+1, round(target['y'])+32))[:3]
        return b-r > 130

    assert not ring('pointer-selection', folder.name), 'pointer selection has an outer focus ring'
    def caption_fill(name, color):
        frame = capture(desk.session['display'], desk.session['xauthority'], desk.run/(name+'.png'),
                        desk.session['host_window'])
        caption = frame.crop((x-36, y+27, x+36, y+52)).convert('RGB')
        return dict((rgb, count) for count, rgb in caption.getcolors(1800)).get(color, 0) > 350

    tokens = json.loads((ROOT/'ui/tokens.json').read_text())
    accent = tuple(bytes.fromhex(tokens['colors']['light']['accent'][1:]))
    wait(lambda: caption_fill('folder-active', accent), 'focused folder uses the accent')
    notes = next(b for b in shell(desk)['switcher_ui']['dock_buttons'] if b['desktop_id'] == 'org.luma.Notes.desktop')
    desk.click(panel(desk, 'dock'), notes['geometry'])
    wait(lambda: (note := desk.window('org.luma.Probe')) and note['active'], 'Notes takes focus', 4)
    wait(lambda: caption_fill('folder-inactive', (85, 86, 90)), 'inactive folder uses a neutral caption', 3)
    assert row(desk, folder.name)['selected']
    write_private_json(appearance, dict(version=1, scheme='light', high_contrast=True))
    contrast = tuple(bytes.fromhex(tokens['highContrastColors']['light']['accent'][1:]))
    wait(lambda: caption_fill('folder-inactive-contrast', contrast), 'high contrast preserves the selection accent')
    write_private_json(appearance, dict(version=1, scheme='light', high_contrast=False))
    wait(lambda: caption_fill('folder-inactive', (85, 86, 90)), 'inactive emphasis returns')
    desk.send('key', 'Super_L+F3')
    wait(lambda: row(desk, folder.name)['focused'] and caption_fill('folder-reactivated', accent),
         'returning to the desktop restores the same highlighted folder')
    record('desktop selection stays visible and changes emphasis while Notes is active')
    desk.send('key', 'shift+F10')
    wait(lambda: desk.control.request('metrics')['shell_popup_geometry'] and caption_fill('folder-menu', accent),
         'the selected item keeps the accent under its own menu')
    desk.send('key', 'Escape')
    wait(lambda: not desk.control.request('metrics')['shell_popup_geometry'] and row(desk, folder.name)['focused'],
         'the menu returns to the selected folder')
    record('high contrast and the folder menu retain the selection accent')
    desk.send('mousemove', 450, 32, 'key', 'Tab')
    wait(lambda: row(desk, document.name)['focused'], 'Tab returns to the original file')
    wait(lambda: ring('keyboard-selection', document.name), 'Tab restores the outer focus ring')
    write_private_json(appearance, dict(version=1, scheme='light', reduce_motion=True))
    wait(lambda: shell(desk)['switcher_ui']['motion']['reduced'], 'reduced motion is active')
    # Start a fresh click outside the double-click interval.
    time.sleep(.6)
    desk.send('mousemove', x, y, 'mousedown', 1)
    try:
        wait(lambda: sample('reduced-down')[0] < idle[0], 'pressed tint without motion')
        time.sleep(.15)
        reduced = sample('reduced-down')
        assert reduced[0] < idle[0] and reduced[2] == idle[2], reduced
    finally:
        desk.send('mouseup', 1)
    desk.send('mousemove', 450, 32, 'key', 'Tab')
    wait(lambda: row(desk, document.name)['focused'], 'Tab after reduced motion click')
    write_private_json(appearance, dict(version=1, scheme='light', reduce_motion=False))
    wait(lambda: not shell(desk)['switcher_ui']['motion']['reduced'], 'motion restored')
    record('folder feedback stays inside the icon and leaves keyboard navigation intact',
           idle=idle, hover=hover, pressed=pressed, reduced=reduced)


def exercise_side_dock(desk, document, appearance, record):
    for side in ('right', 'left', 'bottom'):
        write_private_json(appearance, dict(version=1, scheme='light', dock_position=side,
                                            translucent_menu_bar=True, translucent_dock=True,
                                            translucent_popups=True, dock_magnification=True,
                                            application_blur=True))

        def settled():
            if desk.state()['dock_position'] != side:
                return None
            dock = panel(desk, 'dock')
            entries = shell(desk)['desktop_items_ui']['rows']
            if not dock or dock['layout_pending'] or not any(e['focused'] and e['selected'] and e['name'] == document.name for e in entries):
                return None
            if side == 'bottom':
                return dock if len(entries) == 18 and max(e['x']+e['width'] for e in entries) == 1268 else None
            # One application keeps a single row, centered below the menu bar.
            if (dock['y'], dock['height']) != (216, 396):
                return None
            buttons = shell(desk)['switcher_ui']['dock_buttons']
            if len(buttons) != 1 or buttons[0]['icon_size'] != 40:
                return None
            mark = buttons[0]['status_mark']
            box = mark['geometry']
            center = box['x'] + box['width'] / 2
            if mark['kind'] != 'running' or center != (13 if side == 'left' else dock['width'] - 13):
                return None
            edge = dock['x'] if side == 'right' else 1280
            if dock['width'] >= dock['height'] or max(e['x'] + e['width'] for e in entries) != edge - 12:
                return None
            if not all(e['x'] >= dock['x'] + dock['width'] or e['x'] + e['width'] <= dock['x']
                       for e in entries):
                return None
            return dock if len(entries) == 21 else None

        dock = wait(settled, side+' Dock leaves the desktop grid clear and preserves selection')
        if side == 'bottom':
            continue
        desk.send('key', 'shift+F10')

        def menu_painted():
            menu = desk.control.request('metrics')['shell_popup_geometry']
            if not menu or not menu['width'] or not menu['height']:
                return None
            assert menu['x'] >= dock['x'] + dock['width'] or menu['x']+menu['width'] <= dock['x'], (menu, dock)
            assert menu['x'] + menu['width'] + 4 == row(desk, document.name)['x'], menu
            image = capture(desk.session['display'], desk.session['xauthority'], desk.run/('dock-'+side+'.png'),
                            desk.session['host_window'])
            # The compositor reports popup geometry before the first painted frame.
            red, green, blue = image.getpixel((menu['x'] + 130, menu['y'] + 22))
            return image if blue - red > 120 and blue > green else None

        image = wait(menu_painted, 'the highlighted Open row is visible on '+side)
        # A white file icon lies behind the gap between the first two shortcuts.
        # Its sharp left edge must not show through the menu material.
        x = int(row(desk, document.name)['x']) - 74
        y = desk.control.request('metrics')['shell_popup_geometry']['y'] + 67
        band = image.crop((x, y, x + 14, y + 4)).convert('L')
        step = max(abs(band.getpixel((u, v)) - band.getpixel((u-1, v)))
                   for v in range(band.height) for u in range(1, band.width))
        assert step < 8 and band.getextrema()[1] < 245, (side, step, band.getextrema())
        desk.send('key', 'Escape')
        wait(lambda: not desk.control.request('metrics')['shell_popup_geometry']
             and row(desk, document.name)['focused'], 'closing the menu restores the same item')
    record('both side Docks leave room for icons and their menu and restore the bottom layout')


def exercise_captions(desk, folder, document, appearance, record):
    def focused(name):
        item = row(desk, name)
        return item if item and item['focused'] else None

    wait(lambda: row(desk, document.name), 'desktop captions are available')
    wait(lambda: panel(desk, 'desktop_items') and desk.window('org.luma.Probe'), 'the grid and Notes are mapped')
    desk.send('key', 'Super_L+F3')
    wait(lambda: focused(folder.name), 'focus starts on the folder')
    desk.send('key', 'Tab')
    modes = [(1280, 800, 6), (640, 480, 3)]
    if not desk.remote:
        modes.append((640, 320, 2))
    for width, height, rows in modes:
        if desk.remote:
            desk.remote.configure_output(width, height, 1.5 if height == 480 else 1)
        else:
            desk.send('windowsize', '--sync', desk.session['host_window'], width, height)
        wait(lambda: (p := panel(desk, 'desktop_items')) and (p['width'], p['height']) == (width, height)
             and not p['layout_pending'], 'the desktop surface resizes')
        # The compositor can finish resizing before the grid publishes its new page.
        def settled_page():
            visible = shell(desk)['desktop_items_ui']['rows']
            if len(visible) == rows * 3:
                return next((item for item in visible if item['name'] == document.name and item['focused']), None)

        target = wait(settled_page, f'{rows} rows and the original document focused')
        compact = height == 320
        assert target['caption_lines'] == (1 if compact else 2), target
        assert target['caption_truncated'] == compact and target['caption_bottom'] <= target['height'], target
        if height == 800:
            palette = json.loads((ROOT/'ui/tokens.json').read_text())

            def check_caption(name, contrast):
                colors = (palette['highContrastColors']['dark'] if contrast else palette['colors']['light'])
                accent = tuple(bytes.fromhex(colors['accent'][1:]))
                cx, top = round(target['x'] + target['width']/2), round(target['y'] + 65)
                from PIL import Image
                with Image.open(desk.run/name) as frame:
                    band = frame.crop((cx-50, top, cx+50, top+34)).convert('RGB')
                fill = [x for x in range(band.width) if any(band.getpixel((x, y)) == accent
                                                            for y in range(band.height))]
                assert fill and abs(fill[0]+fill[-1] - 99) <= 2, fill
                lettering = [x for x in fill if any((max(band.getpixel((x, y))) < 100 if contrast
                                                     else min(band.getpixel((x, y))) > 220)
                                                    for y in range(4, band.height-4))]
                assert lettering, name
                margins = lettering[0]-fill[0], fill[-1]-lettering[-1]
                assert all(2 <= side <= 9 for side in margins), (name, margins)
                return margins

            def suffixes_visible(contrast=False):
                name = 'file-types-contrast.png' if contrast else 'file-types.png'
                shot = capture(desk.session['display'], desk.session['xauthority'], desk.run/name,
                               desk.session['host_window'])
                for entry, ink in ((document.name, (71, 90, 118)), ('Example 00.PNG', (112, 68, 184))):
                    item = row(desk, entry)
                    if not item:
                        return False
                    x, y = round(item['x']+item['width']/2), round(item['y']+40)
                    pixels = shot.crop((x-14, y+1, x+14, y+13)).convert('RGB')
                    counts = dict((color, n) for n, color in pixels.getcolors(336))
                    if counts.get((0, 0, 0) if contrast else ink, 0) < 120 or sum(pixels.convert('L').histogram()[210:]) < 10:
                        return False
                # Compare only the pictograms above the suffix labels. Empty
                # files exercise the type artwork independently of any decoder.
                masks = []
                for index, ext in TYPE_SAMPLES.items():
                    item = row(desk, f'Example {index:02d}.{ext}')
                    if not item:
                        return False
                    x, y = round(item['x'] + item['width']/2), round(item['y'] + 25)
                    tile = shot.crop((x-13, y, x+13, y+14)).convert('RGB')
                    pixels = list(tile.get_flattened_data())
                    white = {i for i, rgb in enumerate(pixels) if min(rgb) > 235}
                    if len(white) < 8 or any(len(white ^ other) < 24 for other in masks):
                        return False
                    masks.append(white)
                    if contrast:
                        if sum(max(rgb) < 25 for rgb in pixels) < 150:
                            return False
                    elif sum(max(rgb) - min(rgb) > 50 for rgb in pixels) < 140:
                        return False
                return True
            wait(suffixes_visible, 'TXT and PNG show distinct badges with light lettering')
            write_private_json(appearance, dict(version=1, scheme='dark', high_contrast=True))
            wait(lambda: suffixes_visible(True), 'dark high contrast uses black badges with white lettering')
            write_private_json(appearance, dict(version=1, scheme='light', high_contrast=False))
            wait(suffixes_visible, 'leaving high contrast restores the suffix colors')
            record('two-line selection fits the widest line inside the keyboard focus ring',
                   light=check_caption('file-types.png', False),
                   contrast=check_caption('file-types-contrast.png', True))
            record('desktop file suffixes distinguish text and image entries and follow high contrast')
            record('six desktop pictograms stay distinct in color and monochrome')
            exercise_icon_feedback(desk, folder, document, appearance, record)
            exercise_side_dock(desk, document, appearance, record)
        capture(desk.session['display'], desk.session['xauthority'], desk.run/f'captions-{height}.png',
                desk.session['host_window'])
        desk.send('key', 'Page_Down')
        wait(lambda: focused(f'Example {rows*3-1:02d}.txt'), 'page down preserves the column')
        desk.send('key', 'Page_Up')
        wait(lambda: focused(document.name), 'page up returns to the document')
        record(f'{height}px desktop shows {rows} rows and pages by one screen')


def main():
    parser = argparse.ArgumentParser()
    transport = parser.add_mutually_exclusive_group()
    transport.add_argument('--remote-input', action='store_true')
    transport.add_argument('--direct-desktop', action='store_true',
                           help='exercise installed polling through an isolated HD browser')
    parser.add_argument('--check-poll-reuse', action='store_true',
                        help='also check reader reuse, retirement and the first listing after re-enabling icons')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--item-order', action='store_true', help='verify live and persisted Desktop sort preferences')
    parser.add_argument('--captions-only', action='store_true', help='exercise wrapping and paging with a fixed directory')
    parser.add_argument('--polling-fallback', action='store_true',
                        help='verify installed polling separately when both inotify watches are unavailable')
    args = parser.parse_args()
    if (args.direct_desktop or args.check_poll_reuse) and not args.polling_fallback:
        parser.error('--direct-desktop and --check-poll-reuse each require --polling-fallback')
    if args.polling_fallback and (not args.installed_bundle or args.captions_only or args.item_order):
        parser.error('--polling-fallback requires an installed bundle and default desktop options')
    if args.captions_only and (args.installed_bundle or args.item_order):
        parser.error('--captions-only requires the worktree and default sort')
    base = ROOT/'.local/verification'/f'desktop-items-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile = base/'home', base/'profile'
    home.mkdir(parents=True, mode=0o700)
    directory = home/'LumaDesk'
    folder = directory/'01 Folder'
    folder.mkdir(parents=True)
    (folder/'Inside.txt').write_text('inside the original folder', encoding='utf-8')
    document = directory/'02 中文 <test>.txt'
    document.write_text('desktop test original text', encoding='utf-8')
    (directory/'.hidden').touch()
    os.mkfifo(directory/'pipe')
    (home/'Home-only.txt').touch()
    lease = SessionProfile(profile)
    config = Path(lease.environment()['XDG_CONFIG_HOME'])
    (config/'user-dirs.dirs').write_text('XDG_DESKTOP_DIR="$HOME/LumaDesk"\n')
    lease.close()
    pref = config/'show-desktop-items'
    appearance = config/'luma/appearance.json'
    sources = workspace.sources()
    paths = list((ROOT/'shell').glob('*.py')) + list((ROOT/'shell').glob('*.qml'))
    paths += [ROOT/'scripts'/name for name in ('application_content.py', 'application_model.py',
              'application_service.py', 'content_open_worker.py', 'desktop_preferences.py',
              'desktop_items_scan.py', 'document_recovery.py', 'verify-wallpaper.py',
              'verify-document-recovery.py', 'verify-desktop-items.py', 'capture.py')]
    paths += [ROOT/'files/scan.py', ROOT/'files/main.py', ROOT/'settings/Wallpaper.qml', ROOT/'settings/main.py']
    sources.update({str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths})
    result = dict(passed=False, remote=args.remote_input, item_order=args.item_order,
                  checks=[], core_builds=[], source_sha256=sources)
    product, bundle, launch = ROOT, None, helpers.launch
    result['direct_desktop'] = args.direct_desktop
    if args.direct_desktop:
        for name in ('validation_remote.py', 'browser_fixture.py', 'remote_measurement.py'):
            sources['scripts/'+name] = hashlib.sha256((ROOT/'scripts'/name).read_bytes()).hexdigest()
    if args.installed_bundle:
        product, bundle, launch = helpers.installed_launch(*args.installed_bundle)
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'payload')}
        if args.polling_fallback:
            runtime = ['shell/desktop_items.py', 'scripts/desktop_items_scan.py']
            if args.direct_desktop:
                runtime.append('remote/viewer.js')
            result['installed_sources'] = {name: hashlib.sha256((product/name).read_bytes()).hexdigest()
                                           for name in runtime}

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        run = base/'primary'
        if args.captions_only:
            result['captions_only'] = True
            pref.write_text('1\n')
            for index in range(25):
                ext = TYPE_SAMPLES.get(index, 'txt')
                (directory/f'Example {index:02d}.{ext}').touch()
        flags = ('--profile', args.profile)
        if args.direct_desktop:
            flags += ('--direct-desktop', '--remote-fixed-size')
        with launch(run, home, profile, remote=args.remote_input, extra_args=flags) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            documents.install_reader(base, profile, 'wayland', product=product)
            with ControlClient(session['runtime']) as control:
                with desktop_input(args, run, session, product, bundle, control, result) as client:
                    desk = helpers.Desktop(run, session, control, client)
                    if args.captions_only:
                        exercise_captions(desk, folder, document, appearance, record)
                        result['passed'] = True
                        return
                    assert panel(desk, 'desktop_items') is None
                    initial_panels = set(wait(lambda: shell(desk).get('panel_entries'),
                                              'the native menu-bar observer is registered'))
                    assert len(initial_panels) == 1, initial_panels
                    toggled(desk, True)
                    wallpaper.key(desk, 'd')
                    wait(lambda: workspace.model(desk)['desktop_shown'], 'Show Desktop from keyboard')
                    wait(lambda: panel(desk, 'desktop_items'), 'real desktop items surface')
                    rows = wait(lambda: shell(desk).get('desktop_items_ui', {}).get('rows') if row(desk, document.name)
                                and row(desk, folder.name) else None, 'both real desktop entries')
                    assert {item['name'] for item in rows} == {folder.name, document.name}
                    panels_with_items = set(shell(desk)['panel_entries'])
                    assert len(panels_with_items) == 2 and initial_panels < panels_with_items
                    assert pref.read_text() == '1\n'
                    if not args.installed_bundle:
                        def captions_fit():
                            short, long = row(desk, folder.name), row(desk, document.name)
                            return (short and long and short['caption_lines'] == 1 and long['caption_lines'] == 2
                                    and all(not item['caption_truncated'] and item['caption_bottom'] <= item['height']
                                            for item in (short, long)))
                        wait(captions_fit, 'the mixed-script filename fits two lines including the extension')
                        record('short and wrapped desktop labels fit inside their separate click targets')
                    if args.direct_desktop:
                        client.canvas.screenshot(path=str(run/'desktop-items.png'))
                    else:
                        capture(session['display'], session['xauthority'], run/'desktop-items.png', session['host_window'])
                    record('the actual checkbox displays the configured folder items on Show Desktop')

                    if args.polling_fallback:
                        result['polling_fallback'] = True
                        exercise_polling(desk, product, directory, folder, document, record,
                                         check_reuse=args.check_poll_reuse)
                        result['passed'] = True
                        return

                    if args.item_order:
                        sort_prefix = exercise_sort(desk, directory, folder, document, appearance, record)

                    watcher = wait(lambda: directory_watcher(session, product), 'Shell child with a live inotify descriptor')
                    # Cross the old 2.5-second retry interval with an unchanged directory.
                    time.sleep(3.1)
                    assert directory_watcher(session, product) == watcher, 'idle desktop reader was restarted'
                    trigger = directory/'Watcher event.txt'
                    trigger.write_text('directory event', encoding='utf-8')
                    wait(lambda: row(desk, trigger.name), 'new file appears in the live desktop grid')
                    next_watcher = wait(lambda: current if (current := directory_watcher(session, product))
                                        and current != watcher else None, 'file event replaces the idle reader')
                    trigger.unlink()
                    wait(lambda: not row(desk, trigger.name), 'deleted file leaves the live desktop grid')
                    record('the desktop watcher stays alive while idle and refreshes on a file event',
                           idle_seconds=3.1, idle_reader=watcher, event_reader=next_watcher)

                    displaced_directory = home/'Displaced desktop'
                    directory.rename(displaced_directory)
                    wait(lambda: not panel(desk, 'desktop_items'), 'missing desktop withdraws the surface')
                    parent_watcher = wait(lambda: directory_watcher(session, product), 'watcher for the missing desktop folder')
                    displaced_directory.rename(directory)
                    wait(lambda: row(desk, document.name) and row(desk, folder.name), 'recreated desktop restores items')
                    assert set(shell(desk)['panel_entries']) == panels_with_items
                    record('the first listing creates one native panel and the next listing reuses it')
                    record('moving the Desktop folder away and back refreshes through the parent watcher',
                           missing_reader=parent_watcher)

                    external = home/'External target.txt'
                    link = directory/'External link.txt'
                    watcher = wait(lambda: directory_watcher(session, product), 'watcher on the restored directory')
                    link.symlink_to(external)
                    wait(lambda: (current := directory_watcher(session, product)) and current != watcher,
                         'watcher observes the dangling symlink')
                    assert not row(desk, link.name)
                    external.write_text('first external target', encoding='utf-8')
                    wait(lambda: row(desk, link.name), 'link to an external file appears')
                    external.unlink()
                    wait(lambda: not row(desk, link.name), 'externally removed target withdraws the link')
                    external.write_text('replacement target', encoding='utf-8')
                    wait(lambda: row(desk, link.name), 'externally recreated target restores the link')
                    link.unlink()
                    wait(lambda: not row(desk, link.name), 'link fixture is removed')
                    record('a link with a target outside the Desktop refreshes when its target disappears and returns')

                    click_item(desk, document.name)
                    dialog, ui = chooser(desk, document, documents.DESKTOP)
                    assert workspace.model(desk)['desktop_shown']
                    assert desk.window(documents.APP) is None
                    desk.click(dialog, ui['cancel'])
                    wait(lambda: not presented_chooser(desk), 'real Cancel closes the desktop chooser')
                    assert desk.window(documents.APP) is None
                    record('real desktop double click previews the exact file and Cancel leaves it unopened')

                    click_item(desk, document.name)
                    dialog, ui = chooser(desk, document, documents.DESKTOP)
                    desk.click(dialog, ui['open'])
                    reader = wait(lambda: desk.window(documents.APP), 'document reader receives selected file')
                    assert reader['title'] == document.read_text()
                    assert not workspace.model(desk)['desktop_shown']
                    wait(lambda: not presented_chooser(desk) and (w := desk.window(documents.APP))
                         and w['active'], 'document owns focus after confirmation closes')
                    record('real Open executes the managed document handler and reveals the new document')

                    wallpaper.key(desk, 'd')
                    wait(lambda: workspace.model(desk)['desktop_shown'], 'desktop code hides document window')
                    click_item(desk, folder.name)
                    dialog, ui = chooser(desk, folder, FOLDER_HANDLER)
                    displaced = directory/'Saved original folder'
                    folder.rename(displaced)
                    folder.mkdir()
                    desk.click(dialog, ui['open'])
                    wait(lambda: 'changed' in shell(desk).get('content_open', {}).get('message', ''),
                         'the accepted operation refuses the replacement directory')
                    assert desk.window('org.luma.Files') is None
                    desk.click(dialog, ui['cancel'])
                    wait(lambda: not presented_chooser(desk), 'cancel the stale folder choice')
                    wait(lambda: row(desk, displaced.name), 'desktop has published the intermediate rename')
                    folder.rmdir()
                    displaced.rename(folder)
                    wait(lambda: row(desk, folder.name) and not row(desk, displaced.name),
                         'the original directory is restored in the real item grid')
                    if not workspace.model(desk)['desktop_shown']:
                        wallpaper.key(desk, 'd')
                        wait(lambda: workspace.model(desk)['desktop_shown'], 'desktop shown for the restored folder')
                    record('replacing a directory after confirmation is prepared cannot open the replacement')

                    click_item(desk, folder.name)
                    dialog, ui = chooser(desk, folder, FOLDER_HANDLER)
                    desk.click(dialog, ui['open'])
                    opened = wait(lambda: desk.window('org.luma.Files'), 'managed Files opens actual folder')
                    state = wait(lambda: data if (data := helpers.read(run/'files-state.json')).get('path') == str(folder)
                                 and not data.get('busy', True) else None, 'real Files on the selected directory')
                    assert any(item['name'] == 'Inside.txt' for item in state['rows'])
                    assert opened['pid'] != reader['pid']
                    record('real folder selection opens Files at the exact directory')

                    wait(lambda: not presented_chooser(desk), 'folder confirmation closes')
                    activate_window_menu(control, run, opened['id'], desk.send, operation='maximize')
                    wait(lambda: (window := desk.window('org.luma.Files')) and window['maximized']
                         and not window['layout_pending'], 'Files covers the desktop icon position')
                    click_item(desk, folder.name)
                    time.sleep(.3)
                    assert not presented_chooser(desk) and desk.window('org.luma.Files')['active']
                    record('double click over a covered icon goes to the ordinary foreground window')

                    activate_window_menu(control, run, opened['id'], desk.send, operation='fullscreen')
                    items = next(w for w in desk.state()['windows'] if w['shell_panel'] == 'desktop_items')
                    wait(lambda: opened['id'] in (shown := control.request('metrics')['presented_windows'])
                         and items['id'] not in shown, 'fullscreen omits desktop item pixels')
                    activate_window_menu(control, run, opened['id'], desk.send, operation='unfullscreen')
                    record('fullscreen removes desktop items from the frame')

                    renamed = directory/'03 renamed.txt'
                    document.rename(renamed)
                    wait(lambda: row(desk, renamed.name) and not row(desk, document.name),
                         'a real directory change refreshes the displayed entries')
                    record('renaming a file refreshes the real desktop listing')

        second = base/'reopened'
        with launch(second, home, profile, remote=not args.remote_input, demo=False,
                    extra_args=('--profile', args.profile)) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                client = RemoteInput(session, second, control) if not args.remote_input else None
                try:
                    desk = helpers.Desktop(second, session, control, client)
                    wait(lambda: row(desk, renamed.name), 'saved enable shows actual items after restart')
                    if args.item_order:
                        wait(lambda: grid_order(desk) == [*sort_prefix, renamed.name],
                             'the reopened desktop renders the saved sort order')
                        assert helpers.read(appearance)['desktop_item_order'] == 'size'
                        record('the saved Desktop item order takes effect in a fresh session')
                    wait(lambda: directory_watcher(session, product), 'reopened desktop starts a watcher')
                    toggled(desk, False)
                    wait(lambda: not panel(desk, 'desktop_items'), 'real checkbox withdraws desktop item surface')
                    wait(lambda: not directory_watcher(session, product), 'disabling desktop items closes the watcher')
                    assert (folder/'Inside.txt').is_file() and renamed.is_file() and pref.read_text() == '0\n'
                    record('saved visibility survives session reopen and disabling withdraws items and closes the watcher')
                finally:
                    if client:
                        client.close(control)
        result['passed'] = True
    except BaseException:
        result['passed'] = False
        raise
    finally:
        completed = result['passed']
        if bundle:
            record_bundle_seal(result, *args.installed_bundle, product, bundle)
        (base/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')
        print(base, flush=True)
        if completed and not result['passed']:
            raise AssertionError('the installed bundle changed during verification')


if __name__ == '__main__':
    main()
