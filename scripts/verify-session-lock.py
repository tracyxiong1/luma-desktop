#!/usr/bin/env python3
"""Exercise the protected Wayland locker with real compositor and input."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import shlex
import signal
import subprocess
import tempfile
import time

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_launch import build_fixture as build_window_fixture
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
HELPERS = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
REMOTE_STRIP = runpy.run_path(str(ROOT/'scripts/verify-menu-bar-material.py'))['remote_strip']
CLIENT = ROOT/'tests/clients/session-lock.c'
BLACK = (0, 0, 0)
LOCK_COLOR = (34, 75, 92)


def build_fixture(base):
    crate = next((ROOT/'.local/cargo/registry/src').glob('*/wayland-protocols-0.32.13'))
    protocol = crate/'protocols/staging/ext-session-lock/ext-session-lock-v1.xml'
    sysroot = ROOT/'.local/sysroot/usr'
    scanner = sysroot/'bin/wayland-scanner'
    source = base/'ext-session-lock-v1.c'
    header = base/'ext-session-lock-v1-client.h'
    for mode, path in [('client-header', header), ('private-code', source)]:
        subprocess.run([scanner, mode, protocol, path], check=True)
    binary = base/'lock-fixture'
    subprocess.run(['cc', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-I'+str(sysroot/'include'), '-I'+str(base), CLIENT, source,
                    '-L'+str(sysroot/'lib/x86_64-linux-gnu'), '-lwayland-client', '-o', binary], check=True)
    return binary, protocol


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def exercise(base, binary, *, remote_input, dual, record, result, options, premature=False, startup_timeout=False,
             manual_retry=False, launcher_entry=False, display_preview=False, preview_shortcut=False,
             withdrawn_focus=False, profile='debug'):
    home, run, commands = base/'home', base/'live', base/'commands'
    home.mkdir(0o700, parents=True)
    commands.mkdir(0o700)
    if premature:
        (commands/'premature').touch()
    locker = base/'locker'
    locker.write_text('#!/bin/sh\nexec '+shlex.join([str(binary), str(commands)])+'\n')
    locker.chmod(0o700)
    extra = ['--session-locker', str(locker)]
    if not result['bundle_commit']:
        extra += ['--profile', profile]
    if preview_shortcut:
        extra += ['--with-ime', '--with-gtk']
    if dual:
        extra += ['--with-virtual-dual-output', '--virtual-secondary-scale', '1.25']
    selected = base/'profile' if display_preview else None
    saved_mode = None
    if selected:
        lease = SessionProfile(selected)
        saved_mode = selected/'config'/('display-virtual.json' if dual else 'display-single.json')
        mode = (dict(topology='virtual', connected=True, scale=1.25, rotation=0) if dual
                else dict(topology='single', width=1280, height=800, scale=1.0))
        saved_mode.write_text(json.dumps(dict(version=1, mode=mode))+'\n')
        saved_mode.chmod(0o600)
        lease.close()
        if dual:
            extra += ['--max-output-size', '3200x2400']

    environment = {'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'} if launcher_entry and not remote_input else None
    with HELPERS['launch'](run, home, selected, remote=remote_input, extra_args=extra,
                           extra_env=environment, **options) as (_, session):
        assert session['display'] != ':1'
        exe = Path(f"/proc/{session['compositor_pid']}/exe")
        if result['bundle_commit']:
            assert exe.resolve() == options['session_root']/'target'/result['bundle_profile']/'luma-compositor'
            if launcher_entry:
                verify_qt = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))['verify_qt']
                verify_qt(session['shell_pid'], options['session_root'], 'shell/main.py')
                record('the running Shell and compositor come from the installed bundle')
        build = digest(exe)
        assert build == session['compositor_build']['sha256']
        result['compositor_builds'].append(build)
        with ControlClient(session['runtime']) as control:
            remote = RemoteInput(session, run, control) if remote_input else None
            try:
                desktop = HELPERS['Desktop'](run, session, control, remote)
                if display_preview:
                    verify_display_preview_lock(desktop, commands, saved_mode, record, result)
                elif preview_shortcut:
                    verify_preview_shortcut_lock(desktop, commands, record, result)
                elif launcher_entry:
                    verify_launcher_lock(desktop, commands, record, result)
                elif withdrawn_focus:
                    verify_withdrawn_focus(desktop, commands, record, result)
                else:
                    verify_lock(desktop, run, commands, binary, dual, record, result, premature, startup_timeout,
                                options.get('session_root', ROOT) if manual_retry else None)
            finally:
                if remote:
                    remote.close(control)


def verify_display_preview_lock(desktop, commands, saved_mode, record, result):
    display = runpy.run_path(str(ROOT/'scripts/verify-display-profile.py'))
    control, run, session = desktop.control, desktop.run, desktop.session
    dual = result['dual_output']
    if dual:
        desktop.send('windowsize', '--sync', session['host_window'], 1920, 960)
        wait(lambda: desktop.state()['outputs'][0]['physical_width'] == 960, 'the two real outputs are ready')
    assert desktop.state()['display_profile']['startup'] == 'loaded'
    previous = saved_mode.read_bytes()

    def modes():
        return [{name: output[name] for name in ('width', 'height', 'physical_width',
                                                  'physical_height', 'scale', 'rotation')}
                for output in desktop.state()['outputs']]

    before = modes()
    display['open_settings'](desktop)
    window = desktop.window(display['APP'])

    def preview():
        if dual:
            display['choose_primary_scale'](desktop, 1.25)
            display['SCALE']['choose'](desktop, 1.5)
            display['ROTATION']['choose'](desktop, 90)
            display['click'](desktop, 'apply')
        else:
            display['edit_single'](desktop)
        wait(lambda: display['settings'](desktop)['ui'].get('confirmation_visible'),
             'Settings shows confirmation for the changed output')
        state = desktop.state()['display_preview']
        assert state['presented'] and modes() != before and saved_mode.read_bytes() == previous
        return state['configuration_id']

    first = preview()
    result['before_lock'] = modes()
    desktop.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
    wait(lambda: control.request('metrics')['session_lock'] == 'locked', 'the real locker confirms')
    result['at_lock'] = dict(modes=modes(), preview=desktop.state()['display_preview'])
    try:
        wait(lambda: modes() == before and desktop.state()['display_preview'] is None
             and not display['settings'](desktop)['ui'].get('confirmation_visible'),
             'locking promptly cancels the dialog and restores the original layout', timeout=4)
    finally:
        result['after_lock'] = dict(modes=modes(), preview=desktop.state()['display_preview'])
    output = desktop.state()['outputs'][0]
    assert output['configuration_id'] > first and saved_mode.read_bytes() == previous
    assert not control.request('metrics')['presented_windows']
    assert control.request('confirm_output_preview', configuration_id=first)['status'] == 'rejected'
    record('locking restores the confirmed output and withdraws the original preview')

    if dual:
        command = dict(output=desktop.state()['outputs'][1]['name'], scale=1.5, rotation=90)
        rejection = control.request('preview_virtual_output', **command)
    else:
        rejection = control.request('preview_output', width=960, height=592, scale=1.25)
    assert rejection['status'] == 'rejected' and modes() == before
    assert saved_mode.read_bytes() == previous
    record('display previews remain unavailable while the locker owns the session')

    (commands/'draw').touch()
    target = tuple((component, component) for component in LOCK_COLOR)
    wait(lambda: capture(session['display'], session['xauthority'], run/'locked-output.png',
                         session['host_window']).getextrema() == target,
         'the painted locker fills the restored physical canvas')
    desktop.send('key', 'a', 'Return')
    wait(lambda: control.request('metrics')['session_lock'] == 'unlocked'
         and (current := desktop.window(display['APP'])) and current['active']
         and (current['id'], current['pid']) == (window['id'], window['pid']),
         'the original Settings window regains focus')
    assert modes() == before and saved_mode.read_bytes() == previous
    assert preview() > first
    desktop.send('key', 'Escape')
    wait(lambda: modes() == before and desktop.state()['display_preview'] is None,
         'a new preview can be started and reverted after unlock')
    assert saved_mode.read_bytes() == previous
    record('unlock returns to the same Settings window and a fresh trial can start')


def verify_preview_shortcut_lock(desktop, commands, record, result):
    run, session, control = desktop.run, desktop.session, desktop.control

    def active():
        return next((window['id'] for window in desktop.state()['windows'] if window['active']), None)

    def client(pid):
        return wait(lambda: next((w for w in desktop.state()['windows']
                                   if w['pid'] == pid and w['mapped'] and w['buffer']), None),
                    'mapped IME fixture')

    def clean_keys():
        def neutral():
            response = control.request('metrics')
            keys = response['system_keys']
            return (not keys['physical_keys'] and not keys['consumed_keys'] and not keys['pending_prefix']
                    and not response['keyboard_pressed_count'] and not response['keyboard_forwarded_pressed_count'])
        wait(neutral, 'no shortcut keys remain held in the system or seat')

    notes, gtk = (client(session[name]) for name in ('demo_pid', 'gtk_pid'))
    result['preview_shortcuts'] = {}
    scenarios = (('keyboard switcher', notes, 'qt-ime.json', 'Tab', 'l'),
                 ('mouse switcher', gtk, 'gtk-state.json', None, 'F4'),
                 ('keyboard overview', gtk, 'gtk-state.json', 'F9', 'F4'))
    for scene, target, filename, opener, trigger in scenarios:
        for path in commands.iterdir():
            path.unlink()
        clean_keys()
        shortcuts = desktop.state()['shortcuts']
        if shortcuts['bindings']['lock_session'] != trigger:
            response = control.request('set_shortcuts', revision=shortcuts['revision'],
                                       bindings=dict(shortcuts['bindings'], lock_session=trigger))
            assert response['status'] == 'accepted', response
        activate_window_menu(control, run, target['id'], desktop.send)
        field = (100, 180, 0, 0)
        if target == gtk:
            field = wait(lambda: HELPERS['read'](run/'gtk-geometry.json').get('entry'), 'GTK editable bounds')
        desktop.click(target, dict(zip(('x', 'y', 'width', 'height'), field)))
        editor = lambda: HELPERS['read'](run/filename)
        wait(lambda: active() == target['id'] and desktop.state()['input_method_keyboard_grabbed'], 'real Fcitx grab')
        desktop.send('key', 'ctrl+a', 'BackSpace')

        def pinyin():
            return editor().get('preedit', '').replace(' ', '') == 'nihao'

        def compose():
            desktop.send('type', '--clearmodifiers', '--', 'nihao')
            wait(lambda: pinyin() or editor().get('text') == 'nihao', 'typing reaches the original editor')
            if not pinyin():
                desktop.send('key', 'ctrl+a', 'BackSpace', 'ctrl+space')
                desktop.send('type', '--clearmodifiers', '--', 'nihao')
                wait(pinyin, 'real Pinyin preedit')

        compose()
        if opener is None:
            dock = wait(lambda: next((w for w in desktop.state()['windows']
                                      if w.get('shell_panel') == 'dock' and w['visible'] and w['buffer']), None),
                        'mapped Dock')
            apps = wait(lambda: HELPERS['read'](run/'shell-state.json').get('switcher_ui', {})
                        .get('buttons', {}).get('apps'), 'Apps button')
            desktop.click(dock, apps)
        else:
            desktop.send('keydown', 'Super_L', 'key', opener)
        overview = opener == 'F9'
        wait(lambda: desktop.state().get('overview') if overview else desktop.state()['switcher']['active'],
             'original preview appears')
        assert active() == target['id'] and editor()['preedit'].replace(' ', '') == 'nihao'
        if opener is None:
            desktop.send('keydown', 'Super_L')
        if trigger != 'l':
            desktop.send('keydown', 'l')
            wait(lambda: control.request('metrics')['system_keys']['physical_keys'] == 2,
                 'former lock key is handled in the preview')
            assert control.request('metrics')['session_lock'] == 'unlocked'
            desktop.send('keyup', 'l')
            wait(lambda: control.request('metrics')['system_keys']['physical_keys'] == 1,
                 'former lock key has been released')
        desktop.send('key', trigger)
        wait(lambda: control.request('metrics')['session_lock'] == 'locked', scene+' locks the session')
        desktop.send('keyup', 'Super_L')
        assert not desktop.state()['switcher']['active'] and desktop.state().get('overview') is None
        assert control.request('metrics')['presented_windows'] == []
        (commands/'draw').touch()
        wait(lambda: (commands/'keyboard').exists() and (commands/'painted').exists(), 'lock surface has focus')
        assert (commands/'enter-keys').read_text().strip() == '0'
        desktop.send('key', 'a', 'Return')
        wait(lambda: control.request('metrics')['session_lock'] == 'unlocked' and active() == target['id'],
             'unlocks to the original editor')
        wait(lambda: desktop.state()['input_method_keyboard_grabbed'], 'Fcitx owns the restored editor')
        wait(lambda: not editor().get('preedit'), 'the original editor discards its old preedit at lock')
        assert editor().get('text', '') == ''
        compose()
        desktop.send('key', 'space')
        wait(lambda: editor().get('text') == '你好', 'original editor receives a real composition commit')
        desktop.send('key', 'ctrl+a', 'BackSpace')
        wait(lambda: editor().get('text') == '', 'ordinary Select All still reaches the original editor')
        clean_keys()
        result['preview_shortcuts'][scene] = dict(binding=trigger, window=target['id'], committed='你好',
                                                 select_all_restored=True)
        record(f'{scene} yields to the lock shortcut during Pinyin preedit and restores the original editor')


def verify_launcher_lock(desktop, commands, record, result):
    run, session = desktop.run, desktop.session

    def shell():
        return HELPERS['read'](run/'shell-state.json')

    def metric():
        return desktop.control.request('metrics')

    def confirm_frame(mode, name, color):
        expected = tuple((value, value) for value in color)
        image = run / f'{mode}-{name}.png'
        wait(lambda: capture(session['display'], session['xauthority'], image,
                             session['host_window']).getextrema() == expected, name+' host pixels')
        if desktop.remote:
            wait(lambda: REMOTE_STRIP(desktop.remote, 80, 384, 96, y=120).getextrema() == expected,
                 name+' authenticated RFB pixels')

    def dock():
        return wait(lambda: next((w for w in desktop.state()['windows'] if w.get('shell_panel') == 'dock'
                                 and w['visible'] and w['buffer']), None), 'mapped Dock')

    def query(text, *keys):
        if not shell().get('catalog_popup_visible'):
            button = wait(lambda: shell().get('switcher_ui', {}).get('buttons', {}).get('launcher'),
                          'Launcher button')
            desktop.click(dock(), button)
        wait(lambda: shell().get('switcher_ui', {}).get('catalog_popup_native_focused')
             and shell()['switcher_ui']['catalog_actions']['search_focused'], 'focused Launcher search')
        desktop.send('key', 'ctrl+a', 'BackSpace')
        desktop.send('type', '--clearmodifiers', '--', text)
        wait(lambda: shell().get('catalog_query') == text
             and [row.get('system_action') for row in shell()['filtered_catalog']] == list(keys),
             'exact Launcher results for '+text)

    wait(lambda: desktop.state().get('session_lock_available') is True, 'configured locker')
    key = 'system:session.lock'
    query('> lock session', key)
    desktop.send('keydown', 'Return')
    try:
        wait(lambda: shell()['system_actions']['pending'] == 1, 'held lock press')
        query('> lock session unknown')
        wait(lambda: shell()['system_actions']['pending'] == 0, 'search revokes held lock press')
    finally:
        desktop.send('keyup', 'Return')
    assert metric()['session_lock'] == 'unlocked' and not shell()['system_actions']['last']
    assert not (commands/'locked').exists()
    record('editing the query while Return is held cancels the original lock press')

    actor = None
    result['launcher_replies'] = {}
    try:
        if not desktop.remote:
            Access = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
            actor = Access(session, run)
            wait(lambda: actor.request('locate'), 'native Shell on AT-SPI')
        for mode in ('keyboard', 'pointer', 'accessibility') if actor else ('keyboard', 'pointer'):
            query('> lock screen', key)
            previous = (shell()['system_actions']['last'] or {}).get('action_id')
            if mode == 'keyboard':
                desktop.send('key', 'Return')
            elif mode == 'pointer':
                box = wait(lambda: shell()['switcher_ui']['catalog_actions']['result'], 'Lock Screen geometry')
                desktop.click(dock(), box)
            else:
                actor.press('Lock Screen', 'list item')

            def reply():
                row = shell()['system_actions']['last'] or {}
                return row if row.get('event') == 'reply' and row['action_id'] != previous else None

            row = wait(reply, mode+' lock reply')
            assert row['action'] == {'type': 'lock_session', 'source': 'launcher'}, row
            assert row['status'] == 'accepted' and row['consumed'] and row['action_state'] == 'applied', row
            assert row['actor'] == ('native_accessibility' if mode == 'accessibility' else 'input'), row
            result['launcher_replies'][mode] = row
            wait(lambda: metric()['session_lock'] == 'locked', mode+' locker confirmation')
            wait(lambda: not shell()['catalog_popup_visible'], 'lock dismisses the Launcher')
            assert metric()['presented_windows'] == []
            confirm_frame(mode, 'protected', BLACK)
            (commands/'draw').touch()
            wait(lambda: (commands/'painted').is_file(), 'lock surface painted')
            confirm_frame(mode, 'locker', LOCK_COLOR)
            desktop.send('key', 'z', 'Return')
            wait(lambda: (commands/'rejected').is_file(), 'incorrect fixture credential rejected')
            assert metric()['session_lock'] == 'locked' and metric()['presented_windows'] == []
            desktop.send('key', 'a', 'Return')
            wait(lambda: metric()['session_lock'] == 'unlocked' and metric()['presented_windows'],
                 'accepted fixture credential restores presentation')
            for marker in commands.iterdir():
                marker.unlink()
            record(mode+' shows the protected frame and locker, then restores the desktop after approved authentication')
        query('> undo')
        record('Lock Screen has no Launcher undo')
    finally:
        if actor:
            actor.close()


def verify_lock(desktop, run, commands, binary, dual, record, result, premature, startup_timeout, retry_root):
    session, control, remote = desktop.session, desktop.control, desktop.remote
    app_env = dict(os.environ, XDG_RUNTIME_DIR=session['runtime'],
                   WAYLAND_DISPLAY=session['wayland_display'])
    app_env.pop('WAYLAND_SOCKET', None)
    subprocess.run([binary, '--probe'], env=app_env, check=True, timeout=5)
    record('the normal Wayland socket does not advertise the lock manager')

    notes = 'org.luma.Probe'
    window = wait(lambda: desktop.window(notes), 'Notes mapped')
    assert len(desktop.state()['outputs']) == (2 if dual else 1)
    notes_text = run/'input.txt'
    notes_spot = (window['x']+100, window['y']+180)

    def text():
        return notes_text.read_text() if notes_text.exists() else ''

    def metric():
        return control.request('metrics')

    def frame(name):
        return capture(session['display'], session['xauthority'], run/(name+'.png'), session['host_window'])

    def solid(name, rgb):
        target = tuple((component, component) for component in rgb)
        wait(lambda: frame(name).getextrema() == target, name)
        if remote:
            wait(lambda: REMOTE_STRIP(remote, 80, 384, 96, y=120).getextrema() == target, name+' over RFB')

    def mark(name):
        path = commands/name
        return wait(lambda: path.is_file() and path.read_text().strip(), name)

    def lock():
        desktop.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
        mark('locked')
        wait(lambda: metric()['session_lock'] == 'locked', 'confirmed lock state')
        assert metric()['presented_windows'] == []

    def reset_commands():
        for entry in commands.iterdir():
            entry.unlink()

    def kill(pid):
        descriptor = os.pidfd_open(pid)
        try:
            signal.pidfd_send_signal(descriptor, signal.SIGKILL)
        finally:
            os.close(descriptor)

    desktop.send('mousemove', *notes_spot, 'click', 1, 'type', '--clearmodifiers', '--', 'before')
    wait(lambda: text() == 'before', 'real Notes input')
    assert frame('00-desktop').getextrema() != ((0, 0),)*3
    if premature:
        desktop.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
        mark('protocol-error')
        wait(lambda: metric()['session_lock'] == 'locker_unavailable', 'premature locker rejected')
        solid('premature-unlock-rejected', BLACK)
        assert metric()['presented_windows'] == [] and text() == 'before'
        record('a premature protocol unlock is rejected and cannot expose the desktop')
        return
    if startup_timeout:
        (commands/'stall-startup').touch()
        desktop.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
        original = int(mark('stalled'))
        assert Path(f'/proc/{original}/status').read_text().split('State:')[1].split()[0] == 'T'
        assert metric()['session_lock'] == 'locking'
        solid('01-stalled-locker', BLACK)
        try:
            replacement = wait(lambda: (commands/'locked').is_file() and (commands/'locked').read_text().strip(),
                               'an external locker that never requested the lock is replaced', timeout=14)
        except AssertionError:
            result['at_startup_timeout'] = dict(state=metric()['session_lock'],
                                                stalled_pid_alive=Path(f'/proc/{original}').exists())
            raise
        assert int(replacement) != original and not Path(f'/proc/{original}').exists()
        solid('02-replacement-protected', BLACK)
        assert text() == 'before' and not metric()['presented_windows']
        record('a live external client that stalls before confirming the lock is replaced behind black frames')
        (commands/'draw').touch()
        solid('03-recovered-credential', LOCK_COLOR)
        assert int(mark('keyboard')) == int(replacement)
        desktop.send('key', 'Return')
        assert int(mark('rejected')) == int(replacement)
        desktop.send('key', 'a', 'Return')
        wait(lambda: metric()['session_lock'] == 'unlocked'
             and HELPERS['read'](run/'qt-ime.json').get('focused') is True, 'fresh credentials restore Notes')
        desktop.send('key', 'c')
        wait(lambda: text() == 'beforec', 'same Note accepts input')
        record('fresh authentication on the replacement returns input to the original application')
        return

    lock()
    solid('01-black-at-confirmation', BLACK)
    record('the confirmed lock frame replaces the entire desktop before the locker paints')

    desktop.send('mousemove', *notes_spot, 'click', 1, 'key', 'b')
    (commands/'draw').touch()
    mark('painted')
    solid('02-locker', LOCK_COLOR)
    desktop.send('key', 'ctrl+alt+shift+End')
    desktop.send('key', 'z', 'Return')
    mark('keyboard')
    mark('rejected')
    assert metric()['session_lock'] == 'locked' and metric()['presented_windows'] == []
    assert text() == 'before'
    record('only the locker receives keyboard input and a rejected credential leaves the session locked')
    record('the emergency exit shortcut leaves the locked session protected and responsive')

    (commands/'retire').touch()
    mark('retired')
    solid('03-role-destroyed', BLACK)
    (commands/'retire').unlink()
    (commands/'replace').touch()
    mark('replaced')
    solid('04-role-replaced', LOCK_COLOR)
    record('destroying just the lock role blanks the output until a replacement commits')

    desktop.send('key', 'a', 'Return')
    mark('unlocked')
    wait(lambda: metric()['session_lock'] == 'unlocked' and metric()['presented_windows'],
         'desktop presents after approved unlock')
    desktop.send('key', 'c')
    wait(lambda: text() == 'beforec', 'restored keyboard focus')
    record('the confirmed locker can unlock and the previously focused Notes receives new input')

    reset_commands()
    lock()
    (commands/'draw').touch()
    solid('05-second-lock', LOCK_COLOR)
    pid = int(mark('pid'))
    info = Path(f'/proc/{pid}/status').read_text()
    assert f'PPid:\t{session["compositor_pid"]}\n' in info
    desktop.send('key', 'a')
    assert int(mark('credential-started')) == pid
    reset_commands()
    kill(pid)
    wait(lambda: not Path(f'/proc/{pid}').exists(), 'original locker is reaped')
    desktop.send('mousemove', *notes_spot, 'click', 1, 'key', 'a', 'Return', 'd')
    solid('06-locker-killed', BLACK)
    try:
        successor = int(wait(lambda: (commands/'locked').is_file() and (commands/'locked').read_text().strip(),
                             'a fresh authenticated lock role after the crash', timeout=3))
    except AssertionError:
        result['after_crash'] = dict(state=metric()['session_lock'], windows=metric()['presented_windows'])
        raise
    assert successor != pid and text() == 'beforec' and metric()['presented_windows'] == []
    assert not (commands/'keyboard').exists()
    (commands/'draw').touch()
    solid('07-locker-recovered', LOCK_COLOR)
    assert int(mark('keyboard')) == successor and mark('enter-keys') == '0'
    desktop.send('key', 'Return')
    assert int(mark('rejected')) == successor and metric()['session_lock'] == 'locked'
    record('a killed locker is replaced after a black frame and the old partial credential is discarded')

    reset_commands()
    (commands/'disconnect').touch()
    wait(lambda: not Path(f'/proc/{successor}').exists(), 'disconnected locker is reaped')
    solid('08-disconnected-locker', BLACK)
    newest = int(mark('locked'))
    assert newest not in (pid, successor)
    (commands/'draw').touch()
    solid('09-fresh-locker', LOCK_COLOR)
    assert int(mark('keyboard')) == newest
    desktop.send('key', 'a', 'Return')
    assert int(mark('unlocked')) == newest
    wait(lambda: metric()['session_lock'] == 'unlocked'
         and HELPERS['read'](run/'qt-ime.json').get('focused') is True, 'same Notes regains focus')
    assert desktop.window(notes)['id'] == window['id']
    desktop.send('key', 'e')
    wait(lambda: text() == 'beforece', 'original application receives fresh input')
    record('a lost private connection also replaces the locker and only fresh authentication restores the original app')

    reset_commands()
    lock()
    if retry_root and session.get('locker_retry_supported'):
        healthy_pid = int(mark('locked'))
        healthy = HELPERS['command'](run, 'restart-locker', session_root=retry_root)
        assert healthy.returncode != 0 and 'not waiting for a retry' in healthy.stderr
        assert int(mark('locked')) == healthy_pid
        record('the explicit command leaves the healthy locker alone')
    retired = set()
    for _ in range(3):
        current = int(mark('locked'))
        assert current not in retired
        retired.add(current)
        reset_commands()
        kill(current)
        wait(lambda: (commands/'locked').is_file(), 'the next retry confirms a real lock')
    final = int(mark('locked'))
    assert final not in retired
    reset_commands()
    kill(final)
    wait(lambda: not Path(f'/proc/{final}').exists() and metric()['session_lock'] == 'locker_unavailable',
         'the last allowed replacement has exited')
    solid('10-restart-limited', BLACK)
    desktop.send('key', 'a', 'Return')
    time.sleep(.4)
    assert not (commands/'pid').exists() and text() == 'beforece' and metric()['presented_windows'] == []
    record('three unsuccessful restarts in a new lock episode stop the crash loop with the desktop still covered')
    if retry_root:
        ordinary = control.request('restart_locker')
        assert ordinary['status'] != 'accepted' and metric()['session_lock'] == 'locker_unavailable'
        if session.get('locker_retry_supported'):
            stale = run/'stale-control'
            stale.mkdir()
            (stale/'session.json').write_text(json.dumps(dict(session, session_start_ticks='0')))
            rejected = HELPERS['command'](stale, 'restart-locker', session_root=retry_root)
            assert rejected.returncode != 0 and 'no longer running' in rejected.stderr
            assert not (commands/'pid').exists() and metric()['locker_retry_available'] is True
            record('an expired session identity cannot request a locker retry')
        requested = HELPERS['command'](run, 'restart-locker', session_root=retry_root)
        if not session.get('locker_retry_supported'):
            compatibility = HELPERS['command'](run, 'restart-locker')
            result['previous_bundle'] = dict(command_status=requested.returncode,
                                             new_cli_status=compatibility.returncode,
                                             lock=metric()['session_lock'])
            assert requested.returncode != 0 and compatibility.returncode != 0
            if 'invalid choice' not in compatibility.stderr:
                assert 'does not support locker retry' in compatibility.stderr
            assert metric()['session_lock'] == 'locker_unavailable' and not (commands/'pid').exists()
            raise AssertionError('the installed version has no explicit locker retry')
        requested.check_returncode()
        recovered = int(mark('locked'))
        assert recovered not in retired | {final} and metric()['presented_windows'] == []
        solid('11-manual-retry-black', BLACK)
        (commands/'draw').touch()
        solid('12-manual-retry-locker', LOCK_COLOR)
        assert int(mark('keyboard')) == recovered and mark('enter-keys') == '0'
        desktop.send('key', 'Return')
        assert int(mark('rejected')) == recovered
        assert metric()['session_lock'] == 'locked' and text() == 'beforece'
        record('only the session owner can retry, and the replacement requires new credentials')

        reset_commands()
        kill(recovered)
        successor = int(mark('locked'))
        assert successor != recovered and metric()['presented_windows'] == []
        record('another failure after explicit recovery uses the reopened automatic retry budget')
        (commands/'draw').touch()
        solid('13-after-retry-crash', LOCK_COLOR)
        assert int(mark('keyboard')) == successor
        desktop.send('key', 'a', 'Return')
        wait(lambda: metric()['session_lock'] == 'unlocked'
             and HELPERS['read'](run/'qt-ime.json').get('focused') is True, 'explicit recovery restores original focus')
        assert desktop.window(notes)['id'] == window['id']
        desktop.send('key', 'f')
        wait(lambda: text() == 'beforecef', 'original Notes still receives real input')
        record('fresh authentication restores the original application and existing input connection')


def verify_withdrawn_focus(desktop, commands, record, result):
    binary, _ = build_window_fixture(commands.parent/'window-build')
    control = desktop.control
    state_file = desktop.run/'focus-probe.json'
    env = dict(os.environ, XDG_RUNTIME_DIR=desktop.session['runtime'],
               WAYLAND_DISPLAY=desktop.session['wayland_display'], LUMA_MODAL_PROTOCOL_LOG=str(state_file))
    env.pop('WAYLAND_SOCKET', None)
    observations = result['focus_observations'] = []

    with (desktop.run/'focus-probe.log').open('wb') as log, subprocess.Popen(
        [binary], env=env, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
    ) as probe:
        sequence = 0

        def client():
            assert probe.poll() is None, probe.returncode
            return HELPERS['read'](state_file)

        def command(text):
            nonlocal sequence
            sequence += 1
            probe.stdin.write((text+'\n').encode())
            probe.stdin.flush()
            wait(lambda: client().get('sequence') == sequence, 'the fixture completes '+text)

        def window(index):
            return next((w for w in desktop.state()['windows']
                         if w['pid'] == probe.pid and w['mapped'] and w['buffer']
                         and w['title'] == f'Luma Protocol {index}'), None)

        def focus(index):
            found = wait(lambda: window(index), 'a mapped native window is available')
            activate_window_menu(control, desktop.run, found['id'], desktop.send)
            wait(lambda: client()['keyboard'] == index and window(index)['active'], 'the chosen window receives focus')
            return found

        def counts():
            return [w['keys'] for w in client()['windows'][:2]]

        def metric():
            return control.request('metrics')

        def marker(name):
            path = commands/name
            return wait(lambda: path.is_file() and path.read_text().strip(), name)

        try:
            wait(lambda: window(0), 'original native role maps')
            command('create 1 -1 0')
            other = wait(lambda: window(1), 'the other native window maps')
            for change in ('unchanged', 'remapped', 'destroyed'):
                original = focus(0)
                before = counts()
                for entry in commands.iterdir():
                    entry.unlink()
                desktop.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
                locker = int(marker('locked'))
                wait(lambda: metric()['session_lock'] == 'locked' and client()['keyboard'] == -1,
                     'the trusted locker takes keyboard focus from the original window')
                assert metric()['presented_windows'] == []
                if change != 'unchanged':
                    command('hide 0' if change == 'remapped' else 'destroy 0')
                    wait(lambda: not window(0), 'the original window withdraws under the lock')
                if change == 'remapped':
                    command('show 0 -1 0')
                    remapped = wait(lambda: window(0), 'the same Wayland role remaps under the lock')
                    assert remapped['id'] == original['id'] and remapped['pid'] == original['pid']
                assert metric()['presented_windows'] == [] and counts() == before
                (commands/'draw').touch()
                assert int(marker('keyboard')) == locker
                desktop.send('key', 'a', 'Return')
                assert int(marker('unlocked')) == locker
                wait(lambda: metric()['session_lock'] == 'unlocked' and metric()['presented_windows'],
                     'the approved unlock restores desktop presentation')
                observed = dict(change=change, original=original['id'], other=other['id'],
                                active=[w['id'] for w in desktop.state()['windows'] if w['active']],
                                client_keyboard=client()['keyboard'], keys_before=before)
                observations.append(observed)
                if change == 'unchanged':
                    wait(lambda: window(0)['active'] and client()['keyboard'] == 0,
                         'the uninterrupted role resumes the original keyboard focus')
                    index = 0
                else:
                    assert observed['active'] == [] and observed['client_keyboard'] == -1, observed
                    desktop.send('key', 'x')
                    index = 0 if change == 'remapped' else 1
                    assert focus(index)['id'] == (original['id'] if index == 0 else other['id'])
                    assert counts() == before, 'input before an explicit window choice must not leak'
                desktop.send('key', 'y')
                expected = before.copy()
                expected[index] += 1
                wait(lambda: counts() == expected, 'only the chosen window receives the fresh key')
                observed.update(key_receiver=window(index)['id'], keys_after=expected)
                record(f'{change} window focus and input after approved unlock')
                wait(lambda: not Path(f'/proc/{locker}').exists(), 'the finished locker is reaped')
        finally:
            if probe.poll() is None:
                probe.terminate()
            probe.wait(timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--dual-output', action='store_true')
    scenario = parser.add_mutually_exclusive_group()
    scenario.add_argument('--startup-timeout', action='store_true')
    scenario.add_argument('--manual-retry', action='store_true')
    scenario.add_argument('--launcher', action='store_true')
    scenario.add_argument('--display-preview', action='store_true')
    scenario.add_argument('--preview-shortcut', action='store_true')
    scenario.add_argument('--withdrawn-focus', action='store_true',
                          help='withdraw and remap the original focus target during an authenticated lock')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.launcher and args.dual_output:
        parser.error('--launcher validates a single output')
    if args.display_preview and args.remote_input:
        parser.error('--display-preview validates the native Settings controls')
    options, bundle = {}, {}
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(name)
        options = dict(session_root=product, launcher=[
            '/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
            'launch', '--bundle', name, '--',
        ])
    scope = 'launcher-lock' if args.launcher else 'preview-shortcut-lock' if args.preview_shortcut else 'session-lock'
    base = Path(tempfile.mkdtemp(prefix=scope+'-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    files = [Path(__file__).resolve(), CLIENT, ROOT/'dependencies/smithay/0026-session-lock-lifecycle.patch',
             ROOT/'dependencies/smithay/source.json', ROOT/'scripts/run-session.py']
    files.extend(ROOT/'crates/luma-compositor/src'/name for name in (
        'control.rs', 'focus.rs', 'handlers/mod.rs', 'handlers/text_input.rs', 'handlers/xdg_shell.rs',
        'ime_gate.rs', 'input.rs', 'main.rs',
        'remote_seat.rs', 'session_lock.rs', 'state.rs', 'switcher_input.rs', 'window_layout.rs',
        'backend.rs', 'output.rs', 'render.rs', 'xwayland.rs',
    ))
    if args.launcher:
        files.extend(ROOT/name for name in ('shell/Shell.qml', 'shell/main.py', 'shell/system_actions.py',
                                           'crates/luma-compositor/src/shell_actions.rs',
                                           'crates/luma-compositor/src/shell_input/popup.rs'))
    if args.display_preview:
        files.extend(ROOT/name for name in ('settings/Displays.qml', 'settings/main.py',
                                           'scripts/verify-display-profile.py', 'scripts/verify-virtual-output-rotation.py',
                                           'scripts/verify-live-output-scale.py'))
    if args.preview_shortcut:
        files.extend(ROOT/name for name in ('crates/luma-compositor/src/switcher.rs',
                                           'crates/luma-compositor/src/overview.rs'))
    if args.withdrawn_focus:
        files.append(ROOT/'tests/clients/modal_protocol.c')
    result = dict(passed=False, remote_input=args.remote_input, dual_output=args.dual_output, display_preview=args.display_preview,
                  startup_timeout=args.startup_timeout, manual_retry=args.manual_retry,
                  launcher=args.launcher, preview_shortcut=args.preview_shortcut, profile=bundle.get('profile', args.profile),
                  withdrawn_focus=args.withdrawn_focus,
                  compositor_builds=[], checks=[], bundle_commit=bundle.get('commit'),
                  bundle_profile=bundle.get('profile'),
                  source_sha256={str(path.relative_to(ROOT)): digest(path) for path in files})
    reference = tuple(map(Path, ('/tmp/.X11-unix/X1', '/tmp/.X1-lock')))
    original = tuple(map(path_identity, reference))

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        binary, protocol = build_fixture(base)
        result['fixture_sha256'] = digest(binary)
        result['protocol_sha256'] = digest(protocol)
        exercise(base, binary, remote_input=args.remote_input, dual=args.dual_output, record=record,
                 result=result, options=options, startup_timeout=args.startup_timeout, manual_retry=args.manual_retry,
                 launcher_entry=args.launcher, display_preview=args.display_preview, preview_shortcut=args.preview_shortcut,
                 withdrawn_focus=args.withdrawn_focus, profile=args.profile)
        if not (args.remote_input or args.dual_output or args.startup_timeout or args.launcher
                or args.display_preview or args.preview_shortcut or args.withdrawn_focus):
            exercise(base/'premature', binary, remote_input=False, dual=False, record=record,
                     result=result, options=options, premature=True, profile=args.profile)
        assert original == tuple(map(path_identity, reference))
        record('the reference display socket and lock retained their identity')
        if args.installed_bundle:
            assert releases.validate(name) == (product, bundle)
            result['bundle_payload_sha256'] = bundle['payload']['sha256']
            record('the installed bundle is still sealed after the run')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
