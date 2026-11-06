#!/usr/bin/env python3
"""Check Shell registration over real sockets on an explicitly supplied private core.

The caller starts an isolated compositor without a Shell and owns its cleanup.
This verifier starts no processes, sends no signals, and refuses to replace an
existing Shell. All competing connections originate from this one process, so
the core observes the same SO_PEERCRED PID on distinct peers. EOF completion is
observed through metrics replies, never inferred from a fixed delay.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import struct
import threading
import time

from control_client import ControlClient

ROOT = Path(__file__).resolve().parents[1]


class EnvironmentControlClient(ControlClient):
    def __init__(self, runtime):
        self.socket = socket.socket(socket.AF_UNIX)
        self.reader = None
        try:
            self.socket.settimeout(3)
            self.socket.connect(str(Path(runtime) / 'control.sock'))
            self.reader = self.socket.makefile('rb')
            self.sequence = 0
            self.epoch = None
            self.snapshot = None
            token = os.environ.get('LUMA_CONTROL_TOKEN')
            if token is None:
                token = (Path(runtime) / 'control.token').read_text()
            reply = self.request('hello', version=1, token=token)
            if reply.get('status') != 'accepted':
                raise RuntimeError('Control authentication failed')
            self.epoch = reply['epoch']
        except Exception:
            if self.reader is not None:
                self.reader.close()
            self.socket.close()
            raise


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def sources():
    paths = list((ROOT / 'crates/luma-compositor/src').rglob('*.rs'))
    paths += list((ROOT / 'dependencies/smithay').glob('*.patch'))
    paths += [ROOT / name for name in (
        'Cargo.lock', 'crates/luma-compositor/Cargo.toml',
        'dependencies/smithay/source.json', 'scripts/control_client.py',
        'scripts/verify-shell-registration.py')]
    return {str(path.relative_to(ROOT)): digest(path) for path in sorted(paths)}


def start_ticks(pid):
    try:
        return (Path('/proc') / str(pid) / 'stat').read_text().rsplit(') ', 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime', type=Path, default=os.environ.get('XDG_RUNTIME_DIR'))
    parser.add_argument('--expected-compositor-sha256', required=True)
    parser.add_argument('--result', type=Path, default=os.environ.get('LUMA_SHELL_PEER_RESULT'))
    parser.add_argument('--stay-alive', action='store_true',
                        help='After saving the result, wait for SIGTERM/SIGINT without owning a Shell registration')
    args = parser.parse_args()
    if args.runtime is None:
        parser.error('Supply --runtime or XDG_RUNTIME_DIR for an isolated compositor')
    stopped = threading.Event()
    if args.stay_alive:
        signal.signal(signal.SIGTERM, lambda *_: stopped.set())
        signal.signal(signal.SIGINT, lambda *_: stopped.set())
    destination = args.result or ROOT / '.local/verification' / (
        'shell-registration-' + datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
        + '-' + str(os.getpid())) / 'result.json'
    if destination.exists():
        parser.error('The result already exists; choose a new path to preserve prior evidence')
    destination.parent.mkdir(parents=True, exist_ok=True)
    before = sources()
    references = {str(pid): start_ticks(pid) for pid in (4011, 4870)}
    result = dict(started_utc=datetime.now(timezone.utc).isoformat(),
                  runtime=str(args.runtime.resolve()), caller_pid=os.getpid(),
                  source_sha256=before, reference_before=references, checks=[], events=[],
                  passed=False, runtime_owned_by_caller=True,
                  scope='Control connection registration only; no Wayland, Qt, input or GUI validation')
    clients = []
    observer = None
    core_pid = None
    owned_generations = set()

    def connect():
        client = EnvironmentControlClient(args.runtime)
        clients.append(client)
        return client

    def registration():
        reply = observer.request('metrics')
        if reply.get('status') != 'accepted' or 'shell_registration' not in reply:
            raise AssertionError('This core does not expose Shell registration identity')
        return reply['shell_registration']

    def register(client, label):
        reply = client.request('register_shell')
        result['events'].append(dict(peer=label, command='register_shell',
                                     monotonic_ns=time.monotonic_ns(), reply=reply))
        if reply.get('status') == 'accepted':
            owned_generations.add(reply['shell_generation'])
        return reply

    def require(condition, message):
        if not condition:
            raise AssertionError(message)

    def check(name, **evidence):
        result['checks'].append(dict(name=name, passed=True, **evidence))

    def wait_unregistered():
        deadline = time.monotonic() + 3
        observations = []
        while True:
            state = registration()
            observations.append(dict(monotonic_ns=time.monotonic_ns(), state=state))
            if state is None:
                return observations
            if time.monotonic() >= deadline:
                raise AssertionError('Owning control EOF did not revoke registration within 3 seconds')

    try:
        observer = connect()
        core_pid, core_uid, _ = struct.unpack('3i', observer.socket.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))
        core_path = Path('/proc') / str(core_pid) / 'exe'
        actual_hash = digest(core_path)
        result['core'] = dict(pid=core_pid, uid=core_uid, start_ticks=start_ticks(core_pid),
                              executable=os.readlink(core_path), actual_sha256=actual_hash)
        require(actual_hash == args.expected_compositor_sha256, 'Actual core ELF does not match the expected hash')
        require(registration() is None, 'Use an isolated core without an existing Shell; its registration was preserved')

        owner, rejected, successor = connect(), connect(), connect()
        first = register(owner, 'owner')
        require(first.get('status') == 'accepted', 'First owner registration rejected')
        first_state = registration()
        require(first_state is not None and first_state['pid'] == os.getpid()
                and first_state['generation'] == first['shell_generation'],
                'Registration does not match the actual socket process and reply generation')
        check('first_control_peer_owns_registration', registration=first_state)

        repeated = register(owner, 'owner')
        require(repeated.get('status') == 'accepted'
                and repeated['shell_generation'] == first['shell_generation']
                and registration() == first_state, 'Repeated registration changed identity')
        check('same_peer_registration_is_idempotent', generation=repeated['shell_generation'])

        denied = register(rejected, 'rejected')
        require(denied.get('status') == 'rejected' and denied.get('reason') == 'shell_in_use'
                and registration() == first_state, 'A second same-PID connection replaced the owner')
        check('same_pid_second_peer_is_rejected', reply=denied)

        rejected.close()
        # A successful reply is a control-pump barrier, not a timed sleep.
        require(register(owner, 'owner').get('shell_generation') == first['shell_generation']
                and registration() == first_state, 'Rejected peer EOF revoked the owner')
        check('rejected_peer_eof_keeps_owner', registration=registration())

        denied = register(successor, 'successor')
        require(denied.get('reason') == 'shell_in_use', 'Successor acquired before owner EOF')
        owner.close()
        eof = wait_unregistered()
        acquired = register(successor, 'successor')
        next_state = registration()
        require(acquired.get('status') == 'accepted'
                and acquired['shell_generation'] == first['shell_generation'] + 1
                and next_state['peer_id'] != first_state['peer_id']
                and next_state['pid'] == first_state['pid'],
                'Same-PID successor did not receive a new registration after owner EOF')
        check('owner_eof_allows_new_peer_and_generation', eof=eof, registration=next_state)

        successor.close()
        eof = wait_unregistered()
        require(register(observer, 'observer').get('shell_generation') == next_state['generation'] + 1,
                'Another completed lifecycle reused an old generation')
        observer.close()
        observer = connect()
        final_eof = wait_unregistered()
        check('successive_eof_releases_exact_registration', eof=eof, final_eof=final_eof)
        result['passed'] = True
    except Exception as error:
        result['error'] = dict(type=type(error).__name__, message=str(error))
    finally:
        # Never revoke another process's registration or stop its compositor.
        for client in clients:
            client.close()
        result['client_sockets_closed'] = all(client.socket.fileno() == -1 for client in clients)
        if core_pid is not None:
            try:
                with EnvironmentControlClient(args.runtime) as cleanup_observer:
                    deadline = time.monotonic() + 3
                    while True:
                        cleanup = cleanup_observer.request('metrics')
                        current = cleanup.get('shell_registration')
                        result['cleanup_registration'] = current
                        result['owned_registration_released'] = (
                            cleanup.get('status') == 'accepted'
                            and 'shell_registration' in cleanup
                            and (current is None or current.get('pid') != os.getpid()
                                 or current.get('generation') not in owned_generations))
                        if result['owned_registration_released'] or time.monotonic() >= deadline:
                            break
            except Exception as error:
                result['cleanup_error'] = str(error)
                result['owned_registration_released'] = False
            try:
                result['core_unchanged'] = (
                    start_ticks(core_pid) == result['core']['start_ticks']
                    and digest(Path('/proc') / str(core_pid) / 'exe') == result['core']['actual_sha256'])
            except (OSError, KeyError):
                result['core_unchanged'] = False
        result['source_end_sha256'] = sources()
        result['sources_unchanged'] = result['source_end_sha256'] == before
        result['reference_after'] = {str(pid): start_ticks(pid) for pid in (4011, 4870)}
        result['reference_unchanged'] = result['reference_after'] == references
        result['cleanup'] = result['client_sockets_closed'] and result.get('owned_registration_released', False)
        result['passed'] = bool(result['passed'] and result['cleanup'] and result.get('core_unchanged')
                                and result['sources_unchanged'] and result['reference_unchanged'])
        destination.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({'result': str(destination), 'passed': result['passed'],
                      'checks': len(result['checks']), 'cleanup': result['cleanup']}), flush=True)
    if args.stay_alive:
        stopped.wait()
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
