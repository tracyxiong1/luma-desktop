#!/usr/bin/env python3
"""Verify real owned backend cleanup before the session manifest exists."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import textwrap
import time

from display_lease import (DisplayLease, wait_xserver, snapshot_xserver_paths,
                           cleanup_xserver_paths)

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--baseline-ref', help='optional local Git revision for the previous launcher')
    args = parser.parse_args()
    run = args.output_dir.resolve()
    run.mkdir(parents=True, exist_ok=False, mode=0o700)
    names = ['scripts/display_lease.py', 'scripts/run-session.py',
             'scripts/verify-backend-display-cleanup.py']
    sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
    result = dict(passed=False, checks=[], source_sha256={n: sha(ROOT/n) for n in names})

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    def injected(label, source):
        directory = run/label
        directory.mkdir(mode=0o700)
        proof_path = directory/'owned-server.json'
        hook = '''        from display_lease import snapshot_xserver_paths as observe_backend
        observed = observe_backend(xvfb, display)
        observed['runtime'] = str(runtime)
        xvfb.kill()
        observed['server_exit'] = xvfb.wait()
        assert observed['server_exit'] == -signal.SIGKILL
        Path(PROOF_PATH).write_text(json.dumps(observed, indent=2) + '\\n')
        raise RuntimeError('intentional pre-manifest backend SIGKILL')
'''.replace('PROOF_PATH', repr(str(proof_path)))
        source = source.replace('ROOT = Path(__file__).resolve().parents[1]', 'ROOT = Path('+repr(str(ROOT))+')')
        anchors = [line for line in source.splitlines(keepends=True)
                   if line.strip() == "host_keyboard = {'schema': 1, 'status': 'disabled_remote'}"]
        assert len(anchors) == 1
        anchor = anchors[0]
        indentation = anchor[:len(anchor)-len(anchor.lstrip())]
        source = source.replace(anchor, textwrap.indent(textwrap.dedent(hook), indentation)+anchor)
        launcher = directory/'launcher.py'
        launcher.write_text(source)
        session = directory/'session'
        with (directory/'launcher.log').open('wb') as log:
            process = subprocess.Popen(['dbus-run-session', '--', '/usr/bin/python3', str(launcher),
                '--output-dir', str(session)], env=dict(os.environ, PYTHONPATH=str(ROOT/'scripts')),
                cwd=ROOT, stdout=log, stderr=log, start_new_session=True)
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=10)
                raise RuntimeError('fault-injection launcher did not terminate')
        assert process.returncode == 1 and proof_path.exists()
        proof = json.loads(proof_path.read_text())
        assert proof['server_exit'] == -signal.SIGKILL
        remaining = [name for name in proof['files'] if Path(name).exists()]
        assert not (session/'session.json').exists() and not Path(proof['runtime']).exists()
        observation = dict(launcher_exit=process.returncode, proof=proof,
                           remaining_paths_before_verifier_cleanup=remaining)
        # The original PID was recorded while alive, then SIGKILLed and reaped
        # by the private launcher. This narrow adapter supplies its terminal
        # identity; cleanup still verifies every captured pathname and inode.
        class ExitedServer:
            pid = proof['server_pid']
            returncode = proof['server_exit']
            def poll(self):
                return self.returncode
        observation['verifier_cleanup'] = cleanup_xserver_paths(ExitedServer(), proof)
        (directory/'result.json').write_text(json.dumps(observation, indent=2)+'\n')
        return observation

    try:
        if args.baseline_ref:
            old = subprocess.check_output(['git', 'show', args.baseline_ref+':scripts/run-session.py'],
                                          cwd=ROOT, text=True)
            baseline = injected('baseline', old)
            assert len(baseline['remaining_paths_before_verifier_cleanup']) == 2
            result['baseline'] = dict(baseline, cleanup_invariant_passed=False)
            record('previous launcher actually leaves both owned paths after pre-manifest SIGKILL')
        fixed = injected('fixed', (ROOT/'scripts/run-session.py').read_text())
        assert not fixed['remaining_paths_before_verifier_cleanup']
        with DisplayLease(fixed['proof']['display'], fixed['proof']['display']+1):
            pass
        result['fixed'] = fixed
        record('product launcher removes captured backend paths after pre-manifest SIGKILL')

        auth = run/'Xauthority'
        auth.touch(mode=0o600)
        with DisplayLease(100, 200) as lease:
            display = f':{lease.number}'
            subprocess.run(['xauth', '-f', str(auth), 'add', display, '.', secrets.token_hex(16)],
                           check=True, capture_output=True)
            with (run/'guard-server.log').open('wb') as log:
                server = subprocess.Popen(['Xvfb', display, '-screen', '0', '640x480x24',
                    '-nolisten', 'tcp', '-auth', str(auth), '-noreset'],
                    stdout=log, stderr=log, pass_fds=(lease.fd,))
            snapshot = None
            held_fd = None
            replacement = None
            replacement_identity = None
            try:
                wait_xserver(server, lease.number)
                snapshot = snapshot_xserver_paths(server, lease.number)
                try:
                    cleanup_xserver_paths(server, snapshot)
                    raise AssertionError('live server cleanup accepted')
                except RuntimeError as error:
                    assert str(error) == 'Cannot clean paths of a live backend'
                assert all(Path(name).exists() for name in snapshot['files']) and server.poll() is None
                record('live backend cleanup is refused without removing either path')
                server.kill()
                server.wait(timeout=5)
                replacement = Path(f'/tmp/.X{lease.number}-lock')
                held_fd = os.open(replacement, os.O_RDONLY | os.O_NOFOLLOW)
                replacement.unlink()
                replacement.write_text(str(server.pid)+'\n')
                replacement.chmod(0o600)
                info = replacement.lstat()
                replacement_identity = (info.st_dev, info.st_ino, info.st_uid)
                assert replacement.stat().st_ino != snapshot['files'][str(replacement)][1]
                cleanup = cleanup_xserver_paths(server, snapshot)
                assert cleanup['preserved'] == [str(replacement)] and replacement.exists()
                assert not Path(f'/tmp/.X11-unix/X{lease.number}').exists()
                record('replacement inode at the original lock path is preserved', cleanup=cleanup)
            finally:
                if server.poll() is None:
                    server.terminate()
                    server.wait(timeout=5)
                if replacement and replacement.exists():
                    # This replacement was made by this verifier while retaining
                    # the old inode and the display lease, never a foreign path.
                    info = replacement.lstat()
                    if (info.st_dev, info.st_ino, info.st_uid) == replacement_identity:
                        replacement.unlink()
                if held_fd is not None:
                    os.close(held_fd)
                if snapshot:
                    cleanup_xserver_paths(server, snapshot)
                auth.unlink(missing_ok=True)
        result['passed'] = True
    finally:
        result['source_sha256_after'] = {n: sha(ROOT/n) for n in names}
        result['sources_unchanged'] = result['source_sha256'] == result['source_sha256_after']
        result['passed'] = result['passed'] and result['sources_unchanged']
        (run/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
