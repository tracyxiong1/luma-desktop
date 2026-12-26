#!/usr/bin/env python3
"""Own a temporary Shell registration, then observe the real Qt Shell recover.

The session supervisor starts this fixture in place of its Shell. All children
share the fixture process group, and the fixture remains alive until SIGTERM,
including after a failed assertion, so a failure cannot trigger restart loops.
"""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import select
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
from control_client import ControlClient

SPEC = importlib.util.spec_from_file_location(
    'registration_worker_helpers', ROOT / 'scripts/verify-remote-input-integration.py')
HELPER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(HELPER)


def sources():
    values = HELPER.source_hashes()
    for name in ('tests/clients/shell_registration_worker.py',
                 'scripts/verify-shell-registration.py',
                 'scripts/verify-shell-registration-session.py'):
        values[name] = HELPER.digest(ROOT / name)
    return values


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--expected-compositor-sha256', required=True)
    args = parser.parse_args()
    run = Path(os.environ['LUMA_SHELL_STATE_LOG']).parent
    destination = run / 'shell-registration-worker.json'
    if destination.exists():
        parser.error('Worker evidence already exists; use a fresh session')
    runtime = Path(os.environ['XDG_RUNTIME_DIR'])
    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    result = dict(scope=__doc__, worker_pid=os.getpid(), worker_identity=HELPER.identity(os.getpid()),
                  process_group=os.getpgrp(), ready=False, passed=False, phase='starting',
                  checks=[], events=[], source_sha256=sources(), children=[])
    children, pidfds = [], {}
    owner = observer = shell = None

    def save():
        temporary = destination.with_suffix('.tmp')
        temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
        temporary.replace(destination)

    def event(name, **details):
        result['events'].append(dict(event=name, monotonic_ns=time.monotonic_ns(), **details))
        save()

    def launch(command, log_name):
        with (run / log_name).open('wb') as log:
            child = subprocess.Popen(command, cwd=ROOT, env=dict(os.environ),
                                     stdout=log, stderr=log, close_fds=True)
        children.append(child)
        pidfds[child.pid] = os.pidfd_open(child.pid)
        identity = HELPER.identity(child.pid)
        assert identity and os.getpgid(child.pid) == os.getpgrp()
        result['children'].append(dict(identity, command=command, process_group=os.getpgid(child.pid),
                                       interpreter_sha256=HELPER.digest(f'/proc/{child.pid}/exe')))
        event('child_started', pid=child.pid, log=log_name)
        return child

    def wait(check, description, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if stopped.is_set():
                raise InterruptedError('Worker shutdown during ' + description)
            value = check()
            if value:
                return value
            stopped.wait(.02)
        raise TimeoutError(description)

    def registration():
        reply = observer.request('metrics')
        assert reply['status'] == 'accepted' and 'shell_registration' in reply
        return reply['shell_registration']

    def shell_window():
        return next((window for window in observer.state()['state']['windows']
                     if window['pid'] == shell.pid and window['role'] == 'shell'
                     and window['mapped'] and window['buffer']), None)

    def shell_alive():
        if shell.poll() is not None:
            raise RuntimeError('Real Qt Shell exited before fixture shutdown')

    try:
        save()
        inner_path = run / 'shell-registration-inner.json'
        inner = launch([sys.executable, str(ROOT / 'scripts/verify-shell-registration.py'),
                        '--runtime', str(runtime), '--result', str(inner_path),
                        '--expected-compositor-sha256', args.expected_compositor_sha256],
                       'shell-registration-inner.log')
        wait(lambda: inner.poll() is not None, 'inner registration protocol verifier exits', 20)
        inner_result = HELPER.read_json(inner_path)
        result['inner'] = dict(path=str(inner_path), sha256=HELPER.digest(inner_path),
                              exit_code=inner.returncode, checks=len(inner_result.get('checks', [])),
                              passed=inner_result.get('passed', False))
        assert inner.returncode == 0 and inner_result['passed'] and len(inner_result['checks']) == 6
        event('inner_protocol_complete', **result['inner'])

        observer = ControlClient(runtime)
        core_pid, core_uid, _ = struct.unpack('3i', observer.socket.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        result['core'] = dict(pid=core_pid, uid=core_uid, identity=HELPER.identity(core_pid),
                              executable=os.readlink(f'/proc/{core_pid}/exe'),
                              sha256=HELPER.digest(f'/proc/{core_pid}/exe'))
        assert result['core']['sha256'] == args.expected_compositor_sha256
        assert registration() is None
        owner = ControlClient(runtime)
        registered = owner.request('register_shell')
        assert registered['status'] == 'accepted'
        old = registration()
        assert old['pid'] == os.getpid() and old['generation'] == registered['shell_generation']
        result['old_registration'] = old
        event('worker_owns_registration', reply=registered, registration=old)

        shell_log = run / 'registered-shell.log'
        shell = launch([sys.executable, str(ROOT / 'shell/launch.py')], shell_log.name)
        result['child_pid'] = shell.pid
        result['shell_log'] = str(shell_log)

        def rejected():
            shell_alive()
            lines = shell_log.read_text(errors='replace').splitlines()
            return next((line for line in lines
                         if line == 'Control request rejected: register_shell shell_in_use'), None)

        denial = wait(rejected, 'real Qt Shell logs shell_in_use')
        assert registration() == old and not shell_window()
        result['checks'].append(dict(name='real Qt Shell is rejected while another control peer owns the role',
                                     passed=True, rejection_log=denial, old_registration=old,
                                     child_pid=shell.pid, child_alive=True, child_shell_mapped=False))
        event('real_shell_rejected_owner_preserved', registration=registration())
        owner.close()
        owner = None
        event('worker_owner_socket_closed')

        def acquired():
            shell_alive()
            current = registration()
            window = shell_window()
            return dict(registration=current, window=window) if current and current['pid'] == shell.pid and window else None

        replacement = wait(acquired, 'same real Qt Shell reconnects and maps after owner EOF')
        current = replacement['registration']
        assert current['generation'] == old['generation'] + 1 and current['peer_id'] != old['peer_id']
        result['new_registration'] = current
        result['child_identity'] = HELPER.identity(shell.pid)
        result['child_qt_libraries'] = HELPER.mapped_libraries(shell.pid, r'/libQt6WaylandClient\.so')
        result['checks'].append(dict(name='same real Qt Shell automatically reconnects with a new generation and mapped surface',
                                     passed=True, old_registration=old, **replacement))
        result.update(ready=True, phase='running')
        event('real_shell_ready', **replacement)
        while not stopped.wait(.1):
            shell_alive()
    except BaseException:
        result.update(phase='failed', ready=False, error=traceback.format_exc())
        save()
        # Preserve evidence and prevent the product supervisor restarting this
        # worker repeatedly. The outer harness owns the shutdown decision.
        stopped.wait()
    finally:
        result['shutdown_requested'] = stopped.is_set()
        for client in (owner, observer):
            if client is not None:
                client.close()
        forced = []
        for child in reversed(children):
            fd = pidfds[child.pid]
            if child.poll() is None:
                try:
                    signal.pidfd_send_signal(fd, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                forced.append(child.pid)
                signal.pidfd_send_signal(fd, signal.SIGKILL)
                child.wait(timeout=2)
        remaining = [pid for pid, fd in pidfds.items() if not select.select([fd], [], [], 0)[0]]
        for fd in pidfds.values():
            os.close(fd)
        result['cleanup'] = dict(child_exit_codes={str(child.pid): child.returncode for child in children},
                                 forced_processes=forced, remaining_processes=remaining,
                                 children_reaped=all(child.returncode is not None for child in children),
                                 expected_child_exits=all(child.returncode in (0, -signal.SIGTERM) for child in children))
        result['source_sha256_end'] = sources()
        result['sources_unchanged'] = result['source_sha256'] == result['source_sha256_end']
        result['passed'] = bool(result.get('ready') and not result.get('error') and
                                result['shutdown_requested'] and result['sources_unchanged'] and
                                result.get('inner', {}).get('passed') and len(result['checks']) == 2 and
                                not forced and not remaining and result['cleanup']['children_reaped'] and
                                result['cleanup']['expected_child_exits'])
        result['phase'] = 'stopped' if result['passed'] else 'failed'
        save()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
