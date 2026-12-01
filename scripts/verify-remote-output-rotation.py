#!/usr/bin/env python3
"""Rotate a real virtual Wayland output through the authenticated Chromium toolbar."""
import argparse
import base64
import hashlib
import importlib.util
from io import BytesIO
import json
import os
from pathlib import Path
import signal
import time
from urllib.parse import parse_qs, urlsplit

from PIL import Image
from playwright.sync_api import sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from session_profile import SessionProfile
from validation import wait


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('remote_dual_validation', ROOT/'scripts/verify-remote-dual-output.py')
remote = importlib.util.module_from_spec(spec)
spec.loader.exec_module(remote)
mixed, dual, helpers = remote.mixed, remote.dual, remote.helpers
rotation_fixture = mixed.wallpaper.load('virtual-output-rotation')
ROTATE = '/output/secondary/rotation'


def exercise(desk, report, fixed_scale, record):
    page = desk.page
    select = page.locator('#secondary-rotation')
    button = page.locator('#secondary-display')
    preview = page.locator('#preview-output')
    metrics = page.context.new_cdp_session(page)
    leases, input_events, requests, errors = [], [], [], []

    def watch_socket(socket):
        lease = parse_qs(urlsplit(socket.url).query).get('lease')
        if lease:
            leases.append(lease[0])
            socket.on('framesent', lambda frame: input_events.append(frame[0])
                      if isinstance(frame, bytes) and frame and frame[0] in (4, 5, 255) else None)

    def watch_request(request):
        path = urlsplit(request.url).path
        if request.method == 'POST' and path in (ROTATE, '/output', '/output/secondary'):
            requests.append((path, request.post_data_json))

    def viewport(width, height, dpr):
        metrics.send('Emulation.setDeviceMetricsOverride', dict(width=width, height=height,
                     deviceScaleFactor=dpr, mobile=False))

    def post(path, body):
        return page.evaluate('''async ([path, body]) => (await fetch(path, {
            method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)
        })).status''', [path, body])

    def screen_modes(outputs):
        expected = sorted((o['name'], dual.rect(o)) for o in outputs)
        wait(lambda: sorted((o['name'], o['rect']) for o in helpers.read(report).get('screens', [])) == expected,
             'same Qt client observes the new Wayland logical modes')

    def fullscreen(output):
        return wait(lambda: w if (w := desk.window(dual.APP)) and w['fullscreen'] and not w['layout_pending']
                    and dual.rect(w) == dual.rect(output) else None, 'actual remote fullscreen matches its output')

    def pixels(degrees, canvas):
        width, height = (canvas[key] for key in ('physical_width', 'physical_height'))
        x = desk.state()['outputs'][0]['physical_width']
        points = ((65, 65), (x + 65, 65), (width - 65, 65), (x + 65, height - 65), (width - 65, height - 65))
        expected = [list(mixed.LEFT), *(list(rotation_fixture.QUADRANTS[i])
                     for i in rotation_fixture.CORNER_ORDER[degrees])]
        return wait(lambda: sample if (sample := desk.pixels(*points)) == expected else None,
                    f'Chromium decodes all oriented wallpaper quadrants at {degrees} degrees')

    def upright_pixels(output):
        preview.select_option('secondary')
        try:
            box = page.locator('.preview-frame').bounding_box()
            assert box
            x, y, width, height = (box[key] for key in ('x', 'y', 'width', 'height'))
            assert abs(width * output['height'] / output['width'] - height) <= 2, box
            points = [(round(x + width * fx), round(y + height * fy))
                      for fy in (0.08, 0.92) for fx in (0.08, 0.92)]
            viewport_width, viewport_height = page.evaluate('() => [innerWidth, innerHeight]')

            def painted():
                data = metrics.send('Page.captureScreenshot', {'format': 'png', 'captureBeyondViewport': False})
                with Image.open(BytesIO(base64.b64decode(data['data']))) as image:
                    colors = [image.getpixel((round(px * image.width / viewport_width),
                                              round(py * image.height / viewport_height)))[:3]
                              for px, py in points]
                if colors == rotation_fixture.QUADRANTS:
                    return colors

            return wait(painted, 'the browser paints all four upright quadrants inside the selected view')
        finally:
            preview.select_option('all')

    def upright_click(output, x, y):
        preview.select_option('secondary')
        try:
            box = page.locator('.preview-frame').bounding_box()
            pixels_per_unit = box['width'] / output['width']
            page.mouse.click(box['x'] + x * pixels_per_unit, box['y'] + y * pixels_per_unit)
            return wait(lambda: point if (point := helpers.read(report).get('click'))
                        and abs(point[0]-x) <= 2 and abs(point[1]-y) <= 2 else None,
                        'the upright preview reaches the same fullscreen window')
        finally:
            preview.select_option('all')

    def click_probe(output, x, y):
        page.mouse.click(*desk.window_point(desk.window(dual.APP), output, x, y))
        return wait(lambda: point if (point := helpers.read(report).get('click'))
                    and abs(point[0]-x) <= 2 and abs(point[1]-y) <= 2 else None,
                    'rotated browser coordinates hit the real Qt client')

    def choose(degrees):
        with page.expect_response(lambda response: response.url.endswith(ROTATE)
                                  and response.request.method == 'POST') as reply:
            select.select_option(str(degrees))
        assert reply.value.status == 202
        return reply.value.json()['configuration_id']

    page.on('websocket', watch_socket)
    page.on('request', watch_request)
    page.on('pageerror', lambda error: errors.append(str(error)))
    viewport(1504, 980, 1.25)
    page.goto((desk.run/'remote-url').read_text().strip())
    before, left, right = remote.wait_mode(desk, 1280, 800, 1.25, fixed_scale or 1.25)
    assert select.is_visible() and select.input_value() == '0'
    pixels(0, before)
    original = desk.open_app('Output Probe', dual.APP)
    page.mouse.move(*desk.window_point(original, left, 30, 15))
    page.mouse.down()
    page.mouse.move(*desk.point(1050, 315), steps=12)
    page.mouse.up()
    wait(lambda: (w := desk.window(dual.APP))['x'] >= right['x'], 'original window crosses the physical seam')
    shifted = desk.window_after_drag(dual.APP)
    assert shifted['id'] == original['id'] and shifted['x'] >= right['x']
    page.keyboard.press('F11')
    fullscreen(right)
    assert desk.control.request('set_virtual_secondary_rotation', rotation=90)['status'] == 'rejected'
    for invalid in ('90', 45, True):
        assert post(ROTATE, dict(lease=leases[-1], sequence=10000, rotation=invalid)) == 400

    process = os.pidfd_open(original['pid'])
    try:
        signal.pidfd_send_signal(process, signal.SIGSTOP)
        try:
            expected_id = choose(90)
            pending = wait(lambda: state if (state := desk.state())['output_canvas']['configuration_id'] == expected_id
                           else None, 'remote rotation is acknowledged while the actual client is paused')
            assert pending['outputs'][1]['rotation'] == 90 and desk.window(dual.APP)['layout_pending']
            assert pending['output_canvas']['presented_configuration_id'] < expected_id
            assert select.is_disabled() and button.is_disabled()
            assert page.evaluate('document.querySelector("#desktop").inert')
            count = len(input_events)
            page.mouse.click(*desk.point(120, 200))
            page.keyboard.type('paused')
            assert len(input_events) == count
        finally:
            signal.pidfd_send_signal(process, signal.SIGCONT)
        canvas, left, right = remote.wait_mode(desk, 1280, 800, 1.25, fixed_scale or 1.25, 90)
        screen_modes((left, right))
        assert canvas['configuration_id'] == canvas['presented_configuration_id'] == expected_id
        assert fullscreen(right)['id'] == original['id']
        assert [canvas[k] for k in ('physical_width', 'physical_height', 'scale')] == [
            before[k] for k in ('physical_width', 'physical_height', 'scale')]
        point = click_probe(right, 94, 120)
        record('90 degree rotation keeps the RFB extent and fences browser input until client commit',
               canvas=canvas, output=dual.rect(right), click=point)
        page.keyboard.press('F11')
        wait(lambda: (w := desk.window(dual.APP)) and not w['fullscreen'] and not w['layout_pending'],
             'original client exits rotated fullscreen')
        colors = pixels(90, canvas)
        upright = {90: upright_pixels(right)}
        repeated = next(body for path, body in requests if path == ROTATE and body['rotation'] == 90 and body['sequence'] < 10000)
        assert post(ROTATE, repeated) == 409
        assert post('/output/secondary', dict(lease=repeated['lease'], sequence=repeated['sequence'], connected=False)) == 409

        preview.select_option('secondary')
        choose(180)
        canvas, left, right = remote.wait_mode(desk, 1280, 800, 1.25, fixed_scale or 1.25, 180)
        assert preview.input_value() == 'secondary'
        screen_modes((left, right))
        upside_down = pixels(180, canvas)
        upright[180] = upright_pixels(right)
        point = click_probe(right, 82, 110)
        record('decoded quadrant pixels and logical clicks match both quarter and half turns',
               pixels_90=colors, pixels_180=upside_down, click=point)
        page.keyboard.press('F11')
        fullscreen(right)
        oriented_clicks = {180: upright_click(right, 103, 124)}
        # The view switch returns focus to the toolbar. Keep the original
        # fullscreen client focused before the next output operation.
        click_probe(right, 82, 111)

        preview.select_option('secondary')
        signal.pidfd_send_signal(process, signal.SIGSTOP)
        try:
            count = len(requests)
            serial = choose(270)
            page.locator('#resize').check()
            viewport(1480, 900, 1.5)
            bounds = page.locator('#desktop').bounding_box()
            width, height = (int(bounds[key]) // 4 * 4 for key in ('width', 'height'))
            page.wait_for_timeout(300)  # The viewer's resize debounce expires while rotation is pending.
            assert [path for path, _ in requests[count:]] == [ROTATE]
            assert select.is_disabled()
        finally:
            signal.pidfd_send_signal(process, signal.SIGCONT)
        canvas, left, right = remote.wait_mode(desk, width, height, 1.5, fixed_scale or 1.5, 270)
        screen_modes((left, right))
        assert canvas['configuration_id'] > serial and fullscreen(right)['id'] == original['id']
        assert [path for path, _ in requests[count:]] == [ROTATE, '/output']
        assert preview.input_value() == 'secondary'
        oriented_clicks[270] = upright_click(right, 121, 130)
        point = click_probe(right, 112, 135)
        record('viewport and DPR changes queued during a 270 degree rotation preserve fullscreen and input',
               canvas=canvas, outputs=[dual.rect(o) for o in (left, right)], click=point)
        page.keyboard.press('F11')
        wait(lambda: (w := desk.window(dual.APP)) and not w['fullscreen'] and not w['layout_pending'],
             'original client exits fullscreen before reconnect')
    finally:
        os.close(process)

    former = leases[-1]
    page.locator('#disconnect').click()
    page.wait_for_selector('body[data-state=disconnected]', state='attached')
    wait(lambda: desk.control.request('remote_input_status')['remote_input']['phase'] == 'fenced',
         'previous authenticated lease is fenced')
    page.locator('#reconnect').click()
    remote.wait_mode(desk, width, height, 1.5, fixed_scale or 1.5, 270)
    assert leases[-1] != former and select.input_value() == '270'
    assert post(ROTATE, dict(lease=former, sequence=999, rotation=0)) == 409

    button.click()
    wait(lambda: (desk.state()['virtual_secondary_connected'] is False and select.is_hidden()
                  and page.evaluate('document.body.dataset.state') == 'connected'),
         'rotated output is detached and rotation is hidden')
    assert post(ROTATE, dict(lease=leases[-1], sequence=10000, rotation=0)) == 400
    button.click()
    canvas, left, right = remote.wait_mode(desk, width, height, 1.5, fixed_scale or 1.5, 270)
    screen_modes((left, right))
    colors = pixels(270, canvas)
    upright[270] = upright_pixels(right)
    assert select.input_value() == '270' and desk.window(dual.APP)['id'] == original['id']
    record('new lease and output hotplug preserve 270 degrees while stale and detached requests are rejected',
           pixels=colors, output=dual.rect(right))
    choose(0)
    canvas, left, right = remote.wait_mode(desk, width, height, 1.5, fixed_scale or 1.5)
    screen_modes((left, right))
    colors = pixels(0, canvas)
    upright[0] = upright_pixels(right)
    assert not errors, errors
    record('selecting zero restores upright decoded pixels without changing the left output', pixels=colors)
    record('the browser paints the selected monitor upright at every angle and maps clicks to the original app',
           quadrants=upright, clicks=oriented_clicks)

    assert page.locator('#resize').is_checked()
    active_lease = leases[-1]
    count = len(requests)
    intercepted = []
    page.route(lambda url: urlsplit(url).path == '/output', lambda route: intercepted.append(route), times=1)
    with page.expect_request(lambda request: request.method == 'GET' and urlsplit(request.url).path == '/output'):
        viewport(1360, 824, 1.5)
    assert page.evaluate('document.body.dataset.state') == 'connected'
    assert len(intercepted) == 1 and len(requests) == count
    record('viewport reconciliation can be interrupted while its capability request is still in flight',
           prior_output=[canvas['width'], canvas['height']], viewport=[1360, 824])
    with page.expect_request(lambda request: request.method == 'POST' and urlsplit(request.url).path == '/output',
                             timeout=8000) as resumed:
        serial = choose(90)
        intercepted[0].abort()
    bounds = page.locator('#desktop').bounding_box()
    width, height = (int(bounds[key]) // 4 * 4 for key in ('width', 'height'))
    expected = resumed.value.post_data_json
    assert (expected['width'], expected['height'], expected['scale']) == (width, height, 1.5)
    canvas, left, right = remote.wait_mode(desk, width, height, 1.5, fixed_scale or 1.5, 90)
    screen_modes((left, right))
    assert canvas['configuration_id'] > serial and leases[-1] == active_lease
    assert [path for path, _ in requests[count:]] == [ROTATE, '/output']
    assert desk.window(dual.APP)['id'] == original['id']
    assert helpers.read(report)['window']['name'] == left['name']
    point = click_probe(left, 82, 110)
    assert not errors, errors
    record('rotation resumes an in-flight viewport negotiation before it submitted a resize',
           before_rotation_resize_posts=0, canvas=canvas, click=point)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixed-secondary-scale', type=float, choices=(1.0, 1.25, 1.5, 2.0))
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'remote-output-rotation-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile, run = base/'home', base/'profile', base/'session'
    home.mkdir(parents=True, mode=0o700)
    lease = SessionProfile(profile)
    config = Path(lease.environment()['XDG_CONFIG_HOME'])
    mixed.wallpaper.write_image(config/'wallpaper.png', mixed.LEFT)
    digest = hashlib.sha256(mixed.SECONDARY.encode()).hexdigest()
    rotation_fixture.quadrant_wallpaper(config/f'wallpaper-output-{digest}.png')
    lease.close()
    sources = dual.workspace.sources()
    paths = ('scripts/verify-remote-output-rotation.py', 'scripts/verify-remote-dual-output.py',
             'scripts/verify-virtual-output-rotation.py', 'scripts/browser_fixture.py', 'scripts/verify-mixed-dpi.py',
             'scripts/verify-dual-output.py', 'scripts/verify-dual-wallpaper.py', 'scripts/wallpaper.py',
             'remote/gateway.py', 'remote/input_owner.py', 'remote/viewer.js', 'remote/index.html',
             'remote/style.css', 'remote/connection-health.js')
    sources.update({name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in paths})
    result = dict(passed=False, checks=[], source_sha256=sources, fixed_secondary_scale=args.fixed_secondary_scale)

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    flags = ['--with-virtual-dual-output', '--profile', args.profile]
    if args.fixed_secondary_scale is not None:
        flags += ['--virtual-secondary-scale', str(args.fixed_secondary_scale)]
    try:
        with helpers.launch(run, home, profile, remote=True, demo=False, extra_args=flags) as (_, session):
            report = dual.install_probe(base, profile, run)
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with sync_playwright() as playwright, ControlClient(session['runtime']) as control:
                browser = BrowserFixture(run, playwright, (1504, 980))
                try:
                    exercise(remote.Viewer(run, session, control, browser.page), report, args.fixed_secondary_scale, record)
                finally:
                    browser.close()
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
