#!/usr/bin/env python3
"""Check editor commands against real selections and a private desktop clipboard."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import tempfile
from urllib.parse import quote

from validation import wait
from validation_apps import ROOT, SESSION, desktop


def sources():
    paths = ('scripts/verify-text-commands.py', 'scripts/validation_apps.py',
             'ui/Luma/TextCommands.qml', 'ui/Luma/qmldir', 'shell/Probe.qml',
             'files/Files.qml', 'files/FileTrashPanel.qml', 'files/FilePreviewPanel.qml',
             'settings/SettingsFinder.qml', 'remote/text-input.js', 'remote/viewer.js',
             'target/release/luma-compositor')
    return {path: sha256((ROOT/path).read_bytes()).hexdigest() for path in paths}


def exercise(desk, page, out, result, *, data=None):
    home = desk.run.parent/'home'
    sample = home/'Brief.txt'
    content = 'Orbit in two lines.\nOrbit at noon.\n'
    sample.write_text(content)
    trash = (data or desk.run/'data')/'Trash'
    trash.mkdir(mode=0o700, parents=True, exist_ok=True)
    for directory in ('files', 'info'):
        (trash/directory).mkdir(mode=0o700, parents=True, exist_ok=True)
    archived = trash/'files/Report.txt'
    archived.write_text('Isolated Trash fixture')
    info = trash/'info/Report.txt.trashinfo'
    info.write_text('[Trash Info]\nDeletionDate=2026-12-07T12:00:00\nPath='+quote(str(home/archived.name))+'\n')
    original = [(p, p.stat().st_ino, p.read_bytes()) for p in (sample, archived, info)]
    key = page.keyboard.press
    read = SESSION['read']
    report = desk.run/'files-state.json'

    def ui():
        return read(report).get('ui', {})

    def metrics():
        return desk.control.request('metrics')

    def record(name, check):
        page.wait_for_timeout(350)
        assert page.locator('body').get_attribute('data-state') == 'connected'
        result['images'][name] = sha256(page.screenshot(path=out/(name+'.png'))).hexdigest()
        result['checks'].append(check)
        print(check, flush=True)

    def listing():
        wait(lambda: ui().get('listingFocused') and ui()['nativeFocused'] and not ui()['busy'], 'Files listing')

    def edit(name, value, expected):
        # Prove that the selection survives an unbound Command chord. Verify
        # the pasted value, not just the fact that a clipboard owner changed.
        before = metrics()['clipboard_generation']
        key('Meta+a')
        key('Meta+p')
        key('Meta+c')
        wait(lambda: metrics()['clipboard_generation'] > before, name+' copies the selection')
        page.keyboard.type('Other', delay=25)
        wait(lambda: value() == 'Other', name+' replaces all selected text')
        key('Meta+a')
        key('Meta+v')
        wait(lambda: value() == expected, name+' pastes the original text')
        key('Meta+a')
        key('Meta+x')
        wait(lambda: not value(), name+' cuts the query')
        key('Meta+z')
        wait(lambda: value() == expected, name+' undoes the cut in the field')
        key('Meta+Shift+z')
        wait(lambda: not value(), name+' redoes the cut')
        key('Control+v')
        wait(lambda: value() == expected, name+' retains native Ctrl+V')
        record(name, name+' preserves the selection and supports copy, cut, paste, undo and redo')

    desk.open_app('Files', 'org.luma.Files')
    page.mouse.move(88, 258)
    listing()
    key('Meta+f')
    wait(lambda: ui()['nameFilterInput'].get('focused'), 'name filter focus')
    page.keyboard.type('Brief', delay=25)
    wait(lambda: ui()['nameFilterText'] == 'Brief', 'name filter is ready')
    initial = metrics()
    assert initial['clipboard_generation'] == 0 and initial['clipboard_snapshot_formats'] == 0
    for chord in ('Control+v', 'Meta+v'):
        key(chord)
        key('x')
        wait(lambda: ui()['nameFilterText'] == 'Briefx', chord+' with no text leaves the filter intact')
        key('Backspace')
        wait(lambda: ui()['nameFilterText'] == 'Brief', 'ordinary typing still works')
    record('empty', 'Ctrl+V and Command+V with an empty clipboard do not insert letters')
    edit('filter', lambda: ui()['nameFilterText'], 'Brief')
    key('Meta+Enter')
    wait(lambda: (ui().get('subfolderSearch') or {}).get('state') == 'ready', 'subfolder search ready')
    key('Meta+a')
    key('Meta+p')
    key('x')
    wait(lambda: ui()['nameFilterText'] == 'x', 'recursive search retains the Command+A selection')
    key('Escape')
    wait(lambda: not ui()['subfolderSearch'] and ui()['nameFilterOpen'], 'return to local filter')
    key('Escape')
    listing()
    for name, chord in (('address', 'Control+l'), ('go', 'Meta+Shift+g')):
        key(chord)
        wait(lambda: ui()['goFocused'] if name == 'go' else ui()['address']['focused'], name+' has focus')
        page.keyboard.type('Brief', delay=25)
        wait(lambda: ui()['addressText'] == 'Brief', name+' draft')
        edit(name, lambda: ui()['addressText'], 'Brief')
        key('Escape')
        listing()
        assert read(report)['path'] == str(home)
    key('Home')
    wait(lambda: read(report)['selected_rows'] == [0], 'the only file is selected')
    key('Enter')
    wait(lambda: ui()['operationKind'] == 'rename' and ui()['destination']['focused'], 'rename field')
    edit('rename', lambda: ui()['destinationText'], sample.name)
    key('Escape')
    listing()
    key('Space')
    wait(lambda: ui().get('previewOpened') and ui().get('previewTextPrefix') == content, 'text preview')
    key('Meta+f')
    wait(lambda: ui()['previewFindQuery'].get('focused'), 'preview Find')
    page.keyboard.type('Orbit', delay=25)
    key('Meta+a')
    key('Meta+c')
    page.keyboard.type('Other', delay=25)
    key('Meta+f')
    key('Meta+v')
    key('Enter')
    for chord, number in ((None, 1), ('Meta+g', 2), ('Meta+Shift+g', 1)):
        if chord:
            key(chord)
        wait(lambda: ui()['previewFindStatus'] == f'{number} of 2 matches', 'expected pasted text match')
    record('preview', 'Preview Find accepts pasted text and keeps both match navigation commands')
    key('Escape')
    wait(lambda: not ui()['previewFindOpen'], 'close only Find')
    key('Escape')
    listing()
    desk.click_panel_control('dock', lambda: next((r['geometry'] for r in
        read(desk.run/'shell-state.json')['switcher_ui']['dock_controls']
        if r['key'] == 'trash' and r['in_view']), None), 'Dock Trash')
    report = desk.run/'files-state-2.json'
    wait(lambda: ui().get('trashVisible') and not ui()['trashLoading']
         and [row['name'] for row in ui()['trashRows']] == [archived.name], 'Trash shows the synthetic file')
    key('Meta+f')
    wait(lambda: ui()['trashFilter'].get('focused'), 'Trash name filter')
    page.keyboard.type('Report', delay=25)
    wait(lambda: ui()['trashAppliedFilter'] == 'Report' and ui()['trashTotal'] == 1, 'Trash filter applied')
    edit('trash', lambda: ui()['trashFilterText'], 'Report')
    wait(lambda: ui()['trashAppliedFilter'] == 'Report' and ui()['trashTotal'] == 1, 'restored Trash filter')
    desk.open_app('System Settings', 'org.luma.Settings')
    report = desk.run/'display-settings.json'
    wait(lambda: ui().get('native_focused'), 'Settings window')
    key('Meta+f')
    wait(lambda: ui()['finder']['field']['focused'], 'Settings search')
    page.keyboard.type('desktop files', delay=25)
    wait(lambda: ui()['finder']['query'] == 'desktop files', 'Settings query')
    edit('settings', lambda: ui()['finder']['query'], 'desktop files')
    assert all(p.stat().st_ino == inode and p.read_bytes() == contents for p, inode, contents in original)
    result['checks'].append('The original file, Trash file and restore metadata keep their identity and bytes')


def exercise_ime(desk, page, out, result):
    key = page.keyboard.press
    for name, app, report in (('Files', 'org.luma.Files', 'files-state.json'),
                              ('System Settings', 'org.luma.Settings', 'display-settings.json')):
        def ui():
            return SESSION['read'](desk.run/report).get('ui', {})

        def composing():
            return bool(desk.window(app).get('input_popups'))

        def focused():
            view = ui()
            field = view.get('nameFilterInput') if app == 'org.luma.Files' else view.get('finder', {}).get('field')
            return field and field.get('focused')

        def query():
            view = ui()
            return view.get('nameFilterText') if app == 'org.luma.Files' else view['finder']['query']

        desk.open_app(name, app)
        wait(lambda: ui().get('nativeFocused') or ui().get('native_focused'), name+' native focus')
        key('Meta+f')
        wait(focused, name+' search focus')
        page.keyboard.type('seed', delay=45)
        wait(lambda: query() == 'seed', 'Latin prefix')
        page.locator('#ime').click()
        for character in 'nihao':
            key(character)
            page.wait_for_timeout(90)
        wait(composing, 'Fcitx candidate window')
        for chord in ('Meta+a', 'Meta+p', 'Meta+v'):
            key(chord)
            page.wait_for_timeout(250)
            assert focused() and composing() and query() == 'seed', chord
        result['images'][app] = sha256(page.screenshot(path=out/(app+'.png'))).hexdigest()
        key('Space')
        wait(lambda: focused() and query() == 'seed你好' and not composing(), 'commit the unchanged candidate')
        result['checks'].append(name+' retains the focus, candidate and Latin prefix through Command chords')
        page.locator('#ime').click()
        key('Escape')
        key('Control+w')
        wait(lambda: not desk.window(app), name+' closes')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ime', action='store_true', help='check live Fcitx composition in both applications')
    args = parser.parse_args()
    target = ROOT/'.local/verification'
    target.mkdir(parents=True, exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix='text-commands-', dir=target))
    print(out, flush=True)
    result = dict(passed=False, checks=[], images={}, ime=args.ime, source_sha256=sources())
    try:
        with tempfile.TemporaryDirectory(prefix='luma-edit-') as base, desktop(Path(base), ime=args.ime) as (desk, page):
            result.update(core=desk.session['compositor_build']['sha256'], browser=page.context.browser.version)
            assert result['core'] == result['source_sha256']['target/release/luma-compositor']
            try:
                if args.ime:
                    exercise_ime(desk, page, out, result)
                else:
                    exercise(desk, page, out, result)
            except Exception:
                page.screenshot(path=out/'failure.png')
                raise
        assert len(result['checks']) == (2 if args.ime else 9)
        assert result['source_sha256'] == sources(), 'sources changed during validation'
        result['passed'] = True
    finally:
        (out/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
