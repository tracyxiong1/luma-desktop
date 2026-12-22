"""Check menu-bar Search against the live Dock while resizing the output."""
import json
from pathlib import Path
import runpy
import tempfile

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
        desk.send('mousemove', round(search['x'] + search['width']/2), 0, 'click', 1)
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
            # A hidden Search header dismisses the query. Reopen only after
            # the button returns, as in the first-login keyboard sequence.
            desk.send('key', 'f')
            wait(lambda: shell()['catalog_query'] == 'f', 'Search receives input')
            desk.send('windowsize', '--sync', desk.session['host_window'], 432, height)
            wait(lambda: not shell()['top_panel']['search_button']['visible']
                 and not shell()['catalog_popup_visible'], 'hidden header closes Search')
            desk.send('windowsize', '--sync', desk.session['host_window'], width, height)
            wait(header, 'Search returns')
        else:
            desk.send('key', 'Escape')
        wait(lambda: not shell()['catalog_popup_visible'], 'Search dismisses')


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
