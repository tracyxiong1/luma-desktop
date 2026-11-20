"""Start a pinned bubblewrap namespace with only the widget runtime and script."""
import os
from pathlib import Path
import subprocess
import sys
import sysconfig

from portal_sandbox import verify


def checked_tool():
    return verify() / 'usr/bin/bwrap'


def spawn(tool, source, channel):
    runtime = Path(sysconfig.get_path('stdlib'))
    libraries = Path('/lib/x86_64-linux-gnu')
    loader = Path('/lib64/ld-linux-x86-64.so.2')
    runner = Path(__file__).with_name('widget_extension_runner.py').resolve()
    with os.fdopen(os.memfd_create('luma-widget-source', os.MFD_CLOEXEC), 'w+b') as payload:
        payload.write(source)
        payload.seek(0)
        fd = payload.fileno()
        command = [
            tool, '--unshare-user', '--disable-userns', '--unshare-net', '--unshare-pid',
            '--unshare-ipc', '--unshare-uts', '--unshare-cgroup-try', '--uid', '65534', '--gid', '65534',
            '--cap-drop', 'ALL', '--die-with-parent', '--new-session', '--clearenv',
            '--ro-bind', sys.executable, '/usr/bin/python3',
            '--ro-bind', runtime, runtime, '--ro-bind', libraries, libraries, '--ro-bind', loader, loader,
            '--ro-bind', runner, '/runner.py', '--ro-bind-data', str(fd), '/widget.py',
            '--remount-ro', '/', '--setenv', 'LANG', 'C.UTF-8', '--chdir', '/',
            '--', '/usr/bin/python3', '-IBS', '/runner.py',
        ]
        return subprocess.Popen(command, cwd='/', env={}, stdin=channel, stdout=channel,
                                stderr=subprocess.DEVNULL, pass_fds=(fd,), start_new_session=True)
