#!/usr/bin/env python3
"""Verify the global export from an unmodified Qt Widgets QMenuBar."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile

from capture import capture
from control_client import ControlClient
from qt_runtime import prepare as prepare_qt
from validation import path_identity, wait
from validation_dock import activate_window
from validation_orca import OrcaSpeech
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
Accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
COMPAT = ROOT/'.local/compat/usr/lib'


@contextmanager
def qt_probe(desk, xwayland, *, local=False, accessible=False, home=None):
    run, session = desk.run, desk.session
    directory = run/('qt-local-probe' if local else 'qt-menu-probe')
    directory.mkdir(mode=0o700)
    libraries = ROOT/'.local/sysroot/usr/lib/x86_64-linux-gnu'
    environment = dict(os.environ, HOME=str(home or run.parent/'home'), XDG_RUNTIME_DIR=session['runtime'],
                       XDG_CONFIG_HOME=str(run/'config'), XDG_DATA_HOME=str(run/'data'),
                       DBUS_SESSION_BUS_ADDRESS=session['dbus_address'], WAYLAND_DISPLAY=session['wayland_display'],
                       QT_QPA_PLATFORM='wayland', XDG_CURRENT_DESKTOP='Luma', XDG_SESSION_TYPE='wayland',
                       LIBGL_ALWAYS_SOFTWARE='1', LD_LIBRARY_PATH=str(libraries),
                       LUMA_QT_MENU_TEST_DIR=str(directory))
    environment, _ = prepare_qt(environment, 'upstream')
    if accessible:
        environment['QT_LINUX_ACCESSIBILITY_ALWAYS_ON'] = '1'
    if xwayland:
        environment.update(QT_QPA_PLATFORM='xcb', DISPLAY=session['xwayland_display'],
                           XAUTHORITY=session['xwayland_authority'])
        environment.pop('WAYLAND_DISPLAY', None)
        environment['LD_LIBRARY_PATH'] = str(COMPAT/'x86_64-linux-gnu') + ':' + environment.get('LD_LIBRARY_PATH', '')
    else:
        environment.pop('DISPLAY', None)
        environment.pop('XAUTHORITY', None)
    argv = [ROOT/'.local/venv/bin/python', ROOT/'tests/clients/qt_menu_probe.py']
    if local:
        argv.append('--local')
    with (directory/'output.log').open('wb') as log:
        process = subprocess.Popen(argv, env=environment, stdout=log, stderr=subprocess.STDOUT)
    try:
        def window():
            if process.poll() is not None:
                raise RuntimeError((directory/'output.log').read_text())
            return next((w for w in desk.state()['windows'] if w['pid'] == process.pid and w['mapped']
                         and w['visible'] and w['buffer']), None)

        yield wait(window, 'Qt Widgets window maps'), directory
    finally:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)


def exercise(desk, record, xwayland, local_only, orca):
    def panel():
        return SESSION['read'](desk.run/'shell-state.json').get('top_panel', {})

    def menu():
        return panel().get('application_menu', {})

    def window(identity):
        return next((w for w in desk.state()['windows'] if w['id'] == identity), {})

    def focus(w):
        if not window(w['id']).get('active'):
            activate_window(desk.control, desk.run, w['id'], desk.send)

    def open_menu(*, await_preparation=True, keyboard=False):
        if keyboard:
            desk.send('key', 'Super_L+F2')
            wait(lambda: panel().get('native_focused') and panel().get('desktop_focused'), 'the menu bar gets focus')
            desk.send('key', 'Home')
            wait(lambda: panel().get('selected_menu') == 'application', 'App Menu is selected')
            desk.send('key', 'Down')
        else:
            bar = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'menu_bar')
            desk.click(bar, menu()['button'])
        wait(lambda: menu().get('opened') and menu().get('focused'), 'the App Menu receives focus')
        if await_preparation:
            wait(lambda: not menu().get('preparing'), 'the root menu is ready')

    def page(title):
        wait(lambda: menu().get('opened') and menu().get('title') == title, title+' submenu is ready')

    def details():
        open_menu()
        desk.send('key', 'Right')
        page('Tools')
        desk.send('key', 'Down', 'Right')
        page('Details')

    def rows():
        return menu()['entries'][0]['children']

    def widget_state(directory):
        return wait(lambda: (directory/'widget-state').read_text().strip() if (directory/'widget-state').is_file()
                    else None, 'Qt records native and local menubar state')

    def registration(xid):
        return subprocess.check_output([
            'dbus-send', '--session', '--print-reply', '--reply-timeout=2000',
            '--dest=com.canonical.AppMenu.Registrar', '/com/canonical/AppMenu/Registrar',
            'com.canonical.AppMenu.Registrar.GetMenuForWindow', f'uint32:{xid}',
        ], env=dict(os.environ, DBUS_SESSION_BUS_ADDRESS=desk.session['dbus_address']), timeout=3, text=True)

    with qt_probe(desk, xwayland, accessible=bool(orca)) as (qt, directory):
        focus(qt)
        identity = qt['id']
        if local_only:
            assert widget_state(directory) == 'False True' and not window(identity).get('dbus_menu')
            assert not menu().get('visible')
            record('without the registrar, the real Qt window retains its local menu')
            return
        endpoint = wait(lambda: window(identity).get('dbus_menu'), 'Qt publishes its own menu address')
        assert window(identity)['backend'] == ('x11' if xwayland else 'wayland')
        if xwayland:
            assert window(identity)['x11_owner']['pid'] == qt['pid']
            registered = registration(qt['x11_id'])
            assert f'string "{endpoint["bus"]}"' in registered and f'object path "{endpoint["menu"]}"' in registered
            record('the real Qt X11 registration and the verified window address match')
        assert widget_state(directory) == 'True False', widget_state(directory)
        wait(lambda: menu().get('window') == str(identity) and menu().get('visible'), 'the exported menu appears')
        assert rows()[0]['indicator'] == 'check' and not rows()[0]['checked']
        assert rows()[1]['children'][0]['enabled'] is False
        record('an actual Qt QMenuBar publishes the hierarchy, disabled action and unchecked state')
        assert rows()[0].get('shortcut') == 'Ctrl+Shift+M', rows()[0]
        assert rows()[1]['children'][0].get('shortcut') == 'Ctrl+K, Ctrl+L', rows()[1]

        if not orca and panel()['width'] >= 970:
            desk.send('key', 'Super_L+F2')
            wait(lambda: panel()['desktop_focused'], 'menu bar receives keyboard focus')
            desk.send('key', 'Home', 'Right')
            wait(lambda: panel()['selected_menu'] == 'exported-0', 'first exported menu receives focus')
            desk.send('key', 'Down')
            page('Tools')
            wait(lambda: not menu()['preparing'] and menu()['focused'], 'Qt Tools finishes preparation')
            desk.send('key', 'Escape')
            wait(lambda: not menu()['opened'] and panel()['native_focused'], 'return to menu bar')
            desk.send('key', 'Escape')
            wait(lambda: window(identity)['active'], 'return to Qt editor')
            record('the direct keyboard header prepares and opens the Qt Tools submenu')
        checkpoint = orca.checkpoint() if orca else None
        open_menu(keyboard=bool(orca))
        if orca:
            root = orca.hear(checkpoint, 'Tools, submenu')
            checkpoint = orca.checkpoint()
        desk.send('key', 'Right')
        page('Tools')
        if orca:
            unchecked = orca.hear(checkpoint, 'Show grid check box not checked')
            shortcut = orca.hear(checkpoint, 'Shortcut: Ctrl+Shift+M')
            record('Orca speaks the Qt submenu name and the initial unchecked state', speech=[root, unchecked])
            record('Orca reads the exported Qt shortcut after focusing its command', speech=shortcut)
            desk.send('key', 'Escape')
            wait(lambda: not menu().get('opened') and panel().get('native_focused'),
                 'the first Escape returns to the keyboard menu bar')
            checkpoint = orca.checkpoint()
            desk.send('key', 'Escape')
            wait(lambda: not panel().get('native_focused'), 'the second Escape ends keyboard menu bar navigation')
            returned = orca.hear(checkpoint, 'Probe input')
            desk.send('key', 'm')
            typed = directory/'input'
            wait(lambda: typed.is_file() and typed.read_text() == 'm', 'the original Qt widget accepts text')
            record('leaving the popup and then the menu bar restores speech and typing to the original widget',
                   speech=returned)
            open_menu()
            desk.send('key', 'Right')
            page('Tools')
        desk.send('key', 'Return')
        wait(lambda: window(identity).get('title') == 'Qt grid on' and not menu().get('opened'),
             'the original QAction receives the click event')
        wait(lambda: rows()[0]['checked'] and rows()[1]['children'][0]['enabled'], 'Qt publishes its updated states')
        wait(lambda: rows()[0].get('shortcut') == 'Ctrl+Alt+M', 'the real QAction exports the edited shortcut')
        record('Qt exports the original single shortcut, multi-step shortcut and live replacement',
               updated=rows()[0]['shortcut'], multi_step=rows()[1]['children'][0]['shortcut'])
        if orca:
            open_menu()
            checkpoint = orca.checkpoint()
            desk.send('key', 'Right')
            page('Tools')
            checked = orca.hear(checkpoint, 'Show grid check box checked')
            updated_shortcut = orca.hear(checkpoint, 'Shortcut: Ctrl+Alt+M')
            checkpoint = orca.checkpoint()
            desk.send('key', 'Down')
            orca.hear(checkpoint, 'Details, submenu')
            checkpoint = orca.checkpoint()
            desk.send('key', 'Right')
            page('Details')
            steps = orca.hear(checkpoint, 'Shortcut: Ctrl+K, Ctrl+L')
            record('Orca reads the checked state returned by the Qt window', speech=checked)
            record('Orca reads the changed Qt shortcut and both steps of the original combination',
                   speech=[updated_shortcut, steps])
        else:
            details()
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'qt-menu.png', desk.session['host_window'])
        desk.send('key', 'Return')
        wait(lambda: window(identity).get('title') == 'Qt finished 1' and not menu().get('opened'),
             'the nested QAction runs on the original window')
        record('the Qt checkbox updates from the application and the newly enabled nested action executes')

        def select_tools_item(index, *, speak=False):
            open_menu()
            checkpoint = orca.checkpoint() if orca and speak else None
            desk.send('key', 'Right')
            page('Tools')
            if checkpoint is not None:
                orca.hear(checkpoint, 'Show grid check box checked')
                for position in range(1, index + 1):
                    checkpoint = orca.checkpoint()
                    label = rows()[position]['label']
                    desk.send('key', 'Down')
                    orca.hear(checkpoint, label+', submenu')
            else:
                desk.send('key', *(['Down'] * index))
            checkpoint = orca.checkpoint() if orca else None
            desk.send('key', 'Right')
            return checkpoint

        assert rows()[2]['label'] == 'Recent' and not rows()[2]['children']
        checkpoint = select_tools_item(2, speak=True)
        wait(lambda: menu().get('opened') and menu().get('title') == 'Recent'
             and rows()[2]['children'] and menu().get('selection') == 0, 'the original lazy submenu opens with its new action')
        if orca:
            spoken = orca.hear(checkpoint, 'Open recent')
            record('Orca reads the newly populated action on first entry', speech=spoken)
        desk.send('key', 'Return')
        wait(lambda: window(identity).get('title') == 'Qt finished 2' and not menu().get('opened'),
             'the freshly populated action is usable from this opening')
        record('AboutToShow populates the real Qt submenu before the first activation')

        assert rows()[3]['label'] == 'Delayed' and not rows()[3]['children']
        checkpoint = select_tools_item(3, speak=True)
        wait(lambda: (directory/'preparing').is_file(), 'the real Qt delayed callback is running')
        wait(lambda: menu().get('loading'), 'the pending popup displays its delayed status', 2)
        if orca:
            spoken = orca.hear(checkpoint, 'Loading menu', timeout=3)
            record('Orca speaks the delayed preparation status', speech=spoken)
        assert menu().get('preparing') and menu().get('title') == 'Tools'
        try:
            desk.send('key', 'Escape')
            wait(lambda: not menu().get('opened'), 'Escape closes the pending popup')
            open_menu(await_preparation=False)
        finally:
            (directory/'finish-preparation').touch()
        wait(lambda: rows()[3]['children'] and not menu().get('preparing'), 'the original delayed reply has arrived')
        assert menu()['opened'] and menu()['depth'] == 0 and window(identity)['title'] == 'Qt finished 2'
        desk.send('key', 'Escape')
        wait(lambda: not menu().get('opened'), 'the reopened root can be dismissed')
        record('a delayed submenu reply cannot navigate or close the subsequent popup')

        details()
        desk.send('keydown', 'Return')
        try:
            (directory/'change-layout').touch()
            wait(lambda: not menu().get('opened') and rows()[1]['children'][0]['label'] == 'Replacement sample',
                 'Qt layout change retires the old popup')
        finally:
            desk.send('keyup', 'Return')
        assert window(identity)['title'] == 'Qt finished 2'
        details()
        desk.send('key', 'Return')
        wait(lambda: window(identity).get('title') == 'Qt finished 3' and not menu().get('opened'),
             'only a fresh confirmation reaches the replacement action')
        record('a live Qt layout change cancels a held click and allows a fresh activation')

        open_menu()
        desk.send('key', 'Right')
        page('Tools')
        locked = next((row for row in rows() if row['label'] == 'Locked tools'), None)
        assert locked and locked['enabled'] is False, locked
        assert locked['children'][0]['enabled'] is False, locked
        desk.send('key', 'End')
        wait(lambda: menu().get('selection') == 4, 'End stops before the disabled submenu')
        desk.send('key', 'l', 'Down')
        assert menu()['selection'] == 4 and menu()['title'] == 'Tools'
        a11y = Accessibility(desk.session, desk.run)
        try:
            unavailable = a11y.node('Locked tools, submenu', 'menu item')
            assert 'enabled' not in unavailable['states'] and 'sensitive' not in unavailable['states'], unavailable
            x, y, width, height = unavailable['rect']
            assert width > 0 and height > 0, unavailable
            scale = desk.state()['outputs'][0]['scale']
            desk.send('mousemove', round((x + width/2)*scale), round((y + height/2)*scale), 'click', 1)
            a11y.request('press', path=unavailable['path'])
        finally:
            a11y.close()
        assert menu()['opened'] and menu()['title'] == 'Tools' and not menu()['preparing']
        assert not (directory/'locked-prepared').exists() and window(identity)['title'] == 'Qt finished 3'
        record('a disabled submenu remains visible and skips keyboard, pointer and accessible activation',
               states=unavailable['states'], bounds=unavailable['rect'])

        desk.send('key', 'Home', 'Down')
        wait(lambda: menu().get('selection') == 1, 'Details receives keyboard focus')
        desk.send('keydown', 'Right')
        try:
            (directory/'disable-details').touch()
            wait(lambda: rows()[1].get('enabled') is False and menu().get('opened')
                 and menu().get('title') == 'Tools' and menu().get('selection') == 2,
                 'disabling the selected submenu keeps its parent open and focuses Recent')
        finally:
            desk.send('keyup', 'Right')
        assert menu()['title'] == 'Tools' and not menu()['preparing']
        (directory/'enable-details').touch()
        wait(lambda: rows()[1].get('enabled') is True, 'Qt re-enables the same submenu')
        desk.send('key', 'Up', 'Right')
        page('Details')
        desk.send('keydown', 'Return')
        try:
            (directory/'disable-details').touch()
            wait(lambda: rows()[1].get('enabled') is False and not menu().get('opened'),
                 'disabling the current ancestor withdraws its open child page')
        finally:
            desk.send('keyup', 'Return')
        assert window(identity)['title'] == 'Qt finished 3'
        record('Qt availability updates preserve a valid page, restore navigation and cancel a revoked child activation')

        select_tools_item(4)
        wait(lambda: not menu().get('opened') and rows()[0]['label'] == 'New sibling',
             'a sibling change during preparation invalidates the current navigation')
        assert window(identity)['title'] == 'Qt finished 3'
        record('a preparation that also changes the parent layout withdraws the stale popup')

        with qt_probe(desk, xwayland, local=True) as (local, local_directory):
            focus(local)
            assert widget_state(local_directory) == 'False True'
            wait(lambda: not menu().get('visible') and not menu().get('opened'), 'the non-exporting app withdraws the menu')
            assert not window(local['id']).get('dbus_menu')
            focus(qt)
            wait(lambda: menu().get('visible') and menu().get('window') == str(identity), 'switching back restores the original export')
        record('an app opting out retains its local menu and switching back restores the original export')

        environment = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=desk.session['dbus_address'],
                           PYTHONPATH=str(COMPAT/'python3/dist-packages'),
                           GI_TYPELIB_PATH=str(COMPAT/'x86_64-linux-gnu/girepository-1.0'),
                           LD_LIBRARY_PATH=str(COMPAT/'x86_64-linux-gnu'))
        rejected = subprocess.run(['/usr/bin/python3', str(ROOT/'scripts/dbus_menu_worker.py'),
                                   json.dumps(dict(endpoint, pid=os.getpid()))],
                                  env=environment, capture_output=True, timeout=5)
        assert rejected.returncode == 2 and not rejected.stdout, rejected.stderr
        record('the DBusMenu worker rejects an export from a different window process')
    if xwayland:
        wait(lambda: 'string ""' in registration(qt['x11_id']), 'the registrar drops the disconnected Qt peer')
        record('the X11 registrar withdraws the registration when its Qt peer exits')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--xwayland', action='store_true')
    parser.add_argument('--local-only', action='store_true')
    parser.add_argument('--orca-runtime', type=Path)
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='qt-appmenu-', dir=ROOT/'.local/verification'))
    run, home = base/'session', base/'home'
    home.mkdir(mode=0o700)
    reference = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    prior = [path_identity(p) for p in reference]
    sources = ('scripts/run-session.py', 'scripts/appmenu_registrar.py', 'scripts/appmenu_supervision.py',
               'scripts/dbus_menu_worker.py',
               'scripts/gtk_menu_worker.py', 'scripts/verify-qt-application-menu.py', 'scripts/x11_client_identity.py',
               'shell/main.py', 'shell/gtk_menu.py', 'shell/GtkApplicationMenu.qml', 'shell/TopPanel.qml',
               'protocols/kde-appmenu.xml', 'crates/luma-compositor/src/qt_appmenu.rs', 'crates/luma-compositor/src/control.rs',
               'dependencies/smithay/0025-x11-dbus-menu-address.patch', 'tests/clients/qt_menu_probe.py',
               'scripts/validation_orca.py', 'scripts/verify-shell-accessibility.py', 'tests/clients/atspi_probe.py')
    result = dict(passed=False, remote=args.remote_input, xwayland=args.xwayland, local_only=args.local_only,
                  orca=bool(args.orca_runtime), checks=[],
                  source_sha256={path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in sources})

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    flags = [] if args.local_only else ['--with-qt-appmenu']
    if args.xwayland:
        flags.append('--with-x11')
    try:
        environment = {'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1', 'GSETTINGS_BACKEND': 'memory'}
        with SESSION['launch'](run, home, None, remote=args.remote_input, extra_args=flags,
                               extra_env=environment) as (proc, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                orca = OrcaSpeech(args.orca_runtime, session, run) if args.orca_runtime else None
                try:
                    if orca:
                        record('the private Orca and eSpeak NG runtime synthesize audio', speech=orca.start())
                    exercise(SESSION['Desktop'](run, session, control, remote), record, args.xwayland, args.local_only, orca)
                finally:
                    try:
                        if orca:
                            result['orca_cleaned'] = orca.close()
                    finally:
                        if remote:
                            remote.close(control)
        assert result.get('orca_cleaned', True)
        assert proc.returncode == 0 and [path_identity(p) for p in reference] == prior
        record('the private session shuts down with the reference display untouched')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
