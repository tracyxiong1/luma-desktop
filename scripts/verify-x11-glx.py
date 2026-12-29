#!/usr/bin/env python3
"""Require an actual software GLX context on Luma's private XWayland server."""
from pathlib import Path
import runpy
import subprocess
import tempfile

from validation import wait

ROOT = Path(__file__).resolve().parents[1]


def main():
    launch = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))['launch']
    base = ROOT / '.local/verification'
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='glx-', dir=base) as directory:
        root = Path(directory)
        home = root / 'home'
        home.mkdir(mode=0o700)
        client = root / 'glx-test'
        subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror',
                        '-I' + str(ROOT / '.local/xwayland-sysroot/usr/include'),
                        ROOT / 'tests/clients/x11_glx.c', '-l:libGL.so.1', '-l:libX11.so.6', '-o', client],
                       check=True, timeout=30)
        with launch(root / 'run', home, None, demo=False,
                    extra_args=('--profile', 'release', '--headless', '--with-x11')) as (_, session):
            wait((root/'run/x11-state.json').exists, 'the first GTK3 X11 client has initialized')
            gtk = (Path('/proc') / str(session['x11_pid']) / 'maps').read_text()
            if 'libgdk-3.so' not in gtk or 'libLLVM' in gtk or 'swrast_dri.so' in gtk:
                raise AssertionError('An ordinary GTK3 X11 window should not retain an OpenGL driver')
            env = dict(HOME=str(home), DISPLAY=session['xwayland_display'],
                       XAUTHORITY=session['xwayland_authority'], LIBGL_ALWAYS_SOFTWARE='1')
            subprocess.run([client], env=env, check=True, timeout=20)
            # Direct-rendering clients can load llvmpipe. The session-long
            # server should only map its own lightweight software driver.
            maps = (Path('/proc') / str(session['xwayland_pid']) / 'maps').read_text()
            if '/xwayland/mesa/lib/dri/swrast_dri.so' not in maps or 'libLLVM' in maps:
                raise AssertionError('XWayland must use the private non-LLVM Mesa driver')


if __name__ == '__main__':
    main()
