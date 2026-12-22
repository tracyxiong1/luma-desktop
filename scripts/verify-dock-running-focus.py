"""Keep the running mark inside the focused pin as bottom glass changes height."""
from pathlib import Path
import runpy
import tempfile

from PIL import Image

from control_client import ControlClient
from validation import wait

defaults = runpy.run_path(str(Path(__file__).with_name('verify-dock-defaults.py')))
session = defaults['SESSION']


def exercise(desk, base):
    def ui():
        return session['read'](desk.run/'shell-state.json')['switcher_ui']

    desk.open_app('Files', 'org.luma.Files')
    desk.send('mousemove', 120, 100, 'key', 'Super_L+F6')
    wait(lambda: ui()['dock_focus'] == 'launcher', 'keyboard enters Dock')
    for _ in ui()['dock_controls']:
        previous = ui()['dock_focus']
        desk.send('key', 'Tab')
        focus = wait(lambda: key if (key := ui()['dock_focus']) and key != previous else None, 'next control')
        if focus.startswith('application:'):
            break
    for step, width in enumerate((1280, 600, 520, 519, 480, 410, 360, 320, 480, 520)):
        desk.send('windowsize', '--sync', desk.session['host_window'], width, 520)

        def painted():
            state = desk.state()
            output = state['outputs'][0]
            if (output['width'], output['height']) != (width, 520):
                return False
            dock = next(w for w in state['windows'] if w.get('shell_panel') == 'dock')
            view = ui()
            pin = view['dock_buttons'][0]
            mark = pin['status_mark']
            if (view['dock_focus'] != pin['key'] or mark['kind'] != 'running'
                    or view['dock_width'] != dock['width'] or view['dock_height'] != dock['height']):
                return False
            button, dot = pin['geometry'], mark['geometry']
            bottom = round(dock['y'] + button['y'] + button['height'])
            cx = round(dock['x'] + dot['x'] + dot['width']/2)
            cy = int(dock['y'] + dot['y'] + dot['height']/2)
            if bottom - cy < 7:
                return False
            path = base/f'focus-{step}-{width}.png'
            defaults['snapshot'](desk, path)
            with Image.open(path) as frame:
                if frame.size != (width, 520) or not 0 <= cx < width or not 0 <= cy < bottom <= 520:
                    return False
                # The white dot and white inner focus stroke need a dark gap.
                column = [min(frame.getpixel((cx, y))[:3]) for y in range(cy, bottom)]
                return column[0] > 210 and min(column[2:-4]) < 155 and column[-4] > 210

        wait(painted, f'{width}px Files running mark clears the keyboard focus ring')
        print(width, 'passed', flush=True)


def main():
    directory = defaults['ROOT']/'.local/verification'
    directory.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(dir=directory, prefix='dock-running-focus-'))
    print(base, flush=True)
    with tempfile.TemporaryDirectory(dir=base) as private:
        home = Path(private)/'home'
        home.mkdir(mode=0o700)
        run = base/'live'
        with session['launch'](run, home, Path(private)/'profile', demo=False, remote=False,
                               extra_args=['--profile', 'release']) as (_, info):
            with ControlClient(info['runtime']) as control:
                exercise(session['Desktop'](run, info, control, None), base)


if __name__ == '__main__':
    main()
