"""Check Linux application windows on a disposable, provisioned Luma test machine.

Run from the repository root. Starts a fresh home and desktop per entry. The
caller supplies OS and network isolation. No acceptance dialogs are confirmed.
"""
import argparse
import csv
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time

from application_model import install_fixture_entry
from validation import wait
from validation_apps import CODE_APP_IDS, ROOT, SESSION, code_command, desktop, executable, startup_result
from validation_dock import activate_window, activate_window_menu

MANIFEST = ROOT / 'tests/fixtures/linux-windows.csv'


def entries(path=MANIFEST):
    applications = {}
    with path.open(encoding='utf-8', newline='') as file:
        table = csv.DictReader(file)
        if table.fieldnames != ['id', 'package', 'backend', 'app_id', 'minimize', 'fill', 'close']:
            raise ValueError('unexpected window test columns')
        for row in table:
            name = row['id']
            if (None in row or None in row.values() or name in applications or
                    not all(re.fullmatch(r'[a-zA-Z0-9_.-]+', row[k]) for k in ('id', 'package')) or
                    (not row['app_id'] and name != 'google-chrome') or
                    row['backend'] not in ('wayland', 'x11') or
                    any(row[k] not in ('0', '1') for k in ('minimize', 'fill', 'close'))):
                raise ValueError(f'invalid window manifest line {table.line_num}')
            checks = dict.fromkeys(('launcher', 'initial_focus', 'active', 'dock', 'in_view'), True)
            if name == 'geeqie':
                checks['handoff'] = True
            if row['minimize'] == '1':
                checks.update(minimize=True, resume=True)
            if row['fill'] == '1':
                checks.update(fill=True, restore=True)
            if row['close'] == '1':
                checks['close'] = True
            applications[name] = dict(id=name, backend=row['backend'], window_app_id=row['app_id'], checks=checks)
    if not applications:
        raise ValueError('empty window manifest')
    return applications


def prepare(desk, home, name):
    for folder in ('Desktop', 'Documents', 'Downloads', 'Pictures', 'Music', 'Videos'):
        (home / folder).mkdir(mode=0o700, exist_ok=True)
    (home / 'Documents' / 'example.txt').write_text('Luma 中文 sample\n', encoding='utf-8')
    command = None
    if name == 'firefox':
        path = home / 'sample.html'
        path.write_text('<!doctype html><title>Local sample</title><input autofocus>', encoding='utf-8')
        command = [os.environ.get('LUMA_TEST_FIREFOX_ESR', 'firefox-esr'), '--no-remote', path.as_uri()]
    elif name == 'code':
        path = home / 'edit.txt'
        path.write_text('Luma sample text', encoding='utf-8')
        command = code_command(home.parent, path)
    elif name in ('org.gnome.Terminal', 'org.gnome.tweaks'):
        command = ['gnome-terminal' if name.endswith('Terminal') else 'gnome-tweaks']
    if command:
        command[0] = executable(command[0])
        install_fixture_entry(desk.run / 'data', name + '.desktop', 'Local window test', command, visible=True)


def windows(desk):
    return [w for w in desk.state()['windows']
            if w['role'] == 'application' and w['mapped'] and w['buffer']]


