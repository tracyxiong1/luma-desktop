#!/usr/bin/env python3
"""Verify focused search results, real Orca speech and a keyboard document open."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import time

from control_client import ControlClient
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_orca import OrcaSpeech
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
LOCATIONS = runpy.run_path(str(ROOT/'scripts/verify-search-locations.py'))
SESSION, DOCUMENTS = LOCATIONS['SESSION'], LOCATIONS['DOCUMENTS']
ACCESSIBILITY = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
ALL = ['desktop', 'documents', 'downloads']
NAME = 'Shared Search.txt'
BODY = 'The crystal token belongs to the Documents copy.'


def exercise(desk, home, atspi, orca, record):
    query = LOCATIONS['query']
    search_view = LOCATIONS['search_view']

    def state():
        return SESSION['read'](desk.run/'shell-state.json')

    def checkpoint():
        return orca.checkpoint() if orca else None

    def hear(marker, phrase):
        return orca.hear(marker, phrase) if orca else None

    def keyboard_launcher():
        desk.send('key', 'Super_L+F6')
        wait(lambda: state()['switcher_ui'].get('dock_focus') == 'launcher', 'keyboard Launcher entry')
        desk.send('key', 'space')
        wait(lambda: state().get('catalog_popup_visible'), 'keyboard opens original popup')

    mark = checkpoint()
    keyboard_launcher()
    atspi.node('Search applications', 'text', focused=True)
    hear(mark, 'Search applications')
    heading = atspi.node('Applications', 'heading')
    mark = checkpoint()
    query(desk, '? no-match')
    search_view(desk, ALL, [])
    empty = hear(mark, 'No files found')
    atspi.node('Search filenames', 'text', focused=True)
    files_heading = atspi.node('Search Files', 'heading')
    assert files_heading['path'] == heading['path']
    standard = any(value.casefold().rstrip(':') == 'object:announcement'
                   for value in atspi.request('registered_event_types'))
    atspi.node('Search filenames. No files found', 'label' if standard else 'notification')
    record('filename search exposes its mode and reports settled empty results without moving focus', speech=empty)

    mark = checkpoint()
    query(desk, '?? crystal token')
    search_view(desk, ALL, [NAME])
    assert len(state()['filtered_catalog']) == 2
    atspi.node('Search document text', 'text', focused=True)
    content_heading = atspi.node('Search File Contents', 'heading')
    assert content_heading['path'] == heading['path']
    record('the visible Launcher heading exposes each search mode on the same accessible object',
           headings=[node['name'] for node in (heading, files_heading, content_heading)], path=heading['path'])
    count = hear(mark, 'Search document text. 2 results')
    atspi.node('Document text results', 'list')
    record('document mode exposes its own search field, result list and settled count', speech=count)

    spoken = []
    for location in ('Desktop', 'Documents'):
        mark = checkpoint()
        desk.send('key', 'Down')
        expected = f'{NAME}, in {location}'
        node = atspi.node(expected, 'list item', focused=True, selected=True)
        assert any(action[0] == 'Press' for action in node['actions'])
        spoken.append(hear(mark, expected))
    record('keyboard navigation identifies duplicate filenames by their actual folders', speech=spoken)

    mark = checkpoint()
    desktop = home/'Desktop'/NAME
    document = home/'Documents'/NAME
    desktop.unlink()
    document.unlink()
    search_view(desk, ALL, [])
    # Focus must return before a fresh keystroke is sent.
    atspi.node('Search document text', 'text', focused=True)
    withdrawn = hear(mark, 'No files found')
    assert not state()['content_open']['request']
    record('disappearing results restore the search focus and cannot open a removed file', speech=withdrawn)

    document.write_text(BODY)
    search_view(desk, ALL, [NAME])
    mark = checkpoint()
    if orca and not desk.remote:
        atspi.press(NAME+', in Documents', 'list item')
    else:
        desk.send('key', 'Down', 'Return')
    wait(lambda: (content := state()['content_open'])['files'] == str(document)
         and content.get('ui', {}).get('open', {}).get('enabled'), 'exact original Open With request')
    wait(lambda: any(window['active'] and window['title'] == 'Luma Search Open With'
                     for window in desk.state()['windows']), 'search dialog receives keyboard focus automatically')
    atspi.node('Selected files', 'text')
    choices = atspi.node('Applications that can open the selection', 'list')
    assert 'Press Enter to focus Open' in choices['description']
    selected = atspi.node('Document Reader (Default)', 'list item', selected=True)
    assert 'visible' in selected['states'] and not desk.window(DOCUMENTS['APP'])
    chooser = hear(mark, 'Document Reader (Default)')
    record('native AT-SPI Press or remote keyboard activation opens an accessible confirmation for the selected file',
           speech=chooser)

    mark = checkpoint()
    desk.send('keydown', 'Return')
    try:
        time.sleep(0.15)
        assert not atspi.find('Open', 'push button', focused=True)
        assert not desk.window(DOCUMENTS['APP'])
    finally:
        desk.send('keyup', 'Return')
    confirm_speech = hear(mark, 'Open button' if standard else 'Open push button')
    atspi.node('Open', 'push button', focused=True)
    assert not desk.window(DOCUMENTS['APP'])
    desk.send('key', 'Return')
    reader = wait(lambda: (window := desk.window(DOCUMENTS['APP'])) and window['active'] and window,
                  'actual keyboard confirmation opens the reader')
    assert reader['title'] == BODY
    wait(lambda: not state()['content_open']['request'], 'confirmed action closes Open With')
    record('releasing the first Enter focuses Open and a fresh Enter confirms the exact document', speech=confirm_speech)

    query(desk, '> show desktop')
    actions_heading = atspi.node('Desktop Actions', 'heading')
    wait(lambda: any(row.get('system_action') == 'system:desktop.show'
                     for row in state()['filtered_catalog']), 'real Show Desktop command')
    desk.send('key', 'Return')
    wait(lambda: desk.state()['workspaces']['desktop_shown'] and not state()['catalog_popup_visible'],
         'Show Desktop is active')
    query(desk, '?? crystal token')
    search_view(desk, ALL, [NAME])
    desk.send('key', 'Down', 'Return')
    wait(lambda: any(window['active'] and window['title'] == 'Luma Search Open With'
                     for window in desk.state()['windows']), 'search dialog receives focus on Show Desktop')
    desk.send('key', 'Escape')
    wait(lambda: not state()['content_open']['request'] and desk.state()['workspaces']['desktop_shown'],
         'Escape closes the search dialog and returns to Show Desktop')
    record('search confirmation receives focus on Show Desktop and Escape returns to that scene',
           command_heading=actions_heading['name'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--orca-runtime', type=Path)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if not args.orca_runtime and not args.remote_input:
        parser.error('select --orca-runtime or --remote-input')
    base = ROOT/'.local/verification'/f'file-search-accessibility-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile, run = base/'home', base/'profile', base/'session'
    for location in ('Desktop', 'Documents', 'Downloads'):
        (home/location).mkdir(parents=True, mode=0o700)
    (home/'Desktop'/NAME).write_text('The crystal token belongs to the Desktop copy.')
    (home/'Documents'/NAME).write_text(BODY)
    lease = SessionProfile(profile)
    try:
        (profile/'config/user-dirs.dirs').write_text(
            'XDG_DESKTOP_DIR="$HOME/Desktop"\nXDG_DOCUMENTS_DIR="$HOME/Documents"\nXDG_DOWNLOAD_DIR="$HOME/Downloads"\n')
    finally:
        lease.close()
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]
    sources = ('scripts/verify-file-search-accessibility.py', 'scripts/verify-search-locations.py',
               'scripts/validation_orca.py', 'scripts/verify-shell-accessibility.py', 'tests/clients/atspi_probe.py',
               'shell/Shell.qml', 'shell/ContentOpenWindow.qml', 'shell/main.py', 'shell/file_search.py')
    result = dict(passed=False, remote=args.remote_input, orca=bool(args.orca_runtime), checks=[], source_sha256={
        path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in sources})
    launch = SESSION['launch']
    flags = ('--profile', args.profile)
    if args.installed_bundle:
        product, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
        flags = ()
        result['installed_bundle'] = {field: bundle[field] for field in ('name', 'commit', 'profile')}
        result['installed_bundle']['payload_sha256'] = bundle['payload']['sha256']

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        environment = {'QT_LINUX_ACCESSIBILITY_ALWAYS_ON':'1', 'GSETTINGS_BACKEND':'memory'}
        with launch(run, home, profile, demo=True, remote=args.remote_input,
                    extra_env=environment, extra_args=flags) as (proc, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            if args.installed_bundle:
                image = Path('/proc', str(session['compositor_pid']), 'exe')
                assert image.resolve(strict=True) == product/'target'/bundle['profile']/'luma-compositor'
                assert hashlib.sha256(image.read_bytes()).hexdigest() == result['compositor_sha256']
                assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product
            DOCUMENTS['install_reader'](base, profile)
            actor = ACCESSIBILITY(session, run)
            orca = OrcaSpeech(args.orca_runtime, session, run) if args.orca_runtime else None
            try:
                wait(lambda: actor.request('locate'), 'real Shell AT-SPI registration')
                if orca:
                    record('Orca and its private speech synthesizer are running', speech=orca.start())
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, run, control) if args.remote_input else None
                    try:
                        desk = SESSION['Desktop'](run, session, control, remote)
                        exercise(desk, home, actor, orca, record)
                    finally:
                        if remote:
                            remote.close(control)
            finally:
                try:
                    actor.close()
                finally:
                    if orca:
                        result['orca_cleaned'] = orca.close()
        assert actor.process.returncode == 0 and result.get('orca_cleaned', True)
        assert proc.returncode == 0 and [path_identity(path) for path in refs] == before
        assert all(hashlib.sha256((ROOT/path).read_bytes()).hexdigest() == digest
                   for path, digest in result['source_sha256'].items())
        record('the isolated session and accessibility processes shut down with the reference display untouched')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
