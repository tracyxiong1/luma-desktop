#!/usr/bin/env python3
"""Drive live overview controls with native AT-SPI and authenticated pointer input."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import time

from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
common = runpy.run_path(str(ROOT/'scripts/verify-overview-accessibility.py'))
helpers = common['helpers']
overview_helpers = common['overview_helpers']
Accessibility = common['accessibility_helpers'].Accessibility

NEXT = 'Next overview window'
PREVIOUS = 'Previous overview window'
ACTIVATE = 'Activate selected overview window'
CLOSE = 'Close overview'


def exercise(desk, a11y, record):
    state, send, run = desk.state, desk.send, desk.run
    first, second = (row['id'] for row in overview_helpers.launch_probe(desk, 'wayland'))

    def active():
        return next((row['id'] for row in state()['windows'] if row['active']), None)

    def minimized():
        return next(row['minimized'] for row in state()['windows'] if row['id'] == second)

    def model():
        return state().get('overview')

    def selected(index):
        return (view := model()) and view['selection']['name'] == f'Thumbnail probe {index}'

    def reply():
        return helpers.read(run/'shell-state.json').get('preview_actions', {}).get('last') or {}

    def accepted(operation, actor):
        def matching():
            row = reply()
            return row if row.get('event') == 'reply' and row.get('actor') == actor \
                and row.get('action', {}).get('operation') == operation and row.get('consumed') else None
        result = wait(matching, f'core consumes {operation} from {actor}')
        assert result['status'] == 'accepted' and result['action']['type'] == 'overview' and not result['replayed']
        return result

    def open_panel(index):
        send('key', 'Super_L+F10')
        wait(lambda: selected(index), 'original selection appears')
        return a11y.node(NEXT, 'push button')

    def point(name):
        frame = a11y.node('Luma Overview', 'frame')
        item = a11y.node(name, 'push button')
        panel = next(row for row in state()['windows'] if row.get('shell_panel') == 'overview' and row['visible'])
        x, y, width, height = item['rect']
        frame_x, frame_y, *_ = frame['rect']
        scale = state()['outputs'][0]['scale']
        return (round((panel['x']+x-frame_x+width/2)*scale),
                round((panel['y']+y-frame_y+height/2)*scale))

    activate_window_menu(desk.control, run, second, send, operation='minimize')
    wait(minimized, 'real original second window is minimized')
    activate_window_menu(desk.control, run, first, send)
    wait(lambda: active() == first, 'first is active before opening')
    open_panel(0)

    if desk.remote:
        a11y.press(NEXT, 'push button')
        wait(lambda: reply().get('reason') == 'native_accessibility_unavailable',
             'remote session refuses the local native AT actor')
        assert selected(0) and active() == first
        send('mousemove', *point(NEXT), 'click', 1)
        wait(lambda: selected(1), 'real RFB pointer action advances the selection')
        receipt = accepted('next', 'input')
        send('mousemove', *point(ACTIVATE), 'click', 1)
        wait(lambda: model() is None and active() == second and not minimized(),
             'authenticated pointer restores the exact window')
        record('authenticated pointer controls work and the remote session denies the native AT actor',
               receipt=receipt, activation=accepted('activate', 'input'))
        return

    a11y.press(NEXT, 'push button')
    wait(lambda: selected(1), 'AT-SPI advances to the minimized window')
    first_reply = accepted('next', 'native_accessibility')
    a11y.press(PREVIOUS, 'push button')
    wait(lambda: selected(0) and active() == first, 'AT-SPI returns to the original selection without activating it')
    record('native AT-SPI selects in both directions with focus preserved',
           next=first_reply, previous=accepted('previous', 'native_accessibility'))

    original = model()['revision']
    send('mousemove', *point(ACTIVATE), 'mousedown', 1)
    wait(lambda: helpers.read(run/'shell-state.json').get('preview_actions', {}).get('pending') == 1,
         'native panel holds the original press receipt')
    send('key', 'Tab', 'Tab')
    wait(lambda: selected(0) and model()['revision'] != original,
         'keyboard leaves and returns to the original title at a new revision')
    send('mouseup', 1)
    wait(lambda: reply().get('reason') == 'overview_changed', 'release retires the old revision')
    assert selected(0) and active() == first
    record('selection round trip invalidates the old physical activation gesture', stale=reply())

    a11y.press(NEXT, 'push button')
    wait(lambda: selected(1), 'AT-SPI selects the minimized window again')
    a11y.press(ACTIVATE, 'push button')
    wait(lambda: model() is None and active() == second and not minimized(),
         'AT-SPI uses real focus authority to restore the selected window')
    record('native AT-SPI activates and restores the selected window',
           activation=accepted('activate', 'native_accessibility'))

    open_panel(1)
    a11y.press(CLOSE, 'push button')
    wait(lambda: model() is None and active() == second, 'AT closes overview while the original remains active')
    record('native AT-SPI closes overview with focus preserved', closure=accepted('cancel', 'native_accessibility'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'overview-actions-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    sources = [Path(__file__), *[ROOT/'shell'/name for name in ('OverviewStatus.qml', 'Shell.qml', 'main.py', 'switcher_actions.py')],
               *[ROOT/'scripts'/name for name in ('verify-overview-accessibility.py', 'verify-window-overview.py',
                 'verify-session-profile.py', 'verify-shell-accessibility.py', 'validation_remote.py')],
               ROOT/'tests/clients/atspi_probe.py', *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    result = dict(passed=False, checks=[], remote=args.remote_input, source_sha256={
        str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in sources})

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original = [path_identity(path) for path in references]
    try:
        with helpers.launch(run, home, base/'profile', remote=args.remote_input,
                            extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (process, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                desk = helpers.Desktop(run, session, control, remote)
                a11y = Accessibility(session, run)
                try:
                    wait(lambda: a11y.request('locate'), 'native Qt AT-SPI registration')
                    exercise(desk, a11y, record)
                finally:
                    a11y.close()
                    if remote:
                        remote.close(control)
        assert process.returncode == 0 and [path_identity(path) for path in references] == original
        record('the private session exits with the reference display intact')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
