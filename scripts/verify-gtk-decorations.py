#!/usr/bin/env python3
"""Find the three native GTK controls in rendered pixels and use real input."""
import argparse
import json
from pathlib import Path
import runpy
import tempfile

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_dock import activate_window

ROOT = Path(__file__).resolve().parents[1]
session = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))


def exercise(base, version, dark):
    run = base / version
    home = base / (version + '-home')
    home.mkdir(mode=0o700)
    env = {'GTK_THEME': 'Luma:dark'} if dark else {}
    with session['launch'](run, home, None, demo=False, extra_env=env,
                           extra_args=('--profile', 'release', '--with-' + version)) as (_, live):
        with ControlClient(live['runtime']) as control:
            desk = session['Desktop'](run, live, control, None)

            def window():
                return next((w for w in desk.state()['windows'] if w['role'] == 'application' and w['mapped']), None)

            first = wait(lambda: (w if (w := window()) and w['buffer'] else None), 'GTK window')
            target = first['id']
            if not first['active']:
                activate_window(control, run, target, desk.send)

            def controls():
                w = window()
                if not w or w['id'] != target or not w['active'] or w['layout_pending']:
                    return None
                frame = capture(live['display'], live['xauthority'], None, live['host_window'])
                x, y = w['x'], w['y']
                pixels = frame.crop((x, y, x + 110, y + 48)).convert('RGB').load()
                centers = []
                for rgb in [(255, 95, 87), (254, 188, 46), (40, 200, 64)]:
                    points = [(i, j) for j in range(48) for i in range(110) if pixels[i, j] == rgb]
                    if len(points) < 40:
                        return None
                    centers.append((x + round(sum(p[0] for p in points) / len(points)),
                                    y + round(sum(p[1] for p in points) / len(points))))
                assert [cx - centers[0][0] for cx, _ in centers] == [0, 20, 40], centers
                if not w['maximized']:
                    assert centers[0][0] - x == 22, (centers, x)
                assert len({p[1] for p in centers}) == 1
                return frame, centers

            frame, centers = wait(controls, 'initial GTK controls')
            x, y = centers[0]
            assert (frame.getpixel((x+60, y))[0] < 128) == dark
            desk.send('mousemove', 1250, 650, 'click', 1)
            wait(lambda: not window()['active'], 'desktop takes focus')

            def backdrop():
                shot = capture(live['display'], live['xauthority'], None, live['host_window'])
                expected = (87, 90, 99) if dark else (201, 203, 209)
                if all(shot.getpixel(point) == expected for point in centers):
                    return shot

            muted = wait(backdrop, 'inactive title buttons')
            muted.crop((x-30, y-22, x+96, y+22)).save(run/'inactive.png')
            desk.send('mousemove', x, y+7)

            def inactive_hover():
                shot = capture(live['display'], live['xauthority'], None, live['host_window'])
                red = shot.crop((x-6, y-6, x+6, y+6)).convert('RGB')
                if sum(n for n, color in red.getcolors() if color == (255, 95, 87)) < 20:
                    return None
                if version == 'gtk4' and shot.getpixel((x+20, y-3)) != (254, 188, 46):
                    return None
                return shot.crop((x-30, y-22, x+96, y+22))

            wait(inactive_hover, 'inactive hover restores colors').save(run/'inactive-hover.png')
            assert not window()['active']
            desk.send('mousemove', x+90, y)
            wait(backdrop, 'leaving controls restores inactive colors')
            desk.send('click', 1)
            wait(lambda: window()['active'], 'title bar restores focus')

            def click(index):
                frame, centers = wait(controls, 'left-aligned native controls')
                if not (run / 'controls.png').exists():
                    frame.save(run / 'controls.png')
                # Leave the entire disc visible above the cursor hotspot.
                desk.send('mousemove', centers[index][0], centers[index][1] + 7)
                restore = window()['maximized']

                def revealed():
                    shot = capture(live['display'], live['xauthority'], None, live['host_window'])
                    for i, (cx, cy) in enumerate(centers):
                        patch = shot.crop((cx - 4, cy - 4, cx + 5, cy + 5)).convert('L')
                        ink = sum(patch.histogram()[:(85, 135, 90)[i]])
                        # GTK 4 reveals the whole windowcontrols group.
                        if (ink >= 4) != (version == 'gtk4' or i == index):
                            return None
                        # Inward-pointing restore triangles cover less area.
                        if i == index == 2 and (ink < 13) != restore:
                            return None
                    x, y = centers[0]
                    return shot.crop((x - 14, y - 14, centers[-1][0] + 14, y + 14))

                strip = wait(revealed, 'native hover symbols')
                strip.save(run / ('restore.png' if restore else f'hover-{index}.png'))
                # Exercise the inner edges facing the neighbouring control.
                dx = 8 if index == 0 or restore else -8
                desk.send('mousemove', centers[index][0] + dx, centers[index][1], 'click', 1)

            for maximized in (True, False):
                click(2)
                wait(lambda: (w := window()) and w['id'] == target and w['maximized'] == maximized
                     and not w['layout_pending'], 'green toggles maximize')
            click(1)
            wait(lambda: (w := window()) and w['id'] == target and w['minimized'], 'yellow minimizes')
            activate_window(control, run, target, desk.send)
            click(0)
            wait(lambda: not window(), 'red closes')
            return dict(target=target, actions=['maximize', 'restore', 'minimize', 'dock restore', 'close'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dark', action='store_true')
    args = parser.parse_args()
    directory = ROOT / '.local/verification'
    directory.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='gtk-decorations-', dir=directory))
    print(base, flush=True)
    result = dict(passed=False, dark=args.dark)
    try:
        for toolkit in ('gtk', 'gtk4'):
            result[toolkit] = exercise(base, toolkit, args.dark)
        result['passed'] = True
    finally:
        (base / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
