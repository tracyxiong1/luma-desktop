#!/usr/bin/env python3
"""Hear the real Orca announce application and same-application window selections."""
import argparse
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import tempfile

from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from releasectl import Releases
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_orca import OrcaSpeech
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
ACCESSIBILITY = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))


def exercise(desk, accessibility, orca, result, standard, cross_workspace, short_sidebar, saved_workspace=None):
    second_workspace = str(saved_workspace or 2)
    second_label = 'Desktop '+second_workspace
    def current_workspace():
        return desk.state()['workspaces']['active']

    def active():
        return next((row['id'] for row in desk.state()['windows'] if row['active']), None)

    def focus(window):
        activate_window_menu(desk.control, desk.run, window['id'], desk.send)
        wait(lambda: active() == window['id'], 'the requested real window has focus')

    first = desk.open_app('Files', 'org.luma.Files')
    focus(first)
    desk.send('key', 'ctrl+n')
    second = wait(lambda: next((w for w in desk.state()['windows']
                               if w['pid'] == first['pid'] and w['id'] != first['id']
                               and w['active'] and w['buffer']), None), 'second Files window maps')
    roots = {first['id'], second['id']}
    files = wait(lambda: next((a for a in desk.state()['applications']
                              if set(a['root_window_ids']) == roots), None), 'both Files roots are registered')
    notes = wait(lambda: desk.window('org.luma.Probe'), 'original Notes is mapped')
    if cross_workspace:
        assert first['title'] == second['title'], (first, second)
        if not saved_workspace:
            create_workspace = runpy.run_path(str(ROOT/'scripts/verify-window-overview.py'))['create_workspace']
            create_workspace(desk)
            desk.send('key', 'Super_L+Left')
            wait(lambda: current_workspace() == '1', 'return to Desktop 1')
        focus(second)
        desk.send('key', 'Super_L+Shift_L+Right')
        wait(lambda: any(w['id'] == second['id'] and w['workspace'] == second_workspace and not w['visible']
                         for w in desk.state()['windows']), 'move the second Files window to the other desktop')
        assert current_workspace() == '1'
    activate_window_menu(desk.control, desk.run, second['id'], desk.send, operation='minimize')
    wait(lambda: any(w['id'] == second['id'] and w['minimized'] for w in desk.state()['windows']),
         'the second Files window is minimized')
    focus(first)
    focus(notes)
    desk.send('key', 'q')
    if short_sidebar or saved_workspace:
        width, height = (320, 240) if short_sidebar else (450, 600)
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), str(width), str(height)],
                       env=desk.env, check=True, timeout=5)
        wait(lambda: (out := desk.state()['outputs'][0])['width'] == width and out['height'] == height,
             'isolated output has the requested switcher viewport')
        geometry = (200, 104, 180) if short_sidebar else (16, 418, 88)
        wait(lambda: any(w.get('shell_panel') == 'dock' and (w['x'], w['width'], w['height']) == geometry
                         for w in desk.state()['windows']), 'the Dock has the expected geometry')

    def note_text():
        return SESSION['read'](desk.run/'qt-ime.json').get('text')

    wait(lambda: note_text() == 'q', 'the original Notes receives text')

    result['startup_voice'] = orca.start(key_echo=False)

    def subscribed():
        return {value.casefold().replace('-', '').rstrip(':')
                for value in accessibility.request('registered_event_types')}

    wait(lambda: {'object:statechanged:focused', 'window:activate'} <= subscribed(),
         'Orca registers focus and activation events')
    if standard:
        wait(lambda: 'object:announcement' in subscribed(), 'Orca registers standard announcements')
    else:
        assert 'object:announcement' not in subscribed()

    def mark():
        events = accessibility.request('events')
        return orca.checkpoint(), events[-1]['sequence'] if events else 0

    def announce(checkpoint, mode, target, origin, destination=''):
        def selection():
            preview = desk.state()['switcher']
            if preview['active'] and preview['mode'] == mode:
                return next(((entry, position, preview)
                             for position, entry in enumerate(preview['entries'], 1)
                             if entry['id'] == preview['selected'] and entry['window'] == target), None)

        entry, position, preview = wait(selection, 'requested switcher selection')
        assert active() == origin
        assert entry['application'] == files['id'] or target == notes['id']
        scope = 'Applications' if mode == 'applications' else 'Windows'
        phrase = f"{scope}. {entry['name']}. {position} of {len(preview['entries'])}"
        if destination:
            phrase += '. '+destination
        if entry['minimized']:
            phrase += '. Minimized'
        speech_mark, event_mark = checkpoint
        observed = dict(phrase=phrase, entry=entry, focus_before=origin)
        result.setdefault('observations', []).append(observed)
        if cross_workspace:
            def current_view():
                view = SESSION['read'](desk.run/'shell-state.json').get('switcher_ui', {})
                if all(view.get(k) == preview[k] for k in ('active', 'generation', 'selected')):
                    return view

            view = wait(current_view, 'the shown preview matches the selected window')
            observed['scope_label'] = view['scopeText']
            assert view.get('workspaceLabel', '') == destination, observed
            if destination:
                assert view['scopeText'].startswith(destination+' · '), view['scopeText']
                if short_sidebar:
                    assert view['scopeTruncated'] == (saved_workspace is not None and destination == second_label)
                if saved_workspace:
                    assert view['scopePositionFits'] and view['scopePosition'] == f"{position}/{len(preview['entries'])}"
                    if destination == second_label:
                        assert view['scopeTruncated']
                title = accessibility.node(entry['name'], 'label')
                assert destination in title['description'], title
                if mode == 'windows' and target == second['id'] and 'cross_workspace_image' not in result:
                    shot = desk.run.parent/'cross-workspace-switcher.png'
                    capture(desk.session['display'], desk.session['xauthority'], shot, desk.session['host_window'])
                    result['cross_workspace_image'] = shot.name
        try:
            speech = orca.hear(speech_mark, phrase, timeout=6)
        finally:
            observed['utterances'] = list(orca.utterances_since(speech_mark))
            observed['static_name'] = bool(accessibility.find(entry['name'], 'label'))
        node = accessibility.node(phrase, 'label' if standard else 'notification')
        assert 'focused' not in node['states'], node
        events = [event for event in accessibility.request('events', after=event_mark)
                  if (event['sender'], event['path']) == (node['service'], node['path'])]
        announcements = [event for event in events if event['member'] == 'Announcement']
        if standard:
            assert len(announcements) == 1 and announcements[0]['args'][1:4] == [1, 0, phrase], events
            assert not accessibility.find(phrase, 'notification')
        else:
            assert 'focusable' not in node['states'], node
            assert not announcements and any(event['member'] == 'StateChanged'
                                             and event['args'][:2] == ['showing', 1] for event in events), events
        assert sum(phrase in text and ended for text, ended in observed['utterances']) == 1
        assert active() == origin
        observed.update(speech=speech, node=node, announcements=announcements)
        result['checks'].append(phrase)

    checkpoint = mark()
    desk.send('keydown', 'Super_L', 'key', 'Tab')
    announce(checkpoint, 'applications', first['id'], notes['id'])
    checkpoint = mark()
    desk.send('key', 'Tab')
    announce(checkpoint, 'applications', notes['id'], notes['id'])
    desk.send('key', 'Escape', 'keyup', 'Super_L', 'key', 'x')
    wait(lambda: not desk.state()['switcher']['active'] and note_text() == 'qx',
         'Escape restores original Notes typing')
    assert active() == notes['id']
    result['checks'].append('Escape leaves Notes active and the next key edits its original text')

    checkpoint = mark()
    desk.send('keydown', 'Super_L', 'key', 'Tab')
    announce(checkpoint, 'applications', first['id'], notes['id'])
    desk.send('keyup', 'Super_L')
    wait(lambda: not desk.state()['switcher']['active'] and active() == first['id'],
         'release of Super activates the announced application window')
    result['checks'].append('release of Super activates the announced Files window')

    checkpoint = mark()
    desk.send('keydown', 'Super_L', 'key', 'grave')
    announce(checkpoint, 'windows', second['id'], first['id'], second_label if cross_workspace else '')
    if cross_workspace:
        checkpoint = mark()
        desk.send('key', 'grave')
        announce(checkpoint, 'windows', first['id'], first['id'], 'Desktop 1')
        checkpoint = mark()
        desk.send('key', 'grave')
        announce(checkpoint, 'windows', second['id'], first['id'], second_label)
    assert result['observations'][-1]['entry']['minimized']
    desk.send('keyup', 'Super_L')
    wait(lambda: not desk.state()['switcher']['active'] and active() == second['id'],
         'release of Super activates the announced second window')
    assert any(w['id'] == second['id'] and w['visible'] and not w['minimized'] for w in desk.state()['windows'])
    assert current_workspace() == (second_workspace if cross_workspace else '1')
    result['checks'].append('release of Super restores the announced minimized Files window')

    if desk.remote is None:
        checkpoint = mark()
        accessibility.press('Switch applications', 'push button')
        announce(checkpoint, 'applications', notes['id'], second['id'], 'Desktop 1' if cross_workspace else '')
        accessibility.press('Activate selected switcher item', 'push button')
        wait(lambda: not desk.state()['switcher']['active'] and active() == notes['id'],
             'the real AT-SPI action activates the announced Notes window')
        desk.send('key', 'y')
        wait(lambda: note_text() == 'qxy', 'typing continues in the original Notes window')
        result['checks'].append('AT-SPI Switch activates the announced application and restores typing')
    elif cross_workspace:
        checkpoint = mark()
        desk.send('keydown', 'Super_L', 'key', 'Tab')
        announce(checkpoint, 'applications', notes['id'], second['id'], 'Desktop 1')
        desk.send('keyup', 'Super_L')
        wait(lambda: current_workspace() == '1' and active() == notes['id'],
             'the announced application opens on Desktop 1')
        desk.send('key', 'y')
        wait(lambda: note_text() == 'qxy', 'typing continues in the original Notes window')
        result['checks'].append('authenticated input confirms the announced Desktop 1 and restores Notes typing')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--orca-runtime', required=True, type=Path)
    parser.add_argument('--standard-announcements', action='store_true')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--cross-workspace', action='store_true')
    parser.add_argument('--short-sidebar', action='store_true')
    parser.add_argument('--long-workspace-label', action='store_true',
                        help='restore a desktop whose full label needs more space than the switcher status row')
    parser.add_argument('--installed-bundle', required=True, nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.short_sidebar and not args.cross_workspace:
        parser.error('--short-sidebar requires --cross-workspace')
    if args.long_workspace_label and not args.cross_workspace:
        parser.error('--long-workspace-label requires --cross-workspace')
    saved_workspace = 900000000000001 if args.long_workspace_label else None
    product, manifest, launch = SESSION['installed_launch'](*args.installed_bundle)
    base = Path(tempfile.mkdtemp(prefix='switcher-accessibility-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run, profile = base/'home', base/'session', base/'profile'
    home.mkdir(mode=0o700)
    result = dict(passed=False, checks=[], remote_input=args.remote_input,
                  cross_workspace=args.cross_workspace, short_sidebar=args.short_sidebar,
                  saved_workspace=saved_workspace,
                  standard_announcements=args.standard_announcements, orca_runtime=str(args.orca_runtime),
                  bundle={key: manifest[key] for key in ('name', 'commit', 'profile', 'payload')},
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    reference_before = [path_identity(path) for path in references]
    try:
        if args.short_sidebar or saved_workspace:
            SessionProfile(profile).close()
        if args.short_sidebar:
            config = profile/'config/luma'
            config.mkdir(mode=0o700)
            write_private_json(config/'appearance.json',
                               dict(version=1, scheme='light', dock_position='right', dock_size='large'))
        if saved_workspace:
            write_private_json(profile/'state/workspaces.json', dict(version=1, ids=[1, saved_workspace],
                                                                    active=1, next=saved_workspace + 1))
        with launch(run, home, profile, remote=args.remote_input,
                    extra_args=('--profile', manifest['profile']),
                    extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (process, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            executable = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
            assert executable == product/'target'/manifest['profile']/'luma-compositor'
            qt_build = session.get('shell_qt_build') or session['qt_build']
            result['shell_qt_mapping'] = ACCESSIBILITY['qt_mapping'](session['shell_pid'], qt_build)
            with ControlClient(session['runtime']) as control, ExitStack() as cleanup:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                if remote:
                    cleanup.callback(remote.close, control)
                accessibility = ACCESSIBILITY['Accessibility'](session, run)
                cleanup.callback(accessibility.close)
                desk = SESSION['Desktop'](run, session, control, remote)
                orca = OrcaSpeech(args.orca_runtime, session, run)
                cleanup.callback(lambda: result.update(orca_cleanup=orca.close(wake=lambda: desk.send('key', 'Shift_L'))))
                wait(lambda: accessibility.request('locate'), 'real Qt AT-SPI registration')
                exercise(desk, accessibility, orca, result, args.standard_announcements,
                         args.cross_workspace, args.short_sidebar, saved_workspace)
        assert process.returncode == 0 and result['orca_cleanup']
        store, name = args.installed_bundle
        result['sealed_after_run'] = Releases(Path(store)).validate(name) == (product, manifest)
        assert result['sealed_after_run']
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        result['reference_display_unchanged'] = [path_identity(path) for path in references] == reference_before
        result['passed'] &= result['reference_display_unchanged']
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    assert result['passed'], result


if __name__ == '__main__':
    main()
