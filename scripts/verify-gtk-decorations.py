#!/usr/bin/env python3
"""Find the three native GTK controls in rendered pixels and use real input."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import runpy
import tempfile

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_remote import RemoteInput
from validation_dock import activate_window

ROOT = Path(__file__).resolve().parents[1]
session = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))


def exercise(base, version, dark, fractional):
    run = base / version
    home = base / (version + '-home')
    home.mkdir(mode=0o700)
    env = {'GTK_THEME': 'Luma:dark'} if dark else {}
    with session['launch'](run, home, None, demo=False, extra_env=env, remote=fractional,
                           extra_args=('--profile', 'release', '--with-' + version)) as (_, live):
        with ControlClient(live['runtime']) as control, ExitStack() as stack:
            remote = RemoteInput(live, run, control) if fractional else None
            desk = session['Desktop'](run, live, control, remote)
            scale = 1.5 if fractional else 1
            if remote:
                stack.callback(remote.close, control)
                remote.configure_output(1280, 800, scale)
                wait(lambda: desk.state()['outputs'][0]['scale'] == scale, 'fractional output')

            def px(logical):
                return round(logical * scale)

            def window():
                return next((w for w in desk.state()['windows'] if w['role'] == 'application' and w['mapped']), None)

            first = wait(lambda: (w if (w := window()) and w['buffer'] else None), 'GTK window')
            target = first['id']
            if not first['active']:
                activate_window(control, run, target, desk.send)

            colors = [(255, 95, 87), (254, 188, 46), (40, 200, 64)]

            def controls():
                w = window()
                if not w or w['id'] != target or not w['active'] or w['layout_pending']:
                    return None
                frame = capture(live['display'], live['xauthority'], None, live['host_window'])
                x, y = px(w['x']), px(w['y'])
                pixels = frame.crop((x, y, x + px(110), y + px(48))).convert('RGB').load()
                centers = []
                for rgb in colors:
                    points = [(i, j) for j in range(px(48)) for i in range(px(110)) if pixels[i, j] == rgb]
                    if len(points) < 40:
                        return None
                    xs, ys = zip(*points)
                    # Antialiasing affects the centroid of the solid fill. Use its bounds.
                    centers.append((x + (min(xs)+max(xs)+1)//2, y + (min(ys)+max(ys)+1)//2))
                assert [cx - centers[0][0] for cx, _ in centers] == [0, px(20), px(40)], centers
                if not w['maximized']:
                    assert centers[0][0] - x == px(22), (centers, x)
                assert len({p[1] for p in centers}) == 1
                return frame, centers

            frame, centers = wait(controls, 'initial GTK controls')
            assert frame.size == (px(1280), px(800))
            initial_centers = centers
            x, y = centers[0]
            assert (frame.getpixel((x+px(60), y))[0] < 128) == dark
            desk.send('mousemove', px(1250), px(650), 'click', 1)
            wait(lambda: not window()['active'], 'desktop takes focus')

            def backdrop():
                shot = capture(live['display'], live['xauthority'], None, live['host_window'])
                # Center fills from Luma's inactive-dark.svg and inactive.svg.
                expected = (87, 90, 99) if dark else (162, 165, 172)
                if all(shot.getpixel(point) == expected for point in centers):
                    return shot

            muted = wait(backdrop, 'inactive title buttons')
            muted.crop((x-px(30), y-px(22), x+px(96), y+px(22))).save(run/'inactive.png')
            desk.send('mousemove', x, y+px(7))

            def inactive_hover():
                shot = capture(live['display'], live['xauthority'], None, live['host_window'])
                for (cx, cy), rgb in zip(centers, colors):
                    # A filtered 1.5× glyph leaves few exact-color pixels.
                    r = px(6)
                    patch = shot.crop((cx-r, cy-r, cx+r, cy+r)).convert('RGB')
                    count = sum(n for n, color in patch.getcolors(patch.width * patch.height)
                                if max(abs(a-b) for a, b in zip(color, rgb)) <= (8 if fractional else 0))
                    if (count >= 20) != (version == 'gtk4' or cx == x):
                        return None
                return shot.crop((x-px(30), y-px(22), x+px(96), y+px(22)))

            wait(inactive_hover, 'inactive hover restores colors').save(run/'inactive-hover.png')
            assert not window()['active']
            desk.send('mousemove', x+px(90), y)
            wait(backdrop, 'leaving controls restores inactive colors')
            desk.send('click', 1)
            wait(lambda: window()['active'], 'title bar restores focus')

            def click(index):
                # Let GTK clear the previous group hover after the window moves.
                desk.send("mousemove", px(500), px(250))
                frame, centers = wait(controls, 'left-aligned native controls')
                if not (run / 'controls.png').exists():
                    frame.save(run / 'controls.png')
                # Leave the entire disc visible above the cursor hotspot.
                desk.send('mousemove', centers[index][0], centers[index][1] + px(7))
                restore = window()['maximized']

                def revealed():
                    shot = capture(live['display'], live['xauthority'], None, live['host_window'])
                    for i, (cx, cy) in enumerate(centers):
                        patch = shot.crop((cx - px(4), cy - px(4), cx + px(4), cy + px(4))).convert('L')
                        ink = sum(patch.histogram()[:(85, 135, 90)[i]])
                        # GTK 4 reveals the whole windowcontrols group.
                        if (ink >= 4) != (version == 'gtk4' or i == index):
                            return None
                        # Inward-pointing restore triangles cover less area.
                        if i == index == 2 and (ink < 13 * scale**2) != restore:
                            return None
                    x, y = centers[0]
                    return shot.crop((x - px(14), y - px(14), centers[-1][0] + px(14), y + px(14)))

                strip = wait(revealed, 'native hover symbols')
                strip.save(run / ('restore.png' if restore else f'hover-{index}.png'))
                # Exercise the inner edges facing the neighbouring control.
                dx = 8 if index == 0 or restore else -8
                desk.send('mousemove', centers[index][0] + px(dx), centers[index][1], 'click', 1)

            for maximized in (True, False):
                click(2)
                wait(lambda: (w := window()) and w['id'] == target and w['maximized'] == maximized
                     and not w['layout_pending'], 'green toggles maximize')
            click(1)
            wait(lambda: (w := window()) and w['id'] == target and w['minimized'], 'yellow minimizes')
            activate_window(control, run, target, desk.send)
            click(0)
            wait(lambda: not window(), 'red closes')
            return dict(target=target, scale=scale, centers=initial_centers, actions=['maximize', 'restore', 'minimize', 'dock restore', 'close'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dark', action='store_true')
    parser.add_argument('--fractional', action='store_true', help='use remote input at 1.5×')
    args = parser.parse_args()
    directory = ROOT / '.local/verification'
    directory.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='gtk-decorations-', dir=directory))
    print(base, flush=True)
    result = dict(passed=False, dark=args.dark, fractional=args.fractional)
    try:
        for toolkit in ('gtk', 'gtk4'):
            result[toolkit] = exercise(base, toolkit, args.dark, args.fractional)
        result['passed'] = True
    finally:
        (base / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
