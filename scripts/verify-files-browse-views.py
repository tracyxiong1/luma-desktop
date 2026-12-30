#!/usr/bin/env python3
"""Exercise Files Columns and Gallery through a disposable desktop's real viewer."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import shutil
import tempfile

from validation import source_digests, wait
from validation_apps import ROOT, desktop


FILES = 'org.luma.Files'


def sources():
    return source_digests(ROOT, ROOT, drivers=('scripts/verify-files-browse-views.py', 'scripts/validation_apps.py'),
                          runtime=('files/main.py', 'files/Files.qml', 'files/browse_views.py', 'files/FileColumn.qml',
                                   'files/FileSelectionPreview.qml', 'files/preview.py', 'files/preview_worker.py',
                                   'files/scan.py', 'files/thumbnails.py', 'files/menu_translations.py'))


def exercise(desk, page, out, result):
    home = desk.run.parent/'home'
    album = home/'Travel'
    archive = album/'Archive'
    archive.mkdir(parents=True)
    (home/'Reports').mkdir()
    (home/'Notes.txt').write_text('Weekend notes\n')
    (archive/'July.txt').write_text('Summer collection\n')
    checklist = album/'Checklist.txt'
    checklist.write_text('Saturday\n\n • Tripod\n • Camera\n • Water bottle\n')
    image = album/'Blue hour.jpg'
    shutil.copyfile(ROOT/'ui/wallpapers/blue-hour.jpg', image)
    shutil.copyfile(ROOT/'ui/wallpapers/tide.png', album/'Tide.png')
    for icon, name in [('desktops', 'Desktop'), ('windows', 'Projects'), ('settings', 'Studio')]:
        shutil.copyfile(ROOT/f'ui/icons/dock-{icon}.png', album/f'{name}.png')
    original = {p: sha256(p.read_bytes()).hexdigest() for p in (home/'Notes.txt', *album.rglob('*')) if p.is_file()}
    press = page.keyboard.press
    log = desk.run/'files-state.json'

    def state():
        return json.loads(log.read_text()) if log.exists() else {}

    def ui():
        return state().get('ui', {})

    def selected(path, mode, names, *, child=None, preview=None):
        data = state()
        view = data.get('ui', {})
        if (data.get('busy', True) or view.get('viewMode') != mode or Path(data['path']) != path
                or not view.get('listingFocused') or not view.get('nativeFocused') or data.get('error')):
            return False
        if {data['rows'][i]['name'] for i in data['selected_rows']} != set(names):
            return False
        if child is not None and (not view['childColumn'].get('ready') or view['childColumn']['count'] != child):
            return False
        if preview:
            inline = view['viewPreview']
            return (view['viewWorkers']['current'] and inline.get('kind') == preview
                    and inline.get('status') == 'ready' and inline.get(preview))
        return True

    def expect(path, mode, *names, **options):
        wait(lambda: selected(path, mode, names, **options), f'{mode} selection {names} and {options}')

    def record(check, screenshot=None):
        if screenshot:
            page.mouse.move(110, 525)
            page.wait_for_timeout(400)
            assert page.locator('body').get_attribute('data-state') == 'connected'
            page.screenshot(path=out/(screenshot+'.png'), scale='css')
        print(check, flush=True)
        result['checks'].append(check)

    def click_side(which, row):
        view = ui()
        box = view[which]
        assert 0 <= row < box['count']
        desk.click(desk.window(FILES), dict(box, y=box['y'] + row * view['rowHeight'], height=view['rowHeight']))

    def resize(width):
        window = desk.window(FILES)
        frame = ui()['resizeFrame']
        handle = next(h for h in frame['handles'] if h['name'] == 'right')
        x, y = desk.hit_point(window, dict(x=frame['origin']['x'] + handle['x'], y=frame['origin']['y'] + handle['y'],
                                         width=handle['w'], height=handle['h']))
        desk.send('mousemove', x, y, 'mousedown', 1)
        try:
            wait(lambda: desk.control.request('metrics').get('pointer_resize_window') == window['id'],
                 'window manager accepted a pointer resize')
            desk.send('mousemove', x - round((frame['width'] - width) * result['scale']), y)
            wait(lambda: abs(ui()['resizeFrame']['width'] - width) <= 2, 'real window narrowed')
        finally:
            desk.send('mouseup', 1)
        wait(lambda: not desk.window(FILES)['layout_pending'], 'window resize complete')

    desk.open_app('Files', FILES)
    expect(home, 'list', 'Reports')
    press('ArrowDown')
    expect(home, 'list', album.name)
    press('Meta+3')
    expect(home, 'columns', album.name, child=7)
    assert not ui()['parentColumn']
    record('Columns shows the selected folder without navigating or exposing the parent of Home', 'columns')
    click_side('childColumn', 0)
    expect(album, 'columns', archive.name, child=1)
    wait(lambda: ui()['parentColumn'].get('index') == 1, 'current folder highlighted by identity')
    record('Child click navigates to the exact selected directory entry and shows its children', 'nested')
    click_side('parentColumn', 0)
    expect(home, 'columns', 'Reports', child=0)
    press('ArrowDown')
    expect(home, 'columns', album.name, child=7)
    press('ArrowRight')
    expect(album, 'columns', archive.name, child=1)
    press('ArrowLeft')
    expect(home, 'columns', album.name, child=7)
    press('ArrowRight')
    expect(album, 'columns', archive.name, child=1)
    press('ArrowDown')
    expect(album, 'columns', image.name, preview='image')
    record('Ancestor click and arrow navigation preserve the current directory and file', 'column-preview')

    press('Meta+4')
    expect(album, 'gallery', image.name, preview='image')
    wait(lambda: any(r['name'] == image.name and r['thumbnail'] for r in ui()['visibleRows']), 'thumbnail rendered')
    record('Gallery renders a full image and a thumbnail for the same selection', 'gallery')
    press('ArrowRight')
    expect(album, 'gallery', checklist.name, preview='text')
    assert not ui()['viewPreview']['image']
    record('Right Arrow replaces the previous picture with the selected text preview', 'gallery-next')
    press('Space')
    wait(lambda: state()['preview'].get('text_sha256') == original[checklist] and ui()['previewVisible']
         and ui()['viewWorkers']['quiet'] and not ui()['viewPreview'], 'independent Quick Look owns the preview')
    press('Escape')
    expect(album, 'gallery', checklist.name, preview='text')
    record('Space opens the original document in Quick Look, Escape resumes the inline preview')
    press('Meta+t')
    wait(lambda: len(state()['tabs']) == 2, 'New Tab opens a second tab')
    expect(album, 'gallery', archive.name)
    press('ArrowRight')
    expect(album, 'gallery', image.name, preview='image')
    press('Meta+w')
    expect(album, 'gallery', checklist.name, preview='text')
    assert len(state()['tabs']) == 1
    press('Shift+ArrowLeft')
    expect(album, 'gallery', checklist.name, image.name)
    wait(lambda: ui()['viewWorkers']['quiet'] and not ui()['viewWorkers']['current'], 'no renderer for a group')
    press('Meta+1')
    expect(album, 'icons', checklist.name, image.name)
    press('Meta+2')
    expect(album, 'list', checklist.name, image.name)
    assert not ui()['viewPreview']
    record('Tabs restore independent selections, range selection survives Icons and List', 'list-return')

    for index in range(24):
        (album/f'Zoom {index:02}.txt').write_text(f'Shot {index:02}\n')
    wait(lambda: len(state()['rows']) == 31 and not state()['busy'], 'folder watch discovered all new items')
    press('Control+4')
    expect(album, 'gallery', checklist.name, image.name)
    press('Home')
    expect(album, 'gallery', archive.name)
    desk.send('mousemove', *desk.hit_point(desk.window(FILES), ui()['listing']))
    page.mouse.wheel(0, 480)
    wait(lambda: ui()['firstVisibleIndex'] > 0, 'ordinary wheel moves the horizontal strip')
    expect(album, 'gallery', archive.name)
    press('End')
    expect(album, 'gallery', 'Zoom 23.txt', preview='text')
    wait(lambda: ui()['endVisibleIndex'] == 31, 'End reveals the last item')
    press('Home')
    for key in ['ArrowRight', 'ArrowRight', 'ArrowRight', 'ArrowLeft']:
        press(key)
    expect(album, 'gallery', checklist.name, preview='text')
    wait(lambda: ui()['firstVisibleIndex'] == 0, 'selection brought back into view')
    record('Mouse wheel, Home, End and rapid selection keep the strip and current preview in sync')
    press('Control+3')
    expect(album, 'columns', checklist.name, preview='text')
    resize(400)
    expect(album, 'columns', checklist.name, preview='text')
    assert not ui()['parentColumn'] and ui()['listing']['width'] >= 140
    record('Narrow Columns drops the ancestor and retains the current selection and detail', 'narrow-columns')
    press('Meta+4')
    expect(album, 'gallery', checklist.name, preview='text')
    press('ArrowLeft')
    expect(album, 'gallery', image.name, preview='image')
    record('Narrow Gallery keeps the active file visible', 'narrow-gallery')
    press('Meta+2')
    expect(album, 'list', image.name)
    wait(lambda: ui()['viewWorkers']['quiet'] and not ui()['viewWorkers']['current'], 'all auxiliary workers stopped')
    assert all(sha256(path.read_bytes()).hexdigest() == digest for path, digest in original.items())
    record('List releases auxiliary readers and renderers, all original fixture bytes are unchanged')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scale', choices=(1, 2), default=1, type=int)
    args = parser.parse_args()
    root = ROOT/'.local/verification'
    root.mkdir(parents=True, exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix='files-browse-views-', dir=root))
    print(out, flush=True)
    result = dict(passed=False, checks=[], scale=args.scale, sources=sources())
    try:
        with tempfile.TemporaryDirectory(prefix='luma-files-views-') as base:
            with desktop(Path(base), scale=args.scale) as (desk, page):
                result.update(core=desk.session['compositor_build']['sha256'], browser=page.context.browser.version)
                try:
                    exercise(desk, page, out, result)
                except Exception:
                    page.screenshot(path=out/'failure.png', scale='css')
                    raise
        assert result['sources'] == sources(), 'Files changed during verification'
        result['passed'] = True
    finally:
        (out/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
