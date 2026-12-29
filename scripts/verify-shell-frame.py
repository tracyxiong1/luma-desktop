#!/usr/bin/env python3
"""A delayed Shell frame must not re-expose a stationary desktop background."""
from io import BytesIO
from pathlib import Path
import tempfile
import time

from PIL import Image

from validation import paused_process, wait
from validation_apps import ROOT, desktop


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


def main():
    parent = ROOT/'.local/verification'
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent, prefix='shell-frame-') as folder:
        with desktop(Path(folder), scale=2, extra_env={'WAYLAND_DEBUG': 'client'}) as (desk, page):
            exercise(desk, page)
    print('CI_SHELL_FRAME 2 delayed visible dock stable')


if __name__ == '__main__':
    main()
