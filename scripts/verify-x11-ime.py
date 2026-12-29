#!/usr/bin/env python3
"""Exercise real Fcitx XIM and native Wayland text input in one isolated session."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import tempfile

from capture import capture
from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window
from validation_remote import RemoteInput
from validation_shell_supervision import replace_shell

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def check_key_order(run, session):
    client = run / 'xim-order'
    subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror',
                    '-I' + str(ROOT / '.local/xwayland-sysroot/usr/include'),
                    ROOT / 'tests/clients/x11_xim_order.c', '-l:libX11.so.6', '-o', client],
                   check=True, timeout=30)
    env = dict(DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'],
               XMODIFIERS='@im=fcitx', LANG='C.UTF-8', HOME=str(run.parent / 'home'))
    subprocess.run([client], env=env, check=True, timeout=10)


def exercise(desk, seat, reconnect, record, *, shell_recovery, product, result):
    run, session, control = desk.run, desk.session, desk.control
    assert session['x11_ime'] and session['xwayland_display'] != session['display']

    def window(name):
        pid = session['x11_pid' if name == 'x11' else 'demo_pid']
        return next((w for w in desk.state()['windows'] if w['pid'] == pid and w['visible'] and w['buffer']), None)

    def focus(name):
        target = wait(lambda: window(name), 'original '+name+' window')
        activate_window(control, run, target['id'], desk.send)
        if name == 'x11':
            box = dict(zip(('x', 'y', 'width', 'height'), SESSION['read'](run/'x11-geometry.json')['entry']))
        else:
            box = dict(x=100, y=160, width=10, height=10)
        desk.click(window(name), box)

    def read(name):
        return SESSION['read'](run/('x11-state.json' if name == 'x11' else 'qt-ime.json'))

    def text(name, expected):
        wait(lambda: read(name).get('text') == expected, f'{name} editor contains {expected!r}')

    def type_text(pinyin):
        if desk.remote:
            desk.send('type', '--clearmodifiers', '--', pinyin)
        else:
            desk.send('type', '--clearmodifiers', '--delay', 65, '--', pinyin)

    def current_input_method():
        return SESSION['read'](run/'session.json')['ime_pid']

    def xim_owner(ime):
        values = Path(f'/proc/{ime}/environ').read_bytes().split(b'\0')
        assert os.fsencode('DISPLAY='+session['xwayland_display']) in values
        assert os.fsencode('XAUTHORITY='+session['xwayland_authority']) in values
        env = dict(os.environ, DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'])
        def registered():
            reply = subprocess.run(['xprop', '-root', 'XIM_SERVERS'], env=env,
                                   capture_output=True, text=True, timeout=3)
            return reply.returncode == 0 and '@server=fcitx' in reply.stdout
        wait(registered, 'Fcitx XIM registration on the private XWayland root')

    def record_fcitx_modules():
        if session.get('stock_ime'):
            from stock_ime_runtime import observe_daemon

            pid = current_input_method()
            runtime = Path(session.get('ime_backports_root') or '/')
            result.setdefault('system_fcitx', []).append(dict(pid=pid, files=observe_daemon(pid, runtime, xim=True)))

    def popup():
        return next((w for w in desk.state()['windows'] if w['visible'] and w['buffer']
                     and w['title'] == 'Fcitx5 Input Window'), None)

    def owned_popup():
        candidate = popup()
        owner = candidate['x11_owner'] if candidate else None
        return candidate if isinstance(owner, dict) and owner['pid'] == current_input_method() else None

    def xim_candidate(pinyin):
        type_text(pinyin)
        candidate = wait(owned_popup, 'mapped Fcitx XIM candidate with confirmed process ownership')
        owner = candidate['x11_owner']
        bounds = desk.state()['outputs'][0]
        assert candidate['backend'] == 'x11' and candidate['role'] == 'popup'
        assert isinstance(owner, dict) and owner['pid'] == current_input_method()
        assert not candidate['active'] and window('x11')['active']
        assert 0 <= candidate['x'] < candidate['x'] + candidate['width'] <= bounds['width']
        assert 0 <= candidate['y'] < candidate['y'] + candidate['height'] <= bounds['height']
        assert not desk.state()['input_method_keyboard_grabbed']
        return candidate

    def qt_ready():
        wait(lambda: desk.state()['input_method_keyboard_grabbed'], 'native Fcitx Wayland grab')

    original = {name: wait(lambda: window(name), f'{name} initial window')['id'] for name in ('x11', 'qt')}
    xim_owner(session['ime_pid'])
    record('Fcitx advertises XIM on the private XWayland display')
    if session.get('ime_backports_root') and ((product or ROOT)/'ime/xim.cpp').is_file():
        check_key_order(run, session)
        record('Xlib filters a queued burst in order, with one outstanding XIM event')
    focus('x11')
    desk.send('key', 'ctrl+space')
    if shell_recovery:
        candidate = xim_candidate('ni')
        active = window('x11')
        fields = ('id', 'pid', 'window_generation')
        identity = {key: active[key] for key in fields}
        candidate_id = candidate['id']
        owner = candidate['x11_owner']
        display = int(session['xwayland_display'].removeprefix(':'))
        record('the original XWayland editor has an uncommitted composition and an owned candidate')

        def require_composition():
            editor = window('x11')
            assert editor and editor['active'] and {key: editor[key] for key in fields} == identity, editor
            assert read('x11').get('text') == ''
            state = desk.state()
            assert not state['input_method_keyboard_grabbed']
            assert state['xwayland_display'] == display
            current = owned_popup()
            assert current and current['id'] == candidate_id and current['x11_owner'] == owner, current
            return current

        def candidate_image():
            current = require_composition()
            scale = desk.state()['outputs'][0]['scale']
            x, y, width, height = (current[key] for key in ('x', 'y', 'width', 'height'))
            frame = capture(session['display'], session['xauthority'], None, session['host_window'])
            return frame.crop(tuple(round(value * scale) for value in (x, y, x + width, y + height)))

        def continue_composition():
            before = candidate_image()
            before.save(run/'xim-before-shell.png')
            type_text('hao')
            after = wait(lambda: image if (image := candidate_image()) != before else None,
                         'XIM renders the continued composition while the replacement Shell is stopped')
            after.save(run/'xim-during-shell.png')
            record('the original XIM candidate updates while the replacement Shell is stopped')

        result['shell_replacement'] = replace_shell(control, run, while_starting=continue_composition, product=product)
        candidate = require_composition()
        assert SESSION['read'](run/'session.json')['xwayland_pid'] == session['xwayland_pid']
        if seat:
            connection = control.request('remote_input_status')['remote_input']
            assert connection['phase'] == 'active' and connection['browser_lease'] == seat.lease
        result['shell_replacement'].update(editor=identity, candidate=candidate['id'],
                                           xwayland_pid=session['xwayland_pid'], same_lease=bool(seat))
        record('the replacement Shell presents both panels without changing the XIM composition')
    else:
        candidate = xim_candidate('nihao')
    text('x11', '')
    record_fcitx_modules()
    capture(session['display'], session['xauthority'], run/'xim-candidates.png', session['host_window'])
    desk.click(candidate, dict(x=10, y=36, width=30, height=14))
    text('x11', '你好')
    wait(lambda: not popup(), 'candidate closes after pointer selection')
    record('XIM candidate is rendered and pointer selection commits actual Chinese without a Wayland grab')
    if shell_recovery:
        editor = window('x11')
        assert editor['active'] and {key: editor[key] for key in fields} == identity
        record('the original editor commits the composition spanning the Shell restart exactly once')

    xim_candidate('ceshi')
    desk.send('key', 'Escape')
    wait(lambda: not popup(), 'Escape hides the XIM candidate')
    text('x11', '你好')
    desk.send('key', 'BackSpace', 'ctrl+space')
    type_text('-ascii')
    text('x11', '你-ascii')
    record('XIM cancels composition and resumes Latin input after Unicode deletion')

    desk.send('key', 'ctrl+space')
    xim_candidate('ceshi')
    focus('qt')
    qt_ready()
    wait(lambda: not popup(), 'switching from XIM to native Wayland hides the old candidate')
    text('x11', '你-ascii')
    desk.send('key', 'ctrl+space')
    type_text('nihao')
    wait(lambda: read('qt').get('preedit', '').replace(' ', '') == 'nihao', 'fresh native Qt preedit')
    desk.send('key', 'space')
    text('qt', '你好')
    text('x11', '你-ascii')
    record('switching to Qt uses fresh native Wayland composition and preserves the X11 editor')

    focus('x11')
    desk.send('key', 'space')
    text('x11', '你-ascii ')
    xim_candidate('nihao')
    if seat:
        seat = reconnect(seat)
        wait(lambda: not popup(), 'the retiring remote lease withdraws its XIM candidate')
        focus('x11')
        desk.send('key', 'space')
        text('x11', '你-ascii  ')
        xim_candidate('nihao')
        record('a fresh RFB lease gets its own XIM composition after disconnect without committing the old one')

    ime_before = current_input_method()
    os.kill(ime_before, signal.SIGKILL)
    ime_after = wait(lambda: p if (p := current_input_method()) != ime_before
                     and desk.state()['input_method_pid'] == p else None, 'replacement Fcitx instance')
    xim_owner(ime_after)
    wait(lambda: not popup(), 'restart clears the old XIM candidate')
    prefix = '你-ascii  ' if seat else '你-ascii '
    text('x11', prefix)
    focus('x11')
    desk.send('key', 'ctrl+space')
    xim_candidate('nihao')
    record_fcitx_modules()
    desk.send('key', '1')
    text('x11', prefix+'你好')
    assert {name: window(name)['id'] for name in original} == original
    record('Fcitx restart restores XIM on the same display and the original editor accepts a fresh composition')

    xim_candidate('ceshi')
    os.kill(session['xwayland_pid'], signal.SIGKILL)
    wait(lambda: desk.state()['xwayland_display'] is None and not popup(), 'private XWayland exits')
    focus('qt')
    qt_ready()
    desk.send('key', 'ctrl+space')
    type_text('nihao')
    wait(lambda: read('qt').get('preedit', '').replace(' ', '') == 'nihao', 'native preedit after XWayland exit')
    desk.send('key', 'space')
    text('qt', '你好你好')
    assert window('qt')['id'] == original['qt']
    record('XWayland exit withdraws the XIM candidate while native Qt can still compose')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--gtk3', choices=('system', 'luma'), default='system')
    parser.add_argument('--shell-recovery', action='store_true',
                        help='replace Shell during an XIM composition in the original XWayland editor')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    product, manifest, launch = ROOT, None, SESSION['launch']
    if args.installed_bundle:
        product, manifest, launch = SESSION['installed_launch'](*args.installed_bundle)
    base = Path(tempfile.mkdtemp(prefix='x11-ime-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run, home = base/'live', base/'home'
    home.mkdir(mode=0o700)
    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identities = [path_identity(p) for p in reference]
    sources = [Path(__file__), *[ROOT/p for p in ('scripts/run-session.py', 'scripts/launch-ime.py',
               'scripts/verify-session-profile.py', 'scripts/validation_dock.py', 'scripts/validation_remote.py',
               'tests/clients/gtk_probe.py', 'dependencies/ime-host-packages.tsv')]]
    source_sha256 = {}
    if (product/'ime/xim.cpp').is_file():
        sources.append(ROOT/'tests/clients/x11_xim_order.c')
    for source in sources:
        relative = source.relative_to(ROOT)
        live_source = source if source == Path(__file__) or source.name == 'x11_xim_order.c' else product/relative
        source_sha256[str(relative)] = hashlib.sha256(live_source.read_bytes()).hexdigest()
    if args.shell_recovery:
        helper = 'scripts/validation_shell_supervision.py'
        source_sha256[helper] = hashlib.sha256((ROOT/helper).read_bytes()).hexdigest()
    result = dict(passed=False, remote=args.remote_input, gtk3=args.gtk3, checks=[], source_sha256=source_sha256,
                  shell_recovery=args.shell_recovery)
    if manifest:
        result['bundle'] = {key: manifest[key] for key in ('name', 'commit', 'profile')}

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        flags = ('--with-x11', '--with-ime', '--with-x11-ime', '--gtk3', args.gtk3)
        if manifest:
            flags += ('--profile', manifest['profile'])
        with launch(run, home, None, remote=args.remote_input, extra_args=flags) as (process, session):
            result['core_sha256'] = session['compositor_build']['sha256']
            if manifest:
                core = Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True)
                assert core == product/'target'/manifest['profile']/'luma-compositor'
                assert bool(session.get('stock_ime')) == bool(manifest.get('ime'))
                assert bool(session.get('ime_backports_root')) == (manifest.get('ime', {}).get('runtime') == 'backports')
            with ControlClient(session['runtime']) as control:
                seat = RemoteInput(session, run, control) if args.remote_input else None
                desk = SESSION['Desktop'](run, session, control, seat)

                def reconnect(previous):
                    nonlocal seat
                    seat = None
                    previous.close(control)
                    seat = desk.remote = RemoteInput(session, run, control)
                    return seat

                try:
                    exercise(desk, seat, reconnect, record, shell_recovery=args.shell_recovery,
                             product=product if manifest else None, result=result)
                finally:
                    if seat:
                        seat.close(control)
        assert process.returncode == 0 and [path_identity(p) for p in reference] == identities
        record('the private session cleaned up and the reference display is unchanged')
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error) or repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
