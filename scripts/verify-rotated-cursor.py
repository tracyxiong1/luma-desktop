#!/usr/bin/env python3
"""Compare actual resize cursor pixels before and after a virtual output rotates."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import time

from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
HELPERS = runpy.run_path(str(ROOT/'scripts/verify-cursor.py'))
NOTES = 'org.luma.Probe'


def exercise(desk, host, client_shape, record, rotate_viewer=None):
    send, read = desk.send, HELPERS['HELPERS']['read']

    def notes():
        return desk.window(NOTES)

    def chrome():
        return read(desk.run/'qt-ime.json').get('chrome', {})

    def outputs():
        return desk.state()['outputs']

    def physical(logical_x, logical_y):
        left, right = outputs()
        if logical_x < right['x']:
            return round(logical_x), round(logical_y)
        scale = right['scale']
        x, y = (logical_x-right['x'])*scale, (logical_y-right['y'])*scale
        w, h = right['physical_width'], right['physical_height']
        x, y = {0: (x, y), 90: (w-y, x), 180: (w-x, h-y), 270: (y, h-x)}[right['rotation']]
        return left['physical_width'] + round(x), round(y)

    def item_point(bounds):
        w = notes()
        return physical(w['x']-w['geometry_offset']['x']+bounds['x']+bounds['w']/2,
                        w['y']-w['geometry_offset']['y']+bounds['y']+bounds['h']/2)

    def edge(name):
        handles = chrome()['resizeFrame']['handles']
        return item_point(next(row for row in handles if row['name'] == name))

    def move(*point):
        send('mousemove', *point)

    def drag_to(start, target):
        move(*start)
        send('mousedown', 1)
        try:
            drag_steps(start, target)
        finally:
            send('mouseup', 1)

    def drag_steps(start, target):
        for step in range(1, 7):
            send('sleep', .06, 'mousemove', *(a + round((b-a)*step/6) for a,b in zip(start,target)))

    def turn(degrees):
        if rotate_viewer:
            body = rotate_viewer(degrees)
        elif desk.remote:
            desk.remote.sequence += 1
            code, _, body = desk.remote.http('/output/secondary/rotation',
                dict(rotation=degrees, lease=desk.remote.lease, sequence=desk.remote.sequence))
            assert code == 202, body
        else:
            body = desk.control.request('configure_virtual_output', output=outputs()[1]['name'],
                                         scale=1.25, rotation=degrees)
            assert body['status'] == 'accepted', body
        revision = body['configuration_id']
        wait(lambda: (canvas := desk.state()['output_canvas'])['presented_configuration_id'] >= revision
             and outputs()[1]['rotation'] == degrees and not notes()['layout_pending'], 'rotated output presents')

    previous = (None, None)

    def visible_shape(point, expected=None):
        nonlocal previous
        if expected:
            wait(lambda: host.read() == expected[0], f'expected host resize cursor at {point}')
            if client_shape:
                wait(lambda: client_shape(point) == expected[1], f'expected viewer cursor at {point}')
            previous = expected
        else:
            local = wait(lambda: (value := host.read()) not in ('hidden', previous[0]) and value,
                         f'distinct upright host cursor at {point}')
            wire = None
            if client_shape:
                wire = wait(lambda: (value := client_shape(point)) not in (None, 'hidden', previous[1]) and value,
                            f'distinct upright viewer cursor at {point}')
            previous = local, wire
        return previous

    def sample(handle, expected=None):
        point = edge(handle)
        move(*point)
        return visible_shape(point, expected)

    original = wait(notes, 'Notes maps')
    wait(lambda: chrome().get('resizeFrame'), 'actual Notes resize geometry')
    point = edge('left')
    drag_to(point, (point[0]+180, point[1]))
    small = wait(lambda: w if (w := notes()) and w['width'] <= original['width']-170 else None,
                 'real resize fits original Notes on either orientation')
    start = physical(small['x']+150, small['y']+21)
    drag_to(start, physical(outputs()[1]['x']+195, 110))
    wait(lambda: notes()['x'] >= outputs()[1]['x']+35, 'original Notes moves onto secondary')
    assert notes()['id'] == original['id']
    # Enter the title area first, so the first cursor claim is a visible transition.
    point = physical(notes()['x']+150, notes()['y']+21)
    move(*point)
    visible_shape(point)
    width = sample('right')
    height = sample('bottom')
    diagonal_forward = sample('bottomLeft')
    diagonal_back = sample('bottomRight')
    assert len({pair[0] for pair in (width, height, diagonal_forward, diagonal_back)}) == 4
    record('upright Notes supplies four distinct XFixes cursor shapes', hashes=[width, height, diagonal_forward, diagonal_back])

    for degrees in (90, 180, 270):
        turn(degrees)
        match = (width, height, diagonal_forward, diagonal_back) if degrees == 180 else (
                height, width, diagonal_back, diagonal_forward)
        for handle, shape in zip(('right', 'bottom', 'bottomLeft', 'bottomRight'), match):
            sample(handle, shape)
        record(f'{degrees} degrees preserves matching cursor axes for all four Notes handles')

    turn(90)
    sample('right', height)
    point = edge('right')
    before = notes()
    send('mousedown', 1)
    try:
        target = point[0], point[1]+28
        drag_steps(point, target)
        wait(lambda: notes()['width'] >= before['width']+17, 'physical down motion increases rotated logical width')
        visible_shape(target, height)
        # The same grab now sees upright coordinates on the primary output.
        crossed = outputs()[0]['physical_width']-12, target[1]
        drag_steps(target, crossed)
        visible_shape(crossed, width)
    finally:
        send('mouseup', 1)
    assert notes()['id'] == before['id']
    record('an active resize uses the axis of the output that delivers its current pointer motion')


def browser_exercise(run, session, control, host, record):
    from playwright.sync_api import sync_playwright

    from browser_fixture import BrowserFixture

    Viewer = runpy.run_path(str(ROOT/'scripts/verify-remote-dual-output.py'))['Viewer']

    class PointerViewer(Viewer):
        def send(self, *args):
            events = iter(args)
            for command in events:
                if command == 'mousemove':
                    self.page.mouse.move(*self.point(next(events), next(events)))
                elif command == 'mousedown':
                    assert next(events) == 1
                    self.page.mouse.down()
                elif command == 'mouseup':
                    assert next(events) == 1
                    self.page.mouse.up()
                elif command == 'sleep':
                    time.sleep(next(events))
                else:
                    raise AssertionError(command)

    with sync_playwright() as playwright:
        browser = BrowserFixture(run, playwright, (1504, 980))
        page = browser.page
        try:
            desk = PointerViewer(run, session, control, page)
            page.goto((run/'remote-url').read_text().strip())
            select = page.locator('#secondary-rotation')
            wait(lambda: select.is_enabled() and page.evaluate('document.body.dataset.state') == 'connected',
                 'authenticated Chromium viewer ready')

            def rotation(degrees):
                with page.expect_response(lambda response: response.url.endswith('/output/secondary/rotation')
                                          and response.request.method == 'POST') as accepted:
                    select.select_option(str(degrees))
                assert accepted.value.status == 202
                wait(lambda: select.is_enabled(), 'Chromium sees the changed framebuffer ready')
                return accepted.value.json()

            def css_shape(_point):
                style = desk.canvas.evaluate('(canvas) => getComputedStyle(canvas).cursor')
                if style.startswith('url('):
                    return hashlib.sha256(style.encode()).hexdigest()
                return None

            exercise(desk, host, css_shape, record, rotation)
            page.locator('#disconnect').click()
            wait(lambda: control.request('remote_input_status')['remote_input']['phase'] == 'fenced',
                 'the browser input lease is retired')
        finally:
            browser.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--remote-input', action='store_true')
    mode.add_argument('--browser', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'rotated-cursor-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]
    result = dict(passed=False, remote=args.remote_input or args.browser, browser=args.browser, checks=[])
    paths = [Path(__file__).resolve(), ROOT/'scripts/verify-cursor.py', ROOT/'scripts/validation_remote.py',
             ROOT/'crates/luma-compositor/src/input.rs', ROOT/'crates/luma-compositor/src/backend.rs', ROOT/'crates/luma-compositor/src/output.rs',
             ROOT/'crates/luma-compositor/src/cursor.rs', ROOT/'ui/Luma/WindowResizeFrame.qml']
    result['source_sha256'] = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}

    def record(name, **values):
        result['checks'].append(dict(name=name, passed=True, **values))
        print(name, flush=True)

    try:
        extra = ('--with-virtual-dual-output', '--virtual-secondary-scale', '1.25')
        with HELPERS['HELPERS']['launch'](run, home, None, remote=result['remote'], extra_args=extra) as (proc, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                host = HELPERS['HostCursor'](session)
                try:
                    if args.browser:
                        browser_exercise(run, session, control, host, record)
                    else:
                        desk = HELPERS['HELPERS']['Desktop'](run, session, control, remote)
                        frames = HELPERS['RemoteFrames'](remote) if remote else None

                        def rfb_shape(point):
                            x, y = point
                            frames.read(max(0, x-8), max(0, y-8), 16, 16)
                            return frames.cursor

                        exercise(desk, host, rfb_shape if frames else None, record)
                finally:
                    host.close()
                    if remote:
                        remote.close(control)
        assert proc.returncode == 0 and [path_identity(path) for path in refs] == before
        record('the session retires while leaving the reference display intact')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
