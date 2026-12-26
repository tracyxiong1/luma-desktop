"""Calibrate CSS positions against an isolated, headed browser's actual X11 window."""
import json
import math
import os
from pathlib import Path
import runpy
import shlex
import subprocess
import tempfile

from PIL import ImageChops

from capture import capture
from validation import wait

ROOT = Path(__file__).resolve().parents[1]


def build_host_marker(run, source):
    executable = run / 'x11-frame-marker'
    compile_marker = ['cc', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror', str(source),
                      '-o', str(executable)]
    flags = subprocess.run(['pkg-config', '--cflags', '--libs', 'xdamage', 'x11'],
                           capture_output=True, text=True, check=False)
    if flags.returncode == 0:
        subprocess.run([*compile_marker, *shlex.split(flags.stdout)], check=True)
        return executable

    # Compile the measurement tool on the test host. The sealed capture
    # runtime doesn't need to contain development headers.
    lock = ROOT/'dependencies/remote-exporter'
    build = runpy.run_path(str(lock/'build.py'))
    packages = {'libx11-dev', 'libxdamage-dev', 'libxfixes-dev', 'x11proto-dev'}
    records = [record for record in json.loads((lock/'source.json').read_text())['archives']
               if record.get('package') in packages]
    assert {record['package'] for record in records} == packages
    cache = ROOT/'.local/latency-x11-debs'
    cache.mkdir(exist_ok=True)
    previous = ROOT/'.local/remote-exporter/downloads'
    with tempfile.TemporaryDirectory(prefix='.x11-marker-headers-', dir=cache) as temporary:
        workspace = Path(temporary)
        sysroot = workspace/'sdk'
        for record in records:
            name = record['file']
            archive = next((directory/name for directory in (cache, previous)
                            if (directory/name).is_file()), None)
            if archive is None:
                build['download'](record, workspace)
                archive = cache/name
                os.replace(workspace/name, archive)
            build['verify'](archive, record)
            subprocess.run(['dpkg-deb', '-x', str(archive), str(sysroot)], check=True)
        subprocess.run([*compile_marker, '-I'+str(sysroot/'usr/include'),
                        '-l:libXdamage.so.1', '-l:libX11.so.6'], check=True)
    return executable


def browser_pixel(box, view, calibration, frame_x, frame_y):
    scale_x, scale_y = calibration['css_to_x11_scale']
    offset_x, offset_y = calibration['css_to_x11_offset']
    css_x = box['x'] + (frame_x + .5) * box['width'] / view['width']
    css_y = box['y'] + (frame_y + .5) * box['height'] / view['height']
    return math.floor(offset_x + css_x * scale_x), math.floor(offset_y + css_y * scale_y)


def calibrate_browser_window(browser):
    window = int(subprocess.check_output(['xdotool', 'getwindowfocus'], env=browser.env, timeout=5), 0)
    points = [(100, 100, [19, 239, 91]), (800, 160, [235, 21, 189]), (120, 640, [17, 111, 253])]
    marks = browser.page.evaluate_handle("""points => points.map(([x, y, color]) => {
        const mark = document.createElement('div');
        mark.style.cssText = `position:fixed;left:${x}px;top:${y}px;width:12px;height:12px;
            background:rgb(${color.join(',')});z-index:2147483647;pointer-events:none`;
        document.body.append(mark);
        return mark;
    })""", points)
    try:
        def visible_marks():
            channels = capture(browser.env['DISPLAY'], browser.env['XAUTHORITY'], None, window).split()
            bounds = []
            for _, _, color in points:
                red, green, blue = (channel.point([255 if value == expected else 0 for value in range(256)])
                                    for channel, expected in zip(channels, color))
                match = ImageChops.multiply(ImageChops.multiply(red, green), blue).getbbox()
                if not match:
                    return None
                bounds.append(match)
            return bounds

        bounds = wait(visible_marks, 'CSS calibration marks visible in the browser X11 window', 5)
    finally:
        marks.evaluate('marks => marks.forEach(mark => mark.remove())')
        marks.dispose()
    scale_x = (bounds[1][0] - bounds[0][0]) / (points[1][0] - points[0][0])
    scale_y = (bounds[2][1] - bounds[0][1]) / (points[2][1] - points[0][1])
    offset_x = bounds[0][0] - points[0][0] * scale_x
    offset_y = bounds[0][1] - points[0][1] * scale_y
    assert scale_x > 0 and scale_y > 0
    for (x, y, _, _), (css_x, css_y, _) in zip(bounds, points):
        assert abs(x - (offset_x + css_x * scale_x)) <= 1
        assert abs(y - (offset_y + css_y * scale_y)) <= 1

    calibration = {
        'css_to_x11_scale': [scale_x, scale_y], 'css_to_x11_offset': [offset_x, offset_y],
        'calibration_css_points': [point[:2] for point in points], 'calibration_x11_bounds': bounds}
    return window, calibration


def firefox_window_pid(browser):
    title = 'Luma Latency Fixture'
    browser.page.set_content(f'<title>{title}</title>')
    browser.focus(title)
    window = subprocess.check_output(['xdotool', 'getwindowfocus'], env=browser.env, timeout=5).strip()
    return int(subprocess.check_output(['xdotool', 'getwindowpid', window], env=browser.env, timeout=5))
