#!/usr/bin/env python3
"""Exercise virtual dual output through the real authenticated Chromium viewer."""
import argparse
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import time
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from session_profile import SessionProfile
from validation import wait


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('mixed_dpi_validation', ROOT/'scripts/verify-mixed-dpi.py')
mixed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mixed)
dual, helpers = mixed.dual, mixed.helpers


class Viewer(helpers.Desktop):
    def __init__(self, run, session, control, page):
        super().__init__(run, session, control, remote=True)
        self.page = page
        self.canvas = page.locator('canvas')

    def point(self, x, y):
        box = self.canvas.bounding_box()
        pixels = self.canvas.evaluate('(canvas) => [canvas.width, canvas.height]')
        assert box and all(pixels)
        return box['x'] + x * box['width'] / pixels[0], box['y'] + y * box['height'] / pixels[1]

    def window_point(self, window, output, x, y):
        origin = 0 if output['primary'] else self.state()['outputs'][0]['physical_width']
        offset = window['geometry_offset']
        return self.point(
            origin + (window['x'] - output['x'] - offset['x'] + x) * output['scale'],
            (window['y'] - output['y'] - offset['y'] + y) * output['scale'],
        )

    def click(self, window, box):
        primary = self.state()['outputs'][0]
        self.page.mouse.click(*self.window_point(window, primary, box['x'] + box['width'] / 2,
                                                box['y'] + box['height'] / 2))

    def send(self, command, *args):
        if command == 'key':
            for key in args:
                self.page.keyboard.press({'ctrl+a': 'Control+A', 'Return': 'Enter'}.get(key, key))
        elif command == 'type':
            self.page.keyboard.type(args[-1])
        else:
            raise AssertionError(command)

    def pixels(self, *points):
        return self.canvas.evaluate(
            '(canvas, points) => points.map(([x,y]) => Array.from(canvas.getContext("2d").getImageData(x,y,1,1).data).slice(0,3))',
            points,
        )


def wait_mode(desk, width, height, primary_scale, secondary_scale):
    extent = [round(width * primary_scale), round(height * primary_scale)]

    def matched():
        state = desk.state()
        left, right = state['outputs']
        canvas = state['output_canvas']
        view = desk.page.evaluate('''() => {
          const canvas = document.querySelector('canvas');
          return {state: document.body.dataset.state, dpr: devicePixelRatio,
                  pixels: canvas && [canvas.width, canvas.height]};
        }''')
        if (view != dict(state='connected', dpr=primary_scale, pixels=extent)
                or [canvas['width'], canvas['height'], canvas['scale']] != [width, height, primary_scale]
                or [canvas['physical_width'], canvas['physical_height']] != extent
                or [left['scale'], right['scale']] != [primary_scale, secondary_scale]
                or left['pending_configuration_id'] is not None
                or left['configuration_id'] != right['configuration_id']
                or left['configuration_id'] != canvas['configuration_id']
                or not canvas['configuration_id']):
            return None
        left_px = extent[0] // 2
        right_px = extent[0] - left_px
        assert dual.rect(left) == [0, 0, math.ceil(left_px / primary_scale), height]
        assert dual.rect(right) == [left['width'], 0, math.ceil(right_px / secondary_scale),
                                    math.ceil(extent[1] / secondary_scale)]
        assert [(o['physical_width'], o['physical_height']) for o in (left, right)] == [
            (left_px, extent[1]), (right_px, extent[1])]
        assert not any(output['virtual_scale_editable'] for output in (left, right))
        return canvas, left, right

    return wait(matched, 'Chromium, framebuffer and actual Wayland output modes settle', 18)


