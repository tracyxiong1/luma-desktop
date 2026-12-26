#!/usr/bin/env python3
"""Verify metadata-only file types and Kind sorting through native or authenticated RFB input."""
import argparse
from base64 import b64decode
from contextlib import ExitStack
from io import BytesIO
import hashlib
import json
import os
from pathlib import Path
import runpy
import tempfile
import traceback

from PIL import Image, ImageChops

from capture import capture
from network_fault import viewer_url
from profile_record import write_private_json
from control_client import ControlClient
from validation import wait
from validation_remote import RemoteInput, ViewerInput


ROOT = Path(__file__).resolve().parents[1]
APP = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
HELPERS, FILES = APP['helpers'], APP['FILES']

FOLDERS = ['Folder2', 'Folder10.png']
KINDS = {
    'Folder2': 'Folder',
    'Folder10.png': 'Folder',
    'Broken.png': 'Broken link',
    'Pipe.png': 'FIFO',
    'Opaque': 'File',
    'Photo.jpeg': 'JPEG image',
    'Report.pdf': 'PDF document',
    'Note2.txt': 'plain text document',
    'Note10.txt': 'plain text document',
    'Alias3.PNG': 'PNG image link',
    'Image2.png': 'PNG image',
    'Image10.PNG': 'PNG image',
    'Archive.tar.gz': 'Tar archive (gzip-compressed)',
}


