#!/usr/bin/env python3
"""Launch a real PTY application from the private Wayland desktop."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import time

from application_model import install_fixture_entry, process_start
from control_client import ControlClient
from desktop_catalog import read_entry
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
APP_ID = 'org.luma.TerminalProbe'
DESKTOP_ID = APP_ID + '.desktop'
APP_NAME = 'Luma Terminal Probe'
ARGUMENTS = ['argument with spaces', 'literal $HOME', "single'quote", '中文\\参数', '100%', '', '--literal']

spec = importlib.util.spec_from_file_location('session_validation', ROOT/'scripts/verify-session-profile.py')
helpers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)


def exercise(desk, cwd, record):
    run = desk.run
    launched = run/'application-service-state.json'
    shell = run/'shell-state.json'
    source = ROOT/'tests/clients/terminal_probe.py'
    entry = install_fixture_entry(run/'data', DESKTOP_ID, APP_NAME,
                                  ['/usr/bin/python3', source, *ARGUMENTS], visible=True)
    temporary = entry.with_suffix('.tmp')
    lines = [line+' %F' if line.startswith('Exec=') else line for line in entry.read_text().splitlines()]
    temporary.write_text('\n'.join(lines)+f'\nTerminal=true\nPath={cwd}\nMimeType=text/plain;\n')
    temporary.replace(entry)

    def latest():
        return next((app for app in reversed(helpers.read(launched).get('launches', []))
                     if app['desktop_id'] == DESKTOP_ID), None)

    def probe(slot):
        return helpers.read(run/'applications'/slot['instance']/'terminal.json')

    def active_owned_window():
        state = desk.state()
        application_ids = {app['id'] for app in state['applications']
                           if app['desktop_id'] == DESKTOP_ID and app['identity_source'] == 'session_launch'}
        return next((window for window in state['windows']
                     if window['application'] in application_ids and window['app_id'] == APP_ID
                     and window['active'] and window['mapped'] and window['buffer']), None)

    def open_terminal():
        desk.open_app(APP_NAME, APP_ID)
        window = wait(active_owned_window, 'original desktop ID owns the focused native terminal')
        wait(lambda: not helpers.read(shell).get('catalog_popup_visible'), 'Launcher closes after authorized submission')
        slot = wait(lambda: (row := latest()) and row['pid'] == window['pid'] and row['state'] == 'running' and row,
                    'application service associates the terminal window with the original launch')
        assert window['id'] in slot['window_ids'] and window['title'] == APP_NAME
        state = wait(lambda: probe(slot), 'actual terminal child reports its PTY')
        return window, slot, state

    def enter(line):
        desk.send('type', '--clearmodifiers', '--', line)
        desk.send('key', 'Return')

    window, original, state = open_terminal()
    assert state['parent'] == original['pid'] and state['pid'] != original['pid']
    assert state['argv'] == ARGUMENTS and state['cwd'] == str(cwd)
    assert len(set(state['tty'])) == 1 and state['tty'][0].startswith('/dev/pts/')
    assert state['term'] == 'foot' and all(value > 0 for value in state['terminal_size'])
    foot = ROOT/'.local/terminal/usr/bin/foot'
    mappings = Path(f'/proc/{original["pid"]}/maps').read_text().splitlines()
    assert any(line.endswith(' '+str(foot)) and 'r-xp' in line for line in mappings)
    record('the locked native foot window belongs to the original desktop ID and runs exact argv and Path on a real PTY',
           window=window['id'], child=state, foot_sha256=hashlib.sha256(foot.read_bytes()).hexdigest())
    enter('native or remote input')
    wait(lambda: probe(original).get('lines') == ['native or remote input'], 'real input reaches the terminal program')
    record('actual keyboard input reaches the original PTY foreground process')

    again, same, same_child = open_terminal()
    assert (same['pid'], same['instance'], same_child['pid'], again['id']) == (
        original['pid'], original['instance'], state['pid'], window['id'])
    record('launching the running item focuses the same terminal and preserves its original child process')

    enter('fail')
    wait(lambda: (row := latest()) and row['instance'] == original['instance'] and row['state'] == 'failed'
         and row['exit_code'] == 23 and desk.window(APP_ID) is None, 'the real terminal child failure returns code 23')
    record('the terminal forwards the real child failure to the Launcher')

    new_window, retry, child = open_terminal()
    assert new_window['id'] != window['id'] and retry['instance'] != original['instance']
    assert child['pid'] != state['pid'] and child['argv'] == ARGUMENTS
    enter('fresh terminal')
    wait(lambda: probe(retry).get('lines') == ['fresh terminal'], 'the retried CLI accepts new input')
    record('Retry opens a new PTY for the same desktop ID and sends real input to its fresh command')

    document = cwd/'literal 中文.txt'
    document.write_text('Terminal content selection')
    files_id = 'org.luma.Files.desktop'
    files_entry = read_entry(files_id, run/'data/applications'/files_id, os.environ)
    files_argv = [*files_entry.argv(os.environ), '--directory', str(cwd)]
    install_fixture_entry(run/'data', files_id, 'Files', files_argv, visible=True, app_ids=['org.luma.Files'])
    (run/'config/mimeapps.list').write_text(f'[Default Applications]\ntext/plain={DESKTOP_ID};\n')
    desk.open_app('Files', 'org.luma.Files')
    files = wait(lambda: (window := desk.window('org.luma.Files')) and window['active'] and window,
                 'real Files receives focus')

    def listing():
        value = helpers.read(run/'files-state.json')
        return value.get('ui', {}).get('listing') if value.get('rows') and not value.get('busy') else None

    box = wait(listing, 'the actual Files list shows the selected directory')
    desk.click(files, dict(x=box['x']+90, y=box['y']+20, width=20, height=8))
    desk.send('key', 'ctrl+o')

    def confirmation():
        view = helpers.read(shell).get('content_open', {})
        ui = view.get('ui', {})
        button = ui.get('open', {})
        window = next((w for w in desk.state()['windows'] if w.get('shell_panel') == 'content_dialog'
                       and w['visible'] and w['buffer']), None)
        return (view, window, button) if window and button.get('enabled') and ui.get('request') == view.get('request') else None

    view, dialog, button = wait(confirmation, 'the selected file has a real Open With confirmation')
    assert view['handlers'][view['selected']]['desktop_id'] == DESKTOP_ID
    assert view['files'] in (str(document), document.as_uri())
    assert latest()['pid'] == retry['pid']
    desk.click(dialog, button)
    content = wait(lambda: (row := latest()) and row['instance'] != retry['instance']
                   and row['state'] == 'running' and row, 'the confirmed document starts a distinct terminal')
    opened = wait(lambda: probe(content), 'the content command receives its argument on a PTY')
    assert opened['argv'] == [*ARGUMENTS, str(document)] and opened['parent'] == content['pid']
    assert opened['cwd'] == str(cwd) and opened['tty'][0].startswith('/dev/pts/')
    assert opened['pid'] != child['pid'] and process_start(child['pid']) is not None
    wait(lambda: not helpers.read(shell).get('content_open', {}).get('request'), 'confirmation settles after the terminal maps')
    record('the real Files Open With confirmation sends an exact file path to a distinct terminal instance',
           child=opened, launch=content['instance'])
    return {pid: process_start(pid) for pid in (retry['pid'], child['pid'], content['pid'], opened['pid'])}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'terminal-launcher-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run, cwd = base/'home', base/'session', base/'Project 路径'
    home.mkdir(parents=True, mode=0o700)
    cwd.mkdir()
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    source_paths = [Path(__file__), ROOT/'tests/clients/terminal_probe.py',
                    *[ROOT/'scripts'/name for name in ('bootstrap-terminal.sh', 'desktop_catalog.py', 'application_content.py',
                        'application_service.py', 'application_process.py', 'application_exec_gate.py', 'application_model.py',
                        'run-session.py', 'env.sh', 'verify-session-profile.py', 'validation_remote.py',
                        'verify-remote-input-integration.py')],
                    ROOT/'dependencies/terminal-packages.txt', ROOT/'dependencies/terminal-packages.sha256', ROOT/'shell/Shell.qml']
    sources = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in source_paths}
    result = dict(passed=False, checks=[], source_sha256=sources,
                  input_mode='authenticated RFB' if args.remote_input else 'native XTEST')

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        assert (ROOT/'.local/terminal/bin/foot').is_file(), 'Run scripts/bootstrap-terminal.sh first'
        with helpers.launch(run, home, None, remote=args.remote_input, demo=False,
                            extra_env={'XDG_DATA_DIRS': str(base/'empty-system-entries')}) as (_, session):
            result['qt_build'] = session['qt_build']
            result['running_core_sha256'] = hashlib.sha256(Path(f'/proc/{session["compositor_pid"]}/exe').read_bytes()).hexdigest()
            assert result['running_core_sha256'] == session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    running = exercise(helpers.Desktop(run, session, control, remote), cwd, record)
                finally:
                    if remote:
                        remote.close(control)
        assert all(start and process_start(pid) != start for pid, start in running.items()), running
        assert [path_identity(path) for path in references] == before
        record('session shutdown reaps the real terminal and its foreground child and preserves the reference display')
        assert all(hashlib.sha256((ROOT/name).read_bytes()).hexdigest() == sha for name, sha in sources.items())
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
