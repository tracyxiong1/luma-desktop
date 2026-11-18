#!/usr/bin/env python3
"""Delay real client configure commits across resize release and a new move."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
import traceback

from capture import capture
from control_client import ControlClient
from validation import wait

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--session', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--tile-buffer', action='store_true', help='ack a tile with an old-sized buffer first')
    args = parser.parse_args()
    run = args.output.resolve()
    run.mkdir(parents=True, exist_ok=False)
    session = json.loads(args.session.read_text())
    result = {'scope': 'actual native shm client, actual seat press serials and received configure ACKs',
              'compositor_build': session['compositor_build'], 'checks': [], 'events': []}
    fixture = None
    button_down = False
    try:
        stat = Path(f"/proc/{session['session_pid']}/stat").read_text().rsplit(')', 1)[1].split()
        if stat[19] != session['session_start_ticks'] or session['remote'] is not None:
            raise ValueError('Requires a live, isolated native --with-demo session')
        with Path(f"/proc/{session['compositor_pid']}/exe").open('rb') as core:
            result['running_core_sha256'] = hashlib.file_digest(core, 'sha256').hexdigest()
        assert result['running_core_sha256'] == session['compositor_build']['sha256']

        scanner = ROOT / '.local/sysroot/usr/bin/wayland-scanner'
        protocol = ROOT / '.local/qt-sdk/share/qt6/wayland/protocols/xdg-shell/xdg-shell.xml'
        for mode, output in [('client-header', 'xdg-shell-client.h'), ('private-code', 'xdg-shell.c')]:
            subprocess.run([str(scanner), mode, str(protocol), str(run / output)], check=True)
        binary = run / 'resize-protocol'
        source = ROOT / 'tests/clients/resize_protocol.c'
        subprocess.run(['cc', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
                        '-I' + str(ROOT / '.local/sysroot/usr/include'), '-I' + str(run),
                        str(source), str(run / 'xdg-shell.c'), '-l:libwayland-client.so.0', '-o', str(binary)], check=True)
        inputs = [source, Path(__file__).resolve(), protocol, scanner,
                  ROOT / 'scripts/capture.py', ROOT / 'scripts/control_client.py', ROOT / 'scripts/validation.py']
        result['inputs'] = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in inputs}
        result['client_sha256'] = hashlib.sha256(binary.read_bytes()).hexdigest()

        def ev(*arguments):
            nonlocal button_down
            result['events'].append(list(arguments))
            if arguments == ('mousedown', 1):
                button_down = True
            subprocess.run(['xdotool', *map(str, arguments)], check=True, capture_output=True,
                           env=dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority']))
            if arguments == ('mouseup', 1):
                button_down = False

        def record(name, passed, **details):
            result['checks'].append(dict(name=name, passed=bool(passed), **details))
            print(name, bool(passed), flush=True)

        with ControlClient(session['runtime']) as control:
            def window(pid):
                return next((w for w in control.state()['state']['windows']
                             if w['pid'] == pid and w['buffer'] and w['buffer']['width']), None)

            ev('windowfocus', '--sync', session['host_window'])
            wait(lambda: window(session['demo_pid']), 'Notes peer mapped')
            scenarios = ['late-tile-buffer', 'tile-buffer-timeout'] if args.tile_buffer else ['delayed-final', 'new-move']
            for scenario in scenarios:
                client_log = run / (scenario + '-client.json')
                with (run / (scenario + '.log')).open('wb') as log:
                    fixture = subprocess.Popen([str(binary)], stdin=subprocess.PIPE, stdout=log, stderr=log,
                        env=dict(os.environ, XDG_RUNTIME_DIR=session['runtime'], WAYLAND_DISPLAY=session['wayland_display'],
                                 LUMA_RESIZE_PROTOCOL_LOG=str(client_log)), start_new_session=True)
                sequence = 0

                def state():
                    return json.loads(client_log.read_text())

                def command(line):
                    nonlocal sequence
                    sequence += 1
                    fixture.stdin.write((line + '\n').encode()); fixture.stdin.flush()
                    wait(lambda: state()['sequence'] == sequence, 'client command ' + line)

                before = wait(lambda: w if (w := window(fixture.pid)) and w['visible'] else None,
                              'visible raw resize client')
                result[scenario + '_initial_window'] = before
                wait(lambda: client_log.exists(), 'client log')
                if args.tile_buffer:
                    def geometry(w):
                        return [w[key] for key in ('x', 'y', 'width', 'height')]

                    work = control.state()['state']['outputs'][0]['work_area']
                    g = [work['x'], work['y'], work['width'] // 2, work['height']]
                    command('hold')
                    command('move')
                    # The Notes peer can overlap the new test window's left
                    # half. Use the right edge exposed in this fixture.
                    ev('mousemove', before['x'] + before['width'] - 25, before['y'] + 24)
                    wait(lambda: state()['pointer'], 'raw client pointer enters original window')
                    ev('mousedown', 1)
                    wait(lambda: state()['press_serial'] > 0, 'native press serial in raw Wayland client')
                    ev('mousemove', work['x'] + 3, work['y'] + 180)
                    wait(lambda: (p := control.state()['state']['tile_preview']) and p['tile'] == 'left'
                         and p['window'] == before['id'], 'actual native pointer selects left preview')
                    ev('mouseup', 1)

                    def received(size):
                        return next(((i, c) for i, c in enumerate(state()['configures'])
                                     if [c['width'], c['height']] == size), None)

                    index, tile_config = wait(lambda: received(g[2:]), 'actual tile configure from compositor')
                    acknowledged_at = time.monotonic()
                    command(f'ack-old {index}')
                    acked = window(fixture.pid)
                    assert state()['last_commit'] == tile_config['serial']
                    assert acked['layout_pending'] and acked['tile'] is None
                    assert acked['buffer']['width'] == before['buffer']['width']
                    assert received(geometry(before)[2:]) is None, 'old-sized buffer must not immediately undo the tile'
                    record(scenario + ': original-size buffer leaves acknowledged tile pending', True,
                           configure=tile_config, buffer=acked['buffer'], geometry=geometry(acked))

                    def applied(tile, expected):
                        w = window(fixture.pid)
                        return w and not w['layout_pending'] and w['tile'] == tile and geometry(w) == expected and w

                    if scenario == 'late-tile-buffer':
                        command(f'attach-acked {index}')
                        placed = wait(lambda: applied('left', g), 'matching buffer applies original acknowledged tile')
                        until = time.monotonic() + 1.1
                        wait(lambda: time.monotonic() >= until, 'the earlier grace period has expired')
                        assert applied('left', g)
                        assert received(geometry(before)[2:]) is None
                        record('matching raw buffer applies the already-acknowledged tile and stays after the timer', True,
                               tile=g, buffer=placed['buffer'])
                    else:
                        original = geometry(before)
                        fallback, config = wait(lambda: received(original[2:]), 'one restore configure after grace period')
                        waited = time.monotonic() - acknowledged_at
                        assert waited >= 0.9, waited
                        command(f'commit {fallback}')
                        wait(lambda: applied(None, original), 'original floating rectangle restored after no matching buffer')
                        assert sum([c['width'], c['height']] == original[2:] for c in state()['configures']) == 1
                        record('no matching buffer restores the original floating window after one fallback configure', True,
                               geometry=original, restore=config, waited_s=waited)
                    fixture.stdin.write(b'quit\n'); fixture.stdin.flush()
                    fixture.wait(timeout=5)
                    assert fixture.returncode == 0
                    fixture = None
                    continue
                command('arm 1')
                x, y = before['x'] + before['width'] - 25, before['y'] + 25
                ev('mousemove', x, y)
                wait(lambda: state()['pointer'], 'raw client pointer entered before press')
                ev('mousedown', 1)
                wait(lambda: state()['press_serial'] > 0, 'actual native press')
                for delta in [15, 30, 45]:
                    ev('mousemove', x, y + delta)
                    wait(lambda: any(c['resizing'] and c['height'] == before['height'] - delta
                                     for c in state()['configures']), 'actual resize configure')
                ev('mouseup', 1)
                wait(lambda: state()['final_index'] >= 0, 'actual final configure')
                received = state()
                final = received['final_index']
                assert received['configures'][final]['height'] == before['height'] - 45
                assert not received['configures'][final]['resizing']
                older = next(i for i, c in enumerate(received['configures'])
                             if c['resizing'] and c['height'] == before['height'] - 15)
                # Focus another real toplevel using an exposed pixel, with the final
                # resize configure still uncommitted. No control mutation substitutes input.
                peer = window(session['demo_pid'])
                candidates = [(peer['x'] + 20, peer['y'] + 80),
                              (peer['x'] + peer['width'] - 20, peer['y'] + 80)]
                px, py = next((px, py) for px, py in candidates
                              if not (before['x'] <= px < before['x'] + before['width']
                                      and before['y'] <= py < before['y'] + before['height']))
                ev('mousemove', px, py, 'click', 1)
                wait(lambda: window(session['demo_pid'])['active'], 'independent peer focused')
                command('commit ' + str(older))
                assert state()['last_commit'] == received['configures'][older]['serial']
                middle = wait(lambda: window(fixture.pid) if window(fixture.pid)['height'] == received['configures'][older]['height'] else None,
                              'older real buffer committed')
                stack = [w['pid'] for w in control.state()['state']['windows'] if w['visible']]
                record(scenario + ': older commit preserves opposite edge',
                       middle['y'] + middle['height'] == before['y'] + before['height'], before=before, after=middle)
                record(scenario + ': background geometry commit preserves stacking',
                       stack.index(fixture.pid) < stack.index(session['demo_pid']), stack=stack)
                capture(session['display'], session['xauthority'], run / (scenario + '-older.png'), session['host_window'])

                moved = None
                if scenario == 'new-move':
                    command('move')
                    # The peer overlaps part of the client; use its exposed right side.
                    x, y = middle['x'] + middle['width'] - 25, middle['y'] + 80
                    ev('mousemove', x, y)
                    wait(lambda: state()['pointer'], 'raw client pointer entered before move')
                    press_serial = state()['press_serial']
                    ev('mousedown', 1)
                    wait(lambda: state()['press_serial'] != press_serial, 'actual new move press')
                    wait(lambda: control.request('metrics')['pointer_grabbed'], 'move grab installed')
                    for dx, dy in [(20, -10), (40, -20), (60, -30)]:
                        ev('mousemove', x + dx, y + dy)
                    ev('mouseup', 1)
                    moved = wait(lambda: window(fixture.pid) if window(fixture.pid)['x'] == middle['x'] + 60
                                 and window(fixture.pid)['y'] == middle['y'] - 30 else None, 'new real pointer move')
                command('commit ' + str(final))
                assert state()['last_commit'] == received['configures'][final]['serial']
                after = wait(lambda: window(fixture.pid) if window(fixture.pid)['height'] == received['configures'][final]['height'] else None,
                             'final real buffer committed')
                record(scenario + ': final commit preserves ' + ('new move' if moved else 'opposite edge'),
                       (after['x'], after['y']) == (moved['x'], moved['y']) if moved
                       else after['y'] + after['height'] == before['y'] + before['height'],
                       before=before, middle=middle, moved=moved, after=after, received=received)
                capture(session['display'], session['xauthority'], run / (scenario + '-final.png'), session['host_window'])
                fixture.stdin.write(b'quit\n'); fixture.stdin.flush()
                fixture.wait(timeout=5)
                assert fixture.returncode == 0
                fixture = None
        result['passed'] = all(c['passed'] for c in result['checks'])
    except BaseException:
        result['passed'] = False
        result['error'] = traceback.format_exc()
        raise
    finally:
        if fixture is not None and fixture.poll() is None:
            fixture.terminate(); fixture.wait(timeout=5)
        if button_down:
            try:
                ev('mouseup', 1)
            except (OSError, subprocess.CalledProcessError) as error:
                result['pointer_cleanup_error'] = str(error)
        (run / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
