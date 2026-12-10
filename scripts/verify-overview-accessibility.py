#!/usr/bin/env python3
"""Read the real Qt overview notification through AT-SPI and Orca."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import time

from capture import capture
from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_orca import OrcaSpeech
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT/'scripts'/f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


overview_helpers = load('verify-window-overview')
helpers = overview_helpers.helpers
accessibility_helpers = load('verify-shell-accessibility')


def exercise(desk, a11y, orca, record, dual_output, standard_announcements):
    run = desk.run
    state = desk.state
    send = desk.send

    def summary():
        return state().get('overview')

    def note_text():
        return helpers.read(run/'qt-ime.json').get('text')

    def active():
        return next((row['id'] for row in state()['windows'] if row['active']), None)

    def window(identity):
        return next(row for row in state()['windows'] if row['id'] == identity)

    def panel():
        return next((row for row in state()['windows'] if row.get('shell_panel') == 'overview' and row['visible']), None)

    def announcement_listeners():
        return [value for value in a11y.request('registered_event_types')
                if value.casefold().rstrip(':') == 'object:announcement']

    def mark():
        events = a11y.request('events')
        return (orca.checkpoint(), events[-1]['sequence'] if events else 0)

    def hear(checkpoint, name):
        speech_mark, event_mark = checkpoint
        role = 'label' if standard_announcements else 'notification'
        node = a11y.node(name, role)
        assert 'focused' not in node['states']
        if not standard_announcements:
            assert 'focusable' not in node['states']
        speech = orca.hear(speech_mark, name)
        events = [event for event in a11y.request('events', after=event_mark)
                  if event['sender'] == node['service'] and event['member'] == 'Announcement'
                  and event['path'] == node['path'] and event['args'][3] == name]
        if standard_announcements:
            assert len(events) == 1 and events[0]['args'][1] == 1, events
            assert not a11y.find(name, 'notification')
        else:
            assert not events
        return dict(atspi=node, speech=speech, announcement_events=events)

    note = wait(lambda: next((row for row in state()['windows'] if row['title'] == 'Luma Notes' and row['visible']),
                             None), 'real Notes window')
    if dual_output:
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '1600', '900'],
                       env=desk.env, check=True, timeout=5)
        wait(lambda: state()['outputs'][0]['physical_width'] == 800, 'private host display is resized')
    roots = overview_helpers.launch_probe(desk, 'wayland')
    first, second = (row['id'] for row in roots)
    if dual_output:
        activate_window_menu(desk.control, run, second, send)
        moved = window(second)
        sx, sy = moved['x']+35, moved['y']+15
        send('mousemove', sx, sy, 'mousedown', 1, 'sleep', '.10',
             'mousemove', sx+30, sy, 'sleep', '.12', 'mousemove', 955, 215, 'mouseup', 1)
        wait(lambda: window(second)['x'] >= state()['outputs'][1]['x'], 'second fixture moves to the right display')
    activate_window_menu(desk.control, run, second, send, operation='minimize')
    wait(lambda: window(second)['minimized'], 'original second window is minimized')
    activate_window_menu(desk.control, run, note['id'], send)
    wait(lambda: active() == note['id'] and helpers.read(run/'qt-ime.json').get('focused'),
         'the original editor has native focus')
    send('key', 'q')
    wait(lambda: note_text() == 'q', 'baseline editor input')

    record('the private Orca and eSpeak NG runtime synthesize audio', speech=orca.start())
    if standard_announcements:
        wait(announcement_listeners, 'Orca registers for standard AT-SPI announcements')
    else:
        assert not announcement_listeners()
    primary = '. Display 1' if dual_output else ''
    secondary = '. Display 2' if dual_output else ''
    checkpoint = mark()
    send('key', 'Super_L+F9')
    wait(lambda: (view := summary()) and view['scope'] == 'workspace', 'workspace overview snapshot')
    caption = wait(panel, 'the actual Shell overview caption is mapped')
    assert active() == note['id'] and not caption['active']
    def caption_pixels():
        image = capture(desk.session['display'], desk.session['xauthority'], run/'caption.png',
                        desk.session['host_window'])
        observed = image.getpixel((caption['x']+8, caption['y']+caption['height']//2))
        return observed if observed != image.getpixel((8, 8)) else None
    record('opening overview speaks the selected title and window count without borrowing application focus',
           caption_pixels=wait(caption_pixels, 'caption is actually composited'),
           **hear(checkpoint, 'Window overview. Luma Notes. 1 of 3'+primary))

    checkpoint = mark()
    send('key', 'Tab')
    view = wait(lambda: value if (value := summary()) and value['selection']['position'] == 2 else None,
                'Tab selects the second overview card')
    row = view['selection']
    label = f"Window overview. {row['name']}. 2 of 3"
    if dual_output:
        label += f". Display {row['display']}"
    if row['minimized']:
        label += '. Minimized'
    speech = hear(checkpoint, label)
    send('key', 'z', 'Escape')
    wait(lambda: summary() is None and active() == note['id'] and not panel(), 'Escape dismisses the visible caption')
    send('key', 'm')
    wait(lambda: note_text() == 'qm', 'ordinary keys resume in original Notes after Escape')
    record('keyboard navigation announces the exact card and Escape restores normal editor input', **speech)

    activate_window_menu(desk.control, run, first, send)
    wait(lambda: active() == first, 'test application is in front')
    checkpoint = mark()
    send('key', 'Super_L+F10')
    hear(checkpoint, 'Application overview. Thumbnail probe 0. 1 of 2'+primary)
    checkpoint = mark()
    send('key', 'Right')
    wait(lambda: (model := summary()) and model['selection']['minimized'], 'arrow selects the minimized original')
    speech = hear(checkpoint, f'Application overview. Thumbnail probe 1. 2 of 2{secondary}. Minimized')
    send('key', 'Return')
    wait(lambda: summary() is None and active() == second and not window(second)['minimized'],
         'Enter restores and activates the window Orca announced')
    record('application overview announces minimization before keyboard confirmation restores the original', **speech)

    launch = wait(lambda: next((row for row in helpers.read(run/'application-service-state.json').get('launches', [])
                              if row['desktop_id'] == overview_helpers.APP+'.desktop' and row['pid'] == roots[0]['pid']),
                             None), 'fixture process directory')
    checkpoint = mark()
    send('key', 'Super_L+F10')
    hear(checkpoint, 'Application overview. Thumbnail probe 1. 1 of 2'+secondary)
    checkpoint = mark()
    commands = run/'applications'/launch['instance']
    (commands/'command.json').write_text(json.dumps(dict(sequence=1, operation='close', window=1)))
    speech = hear(checkpoint, 'Application overview. Thumbnail probe 0. 1 of 1'+primary)
    send('key', 'Return')
    wait(lambda: summary() is None and active() == first, 'remaining window is the one selected by Enter')
    record('closed selection is retired and Orca reads the surviving window', **speech)

    overview_helpers.create_workspace(desk)
    checkpoint = mark()
    send('key', 'Super_L+F9')
    wait(lambda: (model := summary()) and model['windows'] == 0, 'empty current workspace stays open for its strip')
    speech = hear(checkpoint, 'Window overview. No windows in this workspace')
    send('key', 'Escape')
    wait(lambda: summary() is None and not panel(), 'empty scene and its notification retire')
    record('Orca speaks the empty workspace state', **speech)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--orca-runtime', type=Path, required=True)
    parser.add_argument('--dual-output', action='store_true')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--standard-announcements', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'overview-accessibility-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    sources = [Path(__file__), ROOT/'shell/OverviewStatus.qml', ROOT/'shell/main.py', ROOT/'shell/Shell.qml',
               ROOT/'tests/clients/dock_thumbnail_probe.py', ROOT/'tests/clients/atspi_probe.py',
               *[ROOT/'scripts'/name for name in ('verify-window-overview.py', 'verify-session-profile.py',
                   'verify-shell-accessibility.py', 'validation_orca.py', 'validation_dock.py', 'validation_remote.py',
                   'capture.py', 'atspi_announcements.py')],
               *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    result = dict(passed=False, checks=[], gpu_validation=False,
                  input_mode='authenticated RFB' if args.remote_input else 'native XTEST',
                  dual_output=args.dual_output, standard_announcements=args.standard_announcements,
                  source_sha256={str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                                 for path in sources})

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original = [path_identity(path) for path in references]
    try:
        args_output = ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.5'] if args.dual_output else []
        if args.dual_output and not args.remote_input:
            args_output += ['--max-output-size', '3200x2400']
        with helpers.launch(run, home, base/'profile', remote=args.remote_input,
                            extra_args=['--profile', args.profile, *args_output],
                            extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (process, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            result['shell_qt_mapping'] = accessibility_helpers.qt_mapping(session['shell_pid'], session['shell_qt_build'])
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                desk = helpers.Desktop(run, session, control, remote)
                a11y = accessibility_helpers.Accessibility(session, run)
                orca = OrcaSpeech(args.orca_runtime, session, run)
                try:
                    wait(lambda: a11y.request('locate'), 'actual Shell AT-SPI registration')
                    exercise(desk, a11y, orca, record, args.dual_output, args.standard_announcements)
                finally:
                    result['orca_cleanup'] = orca.close()
                    result['last_nodes'] = a11y.last
                    a11y.close()
                    if remote:
                        remote.close(control)
        assert process.returncode == 0 and result['orca_cleanup']
        assert [path_identity(path) for path in references] == original
        record('the private session exits with the reference display intact')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
