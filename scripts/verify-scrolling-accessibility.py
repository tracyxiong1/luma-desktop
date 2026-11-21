#!/usr/bin/env python3
"""Exercise the Settings scrolling preference with real keyboard input, AT-SPI and Orca."""
import argparse
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import runpy
import tempfile

from control_client import ControlClient
from validation import path_identity, wait
from validation_orca import OrcaSpeech
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
SCROLLING = runpy.run_path(str(ROOT/'scripts/verify-reverse-scrolling.py'))
SESSION = SCROLLING['SESSION']
PREFERENCE = 'Reverse scrolling'
ROLE = 'check box'
SAVE_FAILURE = 'Could not save the scrolling preference.'
RETRY = 'Retry saving the scrolling preference'


def exercise(desk, profile, actor, speech, record):
    resize = (desk.remote.configure_output(640, 480, 1.25) if desk.remote else
              desk.control.request('configure_output', width=640, height=480, scale=1.25))
    assert resize['status'] == 'accepted'
    wait(lambda: desk.state()['outputs'][0]['configuration_id'] == resize['configuration_id'],
         'narrow fractional output')
    record('Orca starts speech synthesis', speech=speech.start())
    before_search = speech.checkpoint()
    settings = SCROLLING['open_mouse'](desk, False)
    wait(lambda: actor.request('retarget', pid=settings['pid']), 'Settings AT-SPI registration')
    actor.node('Mouse and Trackpad', 'heading')
    original = actor.node(PREFERENCE, ROLE, focused=True)
    assert 'checked' not in original['states']
    assert 'horizontal and vertical scrolling' in original['description']
    ui = SCROLLING['view'](desk)['ui']
    checkbox, viewport = ui['mouse']['reverse'], ui['viewport']
    assert viewport['y'] <= checkbox['y'] <= checkbox['y'] + checkbox['height'] <= viewport['y'] + viewport['height']
    record('search focuses the named checkbox with its description', speech=speech.hear(before_search, PREFERENCE))

    def preference(checked, storage='saved'):
        wait(lambda: (s := desk.state()['scrolling'])['reversed'] is checked
             and s['storage']['status'] == storage, 'compositor confirms scrolling and persistence')
        node = wait(lambda: node if (node := actor.find(PREFERENCE, ROLE))
                    and ('checked' in node['states']) == checked and 'focused' in node['states'] else None,
                    'the focused checkbox exposes its updated checked state')
        assert node['path'] == original['path']
        return node

    saved = profile/'config'/SCROLLING['PREF']
    checkpoint = speech.checkpoint()
    desk.send('key', 'space')
    preference(True)
    assert json.loads(saved.read_bytes()) is True
    spoken = speech.hear(checkpoint, 'checked')
    assert spoken['text'].strip() == 'checked', spoken
    record('the keyboard updates the focused checkbox and Orca reads its new state', speech=spoken)

    saved.unlink()
    saved.mkdir()
    checkpoint = speech.checkpoint()
    SCROLLING['choose'](desk, False, storage='write_failed')
    preference(False, 'write_failed')
    actor.node(SAVE_FAILURE, 'label')
    record('the live choice is reflected even when writing fails')
    record('Orca speaks the actual storage failure', speech=speech.hear(checkpoint, SAVE_FAILURE))
    notice = actor.node(SAVE_FAILURE, 'notification')
    assert 'focusable' not in notice['states']

    desk.send('key', 'Tab')
    actor.node(RETRY, 'push button', focused=True)
    saved.rmdir()
    if desk.remote:
        desk.send('key', 'space')
    else:
        actor.press(RETRY, 'push button')
    preference(False)
    assert json.loads(saved.read_bytes()) is False
    wait(lambda: not actor.find(SAVE_FAILURE), 'the resolved failure is no longer exposed')
    assert not actor.find(RETRY, 'push button')
    assert desk.window(SCROLLING['APP'])['id'] == settings['id']
    record('retry saves the same choice, returns focus and withdraws the notification',
           input='RFB keyboard' if desk.remote else 'AT-SPI action')

    if desk.remote:
        desk.send('key', 'space')
    else:
        actor.press(PREFERENCE, ROLE)
    preference(True)
    assert json.loads(saved.read_bytes()) is True
    record('the original checkbox remains operable after recovery')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--orca-runtime', type=Path, required=True)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='scrolling-accessibility-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run, profile = base/'home', base/'live', base/'profile'
    home.mkdir(mode=0o700)
    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identity = [path_identity(path) for path in reference]
    sources = [Path(__file__), *[ROOT/name for name in (
        'settings/Mouse.qml', 'settings/main.py', 'settings/Displays.qml',
        'scripts/verify-reverse-scrolling.py', 'scripts/verify-session-profile.py',
        'scripts/verify-shell-accessibility.py', 'scripts/validation_orca.py', 'tests/clients/atspi_probe.py')]]
    result = dict(passed=False, remote=args.remote_input, checks=[], source_sha256={
        str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sources})

    def record(name, **details):
        result['checks'].append(dict(name=name, **details))
        print(name, flush=True)

    actor_class = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
    flags = () if args.remote_input else ('--max-output-size', '3200x2400')
    try:
        with SESSION['launch'](run, home, profile, remote=args.remote_input, demo=False, extra_args=flags,
                               extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (supervisor, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control, ExitStack() as stack:
                seat = RemoteInput(session, run, control) if args.remote_input else None
                if seat:
                    stack.callback(seat.close, control)
                actor = actor_class(session, run)
                stack.callback(actor.close)
                speech = OrcaSpeech(args.orca_runtime, session, run)
                try:
                    exercise(SESSION['Desktop'](run, session, control, seat), profile, actor, speech, record)
                finally:
                    result['orca_cleanup'] = speech.close()
        assert supervisor.returncode == 0 and result['orca_cleanup']
        assert [path_identity(path) for path in reference] == identity
        record('private processes clean up and preserve the reference display')
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error) or repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
