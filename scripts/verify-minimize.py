#!/usr/bin/env python3
"""Real Notes titlebar minimization, Dock restoration, scaling and Shell failure."""
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import time
import traceback

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_wallpaper import ASSET, filled, near

ROOT = Path(__file__).resolve().parents[1]


def main():
    run = ROOT / '.local/verification' / f"minimize-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    result = {'scope': 'native Wayland minimization; Qt Quick Notes and real Dock, software winit', 'checks': []}
    process = session = None
    owned_shells = set()
    try:
        process = subprocess.Popen([str(ROOT / 'scripts/run-session.sh'), '--with-demo', '--with-remote', '--output-dir', str(run)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        def ready():
            if process.poll() is not None:
                raise RuntimeError(process.communicate())
            return (run / 'session.json').exists()
        wait(ready, 'session', 30)
        manifest = lambda: json.loads((run / 'session.json').read_text())
        session = manifest()
        owned_shells.add(session['shell_pid'])
        result['compositor_build'] = session['compositor_build']
        def ev(*args):
            subprocess.run(['xdotool', *map(str, args)], env=dict(os.environ, DISPLAY=session['display'],
                XAUTHORITY=session['xauthority']), check=True, capture_output=True)
        def record(name, **details):
            result['checks'].append(dict(name=name, passed=True, **details)); print(name, flush=True)
        with ControlClient(session['runtime']) as control:
            def windows():
                return control.state()['state']['windows']
            def note():
                return next((w for w in windows() if w['title'] == 'Luma Notes' and w['mapped']), None)
            def shell():
                return next((w for w in windows() if w['role'] == 'shell' and w['mapped']), None)
            def dock_restore(scale=1):
                dock = wait(shell, 'Dock mapped')
                ev('mousemove', round((dock['x'] + 230) * scale), round((dock['y'] + 44) * scale), 'click', 1)
                wait(lambda: note()['active'] and note()['visible'] and not note()['minimized'], 'actual Dock restores Notes')
            def text(expected):
                wait(lambda: (run / 'input.txt').exists() and (run / 'input.txt').read_text() == expected, 'retained Notes text')
            def enter(value, expected, scale=1):
                w = note()
                ev('mousemove', round((w['x'] + 100) * scale), round((w['y'] + 180) * scale), 'click', 1)
                ev('key', 'ctrl+End'); ev('type', '--clearmodifiers', '--', value); text(expected)
            wait(lambda: note() and shell(), 'Notes and Dock')
            ev('search', '--name', '^Luma Desktop$', 'windowfocus', '--sync')
            enter('kept-through-minimize', 'kept-through-minimize')
            ev('mousemove', 10, 10, 'click', 1)
            wait(lambda: not any(w['active'] for w in windows()), 'background clears activation')
            ev('type', '--clearmodifiers', 'discarded')
            text('kept-through-minimize')
            dock_restore()
            record('background focus clear updates activation and does not deliver text to the previous app')
            original = note()
            identity = {k: original[k] for k in ['id', 'pid', 'x', 'y', 'width', 'height']}
            ev('mousemove', original['x'] + original['width'] - 24, original['y'] + 24, 'click', 1)
            wait(lambda: note()['minimized'] and not note()['active'], 'real Notes titlebar minimize')
            wait(lambda: original['id'] not in control.request('metrics')['presented_windows'], 'Notes absent from rendered scene')
            image = capture(session['display'], session['xauthority'], run / 'minimized.png', session['host_window'])
            point = original['x'] + 100, original['y'] + 100
            assert near(image.getpixel(point), filled(image.size).getpixel(point))
            assert note()['mapped'] and note()['buffer']['width'] == 600
            record('titlebar minimizes the real Notes surface; pixels clear while the buffer and ID remain')

            old_shell = session['shell_pid']; os.kill(old_shell, signal.SIGKILL)
            wait(lambda: manifest()['shell_pid'] != old_shell and shell() and shell()['pid'] == manifest()['shell_pid'], 'Shell restarts')
            owned_shells.add(manifest()['shell_pid'])
            wait(lambda: any(w['id'] == original['id'] and w['minimized'] for w in
                 json.loads((run / 'shell-state.json').read_text())['state']['windows']), 'new Shell receives minimized state')
            assert note()['minimized']
            dock_restore()
            assert {k: note()[k] for k in identity} == identity
            enter('-restored', 'kept-through-minimize-restored')
            record('Shell failure preserves minimization; its new Dock restores geometry, identity and editable content')

            for _ in range(6):
                current_note = note()
                ev('mousemove', current_note['x'] + current_note['width'] - 24, current_note['y'] + 24, 'click', 1)
                wait(lambda: note()['minimized'], 'repeat real titlebar minimize')
                assert control.request('minimize', window=note()['id'])['status'] == 'accepted'
                wait(lambda: note()['minimized'], 'repeat minimize')
                dock_restore()
            assert {k: note()[k] for k in identity} == identity
            text('kept-through-minimize-restored')
            record('six real titlebar and Dock cycles plus repeated requests retain content and geometry', cycles=6)

            control.request('minimize', window=note()['id'])
            change = control.request('configure_output', width=640, height=480, scale=2)
            assert change['status'] == 'accepted'
            wait(lambda: control.state()['state']['outputs'][0]['configuration_id'] == change['configuration_id'], 'output changes while minimized')
            dock_restore(2)
            wait(lambda: note()['buffer']['width'] == 1200, '2x native Notes buffer')
            output = control.state()['state']['outputs'][0]
            assert 0 <= note()['x'] <= output['width'] - note()['width']
            assert 0 <= note()['y'] <= output['height'] - note()['height']
            assert note()['x'] == min(identity['x'], output['width'] - note()['width'])
            assert note()['y'] == min(identity['y'], output['height'] - note()['height'])
            enter('-2x', 'kept-through-minimize-restored-2x', 2)
            capture(session['display'], session['xauthority'], run / 'restored-2x.png', session['host_window'])
            record('output resize while minimized restores reachable geometry, native 2x buffer and real input')

            denied = control.request('minimize', window=shell()['id'])
            assert denied['status'] == 'rejected' and denied['reason'] == 'unsupported_window_role_or_backend'
            assert shell()['visible']
            record('Shell is not a minimizable application window')
            result['final_note'] = note()
        result['passed'] = True
    except Exception as error:
        result.update(passed=False, error=str(error), traceback=traceback.format_exc())
        if session:
            try:
                with ControlClient(session['runtime']) as control:
                    result['failure_windows'] = control.state()['state']['windows']
            except Exception as snapshot_error:
                result['failure_snapshot_error'] = str(snapshot_error)
    finally:
        current = manifest() if session else None
        if process:
            if process.poll() is None: os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
            process.communicate(timeout=20)
        if current:
            result['cleanup'] = not Path(current['runtime']).exists() and all(not Path(f'/proc/{pid}').exists() for pid in
                [current['session_pid'], current['compositor_pid'], current['shell_pid'], current['demo_pid'],
                 *owned_shells, *current.get('remote_pids', []),
                 *[value for key, value in current.items() if key.endswith('_pid') and isinstance(value, int)]])
            result['passed'] = result.get('passed', False) and result['cleanup']
        sources = [Path(__file__), ROOT/'shell/main.py', ROOT/'shell/Shell.qml', ROOT/'shell/Probe.qml',
                   ROOT/'shell/WallpaperWindow.qml', ROOT/'ui/Luma/WallpaperImage.qml', ROOT/'scripts/validation_wallpaper.py', ASSET,
                   *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
        result['source_sha256'] = {str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in sources}
        run.mkdir(parents=True, exist_ok=True)
        (run/'result.json').write_text(json.dumps(result,indent=2)+'\n'); print(run,flush=True)
    if not result.get('passed'): raise SystemExit(result.get('error','minimize validation or cleanup failed'))


if __name__ == '__main__':
    main()