def exercise(desk, home, record, *, screenshot, artwork, folder_sorts, worktree, scheme, contrast):
    for name in FOLDERS:
        (home/name).mkdir()
    for name in ('Note2.txt', 'Note10.txt', 'Archive.tar.gz'):
        (home/name).write_text('Fixture data')
    for name, color in (('Photo.jpeg', 'darkblue'), ('Image2.png', 'darkgreen'), ('Image10.PNG', 'darkred')):
        Image.new('RGB', (160, 80), color).save(home/name)
    Image.new('RGB', (128, 64), 'orange').save(home/'Report.pdf')
    (home/'Opaque').write_bytes((home/'Image2.png').read_bytes())
    (home/'Alias3.PNG').symlink_to('Image2.png')
    (home/'Broken.png').symlink_to('missing.png')
    os.mkfifo(home/'Pipe.png')
    os.symlink('missing.png', os.fsencode(home) + b'/Raw-\xff.png')

    window = desk.open_app('Files', FILES)
    APP['expect_tabs'](desk.run, [home], 0)

    def state():
        return APP['files_state'](desk.run)

    def ui():
        return state().get('ui', {})

    def order(snapshot):
        return [row['name'] for row in snapshot['rows']]

    def selected(snapshot):
        return [snapshot['rows'][index]['name'] for index in snapshot['selected_rows']]

    def type_label(name):
        return next((row.get('typeLabel') for row in ui().get('visibleRows', ()) if row['name'] == name), None)

    def ready(sort, descending):
        return wait(lambda: (snapshot := state())['sort'] == sort and not snapshot['busy']
                    and snapshot['descending'] is descending
                    and snapshot['generation'] == snapshot.get('ui', {}).get('generation') and snapshot,
                    'the current layout reflects the requested sort')

    def choose_kind_sort():
        desk.control_click('files-state.json', FILES, 'sort')
        wait(lambda: ui().get('sortPopupVisible'), 'the actual sort menu is open')
        desk.send('key', 'End', 'key', 'Return')
        return ready(3, False)

    raw_label = 'Raw-\ufffd.png'
    rows = ready(0, False)['rows']
    labels = {row['name']: row['type_label'] for row in rows}
    assert labels == KINDS | {raw_label: 'Broken link'}, labels
    wait(lambda: type_label('Archive.tar.gz') == KINDS['Archive.tar.gz'],
         'the native list paints the descriptive type text')
    record('the list shows real platform types with an unknown fallback and preserves folders, FIFOs and broken links')
    assert labels['Opaque'] == 'File'
    record('an extensionless PNG is classified by its listed name without opening the file during the scan')

    if artwork:
        icons = {row['name']: row['artwork'] for row in rows if 'artwork' in row}
        assert icons == {'Report.pdf': 'pdf', 'Archive.tar.gz': 'archive', 'Photo.jpeg': 'image',
                         'Image2.png': 'image', 'Image10.PNG': 'image', 'Alias3.PNG': 'image'}, icons
        record('only recognized regular documents and resolved aliases receive type artwork')

    if screenshot:
        def painted():
            frame = capture(desk.session['display'], desk.session['xauthority'], desk.run/'files-kind-list.png',
                            desk.session['host_window'])
            if not artwork:
                return True
            current = desk.window(FILES)
            scale = desk.state()['outputs'][0]['scale']
            rows = {row['name']: row['geometry'] for row in ui()['visibleRows']}

            def icon_pixels(name):
                box = rows[name]
                x = current['x'] - current['geometry_offset']['x'] + box['x']
                y = current['y'] - current['geometry_offset']['y'] + box['y']
                return (frame.getpixel((i, j)) for i in range(round(x*scale), round((x+27)*scale))
                        for j in range(round(y*scale), round((y+box['height'])*scale)))

            return (sum(r > g+70 and r > b+70 for r, g, b in icon_pixels('Report.pdf')) >= 8
                    and sum(b > r+60 and g > r+30 for r, g, b in icon_pixels('Photo.jpeg')) >= 12
                    and sum(r > b+60 and g > b+20 for r, g, b in icon_pixels('Archive.tar.gz')) >= 8)

        wait(painted, 'the first Files frame contains the expected document icons')
        if artwork:
            record('the screenshot shows the red PDF badge, blue picture and amber archive')

    if screenshot and worktree:
        desk.send('key', 'Home', 'key', 'shift+Down', 'key', 'shift+Down')
        wait(lambda: state()['selected_rows'] == [0, 1, 2], 'select three adjacent rows')
        current = desk.window(FILES)
        scale = desk.state()['outputs'][0]['scale']
        boxes = [row['geometry'] for row in ui()['visibleRows'][:3]]

        palette = 'highContrastColors' if contrast else 'colors'
        tokens = json.loads((ROOT/'ui/tokens.json').read_text())[palette][scheme]
        fill = tuple(bytes.fromhex(tokens['selection' if contrast else 'accent'][1:]))
        focus = tuple(bytes.fromhex(tokens['focus'][1:]))

        def corners(joined):
            shot = desk.run/('joined.png' if joined else 'split.png')
            frame = capture(desk.session['display'], desk.session['xauthority'], shot, desk.session['host_window'])

            def pixel(box, dx, dy):
                x = current['x'] - current['geometry_offset']['x'] + box['x'] + dx
                y = current['y'] - current['geometry_offset']['y'] + box['y'] + dy
                return frame.getpixel((round(x*scale), round(y*scale)))[:3]

            if not ui()['listingFocused']:
                return False
            for i, box in enumerate(boxes):
                selected = joined or i != 1
                if (pixel(box, 210, box['height']//2) == fill) != selected:
                    return False
                focused = i == (2 if joined else 1)
                if contrast and focused and pixel(box, 210, 0) != focus:
                    return False
                for dx in (4, box['width']-5):
                    for dy, inside in ((0, i > 0), (box['height']-1, i < 2)):
                        if (pixel(box, dx, dy) in (fill, focus)) != (joined and inside):
                            return False
            return True

        def compare_viewer(name):
            if not isinstance(desk.remote, ViewerInput):
                return
            first = boxes[0]
            left = current['x'] - current['geometry_offset']['x'] + first['x']
            top = current['y'] - current['geometry_offset']['y'] + first['y']
            region = tuple(round(v*scale) for v in (left, top, left+first['width'],
                                                    top+sum(box['height'] for box in boxes)))
            with Image.open(desk.run/(name+'.png')) as frame:
                expected = frame.crop(region).convert('RGB')

            def restored():
                data = desk.remote.canvas.evaluate("""(c, [x,y,right,bottom]) => {
                    const patch = document.createElement('canvas');
                    patch.width = right-x;
                    patch.height = bottom-y;
                    patch.getContext('2d').drawImage(c, -x, -y);
                    return patch.toDataURL().split(',')[1];
                }""", region)
                received = Image.open(BytesIO(b64decode(data))).convert('RGB')
                received.save(desk.run/('viewer-'+name+'.png'))
                return ImageChops.difference(expected, received).getbbox() is None

            wait(restored, f'viewer restores all RGB pixels of {name} selection', 6)
            record(f'viewer matches the {name} selection across {expected.width} by {expected.height} pixels')

        wait(lambda: corners(True), 'only the outside corners of the selection are rounded')
        compare_viewer('joined')
        desk.send('key', 'ctrl+Up', 'key', 'ctrl+space')
        wait(lambda: state()['selected_rows'] == [0, 2], 'remove the middle row')
        wait(lambda: corners(False), 'separate rows regain their rounded corners')
        compare_viewer('split')
        record('adjacent list selections join and split when the middle row is deselected')

    if worktree:
        desk.send('key', 'Home', 'type', '--clearmodifiers', '--', 'iMage10')
        wait(lambda: selected(state()) == ['Image10.PNG'], 'Shift preserves the existing filename prefix')
        record('mixed-case name input selects the full matching filename')
    desk.send('key', 'Home', 'type', '--clearmodifiers', '--', 'Image2')
    wait(lambda: selected(state()) == ['Image2.png'], 'the real list picks the image by name')
    sorted_view = choose_kind_sort()
    ascending = list(KINDS)
    ascending.insert(3, raw_label)
    assert order(sorted_view) == ascending, order(sorted_view)
    assert selected(sorted_view) == ['Image2.png']
    record('Kind groups matching formats and their links, with a natural name tie-breaker within each group')

    reader = next(event['pid'] for event in reversed(sorted_view['events']) if event['event'] == 'reader_started')
    desk.control_click('files-state.json', FILES, 'descending')
    descending = ready(3, True)
    reversed_order = [*reversed(FOLDERS), *reversed(ascending[len(FOLDERS):])]
    assert order(descending) == reversed_order and selected(descending) == ['Image2.png']
    assert next(event['pid'] for event in reversed(descending['events']) if event['event'] == 'reader_started') == reader
    record('reversing Kind keeps folders first and preserves the selected file and its active directory watcher')

    (home/'Opaque').rename(home/'New report.pdf')
    (home/'Broken.png').unlink()
    (home/'Broken.png').symlink_to('Image10.PNG')
    refreshed = wait(lambda: (snapshot := state())['generation'] > descending['generation'] and not snapshot['busy']
                     and 'New report.pdf' in order(snapshot) and snapshot, 'the real watch sees both filesystem changes')
    new_rows = {row['name']: row for row in refreshed['rows']}
    assert new_rows['New report.pdf']['type_label'] == 'PDF document'
    assert new_rows['Broken.png']['type_label'] == 'PNG image link'
    new_order = [*FOLDERS, raw_label, 'Pipe.png', 'Photo.jpeg', 'New report.pdf', 'Report.pdf', 'Note2.txt', 'Note10.txt',
                 'Alias3.PNG', 'Broken.png', 'Image2.png', 'Image10.PNG', 'Archive.tar.gz']
    assert order(refreshed) == [*reversed(FOLDERS), *reversed(new_order[len(FOLDERS):])], order(refreshed)
    assert selected(refreshed) == ['Image2.png']
    record('directory refresh reclassifies a renamed file and a repaired link while preserving an unrelated selection')

    desk.send('key', 'ctrl+1')
    wait(lambda: ui().get('iconView') and ui()['columns'] > 1, 'the real grid is visible')
    assert order(state()) == order(refreshed) and selected(state()) == ['Image2.png']
    desk.send('key', 'ctrl+2')
    wait(lambda: ui() and not ui()['iconView'] and ui()['listingFocused'], 'the list regains keyboard focus')
    assert order(state()) == order(refreshed) and selected(state()) == ['Image2.png']
    desk.send('key', 'alt+Return')
    properties = wait(lambda: (layout := ui()).get('propertiesVisible') and layout['properties'],
                      'the actual Properties dialog describes the selected PNG')
    assert properties['type_label'] == 'PNG image' and properties['name'] == 'Image2.png'
    desk.send('key', 'Escape')
    wait(lambda: not ui()['propertiesVisible'], 'Properties closes')
    record('list, grid, and Properties agree about the same current type order and selected item')

    desk.send('key', 'ctrl+t')
    APP['expect_tabs'](desk.run, [home, home], 1)
    if folder_sorts:
        assert order(ready(3, True)) == order(refreshed)
        desk.control_click('files-state.json', FILES, 'sort')
        wait(lambda: ui().get('sortPopupVisible'), 'the second tab opens the sort menu')
        desk.send('key', 'Home', 'key', 'Return')
        ready(0, True)
        desk.control_click('files-state.json', FILES, 'descending')
    ready(0, False)
    desk.send('key', 'ctrl+shift+Tab')
    APP['expect_tabs'](desk.run, [home, home], 0)
    assert order(ready(3, True)) == order(refreshed)
    assert selected(state()) == ['Image2.png']
    assert desk.window(FILES)['id'] == window['id']
    record('each tab keeps its own sort and revisiting the first tab restores descending Kind')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument('--remote-input', action='store_true')
    inputs.add_argument('--viewer', choices=('standard', 'hd'))
    parser.add_argument('--scheme', choices=('light', 'dark'), default='light')
    parser.add_argument('--high-contrast', action='store_true')
    parser.add_argument('--screenshot', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.viewer:
        if args.installed_bundle:
            parser.error('--viewer requires the worktree selection checks')
        args.screenshot = True
    base = Path(tempfile.mkdtemp(prefix='files-kinds-', dir=ROOT/'.local/verification'))
    home, run, profile = (base/name for name in ('home', 'session', 'profile'))
    home.mkdir()
    product, bundle, launch = ROOT, None, HELPERS.launch
    if args.installed_bundle:
        product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
    result = dict(passed=False, viewer=args.viewer, remote_input=args.remote_input, checks=[],
                  scheme=args.scheme, high_contrast=args.high_contrast)
    if bundle:
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
    paths = [(product, name) for name in ('files/scan.py', 'files/main.py', 'files/Files.qml', 'scripts/content_handlers.py')]
    artwork = not bundle or (product/'ui/icons/document-pdf.svg').is_file()
    folder_sorts = not bundle or 'class FolderSorts' in (product/'files/main.py').read_text()
    if artwork:
        paths.extend((product, f'ui/icons/document-{kind}.svg') for kind in ('pdf', 'image', 'archive'))
    paths.append((ROOT, 'scripts/verify-files-kinds.py'))
    result['sources'] = {name: hashlib.sha256((folder/name).read_bytes()).hexdigest() for folder, name in paths}

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        options = ('--profile', 'release') + (('--remote-fixed-size',) if args.viewer else ())
        with launch(run, home, profile, remote=bool(args.remote_input or args.viewer), demo=False,
                    extra_env={'LC_MESSAGES': 'C', 'LC_COLLATE': 'C', 'LANGUAGE': 'C'},
                    extra_args=options) as (_, session), ControlClient(session['runtime']) as control, ExitStack() as stack:
            result['core'] = session['compositor_build']['sha256']
            if bundle:
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                    product/'target'/bundle['profile']/'luma-compositor')
            if args.scheme == 'dark' or args.high_contrast:
                # Let first login seed the Dock, global menu and materials.
                # Change only the requested appearance before starting Files.
                preference = profile/'config/luma/appearance.json'
                appearance = json.loads(preference.read_text())
                appearance.update(scheme=args.scheme, high_contrast=args.high_contrast)
                write_private_json(preference, appearance)
                # A contrast change can rearrange the Dock. Wait for the
                # Shell to load it before driving the launcher with the mouse.
                receipt = run/'appearance'/f"{session['shell_pid']}.json"

                def applied():
                    current = json.loads(receipt.read_text())
                    return current['scheme'] == args.scheme and current['high_contrast'] == args.high_contrast

                wait(applied, 'Shell applies the requested theme before launch')
            remote = RemoteInput(session, run, control) if args.remote_input else None
            if args.viewer:
                from playwright.sync_api import sync_playwright
                driver = stack.enter_context(sync_playwright())
                browser = driver.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
                stack.callback(browser.close)
                page = browser.new_page(viewport=dict(width=1280, height=896))
                mode = 'low-bandwidth' if args.viewer == 'standard' else 'hd'
                page.goto(viewer_url((run/'remote-url').read_text().strip(), mode))
                page.locator('body[data-state=connected]').wait_for(timeout=25000)
                remote = ViewerInput(page)
                assert remote.canvas.evaluate('c => [c.width,c.height]') == [1280, 800]
            try:
                exercise(HELPERS.Desktop(run, session, control, remote), home, record, screenshot=args.screenshot,
                         artwork=artwork, folder_sorts=folder_sorts, worktree=not bundle,
                         scheme=args.scheme, contrast=args.high_contrast)
            finally:
                if args.remote_input:
                    remote.close(control)
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(base, flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
