#!/usr/bin/env python3
"""Verify opt-in Headless exporter recovery without changing the T13 contract."""
import argparse
from contextlib import contextmanager, ExitStack
import hashlib
import json
from pathlib import Path
import runpy
import select
import shlex
import signal
import socket
import stat
import tempfile
import traceback
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from control_client import ControlClient
from remote_exporter import start_ticks
from remote_measurement import check_capture
from validation import wait
from validation_browser import browser_driver, browser_sources, headless_browser

ROOT = Path(__file__).resolve().parents[1]
T13 = runpy.run_path(str(ROOT/'scripts/verify-direct-recovery.py'))
SESSION, RECOVERY, LOCK = T13['SESSION'], T13['RECOVERY'], T13['LOCK']
read = SESSION['read']


def same_desktop(before, current):
    assert current['recover_exporter'] is True and current['host_backend'] == 'headless'
    assert current['session_status'] == current['shell_status'] == 'running'
    assert current['core_recovery']['generation'] == before['core_recovery']['generation'] == 1
    for key in ('runtime', 'run_directory', 'session_pid', 'compositor_pid', 'shell_pid', 'demo_pid', 'dbus_pid'):
        assert current[key] == before[key], key


def check_transition(before, current):
    same_desktop(before, current)
    assert current['remote_status'] == 'running' and current['remote_exporter_recovery_error'] is None
    assert current['remote_exporter_exit_code'] == -signal.SIGKILL
    assert current['remote_exporter_restarts'] == before['remote_exporter_restarts']+1 <= 2
    assert current['remote_restarts'] == before['remote_restarts']+1
    exporter, gateway = current['remote_exporter'], current['remote']
    assert current['remote_input_source'] and current['remote_input_source'] != before['remote_input_source']
    assert current['remote_input_source'] == exporter['source_epoch'] == gateway['source_epoch']
    assert exporter['pid'] == gateway['exporter_pid'] and exporter['pid'] != before['remote_exporter']['pid']
    assert str(exporter['start_ticks']) == str(gateway['exporter_start_ticks'])
    assert gateway['pid'] != before['remote']['pid'] and gateway['pid'] != exporter['pid']
    assert set(current['remote_pids']) == {gateway['pid'], exporter['pid']}


def check_fence(previous, fenced, session):
    assert fenced['phase'] == 'fenced' and fenced['allows_input'] is False
    assert fenced['source_epoch'] == session['remote_input_source'] != previous['source_epoch']
    assert fenced['blocked_reason'] is None and fenced['capture_replacing'] is False
    assert fenced['capture_frame_required'] is True
    assert fenced['owner_pid'] == fenced['capture_gateway_pid'] == session['remote']['pid']
    assert fenced['owner_peer_id'] is not None and fenced['owner_peer_id'] != previous['owner_peer_id']
    assert fenced['owner_generation'] > previous['owner_generation']
    assert fenced['supervisor_peer_id'] == previous['supervisor_peer_id']
    assert fenced['supervisor_pid'] == session['session_pid']
    assert fenced['terminal_count'] == previous['expected_terminal']
    assert fenced['lease_generation'] == previous['lease_generation']
    assert fenced['expected_terminal'] is None and fenced['browser_lease'] is None
    assert fenced['capture_frame_generation'] == 0


def check_authorized(previous, fenced, current):
    assert current['phase'] == 'active' and current['delivery'] == 'control' and current['allows_input'] is True
    for key in ('source_epoch', 'owner_peer_id', 'owner_pid', 'owner_generation', 'supervisor_peer_id',
                'capture_gateway_pid', 'capture_frame_required', 'capture_replacing', 'terminal_count'):
        assert current[key] == fenced[key], key
    assert current['browser_lease'] and current['browser_lease'] != previous['browser_lease']
    assert current['lease_owner_generation'] == current['owner_generation']
    assert current['lease_generation'] == fenced['lease_generation']+1
    assert current['previous_terminal'] == fenced['terminal_count']
    assert current['expected_terminal'] == current['terminal_count']+1
    assert current['capture_frame_generation'] > fenced['capture_frame_generation']


def check_blocked(before, current, lease, error):
    same_desktop(before, current)
    reason = {'restart_limit': 'exporter_exited', 'socket_identity_mismatch': 'source_identity_mismatch'}[error]
    if error == 'restart_limit':
        assert before['remote_exporter_restarts'] == 2
    assert current['remote_exporter_recovery_error'] == error
    assert current['remote_status'] == 'source_blocked' and current['remote'] is None
    assert current['remote_exporter_exit_code'] == -signal.SIGKILL
    assert current['remote_input_source'] == before['remote_input_source'] == lease['source_epoch']
    assert current['remote_restarts'] == before['remote_restarts']
    assert current['remote_exporter_restarts'] == before['remote_exporter_restarts']
    assert lease['phase'] == 'blocked' and lease['blocked_reason'] == reason and lease['allows_input'] is False


