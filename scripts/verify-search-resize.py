"""Check menu-bar Search against the live Dock while resizing the output."""
import json
from pathlib import Path
import runpy
import tempfile
import time

from PIL import Image

from control_client import ControlClient
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
DOCK = runpy.run_path(str(ROOT/'scripts/verify-dock-defaults.py'))
SESSION = DOCK['SESSION']


def exercise(desk):
    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    sizes = [(528, 600), (528, 430), (528, 600), (528, 430), (800, 800), (528, 430)]
    for index, (width, height) in enumerate(sizes):
        desk.send('windowsize', '--sync', desk.session['host_window'], width, height)
        wait(lambda: (o := desk.state()['outputs'][0])['height'] == height and o['width'] == width,
             'output resized')

        def header():
            panel = shell()['top_panel']
            button = panel['search_button']
            if button['visible'] and panel['width'] == width:
                return button

        search = wait(header, 'Search header')
        center = round(search['x'] + search['width']/2)
        desk.send('mousemove', center, 0)
        if index == 0:
            def hint():
                return shell()['top_panel'].get('header_hint', {})

            initial = wait(hint, 'hover shows the Search label')
        desk.send('click', 1)
        wait(lambda: shell()['switcher_ui']['catalog_popup_native_focused'], 'Search opens')

        desk.send('key', 'ctrl+a', 'key', 'BackSpace')

        def fits():
            ui = shell()['switcher_ui']
            actions = ui['catalog_actions']
            if 'scope_legend' not in actions:
                return False
            popup = desk.control.request('metrics').get('shell_popup_geometry')
            dock = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock')
            sample = dict(popup=popup, dock_y=dock['y'], legend=actions['scope_legend'],
                          buttons=len(actions['search_scopes']), focused=actions['search_focused'])
            if not samples or samples[-1] != sample:
                samples.append(sample)
                print(height, sample, flush=True)
            return (popup and popup['width'] == min(600, width - 24)
                    and 2 * popup['x'] + popup['width'] == width
                    and popup['height'] == min(484, dock['y'] - 36)
                    and 32 <= popup['y'] <= dock['y'] - popup['height'] - 4
                    and ui['catalog_popup_native_focused'] and sample['focused']
                    and (sample['buttons'] == 4 and not sample['legend'] if height >= 600
                         else not sample['buttons'] and sample['legend'] == '> 系统   >> 计划   ? 文件   ?? 文本'))
        samples = []
        try:
            wait(fits, 'Search fits above Dock and switches category layout', 4)
        finally:
            DOCK['snapshot'](desk, desk.run/f'search-{index}.png')
            (desk.run/f'search-{index}.json').write_text(json.dumps(samples, indent=2))
        if index == 2:
            state = shell()
            rows = state['filtered_catalog']
            pins = [r['desktop_id'] for r in state['dock_applications'] if r['pinned']]
            assert [r['desktop_id'] for r in rows[:len(pins)]] == pins
            assert [i for i, r in enumerate(rows) if r.get('after_pins')] == [len(pins)]
            first = state['switcher_ui']['catalog_actions']['result_popup_geometry']
            popup = samples[-1]['popup']
            # The divider should be in the 4px gap, clear of both rows.
            y = round(popup['y'] + first['y'] + len(pins)*(first['height'] + 4) - 2)
            def divided():
                path = desk.run/'pin-divider.png'
                DOCK['snapshot'](desk, path)
                with Image.open(path) as frame:
                    for x in (width//3, width//2, 2*width//3):
                        above, line, below = [frame.getpixel((x, y+dy))[1] for dy in (-1, 0, 1)]
                        if min(above, below) - line < 15:
                            return False
                    return True
            wait(divided, 'visible line between pinned and alphabetical results')
            # A hidden Search header dismisses the query. Reopen only after
            # the button returns, as in the first-login keyboard sequence.
            desk.send('key', 'f')
            wait(lambda: shell()['catalog_query'] == 'f', 'Search receives input')
            wait(lambda: (rows := shell()['filtered_catalog']) and not any(r.get('after_pins') for r in rows),
                 'typing removes the pinned section')
            desk.send('windowsize', '--sync', desk.session['host_window'], 432, height)
            wait(lambda: not shell()['top_panel']['search_button']['visible']
                 and not shell()['catalog_popup_visible'], 'hidden header closes Search')
            desk.send('windowsize', '--sync', desk.session['host_window'], width, height)
            wait(header, 'Search returns')
        else:
            desk.send('key', 'Escape')
        wait(lambda: not shell()['catalog_popup_visible'], 'Search dismisses')
        if index == 0:
            time.sleep(.8)  # Longer than the 600 ms hover delay.
            DOCK['snapshot'](desk, desk.run/'search-dismissed.png')
            assert not hint(), hint()
            desk.send('mousemove', center, 105)
            wait(lambda: not hint(), 'pointer leaves Search')
            desk.send('mousemove', center, 0)
            wait(lambda: hint().get('text') == initial['text'], 'fresh hover restores the Search label')
            area = (round(initial['x']), round(initial['y']),
                    round(initial['x'] + initial['width']), round(initial['y'] + initial['height']))
            with Image.open(desk.run/'search-dismissed.png') as before:
                pixels = before.crop(area).tobytes()

            def painted():
                path = desk.run/'search-reentered.png'
                DOCK['snapshot'](desk, path)
                with Image.open(path) as frame:
                    return frame.crop(area).tobytes() != pixels

            wait(painted, 'the restored Search label reaches the screen')


def main():
    base = Path(tempfile.mkdtemp(prefix='search-resize-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home = base/'home'
    home.mkdir(mode=0o700)
    with SESSION['launch'](base/'live', home, base/'profile', demo=False,
                           extra_env={'LC_ALL': 'zh_CN.UTF-8'}, extra_args=('--profile', 'release')) as (_, session):
        with ControlClient(session['runtime']) as control:
            exercise(SESSION['Desktop'](base/'live', session, control))


if __name__ == '__main__':
    main()
