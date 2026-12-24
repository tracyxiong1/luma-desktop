#!/usr/bin/env python3
"""Verify a desktop shuts down even when its test driver skips cleanup."""
import argparse
import os
from pathlib import Path
import runpy
import tempfile

from validation import wait

profile = runpy.run_path(str(Path(__file__).with_name('verify-session-profile.py')))
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
args = parser.parse_args()
launch = profile['launch']
root = profile['ROOT']
if args.installed_bundle:
    root, _, launch = profile['installed_launch'](*args.installed_bundle)
base = Path(tempfile.mkdtemp(dir=profile['ROOT']/'.local/verification', prefix='verifier-exit-'))
print(base, flush=True)
for mode in ('abrupt', 'normal'):
    run = base/mode
    home = base/f'{mode}-home'
    home.mkdir(mode=0o700)
    pid = os.fork()
    if not pid:
        with launch(run, home, None, demo=False, remote=True,
                    extra_args=['--headless', '--desktop-preview', '--profile', 'release']):
            if mode == 'abrupt':
                os._exit(0)
        os._exit(0)
    assert os.waitpid(pid, 0)[1] == 0
    def stopped():
        return profile['read'](run/'session.json').get('session_status') == 'stopped'

    try:
        wait(stopped, f'{mode} shutdown', 20)
    except AssertionError:
        # Do not leave an orphan behind when exercising an older launcher.
        profile['command'](run, 'stop', session_root=root)
        wait(stopped, f'{mode} cleanup after failure', 20)
        raise
    state = profile['read'](run/'session.json')
    assert (state.get('session_stop_reason') == 'verifier_exited') == (mode == 'abrupt')
    print(mode, state['session_status'], flush=True)
