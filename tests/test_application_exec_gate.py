"""Exercise the real registration pipes and resident multi-process launcher."""
import os
from pathlib import Path
import select
import subprocess
import sys
import unittest

GATE = Path(__file__).resolve().parents[1] / 'scripts/application_exec_gate.py'


class ApplicationExecGate(unittest.TestCase):
    def test_resident_launcher_keeps_orphan_ancestry_across_exec(self):
        # The application host detaches its editor and exits. The resident
        # wrapper waits for an explicit acknowledgment after reparenting.
        component = """
import os, time
host = os.getpid()
if os.fork():
    os._exit(0)
os.setsid()
deadline = time.monotonic() + 3
while os.getppid() == host and time.monotonic() < deadline:
    time.sleep(.001)
print(os.getppid(), flush=True)
"""
        go, send = os.pipe()
        receive, status = os.pipe()
        with os.fdopen(send, 'wb', buffering=0) as registration, os.fdopen(receive, 'rb') as result:
            try:
                process = subprocess.Popen([
                    sys.executable, GATE, '--go-fd', str(go), '--status-fd', str(status),
                    '--adopt-components', '--', '/bin/bash', '-c',
                    '"$1" -c "$2"; read -t 5 -r done', 'launcher', sys.executable, component,
                ], pass_fds=(go, status), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            finally:
                os.close(go)
                os.close(status)
            with process:
                try:
                    registration.write(b'GO\n')
                    self.assertTrue(select.select([result], [], [], 5)[0])
                    self.assertEqual(result.read(), b'')
                    self.assertTrue(select.select([process.stdout], [], [], 5)[0])
                    self.assertEqual(process.stdout.readline(), f'{process.pid}\n'.encode())
                finally:
                    process.communicate(b'done\n', timeout=6)
                self.assertEqual(process.returncode, 0)
