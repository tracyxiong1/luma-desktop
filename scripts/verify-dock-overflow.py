#!/usr/bin/env python3
"""Real pointer access to clipped Dock applications at three output scales."""
import argparse
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import time
import traceback

from capture import capture
from session_profile import SessionProfile
from profile_record import write_private_json
from control_client import ControlClient
from validation import verifier_session_env, wait
from validation_dock import activate_window, bottom_dock_width

ROOT = Path(__file__).resolve().parents[1]


def initial_dock_size(trace):
    # The menu bar and wallpaper each have their own xdg_toplevel.
    title = re.search(r'xdg_toplevel@(\d+)\.set_title\("Luma"\)', trace)
    assert title, 'no Dock role in Shell trace'
    configure = re.search(rf'xdg_toplevel@{title[1]}\.configure\((\d+), (\d+),', trace[title.end():])
    assert configure, 'no initial configure for the Dock role'
    return int(configure[1]), int(configure[2])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--first-configure', action='store_true', help='trace the initial large Dock size on Wayland')
    args = parser.parse_args()
    run = ROOT / '.local/verification' / f'dock-overflow-native-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    sources = [Path(__file__), ROOT/'scripts/validation_dock.py', ROOT/'scripts/control_client.py',
               ROOT/'scripts/validation.py', ROOT/'scripts/capture.py', ROOT/'shell/Shell.qml',
               *sorted((ROOT/'shell').glob('*.py')), ROOT/'scripts/run-session.py',
               ROOT/'scripts/run-session.sh', ROOT/'scripts/application_service.py',
               ROOT/'scripts/application_model.py', ROOT/'scripts/desktop_catalog.py',
               ROOT/'tests/clients/gtk_probe.py', ROOT/'tests/clients/chromium.html',
               *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
    result = dict(scope='native XTEST pointer Dock overflow; Qt/GTK/Chromium/XWayland software output',
                  gpu_validation=False, checks=[], actions=[],
                  source_sha256={str(p.relative_to(ROOT)): digest(p) for p in sources})
    process = session = None
    try:
        profile = run.with_name(run.name + '-profile')
        SessionProfile(profile).close()
        (profile/'config/luma').mkdir(parents=True, exist_ok=True, mode=0o700)
        write_private_json(profile/'config/luma/appearance.json', dict(version=1, scheme='light', dock_size='large'))
        # The adaptive Dock fits four items at 640 logical pixels. Keep the
        # running Notes root first and add two idle pins between the targets.
        pins = ['org.luma.Notes.desktop', 'org.luma.Files.desktop', 'org.luma.Settings.desktop']
        write_private_json(profile/'config/luma/dock-pins.json', dict(version=1, entries=pins))
        environment = verifier_session_env()
        if args.first_configure:
            environment['WAYLAND_DEBUG'] = 'client'
        process = subprocess.Popen([str(ROOT/'scripts/run-session.sh'), '--profile', args.profile, '--with-demo', '--with-gtk',
            '--with-chromium', '--with-x11', '--session-profile', str(profile), '--max-output-size', '3200x2400', '--output-dir', str(run)],
            env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        def ready():
            if process.poll() is not None:
                raise RuntimeError(process.communicate())
            return (run/'session.json').exists()
        wait(ready, 'private session startup', 40)
        session = json.loads((run/'session.json').read_text())
        result['compositor_build'], result['qt_build'] = session['compositor_build'], session['qt_build']
        result['running_core_sha256'] = digest(Path('/proc', str(session['compositor_pid']), 'exe'))
        assert result['running_core_sha256'] == session['compositor_build']['sha256']
        env = dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])
        def ev(*args):
            with (run/'input.jsonl').open('a') as log:
                log.write(json.dumps(dict(time_ns=time.monotonic_ns(), args=args))+'\n')
            subprocess.run(['xdotool', *map(str, args)], env=env, check=True, capture_output=True, timeout=5)
        with ControlClient(session['runtime']) as control:
            def state():
                return control.state()['state']
            def window(identity):
                return next((w for w in state()['windows'] if w['id'] == identity), None)
            wait(lambda: len([w for w in state()['windows'] if w['role']=='application' and w['buffer']])==4,
                 'four independent application roots')
            def dock_targets():
                path = run/'shell-state.json'
                if not path.exists():
                    return None
                rows = json.loads(path.read_text()).get('switcher_ui',{}).get('dock_buttons',[])
                roots = {w['application']: w for w in state()['windows']
                         if w['role']=='application' and not w['parent']}
                if (len(rows) != 6 or [row['desktop_id'] for row in rows[:3]] != pins
                        or any(row['application'] not in roots for row in (rows[0], *rows[3:]))):
                    return None
                # Application startup order can change. Exercise the actual
                # first and last entries, not an assumed Chromium index.
                targets = []
                for row in [rows[-1], rows[0]]:
                    w = roots[row['application']]
                    kind = {'Luma Notes':'qt', 'Luma GTK Probe':'gtk', 'Luma X11 Probe':'x11',
                            'Luma Chromium Probe':'chromium'}[w['title']]
                    targets.append((w['id'], kind))
                return targets
            targets = wait(dock_targets, 'current first and last Dock application identities')
            ev('windowfocus', '--sync', session['host_window'])
            for scale in (1, 1.5, 2):
                # Six items force real scrolling on the 2× output.
                reply = control.request('configure_output', width=640 if scale == 2 else 1280, height=800, scale=scale)
                assert reply['status']=='accepted', reply
                wait(lambda: state()['outputs'][0]['configuration_id']==reply['configuration_id'], 'output applied')
                def dock_ready():
                    frame = state()
                    output = frame['outputs'][0]
                    dock = next((w for w in frame['windows'] if w.get('shell_panel') == 'dock'), None)
                    if not dock or not dock['visible'] or not dock['buffer'] or frame['dock_size'] != 'large':
                        return False
                    # The first 520×76 buffer can match Qt and the compositor
                    # while the requested large Dock is still being configured.
                    width = bottom_dock_width(frame, output['width'], 'large')
                    height = frame['dock_bottom_thickness']
                    ui = json.loads((run/'shell-state.json').read_text())['switcher_ui']
                    scroll = ui['dock_scroll']
                    # Qt rounds a positive half pixel up (755 × 1.5 becomes 1133).
                    pixels = tuple(int(length * scale + 0.5) for length in (width, height))
                    return (frame['dock_items'] == len(ui['dock_buttons']) == 6
                            and output['configuration_id'] == reply['configuration_id'] and output['scale'] == scale
                            and (dock['width'], dock['height']) == (width, height)
                            and (ui['dock_width'], ui['dock_height']) == (width, height)
                            and (dock['buffer']['width'], dock['buffer']['height']) == pixels
                            and (scroll['content_width'] > scroll['viewport_width']) == (scale == 2)
                            and not scroll['moving'])
                wait(dock_ready, 'Dock buffer and app viewport reflect the requested output')
                if args.first_configure and scale == 1:
                    trace = (run/'shell.log').read_text(errors='replace')
                    initial = result['initial_dock_size'] = initial_dock_size(trace)
                    # The three pins exist before all four clients necessarily map.
                    frame = state()
                    widths = {bottom_dock_width(dict(frame, dock_items=n), frame['outputs'][0]['width'], 'large')
                              for n in range(len(pins), 7)}
                    assert initial[0] in widths and initial[1] == frame['dock_bottom_thickness'], initial
                    result['checks'].append(dict(name='first Dock configure uses the large layout', passed=True))
                for identity, kind in targets:
                    action = activate_window(control, run, identity, ev, overflow='drag')
                    assert action['method']=='pointer' and action['clicks']==1
                    result['actions'].append(dict(scale=scale, kind=kind, **action))
                    w = window(identity)
                    if kind in ('chromium','qt'):
                        x, y = w['x']+120, w['y']+(150 if kind=='chromium' else 180)
                    else:
                        rect = json.loads((run/f'{kind}-geometry.json').read_text())['entry']
                        x = w['x']-w['geometry_offset']['x']+rect[0]+rect[2]/2
                        y = w['y']-w['geometry_offset']['y']+rect[1]+rect[3]/2
                    text = f'overflow-{kind}-{scale}'
                    ev('mousemove', round(x*scale), round(y*scale), 'click', 1, 'key', 'ctrl+a')
                    ev('type', '--clearmodifiers', text)
                    if kind=='chromium':
                        wait(lambda: window(identity)['title']=='Luma Chromium | '+text, 'original Chromium receives actual keys')
                    elif kind=='qt':
                        wait(lambda: (run/'input.txt').read_text()==text, 'original Qt editor receives actual keys')
                    else:
                        wait(lambda: json.loads((run/f'{kind}-state.json').read_text())['text']==text,
                             'original GTK/X11 editor receives actual keys')
                    result['checks'].append(dict(name=f'{kind} pointer Dock activation and text', scale=scale, passed=True))
                    capture(session['display'], session['xauthority'], run/f'{kind}-{scale}x.png')
            assert any(a['drags'] for a in result['actions']), 'No overflow drag was exercised'
            result['passed'] = True
    except Exception as error:
        result.update(passed=False, error=str(error), traceback=traceback.format_exc())
    finally:
        if process:
            if process.poll() is None and session:
                subprocess.run(['python3', str(ROOT/'scripts/sessionctl.py'), str(run), 'stop'], check=True, capture_output=True)
            elif process.poll() is None:
                process.terminate()
            stdout, stderr = process.communicate(timeout=20)
            run.mkdir(parents=True, exist_ok=True)
            (run/'launcher.log').write_bytes(stdout+stderr)
            result['supervisor_exit'] = process.returncode
        result['sources_unchanged'] = all(digest(p)==result['source_sha256'][str(p.relative_to(ROOT))] for p in sources)
        if session:
            result['cleanup'] = process.returncode==0 and not Path(session['runtime']).exists()
            for display in [session['display'], session['xwayland_display']]:
                number = display[1:].split('.')[0]
                result['cleanup'] &= not Path('/tmp/.X11-unix/X'+number).exists() and not Path('/tmp/.X'+number+'-lock').exists()
            result['checks'].append(dict(name='owned runtime, display paths and supervisor cleanup', passed=result['cleanup']))
        result['passed'] = result.get('passed',False) and result.get('cleanup',False) and result['sources_unchanged']
        run.mkdir(parents=True, exist_ok=True)
        (run/'result.json').write_text(json.dumps(result,indent=2)+'\n')
        print(run,flush=True)
    return 0 if result['passed'] else 1


if __name__=='__main__':
    raise SystemExit(main())
