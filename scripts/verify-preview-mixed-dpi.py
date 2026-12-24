#!/usr/bin/env python3
"""Verify one actual Files preview across mixed scale outputs and secondary removal."""
import argparse
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
import traceback

from capture import capture
from control_client import ControlClient
from preview_fixtures import create
from validation import path_identity, wait
from validation_compact import fills_compact_primary
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
profile_validation = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
application_validation = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
FILES = application_validation['FILES']
WIDTH, HEIGHT = 2400, 1020


def exercise(desk, record, report, *, installed_root=None):
    read = application_validation['files_state']
    session = desk.session
    control = desk.control
    if desk.remote:
        desk.remote.configure_output(WIDTH, HEIGHT, 1)
    else:
        desk.send('windowsize', '--sync', session['host_window'], WIDTH, HEIGHT)

    def outputs(count, secondary_scale=None, size=(WIDTH, HEIGHT)):
        def current():
            values = desk.state()['outputs']
            if (len(values) != count or sum(o['physical_width'] for o in values) != size[0]
                    or not all(o['physical_height'] == size[1] for o in values)):
                return
            if count == 2 and values[1]['scale'] != secondary_scale:
                return
            return values
        return wait(current, f'{count} outputs and secondary scale {secondary_scale}')

    left, right = outputs(2, 1.5)
    original = desk.open_app('Files', FILES)
    if installed_root is not None:
        release_checks = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
        release_checks['verify_qt'](original['pid'], installed_root, 'files/main.py')

    def files():
        return read(desk.run)

    def mapped(output):
        def current():
            window = desk.window(FILES)
            if window is None or not window['active'] or window['layout_pending']:
                return
            ui = files().get('ui', {})
            report['last_window'] = {k:window[k] for k in ('x','y','width','height','buffer')}
            report['last_window']['ui_scale'] = ui.get('scale')
            center = window['x'] + window['width']/2
            if ui.get('scale') != output['scale'] or not output['x'] <= center < output['x'] + output['width']:
                return
            assert window['id'] == original['id'] and window['pid'] == original['pid']
            return window, ui
        return wait(current, f'original Files window at {output["scale"]}× on {output["name"]}')

    def physical(output, window, x, y):
        scale = output['scale']
        gx = window['x'] - window['geometry_offset']['x']
        gy = window['y'] - window['geometry_offset']['y']
        return (output['x'] + round((gx - output['x'] + x) * scale),
                round((gy - output['y'] + y) * scale))

    window, ui = mapped(left)
    initial_size = [window['width'], window['height']]
    grip = ui['chrome']['drag']
    dx, dy = grip['x'] + 42, grip['y'] + grip['height']/2
    start_x, start_y = physical(left, window, dx, dy)
    goal_x, goal_y = right['x'] + round(dx * 1.5), 102
    desk.send('mousemove', start_x, start_y, 'mousedown', 1)
    try:
        for i in range(1, 13):
            desk.send('sleep', '.06', 'mousemove', start_x + round((goal_x - start_x)*i/12),
                      start_y + round((goal_y - start_y)*i/12))
    finally:
        desk.send('mouseup', 1)
    mapped(right)
    record('real titlebar drag moves the original Files window to the fractional-scale output',
           initial_size=initial_size)

    def fit(output):
        def fitted():
            window, ui = mapped(output)
            area = output['work_area']
            report['last_fit'] = {
                'screen':output['name'], 'scale':output['scale'],
                'window':{k:window[k] for k in ('x','y','width','height','buffer')}, 'work_area':area,
            }
            return [window['width'], window['height']] == [min(initial_size[0], area['width']),
                                                          min(initial_size[1], area['height'])]
        wait(fitted, f'Files fits the actual {output["name"]} work area', 8)

    fit(right)
    record('the floating Files window fits the secondary work area', fit=report['last_fit'])
    wait(lambda: not files().get('busy', True) and len(files().get('rows', [])) == 1, 'the local preview fixture is listed')
    desk.send('key', 'Home', 'space')

    def ready(output, page=1, zoom=1):
        window, _ = mapped(output)
        def stable():
            value = files()
            preview, ui = value.get('preview', {}), value.get('ui', {})
            if (not ui.get('previewOpened') or ui.get('previewImageStatus') != 1
                    or preview.get('status') != 'ready' or preview.get('kind') != 'pdf'
                    or preview.get('page') != page or ui.get('previewZoom') != zoom):
                return
            view = ui['previewViewport']
            request = (preview['request_width'], preview['request_height'])
            expected = tuple(math.floor(view[k]*output['scale']*zoom+.5) for k in ('width','height'))
            if request != tuple(max(64,min(2048,d)) for d in expected):
                report['last_preview_request'] = dict(actual=request, viewport=view, scale=output['scale'])
                return
            if ui['previewImageSize'] != dict(width=preview['render_width'], height=preview['render_height']):
                return
            return value
        return window, wait(stable, f'rendered page {page}, scale {output["scale"]}, zoom {zoom}')

    def sample(output, window, value, expected, filename, *, fraction=(.2, .1)):
        ui = value['ui']
        view, paint, scroll = (ui[k] for k in ('previewViewport','previewImagePainted','previewImageScroll'))
        x = view['x'] + (scroll['width'] - paint['width'])/2 + paint['width']*fraction[0] - scroll['x']
        y = view['y'] + (scroll['height'] - paint['height'])/2 + paint['height']*fraction[1] - scroll['y']
        assert view['x'] <= x < view['x']+view['width'] and view['y'] <= y < view['y']+view['height']
        point = physical(output, window, x, y)
        def presented():
            image = capture(session['display'], session['xauthority'], desk.run/filename, session['host_window'])
            return image.getpixel(point)[:3] == expected
        wait(presented, f'PDF page displayed at host pixel {point}')
        return list(point)

    window, value = ready(right)
    point = sample(right, window, value, (255, 0, 0), 'secondary-first-page.png')
    record('the fractional-scale preview requests display pixels and paints the first PDF page',
           request=[value['preview']['request_width'],value['preview']['request_height']],
           rendered=[value['preview']['render_width'],value['preview']['render_height']], sample=point)
    desk.send('key', 'Page_Down')
    window, value = ready(right, page=2)
    point = sample(right, window, value, (0, 0, 255), 'secondary-second-page.png')
    record('keyboard paging paints the second page on the secondary output', sample=point)

    for zoom in (1.5, 2.25):
        desk.send('key', 'ctrl+equal')
        ready(right, page=2, zoom=zoom)

    def center(value):
        ui = value['ui']
        v, p, s = (ui[k] for k in ('previewViewport','previewImagePainted','previewImageScroll'))
        return [(s[axis]+(v[size]-s[size]+p[size])/2)/p[size]
                for axis, size in (('x','width'),('y','height'))]

    def centered(output, previous=None):
        def match():
            value = ready(output, page=2, zoom=2.25)[1]
            position = center(value)
            if previous is None or all(abs(a-b) <= .04 for a,b in zip(position,previous,strict=True)):
                return position
            report['last_center'] = {'before':previous,'after':position}
        return wait(match, 'the zoomed PDF retains its viewport center', 10)

    initial_center = centered(right)
    desk.send('key', 'Down')
    before = wait(lambda: coords if (coords := center(files()))[1] > initial_center[1]+.02 else None,
                  'real key pans the zoomed PDF before the output changes')
    if desk.remote:
        # The gateway fixes the secondary scale for the connection. Resize its canvas instead.
        size = (1920, 808)
        reply = desk.remote.configure_output(*size, 1)
        secondary_scale = 1.5
    else:
        size = WIDTH, HEIGHT
        reply = control.request('configure_virtual_output_scale', output=right['name'], scale=2)
        secondary_scale = 2
    assert reply['status'] == 'accepted', reply
    _, right = outputs(2, secondary_scale, size)
    fit(right)
    after = centered(right, before)
    window, value = ready(right, page=2, zoom=2.25)
    point = sample(right, window, value, (0, 0, 255), 'secondary-after-change.png', fraction=(.5, .55))
    close = value['ui']['previewClose']
    bottom = physical(right, window, close['x']+close['width']/2, close['y']+close['height']-2)
    assert right['x'] <= bottom[0] < size[0] and 0 <= bottom[1] < size[1]
    record('secondary mode change redraws the same page and preserves zoom and viewport center',
           before=before, after=after, fit=report['last_fit'], sample=point, close_edge=bottom)

    if desk.remote:
        desk.remote.sequence += 1
        code, _, reply = desk.remote.http('/output/secondary',
                                          dict(lease=desk.remote.lease, sequence=desk.remote.sequence, connected=False))
        assert code == 202, reply
    else:
        reply = control.request('set_virtual_secondary_connected', connected=False)
        assert reply['status'] == 'accepted', reply
    primary, = outputs(1, size=size)
    after = centered(primary, after)
    window, value = ready(primary, page=2, zoom=2.25)
    point = sample(primary, window, value, (0, 0, 255), 'primary-after-removal.png', fraction=(.5, .55))
    record('unplugging the secondary moves the same Files and PDF preview onto the primary at 1×',
           after=after, render=[value['preview']['render_width'],value['preview']['render_height']], sample=point)

    close = value['ui']['previewClose']
    point = physical(primary, window, close['x']+close['width']/2, close['y']+close['height']-2)
    desk.send('mousemove', *point, 'click', 1)
    wait(lambda: not files()['ui']['previewVisible'] and files()['ui']['listingFocused'],
         'the Close button lower edge dismisses preview and returns focus')
    record('the actual Close button remains reachable after the display transition')