def exercise(desk, page, item, result):
    name = item['id']
    plan = item['checks']
    checks = result['checks']

    def stage(key):
        result['stage'] = key

    def verify(key, ok):
        checks[key] = bool(ok)
        if not ok:
            raise AssertionError(key)

    def ready():
        return [w for w in windows(desk) if w['visible'] and not w.get('layout_pending')]

    def belongs(w):
        if name == 'chromium':
            return w['app_id'] in ('chromium', 'chromium-browser')
        if name == 'code':
            return w['app_id'] in CODE_APP_IDS
        if name == 'google-chrome' and not w['app_id']:
            return 'Google Chrome' in w['title']
        # The Kdenlive splash is a resizable top-level with its own Dock
        # actions. Check the default project's editor under the test locale.
        if name == 'org.kde.kdenlive' and 'Untitled' not in w['title']:
            return False
        return w['app_id'] == item['window_app_id']

    def target_window(w):
        # Splash and editor can share an app id. Require the tested window
        # actions before measuring focus. Never omit an expected action.
        return (belongs(w) and ('fill' not in plan or w.get('can_maximize')) and
                ('minimize' not in plan or w.get('can_minimize')))

    def front():
        return next((w for w in ready() if w['active'] and target_window(w)), None)

    def prompt(w):
        return (name.startswith('libreoffice-') and
                ('Tip of the Day' in w['title'] or 'Select a Template' in w['title']))

    stage('launcher')
    desk.request_app(name + '.desktop')
    checks['launcher'] = True
    stage('first_buffer')
    started = time.monotonic()
    try:
        wait(ready, 'visible application with a buffer', 60)
    except AssertionError:
        result['startup'] = startup_result(desk.run, name + '.desktop')
        raise
    result['first_buffer_s'] = round(time.monotonic() - started, 2)
    # Some applications map splash windows before creating their first editor.
    page.wait_for_timeout(2500)
    stage('application')
    wait(lambda: any(target_window(w) or prompt(w) or
                     (name == 'chromium' and w['app_id'] == 'gcr-prompter') for w in ready()),
         'application with expected actions or first-run dialog', 30)
    stage('initial_focus')
    for _ in range(3):
        current = next((w for w in ready() if w['active']), None)
        if not current or not prompt(current):
            break
        desk.send('key', 'Escape')
        wait(lambda: all(w['id'] != current['id'] for w in ready()), 'dismissed tip', 5)
        page.wait_for_timeout(250)
    if name == 'chromium' and not front():
        service = next((w for w in ready() if w['app_id'] == 'gcr-prompter'), None)
        if service:
            result['external_prompt'] = True
            checks['initial_focus'] = False
            # Cancel the isolated keyring prompt. Never submit a form or a password.
            if not service['active']:
                activate_window_menu(desk.control, desk.run, service['id'], desk.send)
            wait(lambda: any(w['active'] and w['id'] == service['id'] for w in ready()),
                 'keyring dialog selected', 4)
            desk.send('key', 'Escape')
            target = wait(lambda: next((w for w in ready() if target_window(w)), None), 'browser after cancel', 20)
            if not target['active']:
                activate_window_menu(desk.control, desk.run, target['id'], desk.send)
    w = wait(front, 'expected active application', 15)
    checks.setdefault('initial_focus', True)
    stage('active')
    ident = w['id']
    verify('active', w['active'])
    result['backend'] = w['backend']
    stage('backend')
    if w['backend'].lower() != item['backend'].lower():
        raise AssertionError('display backend changed')

    def same():
        return next((a for a in ready() if a['id'] == ident), None)

    if 'handoff' in plan:
        stage('handoff')

        def transferred():
            owner = (same() or {}).get('x11_owner') or {}
            state = SESSION['read'](desk.run/'application-service-state.json')
            for app in state.get('launches', []):
                if (app['desktop_id'] == name + '.desktop' and app['state'] == 'running'
                        and app['exit_code'] is None and ident in app['window_ids']):
                    pid = app['pid']
                    return (pid != owner['pid'] and os.getsid(owner['pid']) == pid
                            and Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1][0] == 'Z')

        wait(transferred, 'the active image viewer outlives its launcher', 18)
        verify('handoff', bool((active := front()) and active['id'] == ident))

    stage('dock')
    wait(lambda: any(ident in group['window_ids'] for group in
                     SESSION['read'](desk.run / 'shell-state.json')['dock_applications']),
         'window in Dock', 5)
    checks['dock'] = True
    stage('in_view')
    screen = desk.state()['outputs'][0]

    def inside_screen():
        # A Wayland client may still be submitting its response to a
        # size configuration. Keep following the same window through that commit.
        current = same()
        if not current or not current['active']:
            return False
        rect = current.get('presentation') or current
        return (rect['x'] >= -2 and rect['y'] >= -2 and
                rect['x'] + rect['width'] <= screen['width'] + 2 and
                rect['y'] + rect['height'] <= screen['height'] + 2)

    wait(inside_screen, 'foreground window within the screen', 5)
    checks['in_view'] = True
    if 'fill' in plan:
        for value in (not w['maximized'], w['maximized']):
            key = 'fill' if value else 'restore'
            stage(key)
            desk.send('key', 'ctrl+Super_L+f' if value else 'ctrl+Super_L+r')
            wait(lambda: (win := same()) and win['active'] and win['maximized'] == value, key, 5)
            checks[key] = True
            page.wait_for_timeout(200)
    if 'minimize' in plan:
        stage('minimize')
        activate_window_menu(desk.control, desk.run, ident, desk.send, operation='minimize')
        wait(lambda: any(v['id'] == ident and v.get('minimized')
                         for v in desk.state()['windows']), 'minimized', 5)
        checks['minimize'] = True
        stage('resume')
        if desk.state()['dock_keyboard']['active']:
            desk.send('key', 'Escape')
            page.wait_for_timeout(250)
        if windows(desk):
            activate_window_menu(desk.control, desk.run, ident, desk.send)
        else:
            activate_window(desk.control, desk.run, ident, desk.send, overflow='keyboard')
        wait(lambda: (win := same()) and win['active'] and not win['minimized'], 'restored', 5)
        checks['resume'] = True
    if 'close' in plan:
        stage('close')
        prior = {v['id'] for v in windows(desk)}

        def closed_or_confirmed():
            # A pending resize can hide a window from ready() for a frame.
            # Check for withdrawal or a new, visible child on the same snapshot.
            current = windows(desk)
            if all(v['id'] != ident for v in current):
                return 'withdrawn'
            if any(v.get('parent') == ident and v['id'] not in prior and v['visible'] for v in current):
                return 'confirmation'
            return None

        activate_window_menu(desk.control, desk.run, ident, desk.send, operation='close', wait_for_focus=False)
        result['close_result'] = wait(closed_or_confirmed, 'close request or confirmation', 5)
        checks['close'] = True
    stage('complete')


