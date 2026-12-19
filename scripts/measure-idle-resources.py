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
        fields = (Path('/proc') / str(pid) / 'stat').read_bytes().rsplit(b') ', 1)[1].split()
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None
    return dict(parent_pid=int(fields[1]), start_ticks=int(fields[19]),
                cpu_ticks=int(fields[11]) + int(fields[12]),
                waited_child_ticks=int(fields[13]) + int(fields[14]))


def process_groups(roots):
    table = {}
    children = {}
    # Reading a live task's children file can omit surviving siblings when
    # another child exits. Use each process's own parent PID instead.
    with os.scandir('/proc') as entries:
        for entry in entries:
            if entry.name.isascii() and entry.name.isdecimal():
                pid = int(entry.name)
                stat = process_stat(pid)
                if stat is not None:
                    table[pid] = stat
                    children.setdefault(stat['parent_pid'], []).append(pid)

    groups = {}
    seen = set(roots.values())
    for name, root in roots.items():
        group = groups[name] = {}
        if root not in table:
            continue
        pending = [root]
        while pending:
            pid = pending.pop()
            group[pid] = table[pid]
            for child in children.get(pid, ()):
                if child not in seen:
                    pending.append(child)
                    seen.add(child)
    return groups


def process_memory(pid):
    try:
        values = (Path('/proc') / str(pid) / 'smaps_rollup').read_text().splitlines()
        return {fields[0]: int(fields[1]) for line in values
                if (fields := line.split()) and fields[0] in ('Pss:', 'Pss_Anon:')}
    except (PermissionError, FileNotFoundError, ProcessLookupError):
        return {}


def accounting_identity(group):
    return {pid: (stat['start_ticks'], stat['parent_pid'], stat['waited_child_ticks'])
            for pid, stat in group.items()}


def snapshot_process_groups(roots):
    # Bound both sides of the slower PSS reads. A reap between process reads
    # could otherwise count the same CPU time in both the child and parent.
    for _ in range(3):
        before = process_groups(roots)
        memory = {pid: process_memory(pid) for group in before.values() for pid in group}
        groups = process_groups(roots)
        coherent = {name: accounting_identity(group) == accounting_identity(before[name])
                    for name, group in groups.items()}
        if all(coherent.values()):
            break
    for name, group in groups.items():
        for pid, stat in group.items():
            values = memory[pid] if coherent[name] else {}
            stat.update(pss_kib=values.get('Pss:'), pss_anon_kib=values.get('Pss_Anon:'))
    return groups, coherent


def sample(control, roots):
    groups, coherent = snapshot_process_groups(roots)
    assert all(pid in groups[name] for name, pid in roots.items()), 'A measured root disappeared'
    return dict(monotonic=time.monotonic(), rendered_frames=control.request('metrics')['rendered_frames'],
                components=groups, coherent=coherent)


def cpu_accounting(groups):
    # Child ticks move from a live process to its parent's waited counters.
    # Subtract whole-tree totals to count that transfer once, including
    # short-lived children spawned and waited for between snapshots.
    def total(group):
        return sum(proc['cpu_ticks'] + proc['waited_child_ticks'] for proc in group.values())

    def identities(group):
        return {(pid, proc['start_ticks']): proc for pid, proc in group.items()}

    retired = 0
    for before, after in zip(groups, groups[1:]):
        original, final = identities(before), identities(after)
        gone = original.keys() - final.keys()
        retired += len(gone)
        retained = original.keys() & final.keys()
        waited = sum(final[key]['waited_child_ticks'] - original[key]['waited_child_ticks']
                     for key in retained)
        if waited < sum(original[key]['cpu_ticks'] + original[key]['waited_child_ticks'] for key in gone):
            return None, retired, 'unaccounted_child_exit'
        if total(after) < total(before):
            return None, retired, 'counter_decreased'
    return total(groups[-1]) - total(groups[0]), retired, 'observed_with_waited_children'


