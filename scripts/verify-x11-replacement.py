#!/usr/bin/env python3
"""Delay worker registration after XRes admission of a clicked setup window's successor."""
from pathlib import Path
import tempfile
import time

from validation import verifier_session_env, wait
from validation_apps import ROOT, desktop, launch

FIXTURE = ROOT/'tests/clients/x11_replacement.py'


def check(base, case):
    gate = base/'gate'
    gate.mkdir()
    command = ['/usr/bin/python3', '-B', str(FIXTURE)]
    with desktop(base, x11=True, launcher=[*command, 'session', str(gate)],
                 extra_env=verifier_session_env({})) as (desk, _):
        def find(title):
            return next((w for w in desk.state()['windows'] if w['title'] == title and w['visible']
                         and w['buffer'] and w['x11_owner']), None)

        launch(desk, [*command, 'client', case])
        setup = wait(lambda: (w := find('Setup')) and w['active'] and w['launch_instance_generation'] and w,
                     'bound active setup window')
        (gate/'arm').touch()
        desk.click(setup, dict(x=100, y=80, width=10, height=10))
        released = time.monotonic()
        try:
            editor = wait(lambda: find('Editor'), 'verified editor after setup closes')
            wait((gate/str(editor['id'])).exists, 'worker holds this exact editor binding')
            assert not find('Setup') and not editor['active'] and not editor['launch_instance_generation']
            assert editor['x11_owner']['pid'] == setup['x11_owner']['pid']
            if case == 'interrupted':
                desk.send('key', 'Super_L+F6')
                wait(lambda: desk.state()['dock_keyboard']['active'], 'new input goes to Dock')
                desk.send('key', 'Escape')
                wait(lambda: not desk.state()['dock_keyboard']['active'], 'Dock keyboard released')
            # Cross the click deadline, or both deadlines in the expiry case.
            deadline = released + (2.1 if case == 'expired' else 1.1)
            time.sleep(max(0, deadline - time.monotonic()))
            assert not find('Editor')['active']
        finally:
            (gate/'release').touch()
        result = wait(lambda: (w := find('Editor')) and w['launch_instance_generation'] and w,
                      'the same worker registers the editor')
        assert result['id'] == editor['id'] and result['x11_owner'] == editor['x11_owner']
        assert result['launch_instance_generation'] == setup['launch_instance_generation']
        assert result['active'] == (case == 'delayed'), case
        if result['active']:
            desk.send('key', 'x')
            wait(lambda: list((desk.run/'applications').glob('*/typed')), 'key reached the editor')


if __name__ == '__main__':
    parent = ROOT/'.local/verification'
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    for scenario in ('delayed', 'interrupted', 'expired', 'late'):
        with tempfile.TemporaryDirectory(dir=parent, prefix='x11-replacement-') as folder:
            check(Path(folder), scenario)
        print('passed', scenario, flush=True)
