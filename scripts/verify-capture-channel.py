#!/usr/bin/env python3
"""Exercise the private Headless channel against an isolated compositor."""
import argparse
from contextlib import ExitStack
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import select
import socket
import struct
import subprocess
import tempfile
import time

from capture_recovery import CaptureRecovery
from control_client import ControlClient
from remote_exporter import RemoteSupervisor
from validation import wait

ROOT = Path(__file__).resolve().parents[1]


def channel(stack):
    pair = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    for sock in pair:
        stack.enter_context(sock).settimeout(4)
    return pair


def full_frame(receiver, retire_pull=False):
    receiver.sendall(b'F')
    if retire_pull:
        receiver.sendall(b'D')  # must never cancel a new F or its authorization
    while True:
        msg, fds, flags, _ = socket.recv_fds(receiver, 128, 1)
        with ExitStack() as frame:
            for fd in fds:
                frame.callback(os.close, fd)
            assert msg and not flags
            if msg.startswith(b'C'):
                assert not fds
                continue
            assert msg.startswith(b'F') and len(msg) == 9 and len(fds) == 1
            width, height = struct.unpack('<II', msg[1:])
            assert width > 0 and height > 0 and os.fstat(fds[0]).st_size == width*height*4
            seals = fcntl.F_SEAL_SEAL | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_WRITE
            assert fcntl.fcntl(fds[0], fcntl.F_GET_SEALS) & seals == seals
            return width, height


def exercise(stack, runtime, core, frame, supervisor, monitor, *, retire_pull=False):
    wait(lambda: (runtime/'control.sock').exists() or core.poll() is not None, 'private Core')
    assert core.poll() is None
    parent = RemoteSupervisor(runtime, supervisor[0])
    stack.callback(parent.close)
    recovery = CaptureRecovery(supervisor[1], parent)
    stack.callback(recovery.close)

    def reject(op, fds=(), **values):
        packet = dict(op=op, source_epoch=parent.source_epoch, supervisor_peer_id=parent.peer_id)
        packet.update(values)
        raw = json.dumps(packet).encode()
        assert socket.send_fds(recovery.channel, [raw], list(fds)) == len(raw)
        reply = json.loads(recovery.channel.recv(8192))
        assert reply['op'] == op and reply['status'] == 'rejected'
        assert reply['remote_input']['source_epoch'] == parent.source_epoch
        assert reply['remote_input']['allows_input'] is False

    def register():
        peer = stack.enter_context(ControlClient(runtime))
        reply = peer.request('register_remote_owner', source_epoch=parent.source_epoch)
        assert reply['status'] == 'accepted', reply.get('reason')
        return peer

    def acquire(peer, reason=None):
        state = parent.status()
        reply = peer.request('remote_input_acquire', source_epoch=parent.source_epoch,
                             owner_generation=state['owner_generation'], browser_lease=secrets.token_hex(8),
                             previous_terminal=state['terminal_count'])
        assert reply['status'] == ('accepted' if reason is None else 'rejected')
        assert reply.get('reason') == reason and reply['remote_input']['allows_input'] == (reason is None)
        return reply['remote_input']

    owner = register()
    assert acquire(owner)['lease_generation'] == 1
    size = full_frame(frame)
    for cycle in (1, 2):
        if cycle == 1:
            frame.close()
            wait(lambda: parent.status()['phase'] == 'fenced', 'exporter EOF retires lease')
            reject('retire', supervisor_peer_id=parent.peer_id+1)
            reject('retire', source_epoch='stale')
        terminal = recovery.retire()
        assert terminal == cycle
        if cycle == 2:
            # Retirement must detach a still-open endpoint as well.
            assert frame.recv(1) == b''
            frame.close()
        following = secrets.token_hex(16)
        sender, frame = channel(stack)
        fd = sender.fileno()
        reject('bind', [fd], next_source=following)
        owner.close()
        wait(lambda: recovery.drained(terminal, None), 'old gateway EOF')
        reject('bind', next_source=following)
        reject('bind', [fd, fd], next_source=following)
        reject('bind', [fd], next_source=parent.source_epoch)
        stale, other = channel(stack)
        other.send(b'F')
        reject('bind', [stale.fileno()], next_source=following)
        recovery.bind(sender, following, terminal)
        sender.close()
        assert parent.status()['capture_frame_generation'] == 0
        with ControlClient(runtime) as pending:
            reply = pending.request('register_remote_owner', source_epoch=following)
            assert reply['reason'] == 'remote_input_not_fenced'
        with subprocess.Popen(['/bin/true']) as expired:
            dead = os.pidfd_open(expired.pid)
            stack.callback(os.close, dead)
            expired.wait(timeout=2)
            reject('gateway', [dead], gateway_pid=expired.pid)
        lifetime = os.pidfd_open(os.getpid())
        stack.callback(os.close, lifetime)
        reject('gateway', [lifetime], gateway_pid=os.getpid()+1)
        recovery.permit_gateway(os.getpid(), lifetime)
        owner = register()
        acquire(owner, 'remote_frame_not_ready')
        assert full_frame(frame, retire_pull) == size
        if cycle == 1:
            # Simulate a lock between full-frame delivery and lease acquisition.
            # This private monitor has no connection to the host's logind.
            if retire_pull:
                frame.sendall(b'N')
                frame.sendall(b'D')
                time.sleep(0.2)
                assert parent.status()['capture_frame_generation'] == 1
            endpoint, locker = channel(stack)
            socket.send_fds(monitor, [b'M'], [endpoint.fileno()])
            endpoint.close()
            locker.send(b'L')
            locker.send(b'H12345678')
            assert locker.recv(64) == b'H12345678\x01'
            acquire(owner, 'remote_frame_not_ready')
            if retire_pull:
                # A canceled pull must not publish the next damage. A later N
                # must retrieve the accumulated lock transition, never act as F.
                while select.select([frame], [], [], 0.25)[0]:
                    event = frame.recv(128)
                    assert event[:1] == b'C' and len(event) == 17, event[:1]
                frame.sendall(b'N')
                msg, fds, flags, _ = socket.recv_fds(frame, 128, 1)
                with ExitStack() as changed:
                    for fd in fds:
                        changed.callback(os.close, fd)
                    assert not flags and msg[:1] in (b'N', b'P', b'B') and len(msg) == 9 and len(fds) == 1
                acquire(owner, 'remote_frame_not_ready')
            assert full_frame(frame, retire_pull) == size
        state = acquire(owner)
        assert state['lease_generation'] == state['owner_generation'] == cycle+1
        assert state['capture_frame_generation'] == 3-cycle
    recovery.close()
    wait(lambda: parent.status()['phase'] == 'blocked', 'recovery EOF permanently blocks input')
    assert parent.status()['blocked_reason'] == 'capture_recovery_closed'
    return dict(frame=size, replacements=cycle, recovery_eof_blocked=True, retired_pull=retire_pull)


