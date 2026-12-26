#!/usr/bin/env python3
"""Check live xdg roles across unmap, parent destruction and worker disconnect."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile

from application_model import process_start
from control_client import ControlClient
from validation import wait
from validation_launch import build_fixture

ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def launch(binary, log, env, *, stdin=subprocess.DEVNULL):
    with log.open('xb') as stream:
        child = subprocess.Popen([binary], env=env, stdin=stdin, stdout=stream, stderr=subprocess.STDOUT)
    try:
        yield child
    finally:
        if child.poll() is None:
            child.terminate()
        child.wait(timeout=5)
        if child.stdin:
            child.stdin.close()


def exercise(runtime, client, capability, result, control, worker):
    sequence = 0

    def command(line):
        nonlocal sequence
        sequence += 1
        client.stdin.write((line+'\n').encode())
        client.stdin.flush()
        wait(lambda: json.loads((runtime/'client.json').read_text())['sequence'] == sequence, line)

    def state():
        return control.state()['state']

    def windows():
        rows = state()['windows']
        indexed = {row['id']: row for row in rows}
        assert len(rows) == len(indexed), 'duplicate window in the control snapshot'
        return indexed

    def register(peer):
        reply = peer.request('worker_register', core_epoch=peer.epoch, bootstrap_capability=capability,
                             service_incarnation=secrets.token_hex(16))
        assert reply['status'] == 'accepted', reply.get('reason')
        return reply['worker_generation']

    def claim(peer, generation, row):
        reply = peer.request('worker_bind_native_window_owner', worker_generation=generation,
                             window=str(row['id']), client_generation=row['client_generation'],
                             pid=client.pid, start_ticks=str(process_start(client.pid)),
                             process_handle_generation='1')
        assert reply['status'] == 'accepted', reply.get('reason')
        return reply['owner_binding']

    generation = register(worker)

    def admitted(index):
        title = f'Luma Protocol {index}'
        row = wait(lambda: next((w for w in windows().values() if w['title'] == title
                                and w['mapped'] and w['buffer'] and w['buffer']['width']), None), title)
        binding = claim(worker, generation, row)
        wait(lambda: windows()[row['id']]['visible'], 'admitted '+title)
        return row['id'], binding

    root, old_binding = admitted(0)
    command('create 1 0 0')
    middle, _ = admitted(1)
    command('create 2 1 1')
    leaf, _ = admitted(2)
    rows = windows()
    assert rows[middle]['parent'] == root and rows[leaf]['parent'] == middle
    original = rows[middle]
    command('hide 1')
    rows = windows()
    assert not any(rows[middle][key] for key in ('mapped', 'visible', 'active', 'minimized', 'restoring', 'parent'))
    assert rows[leaf]['parent'] == root
    command('show 1 0 0')
    wait(lambda: windows()[middle]['visible'], 'remap the original role')
    rows = windows()
    assert all(rows[middle][key] == original[key] for key in ('client_generation', 'window_generation', 'workspace'))
    assert rows[leaf]['parent'] == root
    result['checks'].append('unmap preserves the role and transfers its child without reviving the old relation')

    command('parent 2 1')
    assert windows()[leaf]['parent'] == middle
    command('destroy 1')
    rows = windows()
    assert middle not in rows and rows[leaf]['parent'] == root
    command('create 1 0 0')
    replacement, _ = admitted(1)
    assert replacement != middle and windows()[leaf]['parent'] == root
    command('hide 1')
    command('destroy 1')
    assert set(windows()) == {root, leaf}
    result['checks'].append('destroying the reattached parent leaves no stale link or hidden replacement')

    # Only the private application authority disconnects. The Wayland client
    # and observer keep their original connections throughout the test.
    worker.close()
    wait(lambda: state()['launch_intents']['worker_generation'] is None, 'worker EOF')
    assert state()['window_owners']['verified_native_windows'] == 0
    rows = windows()
    assert set(rows) == {root, leaf} and rows[leaf]['parent'] == root
    assert all(row['mapped'] and not row['visible'] and not row['active'] for row in rows.values())
    with ControlClient(runtime) as successor:
        current = register(successor)
        assert current != generation
        new_binding = claim(successor, current, rows[root])
        assert new_binding != old_binding
        claim(successor, current, rows[leaf])
        for version, reason in ((generation, 'worker_generation_mismatch'), (current, 'native_owner_mismatch')):
            stale = successor.request('worker_retire_native_window_owner', worker_generation=version,
                                      window=str(root), client_generation=rows[root]['client_generation'],
                                      owner_binding=old_binding)
            assert stale['status'] == 'rejected' and stale['reason'] == reason
        assert state()['window_owners']['verified_native_windows'] == 2
        assert all(row['visible'] for row in windows().values())
        assert windows()[leaf]['parent'] == root
    result['checks'].append('worker loss revokes admission and stale proofs cannot retire a new binding')
    result['identities'] = dict(root=root, original_parent=middle, replacement=replacement, leaf=leaf)
    command('destroy 0')
    assert windows()[leaf]['parent'] is None
    command('destroy 2')
    assert not windows()
    result['checks'].append('unadmitted surviving roles can still detach and close')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    binary = ROOT/'target'/args.profile/'luma-compositor'
    base = Path(tempfile.mkdtemp(prefix='window-lifecycle-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    result = dict(passed=False, checks=[], compositor_sha256=hashlib.sha256(binary.read_bytes()).hexdigest())
    try:
        with tempfile.TemporaryDirectory(prefix='luma-life-') as tmp:
            runtime = Path(tmp)
            fixture, result['protocols'] = build_fixture(runtime/'build')
            capability, token = secrets.token_hex(32), secrets.token_hex(32)
            (runtime/'control.token').write_text(token)
            env = dict(HOME=tmp, XDG_RUNTIME_DIR=tmp, PATH='/usr/bin:/bin',
                       LD_LIBRARY_PATH=str(ROOT/'.local/sysroot/usr/lib/x86_64-linux-gnu'))
            core = dict(env, LUMA_CONTROL_TOKEN=token, LUMA_HEADLESS='1', LIBGL_ALWAYS_SOFTWARE='1',
                        LUMA_APPLICATION_WORKER_PID=str(os.getpid()), LUMA_APPLICATION_WORKER_CAPABILITY=capability)
            with launch(binary, base/'core.log', core) as compositor:
                wait(lambda: (runtime/'control.sock').exists() or compositor.poll() is not None, 'core starts')
                assert compositor.poll() is None
                display = next(path for path in runtime.glob('wayland-*') if path.is_socket())
                env.update(WAYLAND_DISPLAY=display.name, LUMA_MODAL_PROTOCOL_LOG=str(runtime/'client.json'))
                with launch(fixture, base/'client.log', env, stdin=subprocess.PIPE) as client, \
                        ControlClient(runtime) as control, ControlClient(runtime) as worker:
                    exercise(runtime, client, capability, result, control, worker)
        result['passed'] = True
        print(*result['checks'], sep='\n')
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
