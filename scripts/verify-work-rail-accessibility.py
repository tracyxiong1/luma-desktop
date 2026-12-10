#!/usr/bin/env python3
"""Verify work group announcements through the real Qt AT-SPI tree and Orca."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import tempfile

from capture import capture
from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_orca import OrcaSpeech
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
overview = runpy.run_path(str(ROOT/'scripts/verify-overview-accessibility.py'))
helpers = overview['helpers']
fixtures = overview['overview_helpers']
Accessibility = overview['accessibility_helpers'].Accessibility


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def exercise(desk, a11y, orca, record, dual_output, standard_announcements):
    run = desk.run

    def active():
        return next((w['id'] for w in desk.state()['windows'] if w['active']), None)

    def panel():
        return next((w for w in desk.state()['windows']
                     if w.get('shell_panel') == 'work_rail_status' and w['visible']), None)

    def grouped():
        return desk.state().get('grouped_work') or {}

    def focus_window(identity):
        activate_window_menu(desk.control, run, identity, desk.send)
        wait(lambda: active() == identity, 'the requested real window is focused')

    def announcement_listeners():
        return [value for value in a11y.request('registered_event_types')
                if value.casefold().rstrip(':') == 'object:announcement']

    def mark():
        events = a11y.request('events')
        return orca.checkpoint(), events[-1]['sequence'] if events else 0

    def hear(checkpoint, names, position=''):
        phrase = '. '.join(part for part in ('Application groups', names, position) if part)
        speech_mark, event_mark = checkpoint
        speech = orca.hear(speech_mark, phrase)
        node = a11y.node(phrase, 'label' if standard_announcements else 'notification')
        assert 'focused' not in node['states'], node
        events = [event for event in a11y.request('events', after=event_mark)
                  if event['sender'] == node['service'] and event['path'] == node['path']]
        announcements = [event for event in events if event['member'] == 'Announcement']
        if standard_announcements:
            assert len(announcements) == 1 and announcements[0]['args'][1:4] == [1, 0, phrase], events
            assert not a11y.find(phrase, 'notification')
            assert not any(text.lower().startswith('notification') for text, _ in orca.utterances_since(speech_mark))
        else:
            assert 'focusable' not in node['states'], node
            assert not announcements and any(event['member'] == 'StateChanged'
                                             and event['args'][:2] == ['showing', 1] for event in events)
        return dict(node=node, speech=speech, announcement_events=announcements)

    if dual_output:
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '1600', '900'],
                       env=desk.env, check=True, timeout=5)
        wait(lambda: len((outputs := desk.state()['outputs'])) == 2 and outputs[0]['physical_width'] == 800
             and outputs[1]['scale'] == 1.5, 'isolated mixed-scale displays are presented')
    note = wait(lambda: next((w['id'] for w in desk.state()['windows']
                             if w['title'] == 'Luma Notes' and w['visible']), None), 'actual Notes')
    probes = fixtures.launch_probe(desk, 'wayland')
    probe_ids = {row['id'] for row in probes}
    files = desk.open_app('Files', 'org.luma.Files')['id']
    if dual_output:
        focus_window(probes[1]['id'])
        window = next(w for w in desk.state()['windows'] if w['id'] == probes[1]['id'])
        x, y = window['x']+42, window['y']+20
        desk.send('mousemove', x, y, 'mousedown', 1, 'sleep', '.10',
                  'mousemove', x+30, y, 'sleep', '.12', 'mousemove', 970, 210, 'mouseup', 1)
        wait(lambda: next(w['x'] for w in desk.state()['windows'] if w['id'] == probes[1]['id'])
             >= desk.state()['outputs'][1]['x'], 'a grouped client is on the scaled secondary display')
    focus_window(note)
    desk.send('key', 'q', 'Super_L+F12')
    wait(lambda: len(grouped().get('cards', [])) == 2, 'two real background groups')
    wait(lambda: helpers.read(run/'qt-ime.json').get('text') == 'q', 'the original Notes editor has input')
    record('private Orca synthesizes actual speech on the isolated desktop', speech=orca.start())
    if standard_announcements:
        wait(announcement_listeners, 'Orca is subscribed to standard announcements')
    else:
        assert not announcement_listeners()

    checkpoint = mark()
    desk.send('key', 'Super_L+F8')
    wait(lambda: grouped().get('keyboard_selected') in probe_ids, 'the probe group is the first selection')
    caption = wait(panel, 'the actual work rail caption is mapped')
    assert not caption['active'] and active() == note

    def painted_caption():
        image = capture(desk.session['display'], desk.session['xauthority'], run/'work-rail-caption.png',
                        desk.session['host_window'])
        sample = image.getpixel((caption['x']+8, caption['y']+caption['height']//2))
        return sample if sample != image.getpixel((caption['x']+8, caption['y']-3)) else None

    record('Orca speaks the real group name and position while Notes retains focus',
           painted=wait(painted_caption, 'the caption is composited'),
           **hear(checkpoint, 'Thumbnail Probe', '1 of 2'))

    checkpoint = mark()
    desk.send('key', 'End')
    wait(lambda: grouped().get('keyboard_selected') == files, 'the next selection is the original Files')
    spoken = hear(checkpoint, 'Files', '2 of 2')
    desk.send('key', 'z', 'Escape', 'm')
    wait(lambda: helpers.read(run/'qt-ime.json').get('text') == 'qm' and not panel(),
         'Escape closes the caption and only fresh typing reaches Notes')
    assert active() == note
    record('changing selection speaks a new group and Escape restores original editor input', **spoken)

    desk.send('key', 'Super_L+F8', 'Home', 'space')
    wait(lambda: len(grouped().get('cards', [])) == 1 and all(
        row['visible'] for row in desk.state()['windows'] if row['id'] in probe_ids | {note}),
        'Notes and the original probe windows become one group')
    focus_window(files)
    checkpoint = mark()
    desk.send('key', 'Super_L+F8')
    compound = hear(checkpoint, 'Luma Notes, Thumbnail Probe', '1 of 1')
    assert active() == files
    desk.send('key', 'Return')
    wait(lambda: active() in probe_ids | {note} and not panel(), 'Enter activates part of the announced compound group')
    record('Orca reads both application names in the same group before the exact keyboard activation', **compound)

    focus_window(files)
    checkpoint = mark()
    desk.send('key', 'Super_L+F8')
    reopened = hear(checkpoint, 'Luma Notes, Thumbnail Probe', '1 of 1')
    assert panel() and active() == files
    record('reopening announces the unchanged compound selection with Files still focused', **reopened)
    launch = wait(lambda: next((row for row in helpers.read(run/'application-service-state.json').get('launches', [])
                               if row['pid'] == probes[0]['pid']), None), 'the actual fixture process')
    checkpoint = mark()
    command = run/'applications'/launch['instance']/'command.json'
    command.write_text(json.dumps(dict(operation='quit', window=0, sequence=1)))
    wait(lambda: grouped().get('keyboard_active') and grouped().get('keyboard_selected') is None,
         'the former compound selection loses its identity')
    unavailable = hear(checkpoint, 'Group unavailable')
    desk.send('key', 'Return')
    wait(lambda: not panel() and active() == files, 'stale Enter closes the announcement and keeps Files focused')
    record('retiring the selected group announces that it is unavailable before stale Enter is consumed', **unavailable)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--orca-runtime', type=Path, required=True)
    parser.add_argument('--dual-output', action='store_true')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--standard-announcements', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='work-rail-accessibility-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'session'
    home.mkdir(mode=0o700)
    sources = [Path(__file__), ROOT/'shell/WorkRailStatus.qml', ROOT/'shell/Shell.qml', ROOT/'shell/main.py',
               *[ROOT/'scripts'/name for name in ('validation_orca.py', 'validation_dock.py', 'verify-window-overview.py',
                                                 'verify-overview-accessibility.py', 'verify-session-profile.py',
                                                 'verify-shell-accessibility.py', 'validation_remote.py', 'capture.py',
                                                 'atspi_announcements.py')],
               *[ROOT/'tests/clients'/name for name in ('dock_thumbnail_probe.py', 'atspi_probe.py')],
               *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    result = dict(passed=False, checks=[], gpu_validation=False, dual_output=args.dual_output,
                  input_mode='authenticated RFB' if args.remote_input else 'native XTEST',
                  standard_announcements=args.standard_announcements,
                  source_sha256={str(path.relative_to(ROOT)): digest(path) for path in sources})

    def record(name, **details):
        print(name, flush=True)
        result['checks'].append(dict(name=name, passed=True, **details))

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original = [path_identity(path) for path in references]
    flags = ['--profile', args.profile]
    if args.dual_output:
        flags += ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.5']
        if not args.remote_input:
            flags += ['--max-output-size', '3200x2400']
    try:
        with helpers.launch(run, home, base/'profile', remote=args.remote_input, extra_args=flags,
                            extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (process, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            result['shell_qt_mapping'] = overview['accessibility_helpers'].qt_mapping(
                session['shell_pid'], session['shell_qt_build'])
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                desk = helpers.Desktop(run, session, control, remote)
                a11y = Accessibility(session, run)
                orca = OrcaSpeech(args.orca_runtime, session, run)
                try:
                    wait(lambda: a11y.request('locate'), 'actual Qt AT-SPI registration')
                    exercise(desk, a11y, orca, record, args.dual_output, args.standard_announcements)
                finally:
                    result['orca_cleanup'] = orca.close()
                    a11y.close()
                    if remote:
                        remote.close(control)
        assert process.returncode == 0 and result['orca_cleanup']
        assert [path_identity(path) for path in references] == original
        assert all(digest(ROOT/name) == expected for name, expected in result['source_sha256'].items())
        record('the private session exits with the reference display intact')
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