def exercise_compact_toolbar(desk, record, report):
    session = desk.session

    def files():
        return application_validation['files_state'](desk.run)

    def ready(name='preview.pdf', kind='pdf', page=1, zoom=1, *, match_size=False):
        def rendered():
            value = files()
            preview, ui = value.get('preview', {}), value.get('ui', {})
            if (ui.get('previewOpened') and preview.get('status') == 'ready' and not preview.get('busy')
                    and preview.get('name') == name and preview.get('kind') == kind
                    and (kind == 'text' or (preview.get('page') == page and ui['previewZoom'] == zoom
                                            and ui['previewImageStatus'] == 1))):
                if match_size:
                    view = ui['previewViewport']
                    requested = tuple(max(64, round(view[key] * ui['scale'])) for key in ('width', 'height'))
                    if (preview['request_width'], preview['request_height']) != requested:
                        return None
                return value

        return wait(rendered, 'the actual preview renders ' + name)

    def selected():
        value = files()
        return [value['rows'][index]['name'] for index in value['selected_rows']]

    def settled_page():
        first = ready(match_size=True)
        time.sleep(.4)
        last = ready(match_size=True)
        assert last['preview']['generation'] == first['preview']['generation'], (first['preview'], last['preview'])
        return last

    def configured_window():
        window = desk.window(FILES)
        frame = files().get('ui', {}).get('resizeFrame', {})
        if (window and window['id'] == original['id'] and window['active'] and not window['layout_pending']
                and (frame.get('width'), frame.get('height')) == (window['width'], window['height'])):
            return window

    def resize(width, height):
        subprocess.run(['xdotool', 'windowsize', '--sync', str(session['host_window']), str(width * 2), str(height)],
                       env=desk.env, check=True, timeout=5)

        def fitted():
            left = desk.state()['outputs'][0]
            window = configured_window()
            if ((left['width'], left['height']) == (width, height) and window
                    and window['width'] == min(original['width'], width)
                    and (width != 320 or fills_compact_primary(left, window))):
                return window

        return wait(fitted, 'the same Files fits the resized primary output')

    def toolbar(label, state):
        ui = state['ui']
        view = ui['previewViewport']
        keys = ('previewPrevious', 'previewNext', 'previewRetry', 'previewPagePrevious', 'previewPageNext',
                'previewPageNumber', 'previewZoomIn', 'previewFit')
        controls = {name: ui[name] for name in keys}
        frame = ui['resizeFrame']
        report.setdefault('toolbar_geometry', {})[label] = dict(controls=controls, viewport=view,
                                                                window_width=frame['width'])
        assert view['height'] > 0 and 0 <= view['x'] < view['x'] + view['width'] <= frame['width'], view
        for name, box in controls.items():
            assert view['x'] <= box['x'] < box['x'] + box['width'] <= view['x'] + view['width'], (name, view, box)
            assert ui['chrome']['height'] <= box['y'] < box['y'] + box['height'] <= view['y'], (name, view, box)
        return controls

    def click(name):
        desk.click(desk.window(FILES), files()['ui'][name])

    original = desk.open_app('Files', FILES)

    def listing_ready():
        value = files()
        return (not value.get('busy', True) and value.get('ui', {}).get('listingFocused')
                and len(value.get('rows', [])) == 3)

    wait(listing_ready, 'the three files are visible in the original list')
    desk.send('key', 'Home', 'Down')
    wait(lambda: selected() == ['preview.pdf'], 'the keyboard selects the middle PDF')
    desk.send('key', 'space')
    initial = ready()
    # The window returned by the Launcher may have a provisional size until its first layout settles.
    original = wait(configured_window, 'the original Files window finishes its first configured preview')
    wide = toolbar('initial', initial)
    assert original['width'] == report['toolbar_geometry']['initial']['window_width']
    narrow = resize(320, 480)
    assert (narrow['id'], narrow['pid']) == (original['id'], original['pid'])
    toolbar('narrow-before-render', files())
    compact = toolbar('compact', settled_page())
    assert compact['previewPageNext']['y'] > compact['previewPrevious']['y']
    capture(session['display'], session['xauthority'], desk.run/'compact-preview-toolbar.png', session['host_window'])
    record('the original PDF has fully visible file, page, zoom and retry controls on the compact primary')

    click('previewPageNext')
    ready(page=2)
    click('previewZoomIn')
    ready(page=2, zoom=1.5)
    click('previewFit')
    ready(page=2)
    click('previewPageNumber')
    wait(lambda: files()['ui']['previewPageNumber']['focused'], 'the real page entry receives focus')
    desk.send('key', 'ctrl+a', '1')
    wait(lambda: files()['ui']['previewPageNumberText'] == '1', 'the unsubmitted page number stays editable')
    expanded = resize(640, 800)
    assert (expanded['id'], expanded['pid']) == (original['id'], original['pid'])
    restored = toolbar('restored', ready(page=2, match_size=True))
    assert restored['previewPageNumber']['focused'] and files()['ui']['previewPageNumberText'] == '1'
    for controls in (wide, restored):
        file_button, page_button = controls['previewPrevious'], controls['previewPageNext']
        assert max(file_button['y'], page_button['y']) < min(file_button['y'] + file_button['height'],
                                                            page_button['y'] + page_button['height'])
    desk.send('key', 'Return')
    ready()
    record('pointer paging and zoom work on the compact toolbar and an unsubmitted page entry survives widening')

    resize(460, 560)
    toolbar('intermediate', settled_page())
    record('the page render stays settled at an intermediate toolbar width')
    resize(320, 480)
    ready()
    click('previewNext')
    ready(name='z-after.txt', kind='text')
    click('previewPrevious')
    ready()
    click('previewRetry')
    ready()
    desk.send('key', 'Escape')
    wait(lambda: not files()['ui']['previewVisible'] and files()['ui']['listingFocused'],
         'Escape returns to the original file list')
    assert selected() == ['preview.pdf']
    record('the compact toolbar can navigate and retry before returning focus and selection to the original PDF row')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', default='release', choices=('release','debug'))
    parser.add_argument('--compact-toolbar', action='store_true', help='verify all PDF preview tools on a 320-pixel primary')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE','NAME'))
    args = parser.parse_args()
    product = ROOT
    launch = [str(ROOT/'scripts/run-session.sh'), '--profile', args.profile]
    bundle = None
    if args.installed_bundle:
        from releasectl import Releases
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(name)
        launch = [sys.executable, str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                  'launch', '--bundle', name, '--']

    base = ROOT/'.local/verification'/f'preview-mixed-dpi-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    with tempfile.TemporaryDirectory(dir=base) as directory:
        source = Path(directory)
        create(source, center_marker=True)
        shutil.copyfile(source/'03-pages.pdf', home/'preview.pdf')
    if args.compact_toolbar:
        (home/'a-before.txt').write_text('Before the PDF\n')
        (home/'z-after.txt').write_text('After the PDF\n')

    references = tuple(Path(f) for f in ('/tmp/.X11-unix/X1', '/tmp/.X1-lock'))
    before = tuple(path_identity(p) for p in references)
    inputs = {str(Path(__file__).relative_to(ROOT)), 'scripts/preview_fixtures.py', 'scripts/capture.py',
              'scripts/verify-session-profile.py', 'scripts/verify-application-recovery.py', 'scripts/verify-release-bundle.py',
              'scripts/output_observer.py', 'scripts/validation_remote.py', 'scripts/validation_compact.py',
              'files/preview.py', 'files/preview_worker.py',
              'files/main.py', 'files/Files.qml', 'Cargo.lock'}
    # The verifier and its helpers run from the checkout even for sealed bundles.
    def fingerprints():
        return {p: sha256(((ROOT if p.startswith('scripts/') else product) / p).read_bytes()).hexdigest()
                for p in sorted(inputs)}

    hashes = fingerprints()
    report = dict(passed=False, checks=[], input='rfb' if args.remote_input else 'native', compact_toolbar=args.compact_toolbar,
                  sources=hashes, gpu_validation=False, bundle=bundle and bundle['commit'])

    def record(name, **details):
        report['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    flags = ['--with-virtual-dual-output','--virtual-secondary-scale','1.5']
    if not args.remote_input:
        flags += ['--max-output-size','3200x2400']
    try:
        with profile_validation['launch'](run, home, base/'profile', remote=args.remote_input, demo=False,
                                           extra_args=flags, session_root=product, launcher=launch) as (process, session):
            report['core_sha256'] = session['compositor_build']['sha256']
            if bundle:
                release_checks = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
                release_checks['verify_compositor'](session, product, bundle)
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desktop = profile_validation['Desktop'](run, session, control, remote)
                    if args.compact_toolbar:
                        exercise_compact_toolbar(desktop, record, report)
                    else:
                        exercise(desktop, record, report, installed_root=product if bundle else None)
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0
        assert tuple(path_identity(p) for p in references) == before
        assert fingerprints() == hashes
        if bundle:
            assert releases.validate(name) == (product, bundle)
            report['sealed_after_run'] = True
        record('the isolated session exits with the reference display intact')
        report['passed'] = True
    except Exception:
        report['error'] = traceback.format_exc()
        print(report['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')
        print(base, flush=True)
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
