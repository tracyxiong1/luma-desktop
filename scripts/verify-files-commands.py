#!/usr/bin/env python3
"""Check preview, rename, undo, move and Put Back on an isolated Files desktop."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import tempfile

from PIL import Image

from validation import wait
from validation_apps import ROOT, SESSION, desktop, foreground


def sources():
    paths = (Path(__file__), ROOT/'files/Files.qml', ROOT/'files/FilePreviewPanel.qml',
             ROOT/'files/FileTrashPanel.qml', ROOT/'files/tasks.py', ROOT/'scripts/validation_apps.py',
             ROOT/'remote/viewer.js', ROOT/'remote/text-input.js', ROOT/'target/release/luma-compositor')
    return {str(p.relative_to(ROOT)): sha256(p.read_bytes()).hexdigest() for p in paths}


def identity(path):
    attrs = path.stat()
    return attrs.st_dev, attrs.st_ino, sha256(path.read_bytes()).hexdigest()


def exercise(desk, page, out, result):
    home = desk.run.parent/'home'
    for place in ('Desktop', 'Documents', 'Downloads'):
        target = home/place
        target.mkdir(exist_ok=True)
        (target/'Team.txt').write_text(place)
    folder = home/'Briefs'
    folder.mkdir()
    sibling = home/'Archive'
    sibling.mkdir()
    sample = folder/'Tide.txt'
    text = 'Orbit at 09:30\nOrbit at 12:15\n'
    sample.write_text(text)
    original = identity(sample)
    other = sibling/sample.name
    other.write_text('Keep this one')
    untouched = identity(other)
    moved = home/sample.name
    rename = folder/'Draft.txt'
    first = desk.open_app('Files', 'org.luma.Files')
    press = page.keyboard.press
    read = SESSION['read']

    def state(second=False):
        return read(desk.run/('files-state-2.json' if second else 'files-state.json'))

    def ui(second=False):
        return state(second).get('ui', {})

    def active():
        return foreground(desk, lambda w: w['app_id'] == 'org.luma.Files')

    def listed(path, second=False, *, selected=False):
        value = state(second)
        view = value.get('ui', {})
        if (value.get('path') != str(path.parent) or value.get('busy') or value.get('task_busy')
                or not view.get('listingFocused') or view.get('listingMoving')):
            return False
        return any(row['name'] == path.name and (not selected or value.get('selected_rows') == [i])
                   for i, row in enumerate(value.get('rows', [])))

    def click(path, *, double=False):
        wait(lambda: listed(path), 'a stable list containing '+path.name)
        data = state()
        index = next(i for i, row in enumerate(data['rows']) if row['name'] == path.name)
        view = data['ui']
        assert not view['iconView'] and view['firstVisibleIndex'] == 0
        box = dict(view['listing'], width=140, height=view['rowHeight'])
        box['y'] += index * view['rowHeight']
        position = desk.hit_point(active(), box)
        desk.send('mousemove', *position, 'click', 1)
        if double:
            desk.send('click', 1)
        else:
            wait(lambda: listed(path, selected=True), 'only '+path.name+' selected')

    def photo(label):
        page.wait_for_timeout(450)
        assert page.locator('body').get_attribute('data-state') == 'connected'
        path = out/(label+'.png')
        page.screenshot(path=path)
        result['images'][path.name] = sha256(path.read_bytes()).hexdigest()

    def record(name, path=None):
        assert identity(other) == untouched
        if path:
            assert identity(path) == original
        print(name, flush=True)
        result['checks'].append(name)

    def match(number, offset):
        def found():
            view = ui()
            selected = view.get('previewTextMatch') or {}
            return (view.get('previewFindStatus') == f'{number} of 2 matches'
                    and selected.get('start') == offset and selected['end'] == offset + 5
                    and selected['scrollY'] <= selected['y'] < selected['scrollY'] + view['previewViewport']['height'])
        wait(found, f'preview match {number} highlighted in the visible text')

    click(folder, double=True)
    wait(lambda: listed(sample), 'the selected folder opens')
    click(sample)
    press('Space')
    wait(lambda: ui().get('previewOpened') and ui().get('previewTextPrefix') == text, 'read-only text preview')
    press('Meta+f')
    wait(lambda: ui().get('previewFindQuery', {}).get('focused'), 'preview search field has focus')
    page.keyboard.type('Orbit')
    press('Enter')
    match(1, 0)
    photo('preview-find')
    press('Meta+g')
    match(2, text.rindex('Orbit'))
    press('Meta+Shift+g')
    match(1, 0)
    press('Meta+Backspace')
    page.wait_for_timeout(220)
    assert ui()['previewFindOpen'] and not ui()['operationVisible']
    press('Escape')
    wait(lambda: not ui().get('previewFindOpen'), 'Escape closes only the search bar')
    press('Control+f')
    wait(lambda: ui().get('previewFindOpen'), 'Ctrl-F still opens preview search')
    press('Escape')
    press('Escape')
    wait(lambda: not ui().get('previewVisible') and listed(sample, selected=True), 'original selected file')
    record('Command-F searches the preview, Command-G and Shift-Command-G step both ways and Ctrl-F still works', sample)

    press('Enter')
    wait(lambda: ui().get('operationVisible') and ui()['operationKind'] == 'rename', 'rename activated')
    photo('rename')
    page.keyboard.type('Draft')
    press('Enter')
    wait(lambda: rename.exists() and not sample.exists() and listed(rename, selected=True), 'rename preserves extension')
    record('Return changes the base name and keeps .txt', rename)
    wait(lambda: ui().get('undoTaskVisible'), 'undo rename is available')
    press('Meta+z')
    wait(lambda: not rename.exists() and sample.exists() and listed(sample, selected=True), 'undo restores the exact file')
    photo('undo')
    record('Command-Z restores the selected file and its inode', sample)

    generation = desk.control.request('metrics')['clipboard_generation']
    press('Meta+c')
    wait(lambda: desk.control.request('metrics')['clipboard_generation'] > generation, 'Files published a clipboard offer')
    press('Meta+ArrowUp')
    wait(lambda: listed(folder), 'parent folder regains focus')
    press('AltLeft+MetaRight+v' if result['mac_keys'] else 'Meta+Alt+v')
    wait(lambda: moved.exists() and not sample.exists() and listed(moved, selected=True), 'the original moves up')
    photo('move')
    record('Move Here preserves inode and contents and leaves a namesake untouched', moved)

    press('Meta+f')
    wait(lambda: ui().get('nameFilterOpen'), 'name filter is shown')
    page.keyboard.type('Tide')
    wait(lambda: ui().get('nameFilterText') == 'Tide', 'the file filter is active')
    press('Meta+Backspace')
    page.wait_for_timeout(250)
    assert not ui()['operationVisible'] and moved.exists()
    press('Escape')
    wait(lambda: listed(moved), 'return from the name filter')
    click(moved)
    press('Meta+Backspace')
    wait(lambda: ui()['operationVisible'] and ui()['operationKind'] == 'trash'
         and ui()['operationAccept']['focused'], 'the explicit Trash action is focused')
    assert ui()['operationCancel']['x'] < ui()['operationAccept']['x']
    photo('trash-confirm')
    # A hidden footer can still report its previous geometry and take Return.
    # Verify the painted primary action after inline rename, then use the mouse.
    canvas = page.locator('#desktop canvas').first.bounding_box()
    x, y = desk.hit_point(active(), ui()['operationAccept'])
    x, y = round(x + canvas['x']), round(y + canvas['y'])
    with Image.open(out/'trash-confirm.png') as screen:
        fill = screen.crop((x-26, y-12, x+26, y+12)).convert('RGB')
        colors = fill.getcolors(fill.width * fill.height)
        assert sum(n for n, (r, g, b) in colors if b > r + 60 and b > g + 30) > 300, 'primary action is visible'
    press('Escape')
    wait(lambda: not ui()['operationVisible'] and listed(moved, selected=True), 'Escape cancels the move')
    press('Meta+Backspace')
    wait(lambda: ui()['operationVisible'] and ui()['operationAccept']['focused'], 'Trash reopens after Escape')
    desk.click(active(), ui()['operationCancel'])
    wait(lambda: not ui()['operationVisible'] and listed(moved, selected=True), 'Cancel is clickable')
    record('Command-Backspace is scoped to the list and Escape leaves the file in place', moved)
    press('Meta+Backspace')
    wait(lambda: ui()['operationVisible'] and ui()['operationKind'] == 'trash'
         and ui()['operationAccept']['focused'], 'the original item is still selected')
    press('Enter')
    trash = desk.run/'data/Trash'
    store = trash/'files'
    wait(lambda: not moved.exists() and store.is_dir() and len(list(store.iterdir())) == 1,
         'one recoverable item in this session Trash')
    archived, = store.iterdir()
    assert (trash/'info'/(archived.name+'.trashinfo')).is_file()
    record('Return moves one file into the session Trash with recovery metadata', archived)
    desk.click_panel_control('dock', lambda: next((row['geometry'] for row in
                             read(desk.run/'shell-state.json')['switcher_ui']['dock_controls']
                             if row['key'] == 'trash' and row['in_view']), None), 'the Dock Trash icon')
    wait(lambda: active() and active()['id'] != first['id'] and ui(True).get('trashVisible')
         and any(r['name'] == moved.name and r['select'].get('focused') for r in ui(True)['trashRows']),
         'the new Files window focuses the correct Trash entry')
    press('Space')
    wait(lambda: ui(True)['trashSelectedCount'] == 1, 'the checkbox is selected')
    photo('put-back')
    press('Meta+Backspace')
    wait(lambda: moved.exists() and not archived.exists() and not ui(True)['trashVisible']
         and listed(moved, True, selected=True), 'Put Back returns the original selection')
    assert not list(store.iterdir()) and not list((trash/'info').iterdir())
    photo('restored')
    record('The same chord puts the selected item back and selects it in the second window', moved)
    result['readback'] = dict(name=moved.name, sha256=original[2], same_inode=identity(moved)==original,
                              untouched_namesake=identity(other)==untouched, empty_trash=True)
    for shortcut, path in (('Meta+Shift+d', home/'Desktop/Team.txt'),
                           ('Meta+Shift+o', home/'Documents/Team.txt'),
                           ('Meta+Alt+l', home/'Downloads/Team.txt'),
                           ('Meta+Shift+h', moved)):
        press(shortcut)
        wait(lambda: listed(path, True), shortcut+' reaches '+path.parent.name)
        if path.parent.name == 'Desktop':
            photo('desktop-folder')
        assert state()['path'] == str(home) and identity(moved) == original
    assert all((home/p/'Team.txt').read_text() == p for p in ('Desktop', 'Documents', 'Downloads'))
    record('Command shortcuts navigate only the active window to Desktop, Documents, Downloads and Home', moved)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mac-keys', action='store_true', help='simulate Mac keyboard mapping in the viewer')
    args = parser.parse_args()
    target = ROOT/'.local/verification'
    target.mkdir(parents=True, exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix='files-commands-', dir=target))
    print(out, flush=True)
    result = dict(passed=False, checks=[], images={}, sources=sources(), mac_keys=args.mac_keys)
    try:
        with tempfile.TemporaryDirectory(prefix='luma-file-keys-') as base:
            with desktop(Path(base), mac_keys=args.mac_keys) as (desk, page):
                result['browser'] = page.context.browser.version
                result['core'] = desk.session['compositor_build']['sha256']
                assert result['core'] == result['sources']['target/release/luma-compositor']
                try:
                    exercise(desk, page, out, result)
                except AssertionError:
                    page.screenshot(path=out/'failed.png')
                    raise
        assert result['sources'] == sources() and len(result['checks']) == 8
        result['passed'] = True
    finally:
        (out/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
