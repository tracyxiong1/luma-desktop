#!/usr/bin/env python3
"""Verify a desktop shuts down even when its test driver skips cleanup."""
import os
from pathlib import Path
import runpy
import tempfile

from validation import wait

profile = runpy.run_path(str(Path(__file__).with_name('verify-session-profile.py')))
base = Path(tempfile.mkdtemp(dir=profile['ROOT']/'.local/verification', prefix='verifier-exit-'))
print(base, flush=True)
for mode in ('abrupt', 'normal'):
    run = base/mode
    home = base/f'{mode}-home'
    home.mkdir(mode=0o700)
    pid = os.fork()
    if not pid:
        with profile['launch'](run, home, None, demo=False, remote=True,
                               extra_args=['--headless', '--desktop-preview', '--profile', 'release']):
            if mode == 'abrupt':
                os._exit(0)
        os._exit(0)
    assert os.waitpid(pid, 0)[1] == 0
    wait(lambda: profile['read'](run/'session.json').get('session_status') == 'stopped',
         f'{mode} shutdown', 20)
    state = profile['read'](run/'session.json')
    assert (state.get('session_stop_reason') == 'verifier_exited') == (mode == 'abrupt')
    print(mode, state['session_status'], flush=True)