def exercise(desk, report, secondary_scale, record):
    page = desk.page
    metrics = page.context.new_cdp_session(page)
    leases = []
    errors = []

    def socket_opened(socket):
        lease = parse_qs(urlsplit(socket.url).query).get('lease')
        if lease:
            leases.append(lease[0])

    def viewport(width, height, scale):
        metrics.send('Emulation.setDeviceMetricsOverride', dict(width=width, height=height,
                     deviceScaleFactor=scale, mobile=False))

    page.on('websocket', socket_opened)
    page.on('pageerror', lambda error: errors.append(str(error)))
    viewport(1520, 1020, 1.25)
    page.goto((desk.run/'remote-url').read_text().strip())
    canvas, left, right = wait_mode(desk, 1280, 800, 1.25, secondary_scale or 1.25)
    assert len(leases) == 1
    assert desk.control.request('configure_output', width=1280, height=800, scale=1)['status'] == 'rejected'
    topology = page.evaluate('async lease => (await fetch("/output?lease=" + lease)).json()', leases[0])
    assert topology['output'] == left and topology['outputs'] == [left, right] and topology['canvas'] == canvas
    record('authenticated viewer negotiates the complete canvas and two individual output modes',
           canvas=canvas, outputs=[dual.rect(left), dual.rect(right)])

    colors = [list(mixed.LEFT), list(mixed.RIGHT)]
    wait(lambda: desk.pixels((60, 60), (1520, 60)) == colors, 'both wallpaper colors appear in decoded Chromium pixels')
    record('decoded Chromium framebuffer shows both wallpapers', pixels=colors)

    original = desk.open_app('Output Probe', dual.APP)
    data = wait(lambda: value if (value := helpers.read(report)).get('dpr') == 1.25 else None,
                'actual Qt client enumerates both outputs and starts on the primary')
    assert [screen['rect'] for screen in sorted(data['screens'], key=lambda s: s['rect'][0])] == [
        dual.rect(left), dual.rect(right)]
    assert data['window']['name'] == left['name']
    page.mouse.move(*desk.window_point(original, left, 30, 15))
    page.mouse.down()
    page.mouse.move(*desk.point(1080, 290), steps=12)
    page.mouse.up()
    wait(lambda: (value := helpers.read(report)).get('window', {}).get('name') == right['name']
         and value.get('dpr') == right['scale'], 'browser drag crosses the physical seam and updates Qt DPR')
    shifted = desk.window(dual.APP)
    assert shifted['id'] == original['id'] and shifted['x'] >= right['x']
    record('browser drag moves the original window across the seam and updates Qt DPR',
           dpr=right['scale'], rect=dual.rect(shifted))

    def click_probe(output, x, y):
        page.mouse.click(*desk.window_point(desk.window(dual.APP), output, x, y))
        return wait(lambda: pos if (pos := helpers.read(report).get('click')) and abs(pos[0] - x) <= 2
                    and abs(pos[1] - y) <= 2 else None, 'browser click reaches the intended Qt logical coordinate')

    position = click_probe(right, 75, 115)
    record('browser pointer hits the correct right logical coordinate', click=position)

    page.keyboard.press('F11')
    wait(lambda: (w := desk.window(dual.APP)) and w['fullscreen'] and not w['layout_pending']
         and dual.rect(w) == dual.rect(right), 'original probe is fullscreen on the right only')
    page.locator('#fit').check()
    page.locator('#resize').check()
    viewport(1532, 940, 1.25)
    measure = page.locator('#desktop').bounding_box()
    assert measure
    expanded_width, expanded_height = (int(measure[key]) // 4 * 4 for key in ('width', 'height'))
    expanded, expanded_left, expanded_right = wait_mode(
        desk, expanded_width, expanded_height, 1.25, secondary_scale or 1.25)
    assert expanded_right['x'] > right['x']
    assert expanded_left['physical_width'] + 1 == expanded_right['physical_width']
    wait(lambda: (w := desk.window(dual.APP)) and w['fullscreen'] and not w['layout_pending']
         and dual.rect(w) == dual.rect(expanded_right), 'right fullscreen moves with the logical seam')
    position = click_probe(expanded_right, 112, 130)
    record('wider viewer viewport moves the logical seam and keeps both halves of an odd pixel width',
           canvas=expanded, outputs=[dual.rect(expanded_left), dual.rect(expanded_right)], click=position)

    viewport(1132, 825, 1.5)
    measure = page.locator('#desktop').bounding_box()
    assert measure and measure['width'] < 1280
    new_height = max(480, int(measure['height']) // 4 * 4)
    after_canvas, after_left, after_right = wait_mode(desk, 1280, new_height, 1.5, secondary_scale or 1.5)
    extent = after_canvas['physical_width'], after_canvas['physical_height']
    fullscreen = wait(lambda: w if (w := desk.window(dual.APP)) and w['fullscreen'] and not w['layout_pending']
                      and dual.rect(w) == dual.rect(after_right) else None,
                      'right fullscreen survives the viewer viewport and DPR change')
    assert fullscreen['id'] == original['id'] and after_canvas['configuration_id'] > expanded['configuration_id']
    samples = [list(mixed.LEFT), list(dual.COLOR)]
    wait(lambda: desk.pixels((65, 65), (extent[0] - 60, extent[1] - 60)) == samples,
         'decoded pixels keep fullscreen on the right after a dynamic viewer resize')
    click_probe(after_right, 129, 145)
    record('viewer minimum width and DPR change keep a usable right fullscreen surface',
           canvas=after_canvas, outputs=[dual.rect(after_left), dual.rect(after_right)], pixels=samples)

    note = desk.window('org.luma.Probe')
    assert note and note['x'] < after_right['x']
    page.mouse.click(*desk.window_point(note, after_left, 100, 180))
    page.keyboard.type('left after right fullscreen', delay=20)
    wait(lambda: helpers.read(desk.run/'qt-ime.json').get('text') == 'left after right fullscreen',
         'left Notes accepts actual browser typing while right remains fullscreen')
    assert desk.window(dual.APP)['fullscreen']
    record('left browser input remains usable alongside right fullscreen')

    page.locator('#disconnect').click()
    page.wait_for_selector('body[data-state=disconnected]', state='attached')
    wait(lambda: desk.control.request('remote_input_status')['remote_input']['phase'] == 'fenced',
         'old authenticated browser input lease is fenced')
    page.locator('#reconnect').click()
    wait_mode(desk, 1280, new_height, 1.5, secondary_scale or 1.5)
    assert len(leases) == 2 and leases[0] != leases[1]
    stale = page.evaluate('async lease => (await fetch("/output?lease=" + lease)).status', leases[0])
    assert stale == 409
    position = click_probe(after_right, 170, 180)
    await_restore = desk.window(dual.APP)['id']
    assert await_restore == original['id']
    page.keyboard.press('F11')
    restored = wait(lambda: w if (w := desk.window(dual.APP)) and not w['fullscreen']
                    and not w['layout_pending'] else None, 'same window restores after reconnect')
    assert restored['id'] == original['id'] and restored['x'] >= after_right['x']
    assert not errors, errors
    record('a fresh authenticated lease preserves both outputs and the original window',
           click=position, rect=dual.rect(restored))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--secondary-scale', type=float, choices=(1.0, 1.25, 1.5, 2.0))
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'remote-dual-output-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile, run = base/'home', base/'profile', base/'session'
    home.mkdir(parents=True, mode=0o700)
    lease = SessionProfile(profile)
    config = Path(lease.environment()['XDG_CONFIG_HOME'])
    mixed.wallpaper.write_image(config/'wallpaper.png', mixed.LEFT)
    digest = hashlib.sha256(mixed.SECONDARY.encode()).hexdigest()
    mixed.wallpaper.write_image(config/f'wallpaper-output-{digest}.png', mixed.RIGHT)
    lease.close()

    sources = dual.workspace.sources()
    paths = ('scripts/verify-remote-dual-output.py', 'scripts/verify-mixed-dpi.py', 'scripts/verify-dual-output.py',
             'scripts/verify-dual-wallpaper.py', 'scripts/verify-wallpaper.py', 'scripts/browser_fixture.py',
             'scripts/wallpaper.py', 'shell/WallpaperWindow.qml', 'remote/input_owner.py', 'remote/gateway.py',
             'remote/index.html', 'remote/viewer.js', 'remote/connection-health.js')
    sources.update({name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in paths})
    result = dict(passed=False, checks=[], source_sha256=sources, fixed_secondary_scale=args.secondary_scale)

    def record(name, **evidence):
        result['checks'].append(dict(name=name, passed=True, **evidence))
        print(name, flush=True)

    flags = ['--with-virtual-dual-output']
    if args.secondary_scale is not None:
        flags += ['--virtual-secondary-scale', str(args.secondary_scale)]
    try:
        with helpers.launch(run, home, profile, remote=True, extra_args=flags) as (_, session):
            report = dual.install_probe(base, profile, run)
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with sync_playwright() as playwright, ControlClient(session['runtime']) as control:
                browser = BrowserFixture(run, playwright, (1520, 1020))
                try:
                    exercise(Viewer(run, session, control, browser.page), report, args.secondary_scale, record)
                finally:
                    browser.close()
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