def status(result):
    if result['stage'] != 'complete' or 'error' in result:
        return 'failed'
    if (result['id'] == 'chromium' and result.get('external_prompt') is True and
            result['checks'].get('initial_focus') is False and result['missing'] == ['initial_focus']):
        return 'limited'
    return 'failed' if result['missing'] else 'passed'


def run(item, base, options):
    result = {'id': item['id'], 'stage': 'session', 'checks': {}}
    try:
        with desktop(base, x11=True, ime=True) as (desk, page):
            result['stage'] = 'fixture'
            prepare(desk, base / 'home', item['id'])
            exercise(desk, page, item, result)
    except Exception as error:
        result['error'] = type(error).__name__
        if options.verbose:
            import traceback
            traceback.print_exc()
    result['missing'] = [key for key in item['checks'] if result['checks'].get(key) is not True]
    result['status'] = status(result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('ids', nargs='*', help='explicit desktop ids without the .desktop suffix')
    parser.add_argument('--all', action='store_true', help='run every listed application in order')
    parser.add_argument('--list', action='store_true', help='print the ids without launching any application')
    parser.add_argument('--allow-keyring-prompt', action='store_true',
                        help='still report the Chromium keyring limitation, but allow that result')
    parser.add_argument('--out', type=Path, help='create this new private directory for results')
    parser.add_argument('--verbose', action='store_true', help='show local diagnostics including file names')
    args = parser.parse_args()
    apps = entries()
    if args.list:
        print(*apps, sep='\n')
        return 0
    if bool(args.ids) == args.all or set(args.ids) - apps.keys() or len(set(args.ids)) != len(args.ids):
        parser.error('use --all or one or more distinct ids from --list')
    os.umask(0o077)
    if args.out is None:
        parent = ROOT / '.local/verification'
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder = Path(tempfile.mkdtemp(dir=parent, prefix='linux-windows-'))
    else:
        folder = args.out.absolute()
        folder.mkdir(mode=0o700, parents=True)
    print('Private result directory', folder, flush=True)
    results = []
    for key in (list(apps) if args.all else args.ids):
        # An arbitrarily long report path must not overflow applications'
        # AF_UNIX names (e.g. the image viewer's per-profile command socket).
        with tempfile.TemporaryDirectory(dir='/tmp', prefix='luma-') as temp:
            result = run(apps[key], Path(temp), args)
        results.append(result)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        pending = folder / 'results.json.tmp'
        pending.write_text(json.dumps(results, indent=2) + '\n', encoding='utf-8')
        pending.replace(folder / 'results.json')
    counts = {key: sum(row['status'] == key for row in results) for key in ('passed', 'limited', 'failed')}
    print(json.dumps(counts))
    return int(bool(counts['failed'] or (counts['limited'] and not args.allow_keyring_prompt)))


if __name__ == '__main__':
    sys.exit(main())
