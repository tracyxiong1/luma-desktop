#!/usr/bin/env python3
"""Verify public GtkWindow modal behavior with real GTK 4 and desktop input."""
import argparse
from contextlib import contextmanager, ExitStack
import hashlib
import json
from pathlib import Path
import re
import runpy
import subprocess
import tempfile
import traceback

from control_client import ControlClient
from releasectl import Releases
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT/'tests/clients/gtk4_modal_probe.py'
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
TITLE = 'GTK 4 Modal '


@contextmanager
def fixture(desk, product, home, args):
    session, run = desk.session, desk.run
    lib = product/'.local/compat/usr/lib'
    arch = lib/'x86_64-linux-gnu'
    state = run/'gtk4-modal.json'
    env = dict(HOME=str(home), PATH='/usr/bin:/bin', LANG='C.UTF-8',
               XDG_RUNTIME_DIR=session['runtime'], XDG_CONFIG_HOME=str(run/'gtk4-config'),
               XDG_CACHE_HOME=str(run/'gtk4-cache'), DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
               GDK_BACKEND=args.backend, GSK_RENDERER='cairo', GTK_IM_MODULE='simple',
               PYTHONPATH=str(lib/'python3/dist-packages'), GI_TYPELIB_PATH=str(arch/'girepository-1.0'),
               LD_LIBRARY_PATH=str(arch), LUMA_GTK4_MODAL_STATE=str(state))
    if args.early_parent:
        env['LUMA_GTK4_MODAL_EARLY'] = '1'
    if args.backend == 'wayland':
        env.update(WAYLAND_DISPLAY=session['wayland_display'], WAYLAND_DEBUG='client')
    else:
        env.update(DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'])
    with (run/'gtk4.log').open('wb') as log:
        child = subprocess.Popen(['/usr/bin/python3', str(PROBE)], env=env,
                                 stdin=subprocess.PIPE, stdout=log, stderr=log, text=True)
        try:
            def read():
                assert child.poll() is None, 'GTK 4 fixture exited. See gtk4.log.'
                return SESSION['read'](state)

            sequence = 0

            def command(action, **fields):
                nonlocal sequence
                sequence += 1
                child.stdin.write(json.dumps(dict(action=action, sequence=sequence, **fields))+'\n')
                child.stdin.flush()
                return wait(lambda: (s if (s := read()).get('sequence') == sequence else None), action)

            wait(read, 'GTK 4 application startup')
            library = (arch/'libgtk-4.so.1').resolve(strict=True)
            assert any(line.endswith(' '+str(library)) for line in
                       Path(f'/proc/{child.pid}/maps').read_text().splitlines())
            yield read, command, dict(path=str(library), sha256=hashlib.sha256(library.read_bytes()).hexdigest(),
                                      version=read()['gtk_version'])
        finally:
            try:
                child.stdin.close()
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
        assert child.returncode == 0


def check_early_parent_trace(log):
    wire = log.read_text()
    roles = {}
    for name in ('Parent', 'Dialog'):
        roles[name] = re.search(r'(xdg_toplevel@\d+)\.set_title\("'+TITLE+name+r'"\)', wire)[1]
    parent_role = re.search(r'(xdg_surface@\d+)\.get_toplevel\(new id '+roles['Parent']+r'\)', wire)[1]
    parent_surface = re.search(r'\.get_xdg_surface\(new id '+parent_role+r', (wl_surface@\d+)\)', wire)[1]
    request = roles['Dialog']+'.set_parent('+roles['Parent']+')'
    attach = parent_surface+'.attach(wl_buffer@'
    assert wire.index(request) < wire.index(attach), 'parent must not have attached a buffer at set_parent'
    return dict(request=request, first_parent_buffer=attach)


def exercise(desk, read, command, args, result, record):
    def mapped():
        return {w['title']: w for w in desk.state()['windows'] if w['mapped'] and w['visible'] and w['buffer']}

    def visible(name, windows):
        return windows.get('Luma Notes' if name == 'Notes' else TITLE+name)

    def window(name):
        return visible(name, mapped())

    def active(name):
        return (w := window(name)) and w['active']

    def activate(name, target):
        result['dock_actions'].append(activate_window_menu(
            desk.control, desk.run, window(name)['id'], desk.send,
            expected_window_id=window(target)['id']))

    def expect(parent, *, modal=True, group=False):
        def matches():
            windows = mapped()
            dialog = visible('Dialog', windows)
            if not dialog or dialog['modal_hint'] is not modal:
                return False
            if dialog['parent'] != (visible(parent, windows)['id'] if parent else None):
                return False
            for name in ('Parent', 'Other', 'Notes'):
                blocked_by_dialog = modal and (name == parent or (group and name != 'Notes'))
                if visible(name, windows)['blocked_by'] != (dialog['id'] if blocked_by_dialog else None):
                    return False
            return True
        wait(matches, 'compositor parent and modal routing')

    def type_into(name, suffix):
        text = read()['text']
        desk.send('key', 'End')
        desk.send('type', '--clearmodifiers', '--', suffix)
        text[name] += suffix
        wait(lambda: read()['text'] == text, f'GTK 4 {name} receives {suffix}')

    wait(lambda: all(window(name) for name in ('Parent', 'Other', 'Notes')), 'three mapped roots')
    if args.early_parent:
        assert read()['dialog_parent'] == 'Parent'
        expect(None)
        result['early_parent_wire'] = check_early_parent_trace(desk.run/'gtk4.log')
        dialog_id = window('Dialog')['id']
        activate('Parent', 'Parent')
        record('an initial Wayland request naming a not-yet-mapped parent stays detached')
        command('parent', parent=None)
        command('parent', parent='Parent')
        expect('Parent')
        assert window('Dialog')['id'] == dialog_id
        activate('Parent', 'Dialog')
        type_into('Dialog', 'reattached')
        record('reissuing set_parent after mapping binds the same dialog and redirects input')
        return

    activate('Parent', 'Parent')
    type_into('Parent', 'before')
    command('open', parent='Parent')
    expect('Parent')
    dialog_id = window('Dialog')['id']
    activate('Parent', 'Dialog')
    type_into('Dialog', 'attached')
    record('GTK 4 modal redirects real Dock activation and key input from its explicit parent')

    note = window('Notes')
    activate('Notes', 'Notes')
    desk.send('mousemove', note['x'] + 92, note['y'] + 176, 'click', 1)
    desk.send('type', '--clearmodifiers', '--', 'independent')
    note_text = desk.run/'input.txt'
    wait(lambda: note_text.is_file() and note_text.read_text() == 'independent', 'real Notes input')
    record('an unrelated Qt application remains interactive')

    assert command('modal', enabled=False)['modal'] is False
    expect('Parent', modal=False)
    activate('Parent', 'Parent')
    type_into('Parent', 'released')
    command('modal', enabled=True)
    wait(lambda: active('Dialog'), 'modal hint redirects the already active parent')
    expect('Parent')
    assert window('Dialog')['id'] == dialog_id
    type_into('Dialog', 'restored')
    record('live modal unset restores parent input and set redirects it without a window remap')

    log = desk.run/'gtk4.log'
    offset = log.stat().st_size
    assert command('parent', parent=None)['dialog_parent'] is None
    x11 = args.backend == 'x11'
    expect(None, group=x11)
    activate('Parent', 'Dialog' if x11 else 'Parent')
    if x11:
        activate('Other', 'Dialog')
        type_into('Dialog', 'group')
    else:
        with log.open() as stream:
            stream.seek(offset)
            assert any('xdg_toplevel@' in line and '.set_parent(nil)' in line for line in stream)
    record('live parent clear follows the backend scope for a detached modal')

    activate('Notes', 'Notes')
    assert command('parent', parent='Other')['dialog_parent'] == 'Other'
    expect('Other')
    assert active('Notes') and window('Dialog')['id'] == dialog_id
    activate('Other', 'Dialog')
    type_into('Dialog', 'reparented')
    record('live reparent moves blocking to the exact new root and preserves unrelated focus')

    command('hide')
    wait(lambda: not window('Dialog') and active('Other'), 'hidden dialog returns focus to its parent')
    type_into('Other', 'visible')
    command('show')
    expect('Other')
    activate('Other', 'Dialog')
    type_into('Dialog', 'remapped')
    command('close')
    wait(lambda: not window('Dialog') and active('Other'), 'closed dialog returns focus to its parent')
    type_into('Other', 'closed')
    record('hiding, remapping and destroying the modal restore real input to the current parent')

    if x11:
        return

    command('parent', window='Other', parent='Parent')
    command('modal', window='Other', enabled=True)
    wait(lambda: window('Parent')['blocked_by'] == window('Other')['id'], 'middle GTK window is modal')
    command('open', parent='Other')
    nested = wait(lambda: (child := window('Dialog')) and child['parent'] == window('Other')['id']
                  and window('Parent')['blocked_by'] == child['id'] and child, 'nested GTK modal')
    activate('Parent', 'Dialog')
    type_into('Dialog', 'nested')
    record('real GTK modal activation follows the chain to its deepest dialog')

    command('hide', window='Other')
    wait(lambda: not window('Other') and active('Dialog')
         and window('Dialog')['parent'] == window('Parent')['id'], 'dialog inherits the visible ancestor')
    assert window('Dialog')['id'] == nested['id']
    type_into('Dialog', 'after-hide')
    record('withdrawing the middle GTK window keeps the original modal dialog focused and active')

    command('modal', window='Other', enabled=False)
    command('show', window='Other')
    wait(lambda: window('Other'), 'middle GTK window remaps')
    expect('Parent')
    assert window('Dialog')['id'] == nested['id']
    assert active('Dialog')
    # GTK's own grab can still filter input in its window group. Check
    # compositor activation now and entry input after closing the dialog.
    activate('Other', 'Other')
    activate('Parent', 'Dialog')
    type_into('Dialog', 'after-remap')
    command('close')
    wait(lambda: not window('Dialog') and active('Parent'), 'closing the inherited modal returns focus to the root')
    type_into('Parent', 'returned')
    activate('Other', 'Other')
    type_into('Other', 'remapped')
    record('the remapped middle window stays unblocked and closing the dialog restores the ancestor input')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backend', choices=['wayland', 'x11'], default='wayland')
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'))
    parser.add_argument('--early-parent', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.early_parent and args.backend != 'wayland':
        parser.error('--early-parent tests xdg-shell mapping rules')
    output = Path(tempfile.mkdtemp(prefix='modal-gtk4-', dir=ROOT/'.local/verification'))
    print(output, flush=True)
    home = output/'home'
    home.mkdir(mode=0o700)
    run = output/'session'
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identities = [path_identity(path) for path in references]
    result = dict(passed=False, backend=args.backend, remote_input=args.remote_input,
                  early_parent=args.early_parent, checks=[], dock_actions=[],
                  sources={str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
                           for p in (PROBE, Path(__file__).resolve())})

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        product, launch, bundle = ROOT, None, None
        if args.installed_bundle:
            store, name = args.installed_bundle
            releases = Releases(Path(store))
            product, bundle = releases.validate(name)
            launch = ['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                      'launch', '--bundle', name, '--']
            result['bundle_commit'] = bundle['commit']
        flags = ['--with-x11'] if args.backend == 'x11' else []
        if args.profile:
            flags += ['--profile', args.profile]
        with SESSION['launch'](run, home, None, remote=args.remote_input, launcher=launch,
                               extra_args=flags) as (process, session):
            result['compositor_build'] = session['compositor_build']
            if bundle:
                executable = Path(f"/proc/{session['compositor_pid']}/exe").resolve(strict=True)
                assert executable == product/'target'/bundle['profile']/'luma-compositor'
                assert hashlib.sha256(executable.read_bytes()).hexdigest() == session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control, ExitStack() as stack:
                remote = None
                if args.remote_input:
                    remote = RemoteInput(session, run, control)
                    stack.callback(remote.close, control)
                desk = SESSION['Desktop'](run, session, control, remote)
                read, command, result['gtk4'] = stack.enter_context(fixture(desk, product, home, args))
                try:
                    exercise(desk, read, command, args, result, record)
                except Exception:
                    result['windows_at_failure'] = desk.state()['windows']
                    result['gtk4_state_at_failure'] = read()
                    raise
        assert process.returncode == 0
        assert [path_identity(path) for path in references] == identities
        record('isolated desktop exits cleanly and preserves the host display identity')
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (output/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