def summarize(samples):
    before, after = samples[0], samples[-1]
    seconds = after['monotonic'] - before['monotonic']
    result = {}
    for name, original in before['components'].items():
        final = after['components'][name]
        groups = [reading['components'][name] for reading in samples]

        def pss(processes):
            values = [entry['pss_kib'] for entry in processes.values()]
            return sum(values) if all(value is not None for value in values) else None

        original_identities = {(pid, entry['start_ticks']) for pid, entry in original.items()}
        same = all({(pid, entry['start_ticks']) for pid, entry in group.items()} == original_identities
                   for group in groups[1:])
        if all(reading['coherent'][name] for reading in samples):
            cpu_ticks, retired, accounting = cpu_accounting(groups)
        else:
            cpu_ticks, retired, accounting = None, None, 'inconsistent_snapshot'
        cpu_percent = round(cpu_ticks / CLOCK_TICKS / seconds * 100, 3) if cpu_ticks is not None else None
        result[name] = dict(pss_initial_kib=pss(original), pss_final_kib=pss(final),
                            stable_process_set=same, retired_processes=retired,
                            cpu_accounting=accounting, cpu_ticks=cpu_ticks, cpu_percent_of_one_core=cpu_percent)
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


def measured_sources(workspace, product, remote):
    """Hash the running desktop's sources, and the tools driving the measurement."""
    scripts = ['measure-idle-resources.py', 'control_client.py', 'validation.py']
    if product != workspace:
        scripts.extend(['releasectl.py', 'verify-release-bundle.py'])
    runtime = [product/'scripts/run-session.py', product/'scripts/run-session.sh', product/'shell/Shell.qml',
               *sorted((product/'crates/luma-compositor/src').rglob('*.rs'))]
    if remote:
        scripts.extend(['browser_fixture.py', 'validation_remote.py', 'verify-remote-input-integration.py'])
        runtime.extend([product/'scripts/remote_exporter.py', product/'dependencies/remote-exporter/source.json',
                        *sorted((product/'remote').glob('*.py')), *sorted((product/'remote').glob('*.js')),
                        *sorted((product/'remote').glob('*.c'))])
    sources = {str(path.relative_to(product)): path for path in runtime}
    sources.update({f'scripts/{name}': workspace/'scripts'/name for name in scripts})
    return sources


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seconds', type=int, default=30)
    parser.add_argument('--interval', type=int, default=5)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--remote', action='store_true', help='measure with a real authenticated Chromium viewer connected')
    parser.add_argument('--headless', action='store_true',
                        help='measure the remote desktop with direct headless capture')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.headless and not args.remote:
        parser.error('--headless requires --remote for browser input')
    if args.seconds < 10 or not 1 <= args.interval <= args.seconds:
        parser.error('Use a measurement of at least 10 seconds and an interval within that measurement')
    run = ROOT / '.local/verification' / f'idle-resources-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    sources, hashes = {}, {}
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
        sources = measured_sources(ROOT, product, args.remote)
        hashes.update({name: digest(path) for name, path in sources.items()})
        flags = ['--with-remote'] if args.remote else []
        if args.headless:
            flags.append('--headless')
        process = subprocess.Popen([*launch, '--with-demo', '--with-gtk', '--with-chromium',
                                    '--with-x11', *flags, '--output-dir', str(run)], cwd=product,
                                   start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        manifest = run / 'session.json'
        wait(lambda: manifest.exists() or process.poll() is not None, 'isolated desktop starts', 40)
        if process.poll() is not None:
            raise RuntimeError('Isolated desktop exited before measurement')
        session = json.loads(manifest.read_text())
        roots = {name: session[f'{name}_pid'] for name in COMPONENTS}
        result['host_backend'] = session['host_backend']
        if args.headless:
            assert session['host_backend'] == 'headless' and session['display'] is None
            assert not (run/'backend-display.json').exists()
        else:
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
            capture_args = exporter['argv']
            capture_timing = {option: int(capture_args[capture_args.index(option) + 1])
                              for option in ('-wait', '-defer', '-extra_fbur', '-setdefer')
                              if option in capture_args}
            result['remote_exporter'] = {'sha256': exporter['binary_sha256'], 'xdamage': '-xdamage' in capture_args,
                                         'capture_timing_options': capture_timing}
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
            displays = [session[key].lstrip(':') for key in ('display', 'xwayland_display') if session[key]]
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
        unchanged = bool(hashes) and all(sources[name].is_file() and digest(sources[name]) == value
                                         for name, value in hashes.items())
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
