#!/usr/bin/env python3
"""Prove compositor routing without a toolkit's own modal input filters."""
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import time
import traceback

from control_client import ControlClient
from validation import wait

ROOT = Path(__file__).resolve().parents[1]


def main():
    run = ROOT / '.local/verification' / f"modal-protocol-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    build = ROOT / '.local' / ('build-' + run.name)
    build.mkdir(mode=0o700)
    result = {'scope': 'real xdg-dialog-v1 with an unfiltered native shm client', 'checks': []}
    process = fixture = session = None
    sources = [ROOT / 'tests/clients/modal_protocol.c', Path(__file__)]
    try:
        scanner = ROOT / '.local/sysroot/usr/bin/wayland-scanner'
        for name, relative in [('xdg-shell', 'xdg-shell/xdg-shell.xml'), ('xdg-dialog', 'xdg-dialog/xdg-dialog-v1.xml')]:
            protocol = ROOT / '.local/qt-sdk/share/qt6/wayland/protocols' / relative
            sources.append(protocol)
            subprocess.run([str(scanner), 'client-header', str(protocol), str(build / (name + '-client.h'))], check=True)
            subprocess.run([str(scanner), 'private-code', str(protocol), str(build / (name + '.c'))], check=True)
        binary = build / 'modal-protocol'
        subprocess.run(['cc', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
                        '-I' + str(ROOT / '.local/sysroot/usr/include'), '-I' + str(build),
                        str(sources[0]), str(build / 'xdg-shell.c'), str(build / 'xdg-dialog.c'),
                        '-l:libwayland-client.so.0', '-o', str(binary)], check=True)
        result['client_sha256'] = hashlib.sha256(binary.read_bytes()).hexdigest()
        process = subprocess.Popen([str(ROOT / 'scripts/run-session.sh'), '--with-demo', '--output-dir', str(run)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        def ready():
            if process.poll() is not None:
                raise RuntimeError(process.communicate())
            return (run / 'session.json').exists()
        wait(ready, 'session', 30)
        session = json.loads((run / 'session.json').read_text())
        result['compositor_build'] = session['compositor_build']
        # The session manifest precedes the independently launched demo's first
        # buffer. Finish setup before asserting focus transitions in this client.
        with ControlClient(session['runtime']) as control:
            wait(lambda: any(w['title'] == 'Luma Notes' and w['buffer'] and w['buffer']['width']
                             for w in control.state()['state']['windows']), 'demo mapped before focus scenario')
        with (run / 'client.log').open('wb') as log:
            fixture_environment = dict(os.environ, XDG_RUNTIME_DIR=session['runtime'],
                WAYLAND_DISPLAY=session['wayland_display'], LUMA_MODAL_PROTOCOL_LOG=str(run / 'client.json'))
            if os.environ.get('LUMA_MODAL_PROTOCOL_DEBUG'):
                fixture_environment['WAYLAND_DEBUG'] = 'client'
            fixture = subprocess.Popen([str(binary)], env=fixture_environment,
                stdin=subprocess.PIPE, stdout=log, stderr=log, start_new_session=True)
        sequence = 0
        def state():
            return json.loads((run / 'client.json').read_text())
        def command(line):
            nonlocal sequence
            sequence += 1
            fixture.stdin.write((line + '\n').encode()); fixture.stdin.flush()
            wait(lambda: state()['sequence'] == sequence, 'protocol command ' + line)
        def ev(*args):
            subprocess.run(['xdotool', *map(str, args)], env=dict(os.environ, DISPLAY=session['display'],
                XAUTHORITY=session['xauthority']), check=True, capture_output=True)
        def record(name):
            result['checks'].append({'name': name, 'passed': True})
            print(name, flush=True)
        with ControlClient(session['runtime']) as control:
            def window(index):
                return next((w for w in control.state()['state']['windows'] if w['title'] == f'Luma Protocol {index}'
                             and w['buffer'] and w['buffer']['width']), None)
            def activate(index, target=None):
                assert control.request('activate', window=window(index)['id'])['status'] == 'accepted'
                expected = index if target is None else target
                wait(lambda: state()['keyboard'] == expected and window(expected)['active'], 'protocol keyboard focus')
            def press(index, count):
                ev('key', 'a')
                wait(lambda: state()['windows'][index]['keys'] == count, 'unfiltered client key')
            def click(index):
                w = window(index)
                ev('mousemove', w['x'] + 16, w['y'] + 16, 'click', 1)

            wait(lambda: window(0), 'protocol parent')
            ev('search', '--name', '^Luma Desktop$', 'windowfocus', '--sync')
            command('create 1 -1 0')
            wait(lambda: window(1), 'other root')
            activate(0)
            command('create 2 0 1')
            wait(lambda: window(2), 'protocol dialog')
            activate(0, 2)
            press(2, 1)
            click(0)
            press(2, 2)
            assert state()['windows'][0]['keys'] == state()['windows'][0]['presses'] == 0
            assert state()['windows'][2]['presses'] == 0
            record('raw parent receives no key or pointer press while its modal child receives keys')

            activate(1)
            press(1, 1)
            click(1)
            wait(lambda: state()['windows'][1]['presses'] == state()['windows'][1]['releases'] == 1, 'independent pointer pair')
            record('unrelated toplevel receives both keyboard and paired pointer events')

            command('parent 2 -1')
            wait(lambda: window(2)['parent'] is None, 'parent removed')
            activate(0)
            press(0, 1)
            assert window(0)['blocked_by'] is None and window(2)['modal_hint']
            record('live parent removal releases blocking even while the dialog keeps its modal hint')

            command('parent 2 1')
            assert state()['keyboard'] == 0
            activate(1, 2)
            assert window(2)['parent'] == window(1)['id'] and window(0)['blocked_by'] is None
            record('live reparenting blocks only the new parent without taking unrelated focus')

            command('modal 2 0')
            assert not window(2)['modal_hint'] and window(1)['blocked_by'] is None
            activate(1)
            press(1, 2)
            command('modal 2 1')
            wait(lambda: state()['keyboard'] == 2, 'new hint redirects active parent')
            press(2, 3)
            record('unset and set modal update the active parent without remapping surfaces')

            command('drop_hint 2')
            activate(1)
            assert not window(2)['modal_hint'] and window(1)['blocked_by'] is None
            press(1, 3)
            record('destroying the dialog protocol object releases its effects while the window survives')

            activate(0)
            command('create 3 0 1')
            wait(lambda: window(3), 'second modal')
            activate(0, 3)
            fixture.stdin.write(b'parent 0 3\n'); fixture.stdin.flush()
            fixture.wait(timeout=5)
            assert fixture.returncode != 0
            assert 'invalid parent' in (run / 'client.log').read_text().lower()
            wait(lambda: not any(w['pid'] == fixture.pid for w in control.state()['state']['windows']), 'invalid client removed')
            note = next(w for w in control.state()['state']['windows'] if w['title'] == 'Luma Notes')
            assert control.request('activate', window=note['id'])['status'] == 'accepted'
            ev('mousemove', note['x'] + 100, note['y'] + 180, 'click', 1)
            ev('type', '--clearmodifiers', 'after-invalid-parent')
            wait(lambda: (run / 'input.txt').read_text() == 'after-invalid-parent', 'surviving input')
            record('cyclic parent request disconnects only the invalid client and leaves another app usable')
        result['passed'] = True
    except Exception as error:
        result.update(passed=False, error=str(error), traceback=traceback.format_exc())
        if session:
            try:
                with ControlClient(session['runtime']) as control:
                    result['failure_windows'] = control.state()['state']['windows']
            except Exception as snapshot_error:
                result['failure_snapshot_error'] = str(snapshot_error)
            if (run / 'client.json').exists():
                result['failure_client'] = json.loads((run / 'client.json').read_text())
    finally:
        if fixture and fixture.poll() is None:
            fixture.terminate(); fixture.wait(timeout=5)
        if process:
            if process.poll() is None:
                os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
            process.communicate(timeout=20)
        if session:
            result['cleanup'] = not Path(session['runtime']).exists() and all(not Path(f'/proc/{pid}').exists() for pid in
                [session['session_pid'], session['compositor_pid'], session['shell_pid'], session['demo_pid'],
                 *([fixture.pid] if fixture else [])])
            result['passed'] = result.get('passed', False) and result['cleanup']
        sources += sorted((ROOT / 'crates/luma-compositor/src').rglob('*.rs'))
        result['source_sha256'] = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sources}
        run.mkdir(parents=True, exist_ok=True)
        (run / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(run, flush=True)
    if not result.get('passed'):
        raise SystemExit(result.get('error', 'protocol validation or cleanup failed'))


if __name__ == '__main__':
    main()
