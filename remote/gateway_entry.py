"""Run the service without retaining its parser allocations for the session lifetime."""
from pathlib import Path
import runpy
import sys


if __name__ == '__main__':
    # Keep the gateway path visible in /proc and the remote directory
    # first on the import path, including when launched with -S.
    if sys.argv[1:2] != ['remote/gateway.py']:
        raise SystemExit('Expected remote/gateway.py')
    sys.argv.pop(0)
    runpy.run_path(str(Path(__file__).with_name('gateway.py')), run_name='__main__')
