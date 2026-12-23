#!/usr/bin/env python3
"""Create, rename and browse a folder in the system Thunar on native Wayland."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
import time

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

PEER = runpy.run_path(str(Path(__file__).with_name('verify-dolphin-clipboard.py')))
SESSION = PEER['HELPERS']


def exercise(desk, home, base, report):
    folder = home/'Projects'
    folder.mkdir()
    with ExitStack() as stack:
        binary = Path('/usr/bin/thunar').resolve()
        if report['launcher']:
            entry = Path('/usr/share/applications/thunar.desktop')
            report['entry_sha256'] = PEER['digest'](entry)
            version = subprocess.check_output(['dpkg-query', '-W', 'thunar'], text=True)
            desk.request_app(entry.name, query='thunar')
            launch = wait(lambda: next((row for row in SESSION.read(desk.run/'application-launches.json')
                                        if row['desktop_id'] == entry.name), None), 'Launcher starts Thunar')
            report['launch'] = launch
            pid = launch['pid']
        else:
            process, version = stack.enter_context(
                PEER['launch_peer']('thunar', 'wayland', Path('/'), desk.session, home, folder, base))
            pid = process.pid
        report.update(version=version.splitlines()[0], sha256=PEER['digest'](binary))

        def windows():
            current = [w for w in desk.state()['windows'] if w['pid'] == pid
                       and w['mapped'] and w['visible'] and w['backend'] == 'wayland' and w['buffer']]
            report['windows'] = [{key: w[key] for key in ('id', 'active', 'title', 'app_id')} for w in current]
            return current

        main = wait(lambda: next((w for w in windows() if w['role'] == 'application'), None),
                    'System Thunar maps a Wayland window', 20)
        assert Path(f'/proc/{pid}/exe').resolve(strict=True) == binary
        if report['launcher']:
            wait(lambda: any(row['desktop_id'] == entry.name and main['id'] in row['mapped_window_ids']
                             for row in desk.state()['applications']), 'The system desktop entry owns the window')
            wait(lambda: any(w['id'] == main['id'] and w['active'] for w in windows()), 'Thunar starts focused')
            report['steps'].append('Launcher opened ' + main['title'])
            desk.send('key', 'ctrl+l')
            desk.send('key', 'ctrl+a')
            desk.send('type', '--clearmodifiers', '--', str(folder))
            desk.send('key', 'Return')
        elif not main['active']:
            activate_window_menu(desk.control, desk.run, main['id'], desk.send)

        def focused(path):
            wait(lambda: any(w['id'] == main['id'] and w['active'] and w['title'] == path.name + ' - Thunar'
                             for w in windows()), 'Thunar returns focus to ' + path.name)
            report['steps'].append(path.name)

        def edit(key, text, *, cancel=False):
            desk.send('key', key)
            dialog = wait(lambda: next((w for w in windows() if w['id'] != main['id'] and w['active']), None),
                          'Thunar opens a focused dialog for ' + key)
            report['steps'].append(dialog['title'])
            desk.send('key', 'ctrl+a')
            desk.send('type', '--clearmodifiers', '--', text)
            desk.send('key', 'Escape' if cancel else 'Return')
            focused(folder)

        focused(folder)
        create = 'ctrl+shift+N' if desk.remote else 'ctrl+shift+n'
        edit(create, 'cancelled', cancel=True)
        assert not list(folder.iterdir())
        original, renamed = folder/'first draft', folder/'final draft'
        edit(create, original.name)
        wait(original.is_dir, 'Thunar creates the requested folder')
        inode = original.stat().st_ino
        desk.send('key', 'ctrl+a')
        edit('F2', renamed.name)
        wait(renamed.is_dir, 'Thunar renames the selected folder')
        assert list(folder.iterdir()) == [renamed] and renamed.stat().st_ino == inode
        report['renamed_inode'] = inode
        if report['open_html']:
            page = renamed/'报告 #1 + %2F.html'
            page.write_text('''<!doctype html><meta charset="utf-8"><title>Opening</title>
<input autofocus><script>
const field = document.querySelector('input');
// Chrome can show the closed tab's title before its document is interactive.
const reopened = history.state?.opened;
history.replaceState({opened: true}, '');
function update(event) {
    const value = reopened && event?.type !== 'input' ? 'focused' : (field.value || 'ready');
    document.title = decodeURIComponent(location.pathname.split('/').pop()) + ' | ' +
        (reopened ? 'reopened ' : '') + value;
}
field.addEventListener('input', update);
field.addEventListener('focus', update);
if (document.activeElement === field) update();
</script>''', encoding='utf-8')
            digest = PEER['digest'](page)
        # Select All need not position Thunar's icon cursor. Keep the
        # original Ctrl+A regression separate from explicit selection.
        select = 'Home' if report['keyboard_cursor'] or report['double_click'] else 'ctrl+a'
        activate = 'ctrl+o' if report['open_selection'] else 'Return'
        desk.send('key', select, 'key', activate)
        focused(renamed)
        if report['open_html']:
            # The title can precede directory enumeration. Verify the actual
            # selected file in the rename dialog before opening it unchanged.
            time.sleep(.35)
            desk.send('key', 'ctrl+a', 'key', 'F2')
            dialog = wait(lambda: next((w for w in windows() if w['active'] and w['id'] != main['id']), None),
                          'Thunar selects the local HTML document')
            assert page.name in dialog['title'], dialog['title']
            report['steps'].append(dialog['title'])
            desk.send('key', 'Escape')
            focused(renamed)
            if report['double_click']:
                time.sleep(.5)
                from PIL import ImageChops
                def selected_label():
                    shot = capture(desk.session['display'], desk.session['xauthority'], None,
                                   desk.session['host_window'])
                    window = next(w for w in windows() if w['id'] == main['id'])
                    x, y = window['x'], window['y']
                    region = shot.crop((x, y, x + window['width'], y + window['height'])).convert('RGB')
                    red, _, blue = region.split()
                    mask = ImageChops.subtract(blue, red).point(lambda value: 255 if value > 155 else 0)
                    if mask.histogram()[255] > 1000:
                        left, top, right, bottom = mask.getbbox()
                        return (x + (left+right)//2, y + bottom - 8)
                point = wait(selected_label, 'Selected file is painted')
                report['double_click'] = point
                desk.send('mousemove', *point, 'click', 1, 'click', 1)
            elif report['keyboard_cursor']:
                desk.send('key', 'Home', 'key', 'Return')
            else:
                desk.send('key', 'ctrl+a', 'key', activate)
            time.sleep(2)
            capture(desk.session['display'], desk.session['xauthority'], base/'selected.png', desk.session['host_window'])

            def chrome(text, document=page):
                expected = document.name + ' | ' + text
                def match():
                    mapped = [w for w in desk.state()['windows'] if w['mapped'] and w['app_id'] != 'org.luma.Shell']
                    report['mapped'] = [{k: w[k] for k in ('id', 'title', 'app_id', 'pid', 'active', 'visible',
                                                           'backend')} for w in mapped]
                    active = [w for w in mapped if w['visible'] and w['active']]
                    report['foreground'] = [{k: w[k] for k in ('id', 'title', 'app_id', 'pid')} for w in active]
                    return next((w for w in active if w['app_id'] == 'google-chrome' and w['buffer']
                                 and w['title'].removesuffix(' - Google Chrome') == expected), None)
                window = wait(match, 'Chrome displays ' + expected, 20)
                assert window['backend'] == 'wayland'
                executable = Path(f"/proc/{window['pid']}/exe").resolve(strict=True)
                report['browser_exe'] = str(executable)
                assert executable == Path('/opt/google/chrome/chrome').resolve(strict=True)
                identity = [window['id'], window['pid']]
                assert report.setdefault('chrome_window_pid', identity) == identity
                report['steps'].append(window['title'])

            chrome('ready')
            desk.send('type', '--clearmodifiers', '--', 'work')
            chrome('work')
            if report['second_tab']:
                # Keep each directory single-item so Ctrl+A can only open one page.
                other = folder/'Review'
                other.mkdir()
                second = other/'复核 #2 + %23.html'
                second.write_bytes(page.read_bytes())
                activate_window_menu(desk.control, desk.run, main['id'], desk.send)
                focused(renamed)
                desk.send('key', 'ctrl+l', 'key', 'ctrl+a')
                desk.send('type', '--clearmodifiers', '--', str(other))
                desk.send('key', 'Return')
                focused(other)
                time.sleep(.35)
                desk.send('key', select, 'key', activate)
                chrome('ready', second)
                desk.send('type', '--clearmodifiers', '--', 'review')
                chrome('review', second)
                desk.send('key', 'ctrl+1')
                chrome('work')
                desk.send('key', 'ctrl+2')
                chrome('review', second)
                desk.send('key', 'ctrl+w')
                chrome('work')
                # A restored title alone cannot prove the input regained focus.
                desk.send('type', '--clearmodifiers', '--', 'ing')
                chrome('working')
                # If Ctrl+W merely switched tabs, Ctrl+2 would return to Review.
                desk.send('key', 'ctrl+2')
                desk.send('type', '--clearmodifiers', '--', 'now')
                chrome('workingnow')
                desk.send('key', 'ctrl+shift+T' if desk.remote else 'ctrl+shift+t')
                chrome('reopened focused', second)
                desk.send('key', 'ctrl+a')
                desk.send('type', '--clearmodifiers', '--', 'restored')
                chrome('reopened restored', second)
                desk.send('key', 'ctrl+w')
                chrome('workingnow')
                assert PEER['digest'](second) == digest
            desk.send('key', 'ctrl+w')
            focused(other if report['second_tab'] else renamed)
            assert PEER['digest'](page) == digest
        desk.send('key', 'alt+Up')
        focused(folder)
        desk.send('key', 'ctrl+w')
        wait(lambda: not any(w['id'] == main['id'] and w['mapped'] for w in desk.state()['windows']),
             'Thunar closes its main window')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--launcher', action='store_true', help='search for the installed Thunar in Luma Launcher')
    parser.add_argument('--open-html', action='store_true', help='launch Thunar and open an HTML file in system Chrome')
    method = parser.add_mutually_exclusive_group()
    method.add_argument('--double-click', action='store_true')
    method.add_argument('--keyboard-cursor', action='store_true', help='position the icon cursor with Home before Return')
    method.add_argument('--open-selection', action='store_true', help='use Ctrl+A and Ctrl+O for folder and file')
    parser.add_argument('--second-tab', action='store_true', help='open another HTML document in the same Chrome window')
    args = parser.parse_args()
    if args.second_tab and not (args.open_selection or args.keyboard_cursor):
        parser.error('--second-tab requires --open-selection or --keyboard-cursor')
    if args.double_click or args.keyboard_cursor or args.open_selection:
        args.open_html = True
    if args.open_html:
        args.launcher = True
    root = PEER['ROOT']/'.local/verification'
    root.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='thunar-folders-', dir=root))
    print(base, flush=True)
    home, run = base/'home', base/'session'
    home.mkdir()
    report = dict(passed=False, steps=[], remote_input=args.remote_input, launcher=args.launcher)
    report['open_html'] = args.open_html
    report['double_click'] = args.double_click
    report['second_tab'] = args.second_tab
    report['open_selection'] = args.open_selection
    report['keyboard_cursor'] = args.keyboard_cursor
    options = ('--profile', 'release')
    if args.open_html:
        options += ('--chromium-executable', '/usr/bin/google-chrome')
        report['chrome_version'] = subprocess.check_output(['/usr/bin/google-chrome', '--version'], text=True).strip()
    try:
        with SESSION.launch(run, home, base/'profile', demo=False, remote=args.remote_input,
                            extra_args=options) as (_, session), \
                ControlClient(session['runtime']) as control:
            if args.open_html:
                (base/'profile/config/mimeapps.list').write_text(
                    '[Default Applications]\ntext/html=org.luma.Chromium.desktop;\n')
            remote = RemoteInput(session, run, control) if args.remote_input else None
            try:
                exercise(SESSION.Desktop(run, session, control, remote), home, base, report)
            finally:
                if remote:
                    remote.close(control)
        report['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')


if __name__ == '__main__':
    main()