def endpoint(session):
    identity = session['remote_exporter']
    path = Path(session['runtime'])/'rfb.sock'
    assert str(path) == identity['rfb_socket']
    info = path.lstat()
    assert stat.S_ISSOCK(info.st_mode)
    assert (info.st_dev, info.st_ino) == (identity['rfb_socket_dev'], identity['rfb_socket_inode'])
    assert start_ticks(identity['pid']) == str(identity['start_ticks'])
    for pid in (identity['pid'], session['remote']['pid']):
        parent = Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()[1]
        assert int(parent) == session['session_pid']
    return path


def kill_exporter(stack, process, before):
    descriptors = [RECOVERY['pidfd'](stack, pid) for pid in
                   (before['remote_exporter']['pid'], before['remote']['pid'])]
    start = T13['kill_child'](process, before['remote_exporter']['pid'])
    return start, descriptors


def refused_restart(process, run, product, control, before, error):
    def reported():
        assert process.poll() is None
        state = read(run/'session.json')
        return state if state.get('remote_status') == 'source_blocked' else None

    def verify(state):
        lease = control.request('remote_input_status')['remote_input']
        check_blocked(before, state, lease, error)
        assert not (run/'remote-url').exists() and not (Path(state['run_directory'])/'remote-url').exists()
        assert T13['clean_seat'](control.request('metrics'))

    with ExitStack() as stack:
        start, fds = kill_exporter(stack, process, before)
        blocked = wait(reported, 'permanently blocked source', 25)
        verify(blocked)
        assert all(select.select([fd], [], [], 0)[0] for fd in fds)
        result = dict(blocked_ms=T13['elapsed'](start), error=error, replacements=blocked['remote_exporter_restarts'])
        assert SESSION['command'](run, 'restart-remote', session_root=product).returncode == 0
        final = wait(lambda: s if (s := read(run/'session.json'))['remote_restart_requests']
                     > blocked['remote_restart_requests'] else None, 'refused restart acknowledged')
        assert final['remote_restart_request_outcome'] == 'source_blocked'
        verify(final)
        result['restart_refused_ms'] = T13['elapsed'](start)
        return result


