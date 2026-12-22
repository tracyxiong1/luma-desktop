#!/usr/bin/env python3
"""Real Latin key events -> Fcitx -> native preedit, candidates and CJK commit."""
import argparse
import json
import os
import re
from pathlib import Path
import signal
import subprocess
import time

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_dock import activate_window

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--google-chrome', action='store_true', help='use the installed Google Chrome binary')
args = parser.parse_args()
browser = Path('/opt/google/chrome/chrome') if args.google_chrome else None
browser_args = ['--chromium-executable', str(browser)] if browser else []
registry_probe = ROOT / '.local/registry-probe'
subprocess.run(['cc', '-Wall', '-Wextra', '-Werror', '-I' + str(ROOT / '.local/sysroot/usr/include'),
                str(ROOT / 'tests/clients/registry_probe.c'), '-l:libwayland-client.so.0',
                '-o', str(registry_probe)], check=True)
run = ROOT / '.local/verification' / f"ime-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
process = subprocess.Popen([str(ROOT / 'scripts/run-session.sh'), '--with-demo', '--with-gtk',
                            '--with-chromium', *browser_args, '--with-ime', '--output-dir', str(run)], cwd=ROOT,
                           env=dict(os.environ, LUMA_IME_WAYLAND_DEBUG='1'),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
browser_name = 'Google Chrome' if browser else 'Chromium'
result = {'scope': f'Native Qt Quick / GTK 3 / sandboxed {browser_name}, Fcitx Pinyin, one software output',
          'gpu_validation': False, 'checks': []}
session = None


def record(name, **details):
    result['checks'].append(dict(name=name, passed=True, **details))
    print(name, flush=True)


try:
    wait(lambda: (run / 'session.json').exists(), 'session startup', 40)
    session = json.loads((run / 'session.json').read_text())
    if browser:
        executable = Path(f"/proc/{session['chromium_pid']}/exe").resolve(strict=True)
        assert executable.samefile(browser)
        result['browser'] = dict(executable=str(executable), version=subprocess.check_output(
            [str(browser), '--version'], text=True).strip())
    env = dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])

    def ev(*values):
        subprocess.run(['xdotool', *map(str, values)], env=env, check=True, capture_output=True)

    def client_state(kind):
        path = run / ('qt-ime.json' if kind == 'qt' else 'gtk-state.json')
        return json.loads(path.read_text()) if path.exists() else {}

    with ControlClient(session['runtime']) as control:
        def windows():
            return control.state()['state']['windows']

        def window(kind):
            pid = session[{'qt': 'demo_pid', 'gtk': 'gtk_pid', 'chrome': 'chromium_pid'}[kind]]
            return next((w for w in windows() if w['pid'] == pid and w['buffer'] and w['width'] > 0), None)

        def activate(kind):
            w = wait(lambda: window(kind), kind + ' window')
            result.setdefault('dock_input', []).append(activate_window(control, run, w['id'], ev, settle=True))
            if kind == 'gtk':
                rect = json.loads((run / 'gtk-geometry.json').read_text())['entry']
                x = w['x'] - w['geometry_offset']['x'] + rect[0] + rect[2] // 2
                y = w['y'] - w['geometry_offset']['y'] + rect[1] + rect[3] // 2
            else:
                x, y = w['x'] + 100, w['y'] + (180 if kind == 'qt' else 150)
            scale = control.state()['state']['outputs'][0]['scale']
            ev('mousemove', round(x * scale), round(y * scale), 'click', 1)

        def preedit(kind):
            if kind == 'chrome':
                title = window(kind)['title']
                return title.split(' | ', 1)[1] if title.startswith('Luma Chromium composing | ') else ''
            return client_state(kind).get('preedit', '')

        def committed(kind):
            if kind == 'chrome':
                title = window(kind)['title']
                return title.split(' | ', 1)[1] if title.startswith('Luma Chromium | ') else ''
            return client_state(kind).get('text', '')

        def popup(kind):
            candidates = window(kind)['input_popups']
            return candidates[0] if candidates else None

        def check_popup(kind, label=None):
            # Preedit and candidate buffer commits arrive separately. Let the
            # final candidate frame catch up before capturing the software output.
            time.sleep(.3)
            p = wait(lambda: popup(kind), kind + ' candidate buffer')
            cursor = p['cursor']
            assert p['y'] >= cursor['y'] + cursor['height'] or p['y'] + p['height'] <= cursor['y'], p
            output = control.state()['state']['outputs'][0]
            assert 0 <= p['x'] <= output['width'] - p['width'], p
            assert 0 <= p['y'] <= output['height'] - p['height'], p
            capture(session['display'], session['xauthority'], run / ((label or kind + '-preedit') + '.png'))
            return p

        for kind in ('qt', 'gtk', 'chrome'):
            wait(lambda: window(kind), kind + ' startup')
        ev('search', '--name', '^Luma Desktop$', 'windowfocus', '--sync')
        # Cold-start Qt is intentionally first: do not pre-warm Pinyin or inject CJK text.
        for kind in ('qt', 'gtk', 'chrome'):
            activate(kind)
            wait(lambda: control.state()['state']['input_method_keyboard_grabbed'], kind + ' Fcitx keyboard grab')
            ev('key', 'ctrl+a', 'BackSpace', 'ctrl+space')
            ev('type', '--clearmodifiers', '--delay', 100, 'nihao')
            wait(lambda: preedit(kind).replace(' ', '') == 'nihao', kind + ' Pinyin preedit')
            candidate = check_popup(kind)
            observed = preedit(kind)
            ev('key', 'space')
            wait(lambda: committed(kind) == '你好' and not preedit(kind), kind + ' Chinese commit')
            wait(lambda: not popup(kind), kind + ' candidates hidden')
            capture(session['display'], session['xauthority'], run / (kind + '-commit.png'))
            record(kind + ' preedit, candidate placement and Chinese commit', preedit=observed, text=committed(kind), popup=candidate)
            ev('type', '--clearmodifiers', '--delay', 100, 'ceshi')
            wait(lambda: bool(preedit(kind)), kind + ' second composition')
            ev('key', 'Escape')
            wait(lambda: not preedit(kind) and committed(kind) == '你好', kind + ' cancel without commit')
            ev('key', 'BackSpace')
            wait(lambda: committed(kind) == '你', kind + ' delete committed CJK character')
            ev('key', 'ctrl+space')
            ev('type', '--clearmodifiers', '--delay', 50, '--', '-ascii')
            wait(lambda: committed(kind) == '你-ascii', kind + ' return to Latin input')
            record(kind + ' cancellation, Unicode deletion and Latin input', text=committed(kind))

        probe_env = dict(env, WAYLAND_DISPLAY=session['wayland_display'], XDG_RUNTIME_DIR=session['runtime'])
        visible = subprocess.run([str(registry_probe)], env=probe_env, capture_output=True, text=True, check=True, timeout=5)
        assert 'zwp_text_input_manager_v3' in visible.stdout
        privileged = ('zwp_input_method_manager_v2', 'zwp_virtual_keyboard_manager_v1')
        protocol_log = (run / 'ime.log').read_text()
        for interface in privileged:
            assert interface not in visible.stdout
            match = re.search(r'global\((\d+), "' + interface + r'", 1\)', protocol_log)
            assert match, interface + ' was not advertised to authenticated Fcitx'
            attempt = subprocess.run([str(registry_probe), match[1], interface], env=probe_env,
                                     capture_output=True, text=True, timeout=5)
            assert attempt.returncode == 4 and ('Invalid binding of ' + interface) in attempt.stderr, attempt
        record('ordinary clients cannot enumerate or directly bind IME and virtual keyboard globals')

        activate('qt')
        stable_text = committed('qt')
        stable_windows = {w['id']: w['pid'] for w in windows()}
        ev('key', 'ctrl+space')
        ev('type', '--clearmodifiers', '--delay', 100, 'nihao')
        wait(lambda: preedit('qt').replace(' ', '') == 'nihao', 'composition before IME crash')
        crashed_pid = session['ime_pid']
        os.kill(crashed_pid, signal.SIGKILL)
        def restarted():
            new = json.loads((run / 'session.json').read_text())
            state = control.state()['state']
            return new if new['ime_pid'] != crashed_pid and state['input_method_pid'] == new['ime_pid'] and state['input_method_keyboard_grabbed'] else None
        session = wait(restarted, 'input method restart', 15)
        wait(lambda: not preedit('qt') and not popup('qt'), 'stale composition cleared after IME crash')
        assert committed('qt') == stable_text, client_state('qt')
        assert {w['id']: w['pid'] for w in windows()} == stable_windows
        ev('key', 'ctrl+space')
        ev('type', '--clearmodifiers', '--delay', 100, 'nihao')
        wait(lambda: preedit('qt').replace(' ', '') == 'nihao', 'composition after IME restart')
        ev('key', 'space')
        wait(lambda: committed('qt') == stable_text + '你好', 'commit after IME restart')
        record('IME crash during composition recovers without replacing apps or committed text',
               old_pid=crashed_pid, new_pid=session['ime_pid'], text=committed('qt'))

        # Keep composition active while moving the parent to the lower right.
        ev('key', 'ctrl+a', 'BackSpace')
        ev('type', '--clearmodifiers', '--delay', 100, 'nihao')
        wait(lambda: preedit('qt').replace(' ', '') == 'nihao', 'composition before move')
        initial = wait(lambda: popup('qt'), 'candidate before moving Notes')
        before = window('qt')
        # Place the caret inside the output with less than one candidate
        # row below it, independent of the current Notes toolbar height.
        output = control.state()['state']['outputs'][0]
        cursor = initial['cursor']
        target_y = output['height'] - (cursor['y'] - before['y']) - cursor['height'] - 8
        sx, sy = before['x'] + 150, before['y'] + 24
        ev('mousemove', sx, sy, 'mousedown', 1)
        try:
            for step in range(1, 5):
                ev('sleep', .06, 'mousemove', sx + round((1150 - sx) * step / 4),
                   sy + round((target_y + 24 - sy) * step / 4))
        finally:
            ev('mouseup', 1)
        wait(lambda: (window('qt')['x'], window('qt')['y']) == (1000, target_y), 'move parent near output edge')
        edge = check_popup('qt', 'qt-edge-preedit')
        bottom = edge['cursor']['y'] + edge['cursor']['height']
        assert 0 <= output['height'] - bottom < edge['height'], edge
        assert edge['y'] + edge['height'] <= edge['cursor']['y'], edge
        ev('mousemove', edge['x'] + 18, edge['y'] + 15, 'click', 1)
        wait(lambda: committed('qt') == '你好', 'commit with candidate near output edge')
        record('candidate follows moving parent, flips above caret, stays within output and accepts pointer selection', popup=edge)
        assert control.request('set_scale', scale=1.5)['status'] == 'accepted'
        wait(lambda: window('qt')['buffer']['width'] == 900, 'Qt fractional native buffer')
        activate('qt')
        ev('key', 'ctrl+a', 'BackSpace')
        ev('type', '--clearmodifiers', '--delay', 100, 'nihao')
        wait(lambda: preedit('qt').replace(' ', '') == 'nihao', 'Qt preedit at 1.5x')
        scaled_popup = check_popup('qt', 'qt-1.5x-preedit')
        ev('key', 'space')
        wait(lambda: committed('qt') == '你好', 'Qt commit at 1.5x')
        record('Qt Chinese composition and candidate placement at 1.5x', popup=scaled_popup, buffer=window('qt')['buffer'])
        assert control.request('set_scale', scale=1.0)['status'] == 'accepted'
        wait(lambda: window('qt')['buffer']['width'] == 600, 'return to 1x')
        # Do this last: Pinyin learns the selected emoji and promotes it above
        # the phrase for subsequent nihao input. It must not alter earlier checks.
        for index, kind in enumerate(('qt', 'gtk', 'chrome')):
            activate(kind)
            ev('key', 'ctrl+End')
            previous = committed(kind)
            if index:
                ev('key', 'ctrl+space')
            ev('type', '--clearmodifiers', '--delay', 100, 'nihao')
            wait(lambda: preedit(kind).replace(' ', '') == 'nihao', kind + ' emoji candidate preedit')
            ev('key', '6' if index == 0 else '1')
            wait(lambda: committed(kind) == previous + '👋', kind + ' emoji candidate commit')
            ev('key', 'ctrl+space', 'shift+Left', 'BackSpace')
            wait(lambda: committed(kind) == previous, kind + ' delete selected non-BMP character')
            record(kind + ' emoji candidate and selected Unicode character deletion', emoji='👋', text=committed(kind))
        result['versions'] = session['ime_versions']
        result['passed'] = True
except Exception as error:
    result.update(passed=False, error=str(error))
    if session:
        capture(session['display'], session['xauthority'], run / 'failure.png')
    raise
finally:
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGTERM)
    try:
        stdout, stderr = process.communicate(timeout=12)
    except subprocess.TimeoutExpired:
        process.kill()
        stdout, stderr = process.communicate()
    if run.exists():
        (run / 'launcher.log').write_bytes(stdout + stderr)
    try:
        if session:
            assert not Path(session['runtime']).exists(), 'private runtime was not cleaned'
            assert not Path(f"/proc/{session['ime_pid']}").exists(), 'session input method survived shutdown'
            record('input method process and private runtime cleanup')
    except Exception as error:
        result.update(passed=False, cleanup_error=str(error))
        raise
    finally:
        if run.exists():
            (run / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
        print(run, flush=True)
