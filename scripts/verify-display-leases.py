#!/usr/bin/env python3
"""Real concurrent processes, servers and sessions for X display reservation."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import select
import signal
import subprocess
import sys
import time
import traceback

from control_client import ControlClient
from display_lease import DisplayLease, wait_xserver
from validation import wait

ROOT = Path(__file__).resolve().parents[1]


def worker(kind, run):
    if kind == 'lease':
        sys.stdin.readline()
        with DisplayLease(350, 360) as lease:
            print(json.dumps({'display': lease.number}), flush=True)
            sys.stdin.readline()
        return
    from playwright.sync_api import sync_playwright
    from browser_fixture import BrowserFixture
    with sync_playwright() as playwright:
        browser = BrowserFixture(run, playwright)
        try:
            browser.page.goto('data:text/html,<title>Luma lease check</title><p>isolated browser</p>')
            assert browser.page.locator('p').inner_text() == 'isolated browser'
            print(json.dumps({'display': browser.display_lease.number,
                              'pids': [p.pid for p in browser.children],
                              'version': browser.browser.version}), flush=True)
            sys.stdin.readline()
        finally:
            browser.close()


def read_json(child, timeout=30):
    if not select.select([child.stdout], [], [], timeout)[0]:
        raise TimeoutError('Worker did not report readiness')
    line = child.stdout.readline()
    if not line:
        raise RuntimeError('Worker exited before readiness: ' + child.stderr.read().decode()[-1500:])
    return json.loads(line)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--worker', choices=('lease', 'browser'))
    parser.add_argument('--run', type=Path)
    args = parser.parse_args()
    if args.worker:
        worker(args.worker, args.run)
        return
    run = ROOT / '.local/verification' / f"display-leases-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    run.mkdir(parents=True, mode=0o700)
    result = {'scope': 'owned X display reservation and concurrent Luma/browser startup',
              'gpu_validation': False, 'checks': [], 'source_sha256': {}}
    for name in ('display_lease.py', 'run-session.py', 'browser_fixture.py', 'verify-remote.py', 'verify-display-leases.py'):
        result['source_sha256']['scripts/' + name] = hashlib.sha256((ROOT / 'scripts' / name).read_bytes()).hexdigest()
    workers = []
    sessions = []
    server = sleeper = lease = None

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    def start_worker(kind, directory=None):
        command = [sys.executable, str(Path(__file__).resolve()), '--worker', kind]
        if directory:
            directory.mkdir(mode=0o700)
            command.extend(['--run', str(directory)])
        child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        workers.append(child)
        return child

    def unavailable(number):
        try:
            with DisplayLease(number, number + 1):
                return False
        except RuntimeError as error:
            if not str(error).startswith('No free isolated X display'):
                raise
            return True

    def stop_session(item):
        child, directory, manifest = item
        if child.poll() is None:
            if manifest:
                os.kill(manifest['session_pid'], signal.SIGTERM)
            else:
                os.killpg(child.pid, signal.SIGTERM)
        child.communicate(timeout=20)
        if manifest:
            assert not Path(manifest['runtime']).exists()
            for number in (int(manifest['display'][1:]), int(manifest['xwayland_display'][1:])):
                assert not Path(f'/tmp/.X11-unix/X{number}').exists()
                assert not Path(f'/tmp/.X{number}-lock').exists()
                with DisplayLease(number, number + 1):
                    pass
            assert all(not Path(f'/proc/{pid}').exists() for key, pid in manifest.items()
                       if key.endswith('_pid') and isinstance(pid, int))

    try:
        # Simultaneous selection before any X socket exists reproduces the
        # allocation window deterministically without relying on timing luck.
        batch = [start_worker('lease') for _ in range(8)]
        for child in batch:
            child.stdin.write(b'go\n')
            child.stdin.flush()
        numbers = [read_json(child)['display'] for child in batch]
        assert len(set(numbers)) == 8
        assert all(unavailable(number) for number in numbers)
        record('eight processes reserve distinct displays before server startup', displays=numbers)
        batch[0].kill()
        batch[0].wait(timeout=5)
        with DisplayLease(numbers[0], numbers[0] + 1):
            pass
        for child in batch[1:]:
            child.communicate(b'stop\n', timeout=5)
            assert child.returncode == 0
        record('owner crash and ordinary exit release reservations')

        lease = DisplayLease(390, 400)
        number = lease.number
        auth = run / 'Xauthority'
        subprocess.run(['xauth', '-f', str(auth), 'add', f':{number}', '.', secrets.token_hex(16)],
                       check=True, capture_output=True)
        # The launcher closes its descriptor before exec. The child must keep
        # the reservation across this interval, then across the Xvfb exec.
        command = [sys.executable, '-c', 'import os,sys;sys.stdin.readline();os.execvp(sys.argv[1],sys.argv[1:])',
                   'Xvfb', f':{number}', '-screen', '0', '64x64x24', '-nolisten', 'tcp', '-auth', str(auth)]
        with (run / 'server.log').open('wb') as log:
            server = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=log, stderr=log, pass_fds=(lease.fd,))
        lease.close()
        assert unavailable(number)
        server.stdin.write(b'start\n')
        server.stdin.flush()
        wait_xserver(server, number)
        assert unavailable(number)
        sleeper = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(10)'])
        try:
            wait_xserver(sleeper, number, timeout=.15)
            raise AssertionError('An unrelated existing X socket satisfied readiness')
        except TimeoutError:
            pass
        sleeper.terminate()
        sleeper.wait(timeout=5)
        server.terminate()
        server.communicate(timeout=5)
        with DisplayLease(number, number + 1):
            pass
        record('server retains inherited lease and readiness rejects another PID', display=number)

        with DisplayLease(390, 400) as failed_lease:
            number = failed_lease.number
            with (run / 'expected-startup-error.log').open('wb') as log:
                failed = subprocess.Popen(['Xvfb', f':{number}', '-invalid-luma-test-option'],
                                          stdout=log, stderr=log, pass_fds=(failed_lease.fd,))
            try:
                wait_xserver(failed, number, timeout=2)
                raise AssertionError('Invalid server unexpectedly became ready')
            except RuntimeError as error:
                assert 'exited with status' in str(error), error
            failed.wait(timeout=5)
        with DisplayLease(number, number + 1):
            pass
        record('server startup error fails promptly and releases its reservation')

        for iteration in range(3):
            group = []
            for index in range(3):
                directory = run / f'session-{iteration}-{index}'
                child = subprocess.Popen([str(ROOT / 'scripts/run-session.sh'), '--with-demo', '--with-x11',
                                          '--output-dir', str(directory)], cwd=ROOT, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, start_new_session=True)
                item = [child, directory, None]
                sessions.append(item)
                group.append(item)
            for item in group:
                child, directory, _ = item
                def ready():
                    if child.poll() is not None:
                        raise RuntimeError(child.communicate()[1].decode()[-2000:])
                    return (directory / 'session.json').exists()
                wait(ready, 'concurrent session startup', 40)
                item[2] = json.loads((directory / 'session.json').read_text())
            displays = [item[2]['display'] for item in group]
            xdisplays = [item[2]['xwayland_display'] for item in group]
            assert len(set(displays)) == len(set(xdisplays)) == 3
            for index, (_, directory, manifest) in enumerate(group):
                with ControlClient(manifest['runtime']) as control:
                    w = wait(lambda: next((w for w in control.state()['state']['windows']
                                           if w['pid'] == manifest['demo_pid'] and w['buffer']), None),
                             'concurrent Notes mapped')
                env = dict(os.environ, DISPLAY=manifest['display'], XAUTHORITY=manifest['xauthority'])
                host = str(manifest['host_window'])
                text = f'lease-{iteration}-{index}'
                subprocess.run(['xdotool', 'windowfocus', '--sync', host, 'mousemove', '--window', host,
                                str(w['x'] + 100), str(w['y'] + 180), 'click', '1',
                                'type', '--delay', '10', text], env=env, check=True, capture_output=True)
                wait(lambda: json.loads((directory / 'qt-ime.json').read_text())['text'] == text, 'independent native input')
            for item in group:
                stop_session(item)
            record('three simultaneous sessions and XWayland servers retain isolated input and clean up',
                   iteration=iteration, displays=displays, xwayland_displays=xdisplays)

        batch = [start_worker('browser', run / f'browser-{index}') for index in range(2)]
        ready = [read_json(child, timeout=40) for child in batch]
        assert ready[0]['display'] != ready[1]['display']
        profiles = [run / f'browser-{index}/browser-profile' for index in range(len(batch))]
        assert all((profile / 'DevToolsActivePort').is_file() for profile in profiles)
        for child in batch:
            child.communicate(b'stop\n', timeout=15)
            assert child.returncode == 0
        assert all(not profile.exists() for profile in profiles)
        for detail in ready:
            assert all(not Path(f'/proc/{pid}').exists() for pid in detail['pids'])
            with DisplayLease(detail['display'], detail['display'] + 1):
                pass
        record('two real Chromium fixtures release their display leases and temporary profiles', browsers=ready)
        result['passed'] = True
    except Exception as error:
        result.update(passed=False, error=f'{type(error).__name__}: {error}', traceback=traceback.format_exc())
    finally:
        for child in workers:
            if child.poll() is None:
                child.communicate(b'stop\n', timeout=15)
        for item in sessions:
            if item[0].poll() is None:
                stop_session(item)
        for child in (server, sleeper):
            if child and child.poll() is None:
                child.terminate()
                child.communicate(timeout=5)
        if lease:
            lease.close()
        known_pids = [pid for _, _, manifest in sessions if manifest
                      for key, pid in manifest.items() if key.endswith('_pid') and isinstance(pid, int)]
        result['cleanup'] = (all(child.poll() is not None for child in workers)
                             and all(not Path(f'/proc/{pid}').exists() for pid in known_pids)
                             and all(not Path(manifest['runtime']).exists() for _, _, manifest in sessions if manifest))
        result['passed'] = result.get('passed', False) and result['cleanup']
        (run / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(run, flush=True)
    if not result.get('passed'):
        raise SystemExit(result.get('error', 'display reservation validation failed'))


if __name__ == '__main__':
    main()
