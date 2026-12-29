#!/usr/bin/env python3
"""Check delayed Shell frames, launcher rendering and grid activation through the viewer."""
from io import BytesIO
from pathlib import Path
import tempfile
import time

from PIL import Image

from application_model import install_fixture_entry
from validation import paused_process, wait
from validation_apps import ROOT, SESSION, desktop

CATALOG_SIZE = 96


def grid_return(desk):
    # Populate the reuse pool with distant rows before opening the actions
    # list. The index alone cannot tell us which app a recycled tile targets.
    desk.open_launcher()
    desk.send('key', 'ctrl+a', 'key', 'BackSpace')

    def catalog():
        state = SESSION['read'](desk.run/'shell-state.json')
        return state if not state['catalog_query'] and len(state['filtered_catalog']) >= CATALOG_SIZE else None

    initial = wait(catalog, 'unfiltered application catalog')
    rows = initial['filtered_catalog']
    first = 'org.luma.Files.desktop'
    assert rows[0]['desktop_id'] == first
    opening = initial['switcher_ui']['catalog_actions']['opening']

    def actions():
        return SESSION['read'](desk.run/'shell-state.json')['switcher_ui']['catalog_actions']

    def selected(target):
        def current():
            a = actions()
            return (a['opening'] == opening and not a['desktop_id'] and a['grid_columns']
                    and a['result_focused'] and a['result_in_view'] and a['result_desktop_id'] == target
                    and a['result_popup_geometry'])
        return wait(current, 'focused tile matches the selected desktop entry')

    desk.send('key', 'Down')
    selected(first)
    desk.send('key', 'End')
    selected(rows[-1]['desktop_id'])
    desk.send('key', 'Home')
    box = selected(first)
    desk.send('key', 'Right')
    selected(rows[1]['desktop_id'])
    popup = desk.control.request('metrics')['shell_popup_geometry']
    scale = desk.state()['outputs'][0]['scale']
    x = round((popup['x'] + box['x'] + box['width']/2)*scale)
    y = round((popup['y'] + box['y'] + box['height']/2)*scale)
    desk.send('mousemove', x, y, 'click', 3)
    wait(lambda: actions()['desktop_id'] == first, 'actions for Files')
    desk.send('key', 'Left')
    selected(first)
    assert not desk.window('org.luma.Files')
    desk.send('key', 'Return')
    wait(lambda: (w := desk.window('org.luma.Files')) and w['active'], 'restored tile launches Files')


def exercise(desk, page):
    # The Shell is the only client in this disposable session with a surface
    # the size of the output. Count its full repaints, not RFB refreshes.
    output = desk.state()['outputs'][0]
    extent = output['physical_width'], output['physical_height']
    damage = b'.damage_buffer(0, 0, %d, %d)' % extent

    def repaints():
        with (desk.run/'shell.log').open('rb') as log:
            data = log.read(1024 * 1024)
            assert not log.read(1), 'Incomplete Shell trace'
        return data.count(damage)

    def visible(rgb):
        with Image.open(BytesIO(page.screenshot())) as image:
            point = image.getpixel((image.width//2, image.height//2))
            return all(abs(a - b) < 14 for a, b in zip(point[:3], rgb, strict=True))

    def wallpaper(rgb):
        target = desk.run/'config/wallpaper.png'
        pending = target.with_suffix('.pending')
        Image.new('RGB', (64, 64), rgb).save(pending, format='PNG')
        pending.chmod(0o600)
        pending.replace(target)

    blue, red = (15, 35, 222), (222, 39, 17)
    wallpaper(blue)
    wait(lambda: visible(blue), 'initial wallpaper in the browser')
    before = repaints()
    assert before, 'No full-size wallpaper commit'
    with paused_process(desk.session['compositor_pid']):
        wallpaper(red)
        wait(lambda: repaints() > before, 'wallpaper update awaiting its frame callback', 2)
        # Force a missed Qt exposure timer (100 ms, sampled periodically).
        # No callback can reach the Shell until the compositor resumes.
        time.sleep(.3)
        pending = repaints()
    wait(lambda: visible(red), 'updated wallpaper after the delayed frame')
    desk.send('key', 'Super_L+F6')
    wait(lambda: desk.state()['dock_keyboard']['active'], 'Dock keyboard focus')
    desk.send('key', 'Escape')
    wait(lambda: not desk.state()['dock_keyboard']['active'], 'Dock keyboard released')
    assert visible(red)
    assert repaints() == pending, 'Frame callback caused a redundant full wallpaper repaint'

    # Sample both caps and the repeated middle clear of labels and icons.
    # All three must pick up an underlying change while the grid stays open.
    def tinted_grid(channel, shorter_than=None):
        metrics = desk.control.request('metrics')
        rect = metrics['shell_popup_geometry']
        if not rect or not metrics['popup_grid'] or (shorter_than and rect['height'] >= shorter_than):
            return None
        height = rect['height']
        with Image.open(BytesIO(page.locator('#desktop canvas').first.screenshot())) as image:
            assert image.size == extent
            x = (rect['x'] + 9) * 2
            for row in (16, height//2, height - 16):
                color = image.getpixel((x, (rect['y'] + row) * 2))
                if min(color[:3]) < 175 or color[channel] - color[2 - channel] < 12:
                    return None
        return height

    desk.open_launcher()
    height = wait(lambda: tinted_grid(0), 'launcher over the red wallpaper')
    wallpaper(blue)
    wait(lambda: tinted_grid(2) == height, 'live blue tint across the entire launcher')
    desk.send('key', 'ctrl+a', 'type', '--clearmodifiers', '--', 'org.luma.Notes.desktop')
    wait(lambda: tinted_grid(2, shorter_than=height), 'filtered launcher keeps the refreshed background')
    desk.send('key', 'Escape')
    wait(lambda: not desk.control.request('metrics')['shell_popup_geometry'], 'launcher dismissed')


def main():
    parent = ROOT/'.local/verification'
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent, prefix='shell-frame-') as folder:
        base = Path(folder)
        catalog = base/'catalog'
        for i in range(CATALOG_SIZE):
            install_fixture_entry(catalog, f'grid-{i}.desktop', f'Grid {i:02}', ['/usr/bin/true'], visible=True)
        with desktop(base, scale=2, extra_env={'WAYLAND_DEBUG': 'client',
                                               'XDG_DATA_DIRS': str(catalog)}) as (desk, page):
            exercise(desk, page)
            grid_return(desk)
    print('CI_SHELL_FRAME 2 delayed visible dock stable grid actions')


if __name__ == '__main__':
    main()