class ExporterDesktop(T13['Desktop']):
    def start_viewer(self):
        self.viewer.handshakes.clear()
        number = self.session()['remote_exporter_restarts']+1
        self.exporter_log = self.directory/f'remote-exporter-{number}.log'
        self.log_offset = self.exporter_log.stat().st_size

    def assert_text(self):
        assert (self.directory/'input.txt').read_text() == self.text, 'Notes text changed without authorized input'

    def stall_input(self, locked):
        if locked:
            self.page.keyboard.press('Meta+l')
            wait(lambda: (self.commands/'locked').exists() and self.metrics()['session_lock'] == 'locked',
                 'locked before exporter death')
            wait(lambda: self.canvas.evaluate(T13['SOLID'], LOCK['BLACK']), 'original viewer receives protected frame')
            assert not self.metrics()['presented_windows']
        else:
            self.page.mouse.move(*self.point)
            self.page.keyboard.down('Shift')
            self.page.mouse.down()
            wait(lambda: (m := self.metrics())['keyboard_pressed_count'] and m['pointer_buttons_pressed'],
                 'held modifier and button before exporter death')
        stream = self.proxy.latest()
        stream['blocked'].update(('up', 'down'))
        if not locked:
            self.page.keyboard.up('Shift')
            self.page.mouse.up()
        queued = stream['queued_up']
        self.page.keyboard.press('z')
        wait(lambda: stream['queued_up'] > queued, 'old viewer retains input')
        return stream

    def reject_old_input(self, previous):
        owner = self.control.request('register_remote_owner', source_epoch=previous['source_epoch'])
        assert (owner['status'], owner['reason']) == ('rejected', 'source_epoch_mismatch')
        old = {k: previous[k] for k in ('source_epoch', 'owner_generation', 'browser_lease', 'lease_generation')}
        keys = [dict(kind='key', keycode=44, pressed=down) for down in (True, False)]
        event = self.control.request('remote_seat_input', **old, events=keys)
        assert (event['status'], event['reason']) == ('rejected', 'source_epoch_mismatch')
        self.step['stale_source_rejected'] = True

    def replace_exporter(self, *, locked):
        stream = self.stall_input(locked)
        before, previous = self.session(), self.lease()
        assert previous['phase'] == 'active' and previous['source_epoch'] == before['remote_input_source']
        endpoint(before)
        self.old_credentials.append((self.link, self.cookie))
        with ExitStack() as retired:
            start, fds = kill_exporter(retired, self.process, before)
            self.begin('locked_replacement' if locked else 'active_replacement', start)

            def replaced():
                assert self.process.poll() is None
                state = self.session()
                assert state.get('remote_status') != 'source_blocked', 'replacement failed closed'
                return state if (state.get('remote_status') == 'running' and
                                 state['remote_input_source'] != before['remote_input_source']) else None

            current = wait(replaced, 'new Headless exporter and gateway', 25)
            self.mark('new_link')
            check_transition(before, current)
            assert all(select.select([fd], [], [], 0)[0] for fd in fds)
            endpoint(current)
            self.step['capture'] = check_capture(current, 'headless', self.product, self.manifest)
            self.step['replacements'] = current['remote_exporter_restarts']
            self.step['gateway_restarts'] = current['remote_restarts']
        assert current['remote_input_source'] not in self.sources
        self.sources.add(current['remote_input_source'])
        link = (self.run/'remote-url').read_text().strip()
        assert link == (self.directory/'remote-url').read_text().strip()
        for prior_link, prior_cookie in self.old_credentials:
            assert urlsplit(link).fragment != urlsplit(prior_link).fragment
            T13['check_rejected'](current, prior_link, prior_cookie)
            # Changing the port also changes the cookie name. Check the old
            # value against the new name to prove that the secret rotated.
            cookie = f"luma_session_{current['remote']['port']}=" + prior_cookie.split('=', 1)[1]
            assert RECOVERY['EXIT']['session_code'](current['remote']['url'], cookie=cookie) == 401
        self.step.update(old_token_status=403, old_cookie_status=401)
        fenced = self.lease()
        check_fence(previous, fenced, current)
        assert T13['clean_seat'](self.metrics())
        wait(lambda: stream['server_eof'], 'retired gateway closes old viewer socket')
        stream['blocked'].clear()
        wait(lambda: stream['closed'], 'old viewer input drained')
        assert stream['late_write_attempted'] > 0
        self.step['late_write_bytes'] = stream['late_write_attempted']
        self.assert_text()
        self.open_link(current, locked=locked)
        active = self.lease()
        check_authorized(previous, fenced, active)
        output, = self.control.state()['state']['outputs']
        assert (self.step['viewer']['width'], self.step['viewer']['height']) == (
            output['physical_width'], output['physical_height'])
        self.step['frame_generation'] = active['capture_frame_generation']
        self.reject_old_input(previous)
        self.assert_text()
        if locked:
            assert self.canvas.evaluate(T13['SOLID'], LOCK['BLACK'])
            self.unlock()
        self.type_key('c' if locked else 'b')

    def exercise(self):
        self.begin('initial')
        session = self.generation(1)
        assert session['recover_exporter'] is True and session['remote_exporter_restarts'] == 0
        self.sources = {session['remote_input_source']}
        self.old_credentials = []
        self.open_link(session)
        self.type_key('a')
        self.replace_exporter(locked=False)
        # Rebinding must not turn a later reconnect or gateway restart into
        # a way to reuse the frame that authorized the previous lease.
        generation = self.lease()['capture_frame_generation']
        self.interrupt(lock=False)
        active = self.lease()
        assert active['capture_frame_required'] and active['capture_frame_generation'] > generation
        self.step['frame_generation'] = active['capture_frame_generation']
        self.old_credentials.append((self.link, self.cookie))
        self.replace_gateway()
        changed = self.lease()
        assert changed['capture_frame_required'] and changed['capture_frame_generation'] > active['capture_frame_generation']
        assert changed['owner_pid'] == changed['capture_gateway_pid'] == self.session()['remote']['pid']
        self.step['frame_generation'] = changed['capture_frame_generation']
        self.replace_exporter(locked=True)
        self.begin('restart_limit')
        before = self.session()
        assert before['remote_exporter_restarts'] == 2
        self.step.update(refused_restart(self.process, self.run, self.product, self.control, before, 'restart_limit'))
        self.assert_text()
        window = T13['HEADLESS']['visible'](self.control, 'org.luma.Probe')
        assert all(window[key] == value for key, value in self.app.items())
        assert not self.errors


