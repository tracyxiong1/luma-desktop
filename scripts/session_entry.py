"""Run the service without retaining its parser allocations for the session lifetime."""
from pathlib import Path
import runpy
import sys


if __name__ == '__main__':
    # Session ownership checks use the supervisor path in /proc. Load only
    # the sibling script and keep the process ID and inherited descriptors.
    if sys.argv[1:2] != ['scripts/run-session.py']:
        raise SystemExit('Expected scripts/run-session.py')
    sys.argv.pop(0)
    runpy.run_path(str(Path(__file__).with_name('run-session.py')), run_name='__main__')
