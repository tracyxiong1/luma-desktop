#!/usr/bin/env python3
"""Measure updated host pixels with real mixed-DPI Wayland outputs."""
import argparse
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

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
MEASURE = runpy.run_path(str(ROOT/'scripts/measure-frames.py'))
APP = 'org.luma.FrameProbe'
WIDTH, HEIGHT = 2400, 1000


def exercise(desk, fixture, seconds, require_damage, result):
    def command(name):
        fixture.stdin.write((name+'\n').encode())
        fixture.stdin.flush()

    def frame_trace():
        return desk.control.request('metrics')['frame_trace']

    def image(label):
        return capture(desk.session['display'], desk.session['xauthority'], desk.run/f'{label}.png',
                       desk.session['host_window']).convert('RGB')

    def resize():
        desk.send('windowsize', '--sync', desk.session['host_window'], WIDTH, HEIGHT)
        return wait(lambda: outputs if len(outputs := desk.state()['outputs']) == 2
                    and outputs[0]['physical_width'] == WIDTH//2 and outputs[0]['physical_height'] == HEIGHT
                    else None, 'actual two-output host geometry')

    left, right = resize()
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
        assert desk.control.request('trace_frames', enabled=True)['status'] == 'accepted'
        started = time.monotonic()
        command('start')
        samples = {}
        while time.monotonic()-started < seconds:
            for sample in frame_trace()['samples']:
                samples[sample['index']] = sample
            time.sleep(.2)
        command('stop')
        MEASURE['wait_for_idle'](desk.control)
        trace = frame_trace()
        for sample in trace['samples']:
            samples[sample['index']] = sample
        assert sorted(samples) == list(range(1, trace['total']+1)) and len(samples) > 30, trace['total']
        assert desk.control.request('trace_frames', enabled=False)['status'] == 'accepted'
        after = image(label+'-after')
        assert after.crop(inactive_rects[active]).tobytes() == static_before.tobytes()
        window = desk.window(APP)
        assert window['id'] == original['id'] and window['pid'] == original['pid']

        def physical(x, y):
            px = (window['x']-output['x']+x-window['geometry_offset']['x'])*output['scale']
            py = (window['y']-output['y']+y-window['geometry_offset']['y'])*output['scale']
            width, height = output['physical_width'], output['physical_height']
            px, py = {0: (px, py), 90: (width-py, px), 180: (width-px, height-py), 270: (py, height-px)}[rotation]
            return round(px) + split*active, round(py)

        sequence = sum(1 << bit for bit in range(16) if sum(after.getpixel(physical(30+bit*12, 28))) > 384)
        assert sequence > previous_sequence, (label, sequence, previous_sequence, window)
        previous_sequence = sequence
        retained = [s['retained_host_damage']['damaged_pixels'] for s in samples.values() if 'retained_host_damage' in s]
        uploaded = [s['host_shm_pixels'] for s in samples.values() if 'host_shm_pixels' in s]
        timing = MEASURE['summary']([s['total_us'] for s in samples.values()])
        repaint = MEASURE['summary'](retained) if retained else None
        upload = MEASURE['summary'](uploaded) if uploaded else None
        result['cases'].append(dict(scene=label, samples=list(samples.values()), visible_sequence=sequence,
                                    static_rgb_match=True, total_us=timing, retained_frames=len(retained),
                                    repaint_pixels=repaint, uploaded_pixels=upload))
        if require_damage:
            assert len(retained) == len(uploaded) == len(samples)
            assert 0 < repaint['p95'] < WIDTH*HEIGHT//2
            assert 0 < upload['p95'] < WIDTH*HEIGHT//2
        print(label, timing, upload, flush=True)
    command('quit')
    assert fixture.wait(timeout=5) == 0
    assert previous_sequence == SESSION['read'](desk.run/'fixture.json')['ticks']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seconds', type=float, default=4)
    parser.add_argument('--expect-retained-host', action='store_true')
    args = parser.parse_args()
    if not 3 <= args.seconds <= 20:
        parser.error('--seconds must be in 3..20')
    base = Path(tempfile.mkdtemp(prefix='dual-host-frames-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run, home = base/'live', base/'home'
    home.mkdir()
    files = ('crates/luma-compositor/src/winit/render.rs', 'scripts/measure-dual-host.py',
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
                XDG_CONFIG_HOME=str(run/'fixture-config'), XDG_CACHE_HOME=str(run/'fixture-cache'),
                LUMA_FRAME_FIXTURE_LOG=str(run/'fixture.json')), 'luma')
            with (run/'frame-probe.log').open('wb') as log, ControlClient(session['runtime']) as control:
                fixture = subprocess.Popen([str(ROOT/'.local/venv/bin/python'),str(ROOT/'tests/clients/frame_probe.py')],
                                           env=environment, stdin=subprocess.PIPE, stdout=log, stderr=log)
                try:
                    exercise(SESSION['Desktop'](run,session,control),fixture,args.seconds,args.expect_retained_host,result)
                finally:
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
