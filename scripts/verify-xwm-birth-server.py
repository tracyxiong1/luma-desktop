#!/usr/bin/env python3
"""Run explicit private Smithay birth tests on separately leased Xvfb servers."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import time

from display_lease import DisplayLease, wait_xserver

TESTS = {
    'initial-create-map': 'real_initial_create_map_same_xid_replacement',
    'late-serial': 'real_delayed_serial_payload_cannot_admit_replacement_birth',
}
RETIRED_METADATA = 'real_retired_window_metadata_errors_stay_with_the_query'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--case', choices=(*TESTS, 'retired-metadata'))
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    listing = subprocess.run([str(binary), '--list'], capture_output=True, text=True,
                             check=True).stdout
    cases = TESTS
    if args.case:
        available = {**TESTS, 'retired-metadata': RETIRED_METADATA}
        cases = {args.case: available[args.case]}
    tests = {name: 'xwayland::xwm::fence::real_server_tests::' + test
             for name, test in cases.items()}
    for test in tests.values():
        if test + ': test' not in listing:
            raise RuntimeError('selected ELF is missing required test: ' + test)
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    results = []
    for label, test in tests.items():
        run = args.output.resolve() / label
        run.mkdir(mode=0o700)
        auth = run / 'Xauthority'
        auth.touch(mode=0o600)
        with DisplayLease(100, 200) as lease:
            display = f':{lease.number}'
            server = None
            item = dict(label=label, test=test, binary=str(binary), binary_sha256=digest)
            try:
                subprocess.run(['xauth', '-f', str(auth), 'add', display,
                                'MIT-MAGIC-COOKIE-1', secrets.token_hex(16)],
                               check=True, capture_output=True)
                with (run / 'xvfb.log').open('xb') as log:
                    server = subprocess.Popen(
                        ['Xvfb', display, '-screen', '0', '640x480x24', '-nolisten',
                         'tcp', '-auth', str(auth), '-noreset'], stdout=log,
                        stderr=subprocess.STDOUT, pass_fds=(lease.fd,))
                item.update(server_pid=server.pid, display=display)
                wait_xserver(server, lease.number)
                env = dict(os.environ, XAUTHORITY=str(auth),
                           LUMA_XWM_FENCE_TEST_DISPLAY=display,
                           LUMA_XWM_FENCE_TEST_SERVER_PID=str(server.pid))
                started = time.monotonic_ns()
                with (run / 'test.log').open('xb') as log:
                    result = subprocess.run(
                        [str(binary), '--exact', test, '--ignored', '--nocapture',
                         '--test-threads=1'], env=env, stdout=log,
                        stderr=subprocess.STDOUT, timeout=30)
                output = (run / 'test.log').read_text()
                item.update(exit_code=result.returncode,
                            duration_ns=time.monotonic_ns() - started,
                            passed=result.returncode == 0 and
                            'test result: ok. 1 passed; 0 failed' in output)
            except Exception as error:
                item.update(passed=False, error=repr(error))
            finally:
                if server is not None:
                    if server.poll() is None:
                        server.send_signal(signal.SIGCONT)
                        server.terminate()
                    try:
                        server.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        server.kill()
                        server.wait()
                    item.update(server_exit=server.returncode, server_reaped=True)
                auth.unlink(missing_ok=True)
                item['auth_removed'] = not auth.exists()
                (run / 'result.json').write_text(json.dumps(item, indent=2) + '\n')
                results.append(item)
                (args.output / 'results.json').write_text(json.dumps(results, indent=2) + '\n')
                print(json.dumps(item), flush=True)
        if not item['passed']:
            return 1
    if hashlib.sha256(binary.read_bytes()).hexdigest() != digest:
        raise RuntimeError('test ELF changed during execution')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
