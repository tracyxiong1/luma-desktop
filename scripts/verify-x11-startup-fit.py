#!/usr/bin/env python3
"""Check the first visible buffers of real XWayland clients on a narrow desktop."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import tempfile
import traceback

from application_model import install_fixture_entry
from control_client import ControlClient
from gtk3_runtime import apply as apply_gtk3
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
GTK, XTERM = 'Luma Startup GTK', 'Luma Startup Xterm'
XTERM_CLASS = 'LumaStartupXterm'
RECT = ('x', 'y', 'width', 'height')


def exercise(desk, remote, home, xterm, result):
    scale = 1.5 if remote else 1

    def output(width, height):
        reply = (remote.configure_output(width, height, scale) if remote else
                 desk.control.request('configure_output', width=width, height=height, scale=scale))
        assert reply['status'] == 'accepted', reply
        return wait(lambda: o if (o := desk.state()['outputs'][0])['presented_configuration_id']
                    == reply['configuration_id'] else None, 'the requested output is presented')['work_area']

    x11 = {'DISPLAY': desk.session['xwayland_display'], 'XAUTHORITY': desk.session['xwayland_authority']}
    data = desk.run/'data'
    compat = ROOT/'.local/compat/usr'
    lib = compat/'lib/x86_64-linux-gnu'
    gtk_env = dict(x11, GDK_BACKEND='x11', GTK_CSD='1', LUMA_GTK_TITLE=GTK, LUMA_GTK_DEFAULT_SIZE='920x688',
                   PYTHONPATH=str(compat/'lib/python3/dist-packages'),
                   GI_TYPELIB_PATH=str(lib/'girepository-1.0'),
                   LD_LIBRARY_PATH=os.pathsep.join(filter(None, (str(lib), os.environ.get('LD_LIBRARY_PATH')))),
                   LUMA_GTK_STATE_LOG=str(desk.run/'startup-gtk.json'),
                   LUMA_GTK_GEOMETRY_LOG=str(desk.run/'startup-gtk-geometry.json'))
    apply_gtk3(gtk_env, desk.session['gtk3_runtime'])
    install_fixture_entry(data, 'org.luma.StartupGtk.desktop', GTK,
                          ['/usr/bin/env', *(f'{key}={value}' for key, value in gtk_env.items()),
                           '/usr/bin/python3', ROOT/'tests/clients/gtk_probe.py'], visible=True,
                          app_ids=['org.luma.GtkProbe'])
    install_fixture_entry(data, 'org.luma.StartupXterm.desktop', XTERM,
                          ['/usr/bin/env', *(f'{key}={value}' for key, value in x11.items()),
                           xterm, '-class', XTERM_CLASS, '-T', XTERM, '-geometry', '145x46', '-e', '/bin/bash'],
                          visible=True, app_ids=[XTERM_CLASS])

    def window(title):
        return next((w for w in desk.state()['windows'] if w['title'] == title and w['backend'] == 'x11'
                     and w['mapped'] and w['visible'] and w['buffer']), None)

    def query(*arguments):
        return subprocess.check_output(arguments, env=dict(os.environ, **x11), text=True, timeout=5)

    def sample(w):
        return {name: w[name] for name in ('id', 'pid', 'x11_id', *RECT, 'buffer')}

    def check_server(w):
        details = query('xwininfo', '-id', str(w['x11_id']))
        fields = ('Absolute upper-left X', 'Absolute upper-left Y', 'Width', 'Height')
        measured = [int(re.search(r'^\s*' + field + r':\s*(-?\d+)', details, re.M)[1]) for field in fields]
        assert measured == [w[name] for name in RECT], (details, sample(w))
        assert (w['buffer']['width'], w['buffer']['height']) == (w['width'], w['height']), sample(w)

    def first_map(desktop, title):
        desk.request_app(desktop)
        w = wait(lambda: window(title), title+' first visible buffer')
        result['first_mapped'][title] = sample(w)
        check_server(w)
        return w

    area = result['work_area'] = output(640, 480)
    terminal = first_map('org.luma.StartupXterm.desktop', XTERM)
    hints = query('xprop', '-id', str(terminal['x11_id']), 'WM_NORMAL_HINTS')
    base = tuple(map(int, re.search(r'base size: (\d+) by (\d+)', hints).groups()))
    increments = tuple(map(int, re.search(r'resize increment: (\d+) by (\d+)', hints).groups()))
    cols, rows = ((area[axis]-start)//step for axis, start, step in zip(('width', 'height'), base, increments))
    assert (terminal['width'], terminal['height']) == tuple(
        start+count*step for start, step, count in zip(base, increments, (cols, rows))), sample(terminal)

    activate_window_menu(desk.control, desk.run, terminal['id'], desk.send)
    desk.send('type', '--clearmodifiers', '--', 'stty size > startup-grid.txt')
    desk.send('key', 'Return')
    grid = home/'startup-grid.txt'
    result['grid'] = wait(lambda: grid.read_text().strip() if grid.is_file() else None, 'the startup PTY accepts input')
    assert result['grid'] == f'{rows} {cols}'
    result['checks'].append('the_fitted_xterm_starts_on_the_expected_pty_grid')

    gtk = first_map('org.luma.StartupGtk.desktop', GTK)
    assert (gtk['width'], gtk['height']) == (area['width'], area['height']), sample(gtk)
    for w in (gtk, terminal):
        assert area['x'] <= w['x'] <= area['x']+area['width']-w['width'], sample(w)
        assert area['y'] <= w['y'] <= area['y']+area['height']-w['height'], sample(w)
    result['checks'].append('first_gtk_and_xterm_buffers_fit_the_work_area_and_x11_hints')

    output(1280, 900)
    # GTK's X11 request includes its client-side decorations.
    sizes = {GTK: (930, 744), XTERM: tuple(start+count*step for start, step, count in zip(base, increments, (145, 46)))}
    for title, original in ((GTK, gtk), (XTERM, terminal)):
        def expanded():
            w = window(title)
            return w if w and not w['layout_pending'] and (w['width'], w['height']) == sizes[title] else None
        w = wait(expanded, title+' returns to the original requested size')
        assert all(w[name] == original[name] for name in ('id', 'pid', 'x11_id'))
        check_server(w)
        result['expanded'][title] = sample(w)
    result['checks'].append('the_same_windows_return_to_the_requested_sizes_when_there_is_room')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    report = Path(tempfile.mkdtemp(prefix='x11-startup-fit-', dir=ROOT/'.local/verification'))
    print(report, flush=True)
    sources = ('scripts/verify-x11-startup-fit.py', 'tests/clients/gtk_probe.py',
               'crates/luma-compositor/src/xwayland.rs', 'crates/luma-compositor/src/x11_layout.rs',
               'crates/luma-compositor/src/window_layout.rs')
    result = dict(passed=False, remote=args.remote_input, checks=[], first_mapped={}, expanded={}, sources={
        path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in sources})
    flags = ('--profile', 'release', '--with-x11')
    if not args.remote_input:
        flags += ('--max-output-size', '3200x2400')
    try:
        xterm = shutil.which('xterm')
        assert xterm, 'Install xterm for the private XWayland test'
        with tempfile.TemporaryDirectory(prefix='luma-x11-startup-fit-') as directory:
            home = Path(directory)
            (home/'.bashrc').write_text("PS1='luma$ '\n")
            run = report/'session'
            with SESSION['launch'](run, home, None, demo=False, remote=args.remote_input,
                                   extra_args=flags) as (process, session):
                result['core'] = session['compositor_build']
                with ControlClient(session['runtime']) as control:
                    remote = RemoteInput(session, run, control) if args.remote_input else None
                    try:
                        exercise(SESSION['Desktop'](run, session, control, remote), remote, home, xterm, result)
                    finally:
                        if remote:
                            remote.close(control)
            assert process.returncode == 0
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
