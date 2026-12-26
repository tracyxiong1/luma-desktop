#!/usr/bin/env python3
"""Check screen-text display presets against mixed-scale rendered snapshots."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import runpy
import tempfile

from PIL import Image, ImageDraw, ImageFont

from control_client import ControlClient
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
SHARED = runpy.run_path(str(ROOT/'scripts/verify-screen-text.py'))
HELPERS = SHARED['HELPERS']
APP, PORTAL = SHARED['APP'], SHARED['PORTAL']
PICKER = 'Select Screen Text Area'
PRIMARY = 'PRIMARY SAMPLE'
SECONDARY = 'SECONDARY SAMPLE'
CHANGED = 'UPDATED TEXT'


def wallpaper(path, marker):
    image = Image.new('RGB', (800, 900), 'white')
    font = ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf', 44)
    ImageDraw.Draw(image).text((100, 385), marker, fill='black', font=font)
    temporary = path.with_suffix('.new')
    image.save(temporary, format='PNG')
    temporary.chmod(0o600)
    temporary.replace(path)


def exercise(desk, a11y, secondary, record):
    def resize(width):
        if desk.remote:
            assert desk.remote.configure_output(width, 900, 1)['status'] == 'accepted'
        else:
            desk.send('windowsize', '--sync', desk.session['host_window'], width, 900)

        def configured():
            state = desk.state()
            canvas = state['output_canvas']
            outputs = state['outputs']
            return (canvas.get('physical_width') == width and canvas.get('physical_height') == 900
                    and canvas['configuration_id'] == canvas['presented_configuration_id']
                    and [row['scale'] for row in outputs] == [1.0, 1.5]
                    and [row['physical_width'] for row in outputs] == [width//2]*2)
        wait(configured, 'actual mixed-scale canvas width '+str(width))

    resize(1600)
    app = desk.open_app('Screen Text', APP)
    pid = app['pid']
    images = Path(desk.session['runtime'])/'screenshots'

    def retarget(pid):
        wait(lambda: a11y.request('retarget', pid=pid), 'accessible target process')

    def target(title):
        def visible():
            frame = SHARED['window'](desk, PORTAL, title)
            return frame if frame and frame['active'] else None
        return wait(visible, title)

    def open_picker():
        app = wait(lambda: desk.window(APP), 'Screen Text is visible')
        retarget(pid)
        SHARED['click'](desk, a11y, app, 'Screen Text', 'Read Screen…')
        target('Screen Text Request')
        original = wait(lambda: SHARED['review_pid'](desk.run), 'initial trusted prompt process')
        desk.send('key', 'Tab', 'space')
        picker = target(PICKER)
        retarget(wait(lambda: child if (child := SHARED['review_pid'](desk.run)) and child != original else None,
                      'separate picker process'))
        return picker

    def choose(index, expected):
        picker = target(PICKER)
        SHARED['click'](desk, a11y, picker, PICKER, 'Capture area')
        desk.send('key', 'Home', *(['Down']*index), 'Return')
        a11y.node(expected)

    def recognize():
        SHARED['click'](desk, a11y, target(PICKER), PICKER, 'Read Text')
        wait(lambda: desk.window(APP), 'Screen Text result is visible')
        retarget(pid)
        text = wait(lambda: node.get('text') if (node := a11y.find('Recognized text')) else None,
                    'OCR returns content from the chosen output', 15)
        assert not list(images.iterdir())
        return text

    open_picker()
    choose(2, '800, 0 · 800 × 900')
    SHARED['shot'](desk, 'display-2-selection')
    choose(1, '0, 0 · 800 × 900')
    choose(3, '0, 0 · 1600 × 900')
    record('the trusted scope chooser exposes exact primary, secondary and all-display pixel rectangles')

    resize(1440)
    wallpaper(secondary, CHANGED)
    choose(2, '800, 0 · 800 × 900')
    result = recognize()
    assert SECONDARY in result and PRIMARY not in result and CHANGED not in result, result
    record('the old snapshot keeps its second display geometry and pixels after the actual canvas is resized')

    open_picker()
    choose(1, '0, 0 · 720 × 900')
    SHARED['shot'](desk, 'resized-primary-selection')
    assert PRIMARY in (primary := recognize()) and CHANGED not in primary, primary
    record('a fresh primary-display capture excludes the secondary content at the new extent')

    open_picker()
    choose(3, '0, 0 · 1440 × 900')
    text = recognize()
    assert PRIMARY in text and CHANGED in text, text
    record('All displays recognizes both outputs in the new snapshot without creating a screenshot file')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='screen-text-displays-', dir=ROOT/'.local/verification'))
    home, profile, run = base/'home', base/'profile', base/'live'
    home.mkdir(mode=0o700)
    SessionProfile(profile).close()
    secondary_name = sha256(b'winit-right').hexdigest()
    secondary = profile/'config'/f'wallpaper-output-{secondary_name}.png'
    wallpaper(profile/'config/wallpaper.png', PRIMARY)
    wallpaper(secondary, SECONDARY)
    paths = [Path(__file__), *(ROOT/name for name in (
        'scripts/verify-screen-text.py', 'scripts/portal_screen_text.py', 'scripts/screen_text_worker.py',
        'scripts/portal_screenshot.py',
        'scripts/portal_screenshot_ui.py', 'portal/SelectRegion.qml', 'crates/luma-compositor/src/screenshot.rs',
        'crates/luma-compositor/src/backend.rs', 'crates/luma-compositor/src/output.rs', 'crates/luma-compositor/src/render.rs',
        'screen_text/main.py', 'screen_text/ScreenText.qml', 'shell/main.py', 'scripts/application_service.py'))]
    result = dict(passed=False, remote=args.remote_input, profile=args.profile, checks=[], source_sha256={
        str(path.relative_to(ROOT)): sha256(path.read_bytes()).hexdigest() for path in paths})

    def record(name):
        print(name, flush=True)
        result['checks'].append(name)

    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identity = [path_identity(path) for path in reference]
    flags = ['--with-screen-text', '--with-virtual-dual-output', '--virtual-secondary-scale', '1.5', '--profile', args.profile]
    if not args.remote_input:
        flags += ['--max-output-size', '3200x2400']
    try:
        with HELPERS['launch'](run, home, profile, demo=False, remote=args.remote_input,
                               extra_args=flags, extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (_, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                a11y = SHARED['ACCESSIBILITY'](session, run)
                try:
                    exercise(HELPERS['Desktop'](run, session, control, remote), a11y, secondary, record)
                finally:
                    a11y.close()
                    if remote:
                        remote.close(control)
        assert identity == [path_identity(path) for path in reference]
        record('the private desktop retires without changing the reference display')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
