#!/usr/bin/env python3
"""Exercise selection and middle-button paste in an isolated mixed Wayland/X11 session."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import time

from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput
from x11_selection_client import X11Selection


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('workspace_validation', ROOT/'scripts/verify-workspace-profile.py')
workspace = importlib.util.module_from_spec(spec)
spec.loader.exec_module(workspace)
helpers = workspace.helpers
GTK = {'gtk': 'Luma GTK Probe', 'x11': 'Luma X11 Probe'}


def exercise(desk, record):
    control, run, session = desk.control, desk.run, desk.session

    def named(title):
        return next((w for w in desk.state()['windows'] if w['title'] == title and w['mapped'] and w['buffer']), None)

    def activate(title):
        window = wait(lambda: named(title), 'actual window is mapped: ' + title)
        activate_window_menu(control, run, window['id'], desk.send)
        return window

    def click(kind, button=1):
        window = wait(lambda: named(GTK[kind]), 'live entry: ' + kind)
        geometry = wait(lambda: entry if (entry := helpers.read(run/f'{kind}-geometry.json')).get('entry') else None,
                        'actual GTK entry geometry')
        x, y, width, height = geometry['entry']
        offset = window['geometry_offset']
        desk.send('mousemove', round(window['x'] - offset['x'] + x + width / 2),
                  round(window['y'] - offset['y'] + y + height / 2), 'click', button)

    def text(kind, expected):
        return wait(lambda: helpers.read(run/f'{kind}-state.json').get('text') == expected,
                    f'{kind} contains {expected!r}')

    def enter(kind, content):
        activate(GTK[kind])
        click(kind)
        desk.send('key', 'ctrl+a', 'BackSpace')
        if content:
            desk.send('type', '--clearmodifiers', '--', content)
        text(kind, content)

    def select_all():
        before = control.request('metrics')['primary_generation']
        desk.send('key', 'ctrl+a')
        wait(lambda: control.request('metrics')['primary_generation'] > before,
             'the actual toolkit publishes the primary selection')

    source = wait(lambda: named(GTK['gtk']), 'native GTK is visible')
    notes = wait(lambda: named('Luma Notes'), 'native Qt Notes is visible')
    legacy = wait(lambda: named(GTK['x11']), 'XWayland GTK is visible')
    assert source['backend'] == notes['backend'] == 'wayland' and legacy['backend'] == 'x11'

    enter('gtk', 'explicit-clipboard')
    generation = control.request('metrics')['clipboard_generation']
    desk.send('key', 'ctrl+a', 'ctrl+c')
    clipboard = wait(lambda: n if (n := control.request('metrics')['clipboard_generation']) > generation else None,
                     'native Ctrl+C creates the explicit clipboard')
    enter('gtk', 'native-primary-text')
    select_all()
    assert control.request('metrics')['clipboard_generation'] == clipboard
    raw = X11Selection(session['xwayland_display'], session['xwayland_authority'])
    try:
        owner = wait(lambda: raw.owner('PRIMARY'), 'the XWM publishes native primary as a distinct X11 owner')
        requester = raw.create('Unfocused primary requester')
        raw.convert(requester, 'UTF8_STRING', 'PRIMARY')
        denial = wait(lambda: raw.take(31, lambda e: e.requestor == requester and e.selection == raw.atom('PRIMARY')),
                      'unfocused X11 request finishes')
        assert denial.property == 0 and raw.owner('PRIMARY') == owner
    finally:
        raw.close()
    record('the XWayland proxy denies an unfocused PRIMARY transfer and leaves the explicit clipboard independent')

    activate('Luma Notes')
    window = named('Luma Notes')
    desk.send('mousemove', window['x'] + 126, window['y'] + 180, 'click', 2)
    input_log = run/'input.txt'
    wait(lambda: input_log.is_file() and input_log.read_text() == 'native-primary-text',
         'native Qt Notes receives GTK PRIMARY via middle button')
    record('real middle click transfers native GTK PRIMARY into the original Qt Notes window')

    activate(GTK['x11'])
    click('x11', 2)
    text('x11', 'native-primary-text')
    click('x11')
    desk.send('key', 'ctrl+a', 'ctrl+v')
    text('x11', 'explicit-clipboard')
    assert control.request('metrics')['clipboard_generation'] == clipboard
    record('real XWayland GTK gets different contents from middle click and Ctrl+V')

    for value in ('first-replacement-primary', 'second-replacement-primary'):
        enter('x11', '')
        enter('gtk', value)
        select_all()
        activate(GTK['x11'])
        click('x11', 2)
        text('x11', value)
        assert (named(GTK['x11'])['id'], named(GTK['x11'])['pid']) == (legacy['id'], legacy['pid'])
        assert control.request('metrics')['clipboard_generation'] == clipboard
    record('the same XWayland GTK editor pastes two replacements with the clipboard unchanged')

    enter('gtk', '')
    enter('x11', 'from-xwayland-primary')
    select_all()
    activate(GTK['gtk'])
    click('gtk', 2)
    text('gtk', 'from-xwayland-primary')
    assert control.request('metrics')['clipboard_generation'] == clipboard
    record('real XWayland GTK PRIMARY reaches a native GTK middle click without writing CLIPBOARD')

    enter('gtk', '')
    activate(GTK['x11'])
    click('x11')
    desk.send('key', 'End')
    select_all()
    before_exit = control.request('metrics')['primary_generation']
    pid = os.pidfd_open(session['xwayland_pid'])
    try:
        signal.pidfd_send_signal(pid, signal.SIGKILL)
    finally:
        os.close(pid)
    wait(lambda: desk.state()['xwayland_display'] is None
         and control.request('metrics')['primary_generation'] > before_exit,
         'XWayland disconnect clears only the departed primary owner')
    activate(GTK['gtk'])
    click('gtk', 2)
    text('gtk', '')
    desk.send('key', 'ctrl+v')
    text('gtk', 'explicit-clipboard')
    assert named(GTK['gtk'])['id'] == source['id'] and named('Luma Notes')['id'] == notes['id']
    record('actual XWayland death clears its PRIMARY while the same native window still pastes CLIPBOARD')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'primary-selection-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile, run = base/'home', base/'profile', base/'session'
    home.mkdir(parents=True, mode=0o700)
    sources = workspace.sources()
    paths = ('scripts/verify-primary-selection.py', 'scripts/x11_selection_client.py', 'scripts/x11_test_client.py',
             'scripts/control_client.py', 'scripts/verify-remote-input-integration.py', 'tests/clients/gtk_probe.py',
             'shell/Probe.qml', 'dependencies/smithay/source.json')
    paths += tuple(str(p.relative_to(ROOT)) for p in sorted((ROOT/'dependencies/smithay').glob('*.patch')))
    sources.update({name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in paths})
    result = dict(passed=False, checks=[], source_sha256=sources,
                  input_mode='authenticated RFB' if args.remote_input else 'native XTEST')
    references = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    reference_before = [path_identity(path) for path in references]
    launch = helpers.launch
    flags = ('--with-x11', '--with-gtk')
    if args.installed_bundle:
        product, bundle, launch = helpers.installed_launch(*args.installed_bundle)
        result['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
        result['installed_bundle']['payload_sha256'] = bundle['payload']['sha256']
        flags += ('--profile', bundle['profile'])

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        with launch(run, home, profile, remote=args.remote_input, extra_args=flags) as (process, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            if args.installed_bundle:
                executable = Path('/proc', str(session['compositor_pid']), 'exe')
                assert executable.resolve(strict=True) == product/'target'/bundle['profile']/'luma-compositor'
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(helpers.Desktop(run, session, control, remote), record)
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0 and [path_identity(path) for path in references] == reference_before
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
