#!/usr/bin/env python3
"""Measure updated host pixels with real mixed-DPI Wayland outputs."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import time
import traceback

from capture import capture
from control_client import ControlClient
from qt_runtime import prepare
from validation import wait
from validation_dock import activate_window_menu

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
MEASURE = runpy.run_path(str(ROOT/'scripts/measure-frames.py'))
APP = 'org.luma.FrameProbe'
WIDTH, HEIGHT = 2400, 1000
SMALL_WINDOW = (420, 260)


def command(fixture, name):
    fixture.stdin.write((name+'\n').encode())
    fixture.stdin.flush()


def measure(desk, fixtures, seconds):
    def frame_trace():
        return desk.control.request('metrics')['frame_trace']

    assert desk.control.request('trace_frames', enabled=True)['status'] == 'accepted'
    started = time.monotonic()
    for fixture in fixtures:
        command(fixture, 'start')
    samples = {}
    while time.monotonic()-started < seconds:
        for sample in frame_trace()['samples']:
            samples[sample['index']] = sample
        time.sleep(.2)
    for fixture in fixtures:
        command(fixture, 'stop')
    MEASURE['wait_for_idle'](desk.control)
    trace = frame_trace()
    for sample in trace['samples']:
        samples[sample['index']] = sample
    assert sorted(samples) == list(range(1, trace['total']+1)) and len(samples) > 30, trace['total']
    assert desk.control.request('trace_frames', enabled=False)['status'] == 'accepted'
    return list(samples.values())


def resize(desk):
    desk.send('windowsize', '--sync', desk.session['host_window'], WIDTH, HEIGHT)
    return wait(lambda: outputs if len(outputs := desk.state()['outputs']) == 2
                and outputs[0]['physical_width'] == WIDTH//2 and outputs[0]['physical_height'] == HEIGHT
                else None, 'actual two-output host geometry')


def visible_sequence(frame, window, output, start_x):
    def physical(x, y):
        px = (window['x']-output['x']+x-window['geometry_offset']['x'])*output['scale']
        py = (window['y']-output['y']+y-window['geometry_offset']['y'])*output['scale']
        width, height = output['physical_width'], output['physical_height']
        px, py = {0: (px, py), 90: (width-py, px), 180: (width-px, height-py), 270: (py, height-px)}[output['rotation']]
        return round(px) + start_x, round(py)

    return sum(1 << bit for bit in range(16) if sum(frame.getpixel(physical(30+bit*12, 28))) > 384)


def exercise(desk, fixture, seconds, require_damage, result):
    def image(label):
        return capture(desk.session['display'], desk.session['xauthority'], desk.run/f'{label}.png',
                       desk.session['host_window']).convert('RGB')

    left, right = resize(desk)
    assert left['scale'] == 1 and right['scale'] == 1.25
    original = wait(lambda: desk.window(APP), 'real animation window')
    split = left['physical_width']
    inactive_rects = [(split+10, 120, WIDTH-10, HEIGHT-120), (10,120,split-10,HEIGHT-120)]
    previous_sequence = 0

    cases = [('primary', 0, 0), ('secondary', 1, 0)]
    cases.extend((f'secondary-{degrees}', 1, degrees) for degrees in (90, 180, 270))
    for label, active, rotation in cases:
        if label == 'secondary':
            window = desk.window(APP)
            sx, sy = window['x']+700, window['y']+25
            desk.send('mousemove', sx, sy, 'mousedown', 1)
            try:
                for x in (sx+100, sx+200, split+360, split+920):
                    desk.send('sleep', .06, 'mousemove', x, sy)
            finally:
                desk.send('mouseup', 1)
            wait(lambda: desk.window(APP)['x'] >= right['x'], 'animation window moves to the secondary')
        if rotation:
            accepted = desk.control.request('configure_virtual_output', output=right['name'],
                                           scale=right['scale'], rotation=rotation)
            assert accepted['status'] == 'accepted', accepted
            right = wait(lambda: value if (value := desk.state()['outputs'][1])['presented_configuration_id']
                         == accepted['configuration_id'] else None, 'right output rotation is presented')
        output = left if active == 0 else right
        assert output['rotation'] == rotation
        MEASURE['wait_for_idle'](desk.control)
        static_before = image(label+'-before').crop(inactive_rects[active])
        samples = measure(desk, (fixture,), seconds)
        after = image(label+'-after')
        assert after.crop(inactive_rects[active]).tobytes() == static_before.tobytes()
        window = desk.window(APP)
        assert window['id'] == original['id'] and window['pid'] == original['pid']

        sequence = visible_sequence(after, window, output, split*active)
        assert sequence > previous_sequence, (label, sequence, previous_sequence, window)
        previous_sequence = sequence
        retained = [s['retained_host_damage']['damaged_pixels'] for s in samples if 'retained_host_damage' in s]
        uploaded = [s['host_shm_pixels'] for s in samples if 'host_shm_pixels' in s]
        timing = MEASURE['summary']([s['total_us'] for s in samples])
        repaint = MEASURE['summary'](retained) if retained else None
        upload = MEASURE['summary'](uploaded) if uploaded else None
        result['cases'].append(dict(scene=label, samples=samples, visible_sequence=sequence,
                                    static_rgb_match=True, total_us=timing, retained_frames=len(retained),
                                    repaint_pixels=repaint, uploaded_pixels=upload))
        if require_damage:
            assert len(retained) == len(uploaded) == len(samples)
            assert 0 < repaint['p95'] < WIDTH*HEIGHT//2
            assert 0 < upload['p95'] < WIDTH*HEIGHT//2
        print(label, timing, upload, flush=True)
    command(fixture, 'quit')
    assert fixture.wait(timeout=5) == 0
    assert previous_sequence == SESSION['read'](desk.run/'fixture.json')['ticks']


def exercise_simultaneous(desk, fixtures, seconds, expect_split, result):
    left, right = resize(desk)
    split = left['physical_width']

    def window(fixture):
        return next((w for w in desk.state()['windows'] if w['pid'] == fixture.pid and w['mapped']
                     and w['buffer'] and (w['width'], w['height']) == SMALL_WINDOW and not w['layout_pending']), None)

    originals = [wait(lambda: window(fixture), 'the animation window presents a buffer') for fixture in fixtures]
    activate_window_menu(desk.control, desk.run, originals[1]['id'], desk.send, operation='move_to_other_display')
    wait(lambda: (w := window(fixtures[1])) and w['x'] >= right['x'], 'the second animation window moves to the secondary')
    previous = [0, 0]
    for angle in (0, 90):
        if angle:
            reply = desk.control.request('configure_virtual_output', output=right['name'], scale=1.25, rotation=angle)
            assert reply['status'] == 'accepted'
            right = wait(lambda: output if (output := desk.state()['outputs'][1])['presented_configuration_id']
                         == reply['configuration_id'] else None, 'the rotated output is presented')
        MEASURE['wait_for_idle'](desk.control)
        gap = (800, 120, split-20, HEIGHT-150)
        before = capture(desk.session['display'], desk.session['xauthority'], None,
                         desk.session['host_window']).crop(gap)
        samples = measure(desk, fixtures, seconds)
        windows = [window(fixture) for fixture in fixtures]
        assert [w['id'] for w in windows] == [w['id'] for w in originals]
        frame = capture(desk.session['display'], desk.session['xauthority'], desk.run/f'both-{angle}.png',
                        desk.session['host_window'])
        assert frame.crop(gap).tobytes() == before.tobytes()
        current = [visible_sequence(frame, w, output, start_x)
                   for w, output, start_x in zip(windows, (left,right), (0,split), strict=True)]
        assert all(new > old for new,old in zip(current,previous,strict=True)), (current, previous, windows)
        previous = current
        upload = MEASURE['summary']([sample['host_shm_pixels'] for sample in samples])
        timing = MEASURE['summary']([sample['total_us'] for sample in samples])
        result['cases'].append(dict(scene=f'both-{angle}', samples=samples, visible_sequences=current,
                                    uploaded_pixels=upload, total_us=timing, static_gap_match=True))
        if expect_split:
            width, height = SMALL_WINDOW
            assert 0 < upload['p95'] < 2*width*height*max(left['scale'], right['scale'])**2, upload
        print(angle, timing, upload, flush=True)
    for fixture in fixtures:
        command(fixture, 'quit')
    for index, (fixture, sequence) in enumerate(zip(fixtures, previous, strict=True)):
        assert fixture.wait(timeout=5) == 0
        assert sequence == SESSION['read'](desk.run/f'fixture-{index}.json')['ticks']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seconds', type=float, default=4)
    parser.add_argument('--expect-retained-host', action='store_true')
    parser.add_argument('--simultaneous', action='store_true', help='animate one smaller window on each output')
    parser.add_argument('--expect-split-upload', action='store_true')
    args = parser.parse_args()
    if not 3 <= args.seconds <= 20:
        parser.error('--seconds must be in 3..20')
    if args.expect_split_upload and not args.simultaneous:
        parser.error('--expect-split-upload requires --simultaneous')
    base = Path(tempfile.mkdtemp(prefix='dual-host-frames-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run, home = base/'live', base/'home'
    home.mkdir()
    files = ('crates/luma-compositor/src/winit/render.rs', 'crates/luma-compositor/src/winit/shm_present.rs',
             'scripts/measure-dual-host.py',
             'scripts/measure-frames.py', 'tests/clients/frame_probe.py', 'tests/clients/RenderProbe.qml')
    result = dict(passed=False, cases=[], load_before=os.getloadavg(),
                  sources={file:hashlib.sha256((ROOT/file).read_bytes()).hexdigest() for file in files})
    try:
        flags = ('--profile','release','--with-virtual-dual-output','--virtual-secondary-scale','1.25',
                 '--max-output-size','3200x2400')
        with SESSION['launch'](run, home, None, demo=False, extra_args=flags) as (process, session):
            result['core'] = session['compositor_build']
            environment, _ = prepare(dict(os.environ, XDG_RUNTIME_DIR=session['runtime'],
                WAYLAND_DISPLAY=session['wayland_display'], DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
                QT_QPA_PLATFORM='wayland', QT_QUICK_BACKEND='software', QT_WAYLAND_DISABLE_WINDOWDECORATION='1',
                XDG_CONFIG_HOME=str(run/'fixture-config'), XDG_CACHE_HOME=str(run/'fixture-cache')), 'luma')
            with ExitStack() as resources:
                control = resources.enter_context(ControlClient(session['runtime']))
                fixtures = []
                try:
                    for index in range(2 if args.simultaneous else 1):
                        name = f'fixture-{index}' if args.simultaneous else 'fixture'
                        log = resources.enter_context((run/f'{name}.log').open('wb'))
                        env = dict(environment, LUMA_FRAME_FIXTURE_LOG=str(run/f'{name}.json'))
                        if args.simultaneous:
                            env['LUMA_FRAME_FIXTURE_SIZE'] = 'x'.join(map(str, SMALL_WINDOW))
                        fixtures.append(subprocess.Popen([str(ROOT/'.local/venv/bin/python'),
                                                          str(ROOT/'tests/clients/frame_probe.py')],
                                                        env=env, stdin=subprocess.PIPE, stdout=log, stderr=log))
                    desk = SESSION['Desktop'](run, session, control)
                    if args.simultaneous:
                        exercise_simultaneous(desk, fixtures, args.seconds, args.expect_split_upload, result)
                    else:
                        exercise(desk, fixtures[0], args.seconds, args.expect_retained_host, result)
                finally:
                    for fixture in fixtures:
                        if fixture.poll() is None:
                            fixture.terminate()
                            fixture.wait(timeout=5)
        assert process.returncode == 0
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'],flush=True)
    finally:
        result['load_after'] = os.getloadavg()
        (base/'result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