def run(binary, report, *, retire_pull=False):
    with ExitStack() as stack:
        runtime = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='luma-capture-')))
        sender, receiver = channel(stack)
        controller, supervisor = channel(stack)
        logind, monitor = channel(stack)
        token, source = secrets.token_hex(24), secrets.token_hex(16)
        (runtime/'control.token').write_text(token)
        env = dict(PATH='/usr/bin:/bin', HOME=str(runtime), XDG_RUNTIME_DIR=str(runtime),
                   LD_LIBRARY_PATH=os.environ.get('LD_LIBRARY_PATH', ''), LIBGL_ALWAYS_SOFTWARE='1',
                   LP_NUM_THREADS='2', LUMA_HEADLESS='1', LUMA_HEADLESS_CURSOR='1',
                   LUMA_HEADLESS_FRAME_FD=str(sender.fileno()), LUMA_HEADLESS_RECOVERY_FD=str(controller.fileno()),
                   LUMA_LOGIND_LOCK_FD=str(logind.fileno()), LUMA_SESSION_LOCKER='/bin/false',
                   LUMA_REMOTE_INPUT_SOURCE=source, LUMA_REMOTE_INPUT_SUPERVISED='1',
                   LUMA_REMOTE_INPUT_DELIVERY='control', LUMA_CONTROL_TOKEN=token, LUMA_CONTROL_DIAGNOSTICS='0')
        output = stack.enter_context((report/'compositor.log').open('wb'))
        core = subprocess.Popen([binary], env=env, cwd=runtime, stdout=output, stderr=output,
                                pass_fds=(sender.fileno(), controller.fileno(), logind.fileno()))
        try:
            sender.close()
            controller.close()
            logind.close()
            return exercise(stack, runtime, core, receiver, (source, supervisor), monitor,
                            retire_pull=retire_pull)
        finally:
            if core.poll() is None:
                core.terminate()
            try:
                core.wait(timeout=3)
            except subprocess.TimeoutExpired:
                core.kill()
                core.wait()
                raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--profile', choices=('debug', 'release'), default='release')
    group.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--retire-pull', action='store_true',
                        help='Check cancellation and subsequent damage on a Core that supports D')
    args = parser.parse_args()
    if not __debug__:
        parser.error('verification requires assertions')
    root = ROOT/'.local/verification'
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    report = Path(tempfile.mkdtemp(prefix='capture-channel-', dir=root))
    print(report, flush=True)
    product = ROOT
    result = dict(passed=False, gpu_validation=False)
    if args.installed_bundle:
        from releasectl import Releases
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, manifest = releases.validate(name)
        result.update(commit=manifest['commit'], payload_sha256=manifest['payload']['sha256'])
    binary = product/'target'/args.profile/'luma-compositor'
    try:
        result['core_sha256'] = hashlib.sha256(binary.read_bytes()).hexdigest()
        result.update(run(binary, report, retire_pull=args.retire_pull))
        if args.installed_bundle:
            assert releases.validate(name) == (product, manifest)
            result['sealed_after_run'] = True
        result['passed'] = True
    finally:
        (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
