#!/usr/bin/env python3
"""Exercise incremental filename and document search in a real session."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import time

from application_content import FOLDER_HANDLER
from capture import capture
from control_client import ControlClient
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
DOCUMENTS = runpy.run_path(str(ROOT/'scripts/verify-document-recovery.py'))


def exercise(desk, home, document, restricted, record):
    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    def dock():
        return next((w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock'
                     and w['visible'] and w['buffer']), None)

    def query(text):
        if not shell().get('catalog_popup_visible'):
            button = wait(lambda: shell()['switcher_ui']['buttons']['launcher'], 'Launcher button')
            desk.click(wait(dock, 'mapped Dock'), button)
        wait(lambda: shell()['switcher_ui'].get('catalog_popup_native_focused')
             and shell()['switcher_ui']['catalog_actions']['search_focused'], 'focused Launcher search')
        desk.send('key', 'ctrl+a', 'BackSpace')
        wait(lambda: shell()['catalog_query'] == '', 'original search cleared')
        request = shell()['file_search']['request']
        desk.send('type', '--clearmodifiers', '--', text)
        if text.startswith('??'):
            # The state log intentionally redacts document search terms.
            steps = sum(not character.isspace() for character in text)
            wait(lambda: shell()['catalog_query'] == '??' and shell()['file_search']['request'] >= request + steps,
                 'document query delivered')
        else:
            wait(lambda: shell().get('catalog_query') == text, 'literal query '+text)

    def matches(*expected):
        def current():
            state = shell()
            rows = state['filtered_catalog']
            return state if (not state['file_search']['busy'] and all(row.get('file_result') for row in rows)
                             and {row['name'] for row in rows} == set(expected)) else None
        return wait(current, f'settled results {expected}')

    def chooser(path, handler):
        def prepared():
            item = shell().get('content_open', {})
            index = item.get('selected', -1)
            if (item.get('files') == str(path) and index >= 0 and item['handlers'][index]['desktop_id'] == handler
                    and item.get('ui', {}).get('open', {}).get('enabled')):
                return item['ui']
        ui = wait(prepared, 'chooser ready for '+path.name)
        window = wait(lambda: next((w for w in desk.state()['windows']
                                    if w['title'] == 'Luma Search Open With' and w['visible'] and w['buffer']), None),
                      'actual chooser window')
        wait(lambda: not shell()['catalog_popup_visible'], 'original Launcher closed')
        return window, ui

    def cancel(window, ui):
        desk.click(window, ui['cancel'])
        wait(lambda: not shell()['content_open']['request'], 'real Cancel clears original request')

    def opened(window):
        return window and window['active'] and not shell()['content_open']['request']

    def shot(name):
        session = desk.session
        capture(session['display'], session['xauthority'], desk.run/(name+'.png'), session['host_window'])

    query('? roster')
    state = matches(document.name, 'Roster download.txt', 'Roster desktop.txt')
    assert state['filtered_catalog'][0]['detail'] in ('Desktop', 'Documents/Project', 'Downloads')
    assert state['file_search']['worker_pid'] > 0
    assert not shell()['content_open']['request'] and not desk.window(DOCUMENTS['APP'])
    wait(lambda: shell()['switcher_ui']['catalog_actions']['result'], 'real result delegate geometry')
    time.sleep(.15)  # Allow the composed frame to catch up to the model and geometry.
    shot('file-search')
    record('three configured locations index Unicode names while excluding hidden, unreadable, linked and out-of-scope entries')

    restricted.chmod(0o700)
    matches(document.name, 'Roster download.txt', 'Roster desktop.txt', 'Roster restricted.txt')
    restricted.chmod(0)
    matches(document.name, 'Roster download.txt', 'Roster desktop.txt')
    record('permission changes add and withdraw a subtree while the same search is open')

    download = home/'Downloads/Roster download.txt'
    download.unlink()
    matches(document.name, 'Roster desktop.txt')
    old = document.parent
    moved = home/'Downloads/Renamed'
    old.rename(moved)
    document = moved/document.name
    matches(document.name, 'Roster desktop.txt')
    wait(lambda: any(row['name'] == document.name and row['detail'] == 'Downloads/Renamed'
                     for row in shell()['filtered_catalog']), 'move retires original path')
    child = moved/'Roster additional.txt'
    child.touch()
    matches(document.name, 'Roster desktop.txt', child.name)
    record('create, move and delete update the current query with the new directory and retire old rows')

    query('? additional')
    matches(child.name)
    desk.send('keydown', 'Return')
    child.unlink()
    matches()
    desk.send('keyup', 'Return')
    assert shell()['catalog_popup_visible'] and not shell()['content_open']['request']
    record('deleting a result during the original keypress prevents selection on release')

    query('? cafe')
    state = matches(document.name)
    pid = state['file_search']['worker_pid']
    desk.send('key', 'Escape')
    wait(lambda: (not shell()['catalog_popup_visible'] and not shell()['filtered_catalog']
                  and not Path(f'/proc/{pid}').exists()), 'Escape cancels and reaps the index')
    record('Escape closes the Launcher, clears file results and reaps the original worker')

    query('? cafe')
    matches(document.name)
    desk.send('key', 'Return')
    window, ui = chooser(document, DOCUMENTS['DESKTOP'])
    assert not desk.window(DOCUMENTS['APP'])
    cancel(window, ui)
    assert not desk.window(DOCUMENTS['APP'])
    record('Return opens a confirmation for the exact file and Cancel leaves the handler unstarted')

    query('? cafe')
    matches(document.name)
    desk.send('key', 'Return')
    window, ui = chooser(document, DOCUMENTS['DESKTOP'])
    displaced = document.with_suffix('.saved')
    document.rename(displaced)
    document.write_text('replacement under the original name\n')
    desk.click(window, ui['open'])
    wait(lambda: 'changed' in shell()['content_open']['message'], 'Open rejects a different inode at the chosen path')
    assert not desk.window(DOCUMENTS['APP'])
    cancel(window, ui)
    displaced.replace(document)
    record('replacing a file before confirmation rejects the replacement')

    query('? cafe')
    matches(document.name)
    box = wait(lambda: shell()['switcher_ui']['catalog_actions']['result'], 'selected file geometry')
    desk.click(dock(), box)
    window, ui = chooser(document, DOCUMENTS['DESKTOP'])
    desk.click(window, ui['open'])
    reader = wait(lambda: window if opened(window := desk.window(DOCUMENTS['APP'])) else None,
                  'real document application takes focus after confirmation closes')
    assert reader['title'] == document.read_text().strip()
    record('pointer selection and explicit Open deliver the original file to the actual registered handler')

    query('? renamed')
    wait(lambda: any(row['name'] == moved.name for row in shell()['filtered_catalog']), 'renamed folder result')
    desk.send('key', 'Return')
    window, ui = chooser(moved, FOLDER_HANDLER)
    desk.click(window, ui['open'])
    wait(lambda: opened(desk.window('org.luma.Files')), 'real Files takes focus after confirmation closes')
    wait(lambda: SESSION['read'](desk.run/'files-state.json').get('path') == str(moved), 'exact folder loaded in Files')
    record('a folder result opens the exact directory through the existing Files handler')

    query('? roster')
    state = matches(document.name, 'Roster desktop.txt')
    pid = state['file_search']['worker_pid']
    query('org.luma.Settings.desktop')
    wait(lambda: not Path(f'/proc/{pid}').exists() and [row['desktop_id'] for row in shell()['filtered_catalog']]
         == ['org.luma.Settings.desktop'], 'ordinary catalog query replaces file search and its worker')
    record('switching search modes reaps the index and preserves ordinary application matches')

    primary = moved/'Agenda.txt'
    sentence = 'Luma entry with SIGNAL CAFE\u0301 ATLAS inside the document'
    primary.write_text(sentence+'\n')
    late = moved/'Appendix.TXT'
    late.write_text('x' * 62000 + '\n' + sentence)
    lookalike = moved/'signal cafe atlas.txt'
    lookalike.write_text('unrelated text')
    (moved/'Oversized.txt').write_text(sentence + '\n' + 'x' * 65536)
    (moved/'Binary.txt').write_bytes(sentence.encode() + b'\x00\xff')
    (moved/'Invalid encoding.txt').write_bytes(sentence.encode() + b'\xf0\x80')
    (moved/'.Hidden.txt').write_text(sentence)
    outside = home/'Outside.txt'
    outside.write_text(sentence)
    (moved/'Linked.txt').symlink_to(outside)
    private = moved/'Private/Confidential.txt'
    (moved/'Private').chmod(0o700)
    private.write_text(sentence)
    (moved/'Private').chmod(0)

    query('? signal cafe atlas')
    state = matches(lookalike.name)
    names_pid = state['file_search']['worker_pid']
    desk.send('key', 'Home')
    desk.send('type', '--clearmodifiers', '--', '?')
    state = matches(primary.name, late.name)
    assert state['file_search']['contents'] and state['file_search']['limited']
    assert not Path(f'/proc/{names_pid}').exists()
    assert state['catalog_query'] == '??'
    assert 'inside the document' not in (desk.run/'shell-state.json').read_text()
    wait(lambda: shell()['switcher_ui']['catalog_actions']['result'], 'rendered content result geometry')
    time.sleep(.15)
    shot('content-search')
    record('body-only search normalizes UTF-8 and finds matches near EOF within limits while excluding inaccessible, binary and oversized documents')

    private.parent.chmod(0o700)
    matches(primary.name, late.name, private.name)
    private.parent.chmod(0)
    matches(primary.name, late.name)
    late.unlink()
    matches(primary.name)
    moved_primary = home/'Documents/Meeting agenda.txt'
    primary.rename(moved_primary)
    matches(moved_primary.name)
    wait(lambda: shell()['filtered_catalog'][0]['detail'] == 'Documents', 'content move rebinds the original path')
    record('the open body query follows permission changes, deletion and cross-directory renames')

    desk.send('keydown', 'Return')
    before = moved_primary.stat()
    moved_primary.write_text('y' * before.st_size)
    os.utime(moved_primary, ns=(before.st_atime_ns, before.st_mtime_ns))
    matches()
    desk.send('keyup', 'Return')
    assert not shell()['content_open']['request']
    moved_primary.write_text(sentence)
    matches(moved_primary.name)
    record('an in-place edit invalidates body hits and their original keypress even when size and mtime match')

    desk.send('key', 'Return')
    window, ui = chooser(moved_primary, DOCUMENTS['DESKTOP'])
    desk.click(window, ui['open'])
    wait(lambda: any(row['app_id'] == DOCUMENTS['APP'] and row['title'] == sentence and opened(row)
                     for row in desk.state()['windows']), 'opened the exact result from a body query')
    record('content results use the same explicit Open With path and open the original document')

    query('?? signal cafe atlas')
    state = matches(moved_primary.name)
    contents_pid = state['file_search']['worker_pid']
    desk.send('key', 'Home', 'Right', 'BackSpace')
    wait(lambda: shell()['catalog_query'] == '? signal cafe atlas', 'back to name mode in the same popup')
    state = matches(lookalike.name)
    assert not state['file_search']['contents'] and not Path(f'/proc/{contents_pid}').exists()
    record('leaving body mode destroys the text index and returns to filename matching')
    private.parent.chmod(0o700)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'file-search-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile, run = base/'home', base/'profile', base/'session'
    home.mkdir(parents=True, mode=0o700)
    project = home/'Documents/Project'
    project.mkdir(parents=True)
    (home/'Desktop').mkdir()
    (home/'Downloads').mkdir()
    document = project/'Café 中文 Roster.txt'
    document.write_text('Luma file search opened original content\n')
    (home/'Downloads/Roster download.txt').touch()
    (home/'Desktop/Roster desktop.txt').touch()
    (home/'Roster outside.txt').touch()
    (project/'.Roster hidden.txt').touch()
    (project/'Roster symlink.txt').symlink_to(home/'Roster outside.txt')
    (project/'Roster symlink directory').symlink_to(home, target_is_directory=True)
    restricted = project/'Private'
    restricted.mkdir()
    (restricted/'Roster restricted.txt').touch()
    restricted.chmod(0)
    lease = SessionProfile(profile)
    try:
        (profile/'config/user-dirs.dirs').write_text(
            'XDG_DESKTOP_DIR="$HOME/Desktop"\nXDG_DOCUMENTS_DIR="$HOME/Documents"\nXDG_DOWNLOAD_DIR="$HOME/Downloads"\n')
    finally:
        lease.close()
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]
    sources = ('scripts/verify-file-search.py', 'scripts/file_search_worker.py', 'shell/file_search.py',
               'shell/Shell.qml', 'shell/main.py', 'shell/launch_owners.py', 'shell/content_open.py',
               'scripts/content_open_worker.py', 'scripts/application_content.py')
    result = dict(passed=False, remote=args.remote_input, checks=[], source_sha256={
        path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in sources})

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        with SESSION['launch'](run, home, profile, demo=False, remote=args.remote_input,
                               extra_args=('--profile', args.profile)) as (proc, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            DOCUMENTS['install_reader'](base, profile)
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = SESSION['Desktop'](run, session, control, remote)
                    exercise(desk, home, document, restricted, record)
                finally:
                    if remote:
                        remote.close(control)
        assert proc.returncode == 0 and [path_identity(path) for path in refs] == before
        record('the isolated session shuts down with the reference display untouched')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        if restricted.exists():
            restricted.chmod(0o700)
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
