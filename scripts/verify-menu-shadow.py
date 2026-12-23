#!/usr/bin/env python3
"""Measure Shell popup shadows against the actual desktop before and after dismissal."""
import argparse
import json
from pathlib import Path
import runpy
import tempfile

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def exercise(desk, result, compact):
    def panel():
        return SESSION['read'](desk.run/'shell-state.json').get('top_panel', {})

    def frame():
        session = desk.session
        return capture(session['display'], session['xauthority'], None, session['host_window'])

    def popup():
        box = desk.control.request('metrics').get('shell_popup_geometry')
        return box if box and box['width'] > 0 and box['height'] > 0 else None

    if compact or desk.remote:
        width, height = (640, 480) if compact else (1440, 960)
        if desk.remote:
            desk.remote.configure_output(width, height, 1.5)
        else:
            change = desk.control.request('configure_output', width=width, height=height, scale=1.5)
            assert change['status'] == 'accepted', change
        wait(lambda: desk.state()['outputs'][0]['scale'] == 1.5, 'fractional output')
    scale = desk.state()['outputs'][0]['scale']
    output = desk.state()['outputs'][0]
    size = output['physical_width'], output['physical_height']
    def ready():
        surfaces = {w.get('shell_panel'): w.get('buffer') for w in desk.state()['windows'] if w['visible']}
        return all((surfaces.get(role) or {}).get('width') == size[0] for role in ('wallpaper', 'menu_bar'))
    wait(ready, 'wallpaper and menu bar commit at the requested width')
    header = wait(lambda: panel().get('desktop_button'), 'Spaces header')
    top = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'menu_bar' and w['visible'])
    def background():
        im = frame()
        return im if im.size == size and im.getpixel((100, 150)) != (26, 26, 26) else None
    before = wait(background, 'wallpaper')
    before.save(desk.run/'desktop.png')
    desk.click(top, header)
    wait(lambda: panel().get('menu', {}).get('native_focused'), 'Spaces menu')
    def values(image, pixels):
        return [sum(image.getpixel(point)[:3]) for point in pixels]

    def shaded():
        # Text wrapping can resize the popup after the first native commit.
        box = popup()
        if not box:
            return None
        x, y, w, h = (box[k] for k in ('x', 'y', 'width', 'height'))
        # At the minimum width the right edge can be against the screen.
        edge, direction = (x, -1) if compact else (x+w, 1)
        points = [(edge+4*direction, y+h/2), (x+w/2, y+h+4),
                  (edge+40*direction, y+h/2), (x+w/2, y-5)]
        pixels = [(round(px*scale), round(py*scale)) for px, py in points]
        image = frame()
        original = values(before, pixels)
        sampled = values(image, pixels)
        result.update(geometry=box, scale=scale, original=original, open=sampled)
        if (all(0.55*a < b < 0.94*a for a, b in zip(original[:2], sampled[:2]))
                and sampled[2:] == original[2:] and box == popup()):
            return image, pixels, original

    image, pixels, original = wait(shaded, 'soft shadow on side and bottom only')
    image.save(desk.run/'spaces.png')
    if compact:
        assert size == (960, 720), size
        box = result['geometry']
        assert 0 <= box['x'] <= width - box['width'] and 0 <= box['y'] <= height - box['height'], box
        headers = [panel()[key] for key in ('system_button', 'desktop_title', 'file_button', 'view_button',
                                            'go_button', 'desktop_button', 'window_button', 'search_button')]
        assert all(h.get('visible', True) and h['width'] > 0 for h in headers), headers
        assert all(a['x'] + a['width'] <= b['x'] for a, b in zip(headers, headers[1:])), headers
        rows = panel()['menu']['actions']
        assert rows and all(r['visible'] and not r.get('label_truncated') for r in rows), rows
        result['shortcuts'] = [r['shortcut_text'] for r in rows if r.get('shortcut_text')]
        assert result['shortcuts'] == ['⌘ D', '⌘ F9', '⌘ F10'], result['shortcuts']
    desk.send('mousemove', *pixels[0], 'click', 1)
    wait(lambda: not popup(), 'click through shadow dismisses menu')
    wait(lambda: values(frame(), pixels) == original, 'no shadow left on the desktop')

    # A throw to the upper-left corner should reach the system menu.
    result['system_button'] = panel()['system_button']
    star = result['system_button']
    assert star['x'] == star['y'] == 0, star
    strip = before.crop((0, 0, round(star['width'] * scale), round(star['height'] * scale)))
    ink = strip.convert('L').point(lambda v: 255 if v > 180 else 0).getbbox()
    assert ink, 'missing system symbol'
    result['symbol_center'] = (ink[0] + ink[2]) / (2 * scale)
    assert abs(result['symbol_center'] - 28) <= 1, result['symbol_center']
    desk.send('mousemove', 0, 0, 'click', 1)

    def system_open():
        ui = SESSION['read'](desk.run/'shell-state.json')['switcher_ui']
        return (ui.get('catalog_popup_native_focused')
                and ui['catalog_actions']['result_desktop_id'] == 'system:desktop.show'
                and popup())

    result['corner_popup'] = wait(system_open, 'system menu opens at (0, 0)', 4)
    frame().save(desk.run/'corner-menu.png')
    desk.send('key', 'Escape')
    wait(lambda: not popup(), 'Escape closes the corner menu')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--compact', action='store_true', help='test the 640×480 logical desktop')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='menu-shadow-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'session'
    home.mkdir(mode=0o700)
    result = dict(passed=False)
    try:
        with SESSION['launch'](run, home, base/'profile', demo=False, remote=args.remote_input,
                               extra_args=('--profile', 'release')) as (_, session), ControlClient(session['runtime']) as control:
            result['core'] = session['compositor_build']
            remote = RemoteInput(session, run, control) if args.remote_input else None
            try:
                exercise(SESSION['Desktop'](run, session, control, remote), result, args.compact)
            finally:
                if remote:
                    remote.close(control)
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
