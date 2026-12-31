#!/usr/bin/env python3
"""Launch a real PTY application from the private Wayland desktop."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import runpy
import time

from application_model import install_fixture_entry, process_start
from control_client import ControlClient
from desktop_catalog import read_entry
from terminal_session import VTE_LIBRARY
from validation import path_identity, record_bundle_seal, verification_root, wait
from validation_remote import desktop_input

ROOT = Path(__file__).resolve().parents[1]
APP_ID = 'org.luma.TerminalProbe'
DESKTOP_ID = APP_ID + '.desktop'
APP_NAME = 'Luma Terminal Probe'
ARGUMENTS = ['argument with spaces', 'literal $HOME', "single'quote", '中文\\参数', '100%', '', '--literal']

spec = importlib.util.spec_from_file_location('session_validation', ROOT/'scripts/verify-session-profile.py')
helpers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)


def echo_lines(image, cell, line):
    """Find the prompt, typed line and longer reply in a cropped terminal canvas."""
    from itertools import groupby
    from PIL import Image, ImageChops

    # Sample unused cells in the same terminal, independent of the color scheme.
    # Skip the first three columns to exclude the cursor on the next line.
    background = image.getpixel((image.width - 1, image.height - 1))
    diff = ImageChops.difference(image, Image.new('RGB', image.size, background))
    ink = diff.convert('L').point(lambda level: 255 if level > 48 else 0)
    left = round(3 * cell)
    ink = ink.crop((left, 0, image.width, image.height))
    rows = ink.getprojection()[1]
    bands = []
    for visible, group in groupby(range(len(rows)), key=rows.__getitem__):
        if visible:
            first, *others = group
            if others and len(others) >= line * .25:
                extent = ink.crop((0, first, ink.width, others[-1] + 1)).getbbox()
                bands.append((first, left + extent[2]))

    # All three fixture lines end with "input". Their right edges advance
    # by 3 and 10 columns. A title bar, blinking cursor or key echo is insufficient.
    for a, b, c in zip(bands, bands[1:], bands[2:]):
        if (abs(a[1] / cell - len('Luma terminal input')) < 2.5
                and abs((b[1] - a[1]) / cell - 3) < .8
                and abs((c[1] - b[1]) / cell - len('Received: ')) < 1
                and all(.65 * line < gap < 1.15 * line for gap in (b[0] - a[0], c[0] - b[0]))):
            return [a, b, c]


def observe_terminal_echo(desk, original, terminal_size):
    import base64
    from io import BytesIO
    from PIL import Image

    columns, rows = terminal_size
    assert columns >= 40 and rows >= 10, 'terminal too small for unwrapped echo observation'
    viewer = desk.remote

    def geometry():
        window = desk.window(APP_ID)
        if (not window or not window['active'] or window['layout_pending']
                or any(window[k] != original[k] for k in ('id', 'pid', 'client_generation', 'window_generation'))
                or window['id'] not in desk.control.request('metrics')['presented_windows']):
            return None
        shown = window.get('presentation') or window
        return [round(shown[k]) for k in ('x', 'y', 'width', 'height')]

    def visible():
        frame = geometry()
        if frame is None:
            return None
        x, y, width, height = frame
        cell, line = width / columns, height / rows
        area = [x, y, round(40 * cell), round(10 * line)]
        # HDViewer checks a single presented output and a 1x canvas.
        encoded = viewer.canvas.evaluate("""(canvas, [x,y,w,h]) => {
            if (!canvas.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}) ||
                !w || !h || x < 0 || y < 0 || x+w > canvas.width || y+h > canvas.height) return null;
            const part = document.createElement('canvas');
            part.width = w;
            part.height = h;
            part.getContext('2d').drawImage(canvas, -x, -y);
            return part.toDataURL().split(',')[1];
        }""", area)
        if encoded:
            raw = base64.b64decode(encoded)
            lines = echo_lines(Image.open(BytesIO(raw)).convert('RGB'), cell, line)
            if lines and frame == geometry():
                viewer.check(desk.control)
                (desk.run/'terminal-echo.png').write_bytes(raw)
                return dict(window=original['id'], area=area, lines=lines, sha256=hashlib.sha256(raw).hexdigest())

    try:
        return wait(visible, 'the HD canvas shows the terminal response to the typed line', 3)
    except Exception as error:
        try:
            viewer.canvas.screenshot(path=desk.run/'terminal-echo-timeout.png', timeout=2000)
        except Exception as screenshot:
            error.add_note(f'Terminal canvas capture also failed: {screenshot!r}')
        raise


def open_with_ready(view, window):
    ui = view.get('ui', {})
    button = ui.get('open', {})
    if (not window or not window['mapped'] or not window['active'] or window['layout_pending']
            or not view.get('request') or view.get('busy') or ui.get('request') != view['request']
            or not ui.get('visible') or not ui.get('list_focused') or not button.get('enabled')):
        return False
    rows = sorted((row for row in ui['handlers'] if row['in_view']), key=lambda row: row['index'])
    # This isolated fixture fits every handler. Qt can focus the first row
    # while the next row is still moving the enabled Open button down.
    if ([row['index'] for row in rows] != list(range(len(view['handlers'])))
            or not any(row['index'] == view['selected'] and row['focused'] for row in rows)):
        return False
    bottom = 0
    for box in [*rows, button]:
        if not (0 <= box['x'] < box['x'] + box['width'] <= window['width']
                and bottom <= box['y'] < box['y'] + box['height'] <= window['height']):
            return False
        bottom = box['y'] + box['height']
    margin = window['width'] - button['x'] - button['width']
    return abs(window['height'] - bottom - margin) <= 1


def exercise(desk, cwd, artifact, backend, record, *, direct_viewer=None):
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
    assert state['term'] == ('xterm-256color' if backend == 'vte' else 'foot')
    assert all(value > 0 for value in state['terminal_size'])
    artifact = artifact.resolve(strict=True)
    info = artifact.stat()
    device = os.major(info.st_dev), os.minor(info.st_dev)
    maps = Path(f'/proc/{original["pid"]}/maps').read_text().splitlines()
    assert any(len(mapping) == 6 and mapping[1] == 'r-xp' and mapping[5] == str(artifact)
               and tuple(int(part, 16) for part in mapping[3].split(':')) == device
               and int(mapping[4]) == info.st_ino
               for line in maps if (mapping := line.split(maxsplit=5)))
    record(f'the locked {backend} terminal runs the original desktop ID, argv and Path on a real PTY',
           window=window['id'], child=state, runtime_sha256=hashlib.sha256(artifact.read_bytes()).hexdigest())
    if backend == 'vte' and direct_viewer is not None:
        # A Terminal=true entry must not open another instance of its command,
        # launch a new interactive shell or inject shortcut letters into stdin.
        for shortcut in ('Super_L+t', 'Super_L+n', 'Super_L+c', 'Super_L+v'):
            desk.send('key', shortcut)
    enter('native or remote input')
    wait(lambda: probe(original).get('lines') == ['native or remote input'], 'real input reaches the terminal program')
    if direct_viewer is not None:
        direct_viewer['terminal_echo'] = observe_terminal_echo(desk, window, state['terminal_size'])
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
    wait(lambda: helpers.read(run/'files-state.json').get('selected_rows') == [0], 'document selected in Files')
    desk.send('key', 'ctrl+alt+o')

    def confirmation():
        view = helpers.read(shell).get('content_open', {})
        window = next((w for w in desk.state()['windows'] if w.get('shell_panel') == 'content_dialog'
                       and w['visible'] and w['buffer']), None)
        ready = open_with_ready(view, window)
        ui = view.get('ui', {})
        button = ui.get('open', {})
        if (direct_viewer is not None and window and button.get('enabled')
                and ui.get('request') == view.get('request')):
            chosen = next((row for row in ui['handlers'] if row['index'] == view['selected']), {})
            sample = dict(window=window['id'], active=window['active'], height=window['height'],
                          y=window['y'], button_y=button['y'], button_height=button['height'],
                          list_focused=ui.get('list_focused'), row=bool(chosen), row_visible=chosen.get('in_view'),
                          row_y=chosen.get('y'), row_height=chosen.get('height'), focused=chosen.get('focused'),
                          handler_count=len(view['handlers']),
                          visible_rows=sorted(row['index'] for row in ui['handlers'] if row['in_view']),
                          ready=ready)
            direct_viewer.setdefault('open_first_candidate', sample)
            direct_viewer['open_last_candidate'] = sample
        if ready and window['id'] in desk.control.request('metrics')['presented_windows']:
            if direct_viewer is not None:
                direct_viewer['open_last_candidate']['presented'] = True
            return view, window, view['ui']['open']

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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    transport = parser.add_mutually_exclusive_group()
    transport.add_argument('--remote-input', action='store_true')
    transport.add_argument('--direct-desktop', action='store_true',
                           help='drive a Headless session through an isolated HD Chromium viewer')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--terminal-backend', choices=('foot', 'vte'))
    args = parser.parse_args(argv)
    product, bundle, launch = ROOT, None, helpers.launch
    if args.installed_bundle:
        store, name = args.installed_bundle
        product, bundle, launch = helpers.installed_launch(store, name)
    flags = ('--terminal-backend', args.terminal_backend) if args.terminal_backend else ()
    if args.direct_desktop:
        flags += ('--direct-desktop', '--remote-fixed-size')
    base = verification_root(ROOT)/f'terminal-launcher-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run, cwd = base/'home', base/'session', base/'Project 路径'
    home.mkdir(parents=True, mode=0o700)
    cwd.mkdir()
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    source_files = {name: product/name for name in (
        'scripts/bootstrap-terminal.sh', 'scripts/desktop_catalog.py', 'scripts/application_content.py',
        'scripts/application_service.py', 'scripts/application_process.py', 'scripts/application_exec_gate.py',
        'scripts/application_model.py', 'scripts/run-session.py', 'scripts/env.sh',
        'dependencies/terminal-packages.txt', 'dependencies/terminal-packages.sha256', 'shell/Shell.qml',
    )}
    source_files.update((name, ROOT/name) for name in (
        'scripts/verify-terminal-launcher.py', 'scripts/verify-session-profile.py',
        'scripts/validation_remote.py', 'scripts/verify-remote-input-integration.py',
        'tests/clients/terminal_probe.py',
    ))
    if args.direct_desktop:
        source_files.update((name, ROOT/name) for name in (
            'scripts/browser_fixture.py', 'scripts/display_lease.py', 'scripts/remote_measurement.py',
            'scripts/validation.py', 'scripts/control_client.py', 'scripts/control_frames.py', 'scripts/releasectl.py',
        ))
        source_files.update((name, product/name) for name in ('scripts/run-session.sh', 'remote/viewer.js'))
    for relative in ('scripts/luma-terminal.py', 'scripts/terminal_session.py',
                     'dependencies/terminal-vte-packages.sha256'):
        if (product/relative).is_file():
            source_files[relative] = product/relative
    if bundle:
        source_files['scripts/verify-release-bundle.py'] = ROOT/'scripts/verify-release-bundle.py'
    sources = {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in source_files.items()}
    result = dict(passed=False, checks=[], source_sha256=sources,
                  input_mode=('Headless HD Chromium' if args.direct_desktop
                              else 'authenticated RFB' if args.remote_input else 'native XTEST'))
    if bundle:
        result['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'payload')}

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        with launch(run, home, None, remote=args.remote_input, demo=False,
                    extra_args=flags,
                    extra_env={'XDG_DATA_DIRS': str(base/'empty-system-entries')}) as (proc, session):
            backend = session.get('terminal_backend', 'foot')
            if args.terminal_backend:
                assert backend == args.terminal_backend
            result['terminal_backend'] = backend
            artifact = product/(VTE_LIBRARY if backend == 'vte' else '.local/terminal/usr/bin/foot')
            result['qt_build'] = session['qt_build']
            result['running_core_sha256'] = hashlib.sha256(Path(f'/proc/{session["compositor_pid"]}/exe').read_bytes()).hexdigest()
            assert result['running_core_sha256'] == session['compositor_build']['sha256']
            if bundle:
                checks = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
                checks['verify_compositor'](session, product, bundle)
                checks['verify_qt'](session['shell_pid'], product, 'shell/main.py')
                record('the real compositor and Shell run from the sealed installation')
            with ControlClient(session['runtime']) as control:
                with desktop_input(args, run, session, product, bundle, control, result) as remote:
                    desk = helpers.Desktop(run, session, control, remote)
                    running = exercise(desk, cwd, artifact, backend, record,
                                       direct_viewer=result['direct_viewer'] if args.direct_desktop else None)
        assert proc.returncode == 0
        assert all(start and process_start(pid) != start for pid, start in running.items()), running
        assert [path_identity(path) for path in references] == before
        record('session shutdown reaps the real terminal and its foreground child and preserves the reference display')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        try:
            result['sources_unchanged'] = all(hashlib.sha256(path.read_bytes()).hexdigest() == sources[source]
                                              for source, path in source_files.items())
        except OSError as error:
            result.update(sources_unchanged=False, source_error=str(error))
        result['passed'] &= result['sources_unchanged']
        if bundle:
            record_bundle_seal(result, store, name, product, bundle)
            result['installed_bundle']['sealed_after_run'] = result['sealed_after_run']
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)
    if not result['passed']:
        raise AssertionError('the terminal verifier sources or installed bundle changed during verification')


if __name__ == '__main__':
    main()