@contextmanager
def private_session(base, args, launch, manifest, binary=None):
    assert args.recover_exporter
    home, commands, run = base/'home', base/'commands', base/'live'
    home.mkdir(parents=True, mode=0o700)
    commands.mkdir(mode=0o700)
    flags = ['--direct-desktop', '--recover-core', '--recover-exporter']
    if binary:
        wrapper = base/'locker'
        wrapper.write_text('#!/bin/sh\nexec '+shlex.join([str(binary), str(commands)])+'\n')
        wrapper.chmod(0o700)
        flags += ['--session-locker', str(wrapper)]
    if not manifest:
        flags += ['--profile', args.profile]
    with launch(run, home, base/'profile', extra_args=flags) as (process, _):
        yield process, run, commands
    assert process.returncode == 0 and not (run/'remote-url').exists()


def socket_failure(base, args, launch, product, manifest, case):
    # Keep the original socket alive under a different name so the filesystem
    # cannot recycle its inode. No viewer authenticates to this fixture.
    with private_session(base, args, launch, manifest) as (process, run, _):
        before = RECOVERY['ready'](process, run, 1)
        assert before['recover_exporter'] is True and before['remote_exporter_restarts'] == 0
        case['capture'] = check_capture(before, 'headless', product, manifest)
        path = endpoint(before)
        with ControlClient(before['runtime']) as control, socket.socket(socket.AF_UNIX) as other:
            path.rename(path.with_name('retired-rfb.sock'))
            other.bind(str(path))
            original = path.lstat()
            case['checks']['socket_identity'] = refused_restart(process, run, product, control, before,
                                                                'socket_identity_mismatch')
            assert path.lstat().st_ino == original.st_ino and stat.S_ISSOCK(path.lstat().st_mode)
            case['checks']['socket_preserved'] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--recover-exporter', action='store_true', required=True)
    target = parser.add_mutually_exclusive_group()
    target.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    target.add_argument('--profile', choices=('debug', 'release'), default='release')
    parser.add_argument('--browser', choices=('chromium', 'firefox', 'both'), default='both')
    parser.add_argument('--dpr', type=int, choices=(1, 2), default=2)
    parser.add_argument('--chromium-executable', default='/usr/bin/chromium')
    parser.add_argument('--firefox-executable', type=Path)
    args = parser.parse_args()
    if not __debug__:
        parser.error('assertions are required')
    if args.firefox_executable:
        args.firefox_executable = args.firefox_executable.resolve(strict=True)
    product, manifest, launch = ROOT, None, SESSION['launch']
    if args.installed_bundle:
        product, manifest, launch = SESSION['installed_launch'](*args.installed_bundle)
    root = ROOT/'.local/verification'
    root.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='t16-', dir=root)).resolve(strict=True)
    print(base, flush=True)
    result = dict(passed=False, gpu_validation=False, cases=[], mode='hd',
                  source_sha256=browser_sources(ROOT),
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    if manifest:
        result.update(commit=manifest['commit'], payload_sha256=manifest['payload']['sha256'])
    kinds = ('chromium', 'firefox') if args.browser == 'both' else (args.browser,)
    try:
        binary, _ = LOCK['build_fixture'](base)
        with browser_driver(sync_playwright) as (driver, driver_pid):
            for kind in ('socket_failure', *kinds):
                case = dict(browser=kind, dpr=args.dpr, passed=False, checks={})
                result['cases'].append(case)
                try:
                    if kind == 'socket_failure':
                        socket_failure(base/kind, args, launch, product, manifest, case)
                    else:
                        with private_session(base/kind, args, launch, manifest, binary) as (process, run, commands), ExitStack() as stack:
                            executable = args.chromium_executable if kind == 'chromium' else args.firefox_executable
                            browser, case['browser_sha256'] = stack.enter_context(
                                headless_browser(driver, driver_pid, base/kind/'browser-home', kind, executable))
                            case['version'] = browser.version
                            ExporterDesktop(stack, browser, process, run, commands, case, product, manifest).exercise()
                    case['passed'] = True
                except Exception as error:
                    # Browser errors may contain a live credential. Record only the stack locations.
                    case['failure'] = dict(kind=type(error).__name__,
                        frames=[f'{Path(f.filename).name}:{f.lineno}' for f in traceback.extract_tb(error.__traceback__)])
                    print(kind, case['failure'], flush=True)
                finally:
                    (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        if manifest:
            from releasectl import Releases
            store, name = args.installed_bundle
            assert Releases(Path(store)).validate(name) == (product, manifest)
            result['sealed_after_run'] = True
        result['passed'] = all(case['passed'] for case in result['cases'])
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
