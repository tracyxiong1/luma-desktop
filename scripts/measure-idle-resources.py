#!/usr/bin/env python3
"""Measure idle redraw, CPU and PSS for the isolated software desktop."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import socket
import subprocess
import sys
import time
import traceback

from control_client import ControlClient
from releasectl import Releases
from validation import path_identity, wait

ROOT = Path(__file__).resolve().parents[1]
CLOCK_TICKS = os.sysconf('SC_CLK_TCK')
COMPONENTS = ('compositor', 'shell', 'demo', 'gtk', 'chromium', 'x11', 'xwayland')


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def process_stat(pid):
    try:
        fields = (Path('/proc') / str(pid) / 'stat').read_text().rsplit(') ', 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        return None
    return int(fields[19]), int(fields[11]) + int(fields[12])


def measure_tree(root, other_roots):
    pending = [root]
    processes = {}
    while pending:
        pid = pending.pop()
        if pid in processes or pid in other_roots:
            continue
        proc = Path('/proc') / str(pid)
        previous = process_stat(pid)
        if previous is None:
            continue
        pss = pss_anon = None
        try:
            for task in (proc / 'task').iterdir():
                try:
                    pending.extend(map(int, (task / 'children').read_text().split()))
                except (FileNotFoundError, ProcessLookupError):
                    continue
            reading = (proc / 'smaps_rollup').read_text().splitlines()
            pss = next(int(line.split()[1]) for line in reading if line.startswith('Pss:'))
            pss_anon = next((int(line.split()[1]) for line in reading if line.startswith('Pss_Anon:')), None)
        except (PermissionError, FileNotFoundError, ProcessLookupError):
            pass
        current = process_stat(pid)
        if current is not None and current[0] == previous[0]:
            processes[pid] = dict(start_ticks=current[0], cpu_ticks=current[1], pss_kib=pss, pss_anon_kib=pss_anon)
    return processes


def sample(control, roots):
    all_roots = set(roots.values())
    groups = {name: measure_tree(pid, all_roots - {pid}) for name, pid in roots.items()}
    assert all(roots[name] in group for name, group in groups.items()), 'A measured root disappeared'
    processes = [pid for group in groups.values() for pid in group]
    assert len(set(processes)) == len(processes), 'A process was counted twice'
    return dict(monotonic=time.monotonic(), rendered_frames=control.request('metrics')['rendered_frames'],
                components=groups)


def summarize(samples):
    before, after = samples[0], samples[-1]
    seconds = after['monotonic'] - before['monotonic']
    result = {}
    for name, original in before['components'].items():
        final = after['components'][name]

        def pss(processes):
            values = [entry['pss_kib'] for entry in processes.values()]
            return sum(values) if all(value is not None for value in values) else None

        cpu_ticks = sum(value['cpu_ticks'] - original[pid]['cpu_ticks'] for pid, value in final.items()
                        if pid in original and value['start_ticks'] == original[pid]['start_ticks'])
        same = ({pid: item['start_ticks'] for pid, item in original.items()}
                == {pid: item['start_ticks'] for pid, item in final.items()})
        cpu_percent = round(cpu_ticks / CLOCK_TICKS / seconds * 100, 3) if same else None
        result[name] = dict(pss_initial_kib=pss(original), pss_final_kib=pss(final),
                            stable_process_set=same, cpu_percent_of_one_core=cpu_percent)
    return dict(seconds=round(seconds, 3), idle_rendered_frames=after['rendered_frames'] - before['rendered_frames'],
                components=result)


def browser_dock_focus(stack, run, control, resources, chromium_executable=None):
    from playwright.sync_api import sync_playwright

    from browser_fixture import BrowserFixture
    from validation_remote import wait_for_frame_encoding

    browser = BrowserFixture(run, stack.enter_context(sync_playwright()),
                             chromium_executable=chromium_executable)
    stack.callback(browser.close)
    resources.update(display=browser.display_lease.number, pids=[child.pid for child in browser.children])
    resources['port'] = int((run / 'browser-profile/DevToolsActivePort').read_text().splitlines()[0])
    page = browser.page
    page.goto((run / 'remote-url').read_text().strip())
    connected = page.locator('body[data-state="connected"]')
    connected.wait_for()
    browser.focus()
    wait_for_frame_encoding(run / 'remote-exporter-1.log', 'hextile')
    canvas = page.locator('#desktop canvas').bounding_box()
    page.mouse.click(canvas['x'] + canvas['width'] * .38, canvas['y'] + canvas['height'] * .44)
    wait(lambda: any(w['active'] and w['role'] == 'application' for w in control.state()['state']['windows']),
         'application focus through the real browser')
    page.keyboard.press('Meta+F6')
    wait(lambda: control.state()['state']['dock_keyboard']['panel'] == 'dock', 'Dock focus through the real browser')
    original_lease = control.request('remote_input_status')['remote_input']['browser_lease']
    assert original_lease

    def settle(seconds):
        page.wait_for_timeout(seconds * 1000)
        current = control.request('remote_input_status')['remote_input']
        assert connected.count() == 1 and current['phase'] == 'active' and current['browser_lease'] == original_lease

    return settle, browser.browser.version


def port_closed(port):
    with socket.socket() as probe:
        return probe.connect_ex(('127.0.0.1', port)) != 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seconds', type=int, default=30)
    parser.add_argument('--interval', type=int, default=5)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--remote', action='store_true', help='measure with a real authenticated Chromium viewer connected')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.seconds < 10 or not 1 <= args.interval <= args.seconds:
        parser.error('Use a measurement of at least 10 seconds and an interval within that measurement')
    run = ROOT / '.local/verification' / f'idle-resources-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    sources = [Path(__file__), ROOT / 'scripts/run-session.py', ROOT / 'scripts/run-session.sh',
               ROOT / 'scripts/control_client.py', ROOT / 'scripts/validation.py', ROOT / 'shell/Shell.qml',
               *sorted((ROOT / 'crates/luma-compositor/src').rglob('*.rs'))]
    if args.remote:
        sources.extend([ROOT / 'scripts/browser_fixture.py', ROOT / 'scripts/validation_remote.py',
                        ROOT / 'scripts/remote_exporter.py', ROOT / 'dependencies/remote-exporter/source.json',
                        *sorted((ROOT / 'remote').glob('*.py')), *sorted((ROOT / 'remote').glob('*.js'))])
    hashes = {str(path.relative_to(ROOT)): digest(path) for path in sources}
    result = dict(scope='software-rendered single output, original Qt, GTK, Chromium and XWayland clients',
                  passed=False, connected_browser=args.remote, samples=[], source_sha256=hashes,
                  clock_ticks=CLOCK_TICKS, load_average_before=os.getloadavg())
    session = None
    process = None
    product, bundle = ROOT, None
    roots = {}
    browser_resources = {}
    references = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    reference_before = tuple(map(path_identity, references))
    try:
        launch = [str(ROOT/'scripts/run-session.sh'), '--profile', args.profile]
        chromium_executable = None
        if args.installed_bundle:
            store, bundle_name = args.installed_bundle
            releases = Releases(Path(store))
            product, bundle = releases.validate(bundle_name)
            proof = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
            result['installed_bundle'] = bundle
            if 'chromium' in bundle:
                chromium_executable = product/'.local/chromium/chrome'
            launch = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'),
                      '--store', str(releases.store), 'launch', '--bundle', bundle_name, '--']
        flags = ['--with-remote'] if args.remote else []
        process = subprocess.Popen([*launch, '--with-demo', '--with-gtk', '--with-chromium',
                                    '--with-x11', *flags, '--output-dir', str(run)], cwd=product,
                                   start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        manifest = run / 'session.json'
        wait(lambda: manifest.exists() or process.poll() is not None, 'isolated desktop starts', 40)
        if process.poll() is not None:
            raise RuntimeError('Isolated desktop exited before measurement')
        session = json.loads(manifest.read_text())
        roots = {name: session[f'{name}_pid'] for name in COMPONENTS}
        roots['xvfb'] = json.loads((run/'backend-display.json').read_text())['server_pid']
        result.update(compositor_build=session['compositor_build'], qt_build=session['qt_build'], roots=roots)
        if bundle:
            proof['verify_compositor'](session, product, bundle)
        else:
            assert session['compositor_build']['profile'] == args.profile
            assert digest(f'/proc/{roots["compositor"]}/exe') == session['compositor_build']['sha256']
        if args.remote:
            exporter = session['remote_exporter']
            gateway, = set(session['remote_pids']) - {exporter['pid']}
            roots.update(exporter=exporter['pid'], gateway=gateway)
            result['remote_exporter'] = {'sha256': exporter['binary_sha256'], 'xdamage': '-xdamage' in exporter['argv']}
        with ControlClient(session['runtime']) as control, ExitStack() as stack:
            def ready():
                state = control.state()['state']
                windows = {w['pid'] for w in state['windows'] if w['mapped'] and w['visible'] and w['buffer']}
                report = json.loads(manifest.read_text())
                return (report.get('shell_ready_ns') and report['shell_pid'] == roots['shell']
                        and {roots[name] for name in ('shell', 'demo', 'gtk', 'chromium', 'x11')} <= windows)

            wait(ready, 'four clients and original Shell present actual buffers')
            if bundle:
                proof['verify_qt'](roots['shell'], product, 'shell/main.py')
                proof['verify_qt'](roots['demo'], product, 'shell/main.py')
                if chromium_executable is not None:
                    assert Path(f'/proc/{roots["chromium"]}/exe').resolve() == chromium_executable
            if args.remote:
                settle, result['browser_version'] = browser_dock_focus(
                    stack, run, control, browser_resources, chromium_executable)
            else:
                settle = time.sleep
                env = dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority'])

                def send(*keys):
                    subprocess.run(['xdotool', *map(str, keys)], check=True, timeout=5, env=env)

                send('windowfocus', '--sync', session['host_window'])
                wait(lambda: control.request('metrics')['native_host_keys']['focused'], 'private native input focus')
                send('mousemove', 460, 350, 'click', 1)
                wait(lambda: any(w['active'] and w['role'] == 'application' for w in control.state()['state']['windows']),
                     'original application is active before Dock entry')
                send('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L')
                wait(lambda: control.state()['state']['dock_keyboard']['panel'] == 'dock', 'idle Dock keyboard focus')
            # Wait for the focus and any initial caret or menu animation to settle.
            settle(5)
            start = time.monotonic()
            for offset in [*range(0, args.seconds, args.interval), args.seconds]:
                settle(max(0, start + offset - time.monotonic()))
                reading = sample(control, roots)
                if result['samples']:
                    assert all(reading['components'][name][pid]['start_ticks']
                               == result['samples'][0]['components'][name][pid]['start_ticks']
                               for name, pid in roots.items()), 'A measured root was replaced'
                result['samples'].append(reading)
            result['measurement'] = summarize(result['samples'])
            print(json.dumps(result['measurement'], ensure_ascii=False), flush=True)
            # The visible clock can change during the sample. An idle output
            # should still average fewer than one submitted frame per second.
            assert result['measurement']['idle_rendered_frames'] < args.seconds, 'Idle output redraws continuously'
        result['passed'] = True
    except BaseException as error:
        result.update(error=str(error), traceback=traceback.format_exc())
    finally:
        if process and process.poll() is None:
            if session:
                os.kill(session['session_pid'], signal.SIGTERM)
            else:
                os.killpg(process.pid, signal.SIGTERM)
        run.mkdir(parents=True, exist_ok=True)
        if process:
            try:
                out, err = process.communicate(timeout=20)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                out, err = process.communicate(timeout=5)
            (run / 'launcher.log').write_bytes(out + err)
        cleanup = False
        if session:
            displays = [session[key].lstrip(':') for key in ('display', 'xwayland_display')]
            ports = [session['remote']['port']] if args.remote and session['remote'] else []
            owned = list(roots.values())
            if 'display' in browser_resources:
                displays.append(str(browser_resources['display']))
                owned.extend(browser_resources['pids'])
            if 'port' in browser_resources:
                ports.append(browser_resources['port'])
            cleanup = (process.returncode == 0 and not Path(session['runtime']).exists()
                       and all(not Path(f'/tmp/.X11-unix/X{display}').exists() for display in displays)
                       and all(not Path(f'/tmp/.X{display}-lock').exists() for display in displays)
                       and all(process_stat(pid) is None for pid in owned) and all(port_closed(port) for port in ports))
        unchanged = all(digest(ROOT / path) == value for path, value in hashes.items())
        reference_unchanged = tuple(map(path_identity, references)) == reference_before
        result.update(cleanup=cleanup, sources_unchanged=unchanged, reference_display_unchanged=reference_unchanged,
                      passed=result['passed'] and cleanup and unchanged and reference_unchanged)
        if bundle:
            try:
                result['sealed_after_run'] = releases.validate(bundle_name) == (product, bundle)
            except (OSError, ValueError) as error:
                result.update(sealed_after_run=False, seal_error=str(error))
            result['passed'] &= result['sealed_after_run']
        (run / 'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False) + '\n')
        print(run, flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
