"""Pass the current GIO launch's Wayland activation token to the session browser."""
import os
from pathlib import Path
import sys


def forward_activation(env, pid):
    # GTK 3 can leave the parent's XDG_ACTIVATION_TOKEN in the environment
    # while passing a new input token via DESKTOP_STARTUP_ID. Only prefer
    # that notification on a direct GIO launch, never on a Luma launch or
    # for X11 startup IDs. The compositor still validates and consumes it.
    if env.get('GIO_LAUNCHED_DESKTOP_FILE_PID') != str(pid):
        return
    startup = env.get('DESKTOP_STARTUP_ID', '')
    if len(startup) == 32 and startup.isascii() and startup.isalnum():
        env['XDG_ACTIVATION_TOKEN'] = startup


def browser_command(env, argv):
    """Opt in only for the remote session's temporary Chromium entry."""
    if argv[0] != '--collaboration-browser':
        return argv
    argv = argv[1:]
    runtime = Path(env.get('XDG_RUNTIME_DIR', ''))
    if (env.get('XDG_CURRENT_DESKTOP') == 'Luma' and runtime.is_absolute()
            and env.get('DBUS_SESSION_BUS_ADDRESS') == f'unix:path={runtime}/bus'
            and not env.get('AT_SPI_BUS_ADDRESS') and (runtime/'bus').is_socket()
            and runtime.resolve().name.startswith(f'luma-{os.getuid()}-')
            and runtime.stat().st_uid == os.getuid() and not runtime.stat().st_mode & 0o077):
        env['ACCESSIBILITY_ENABLED'] = '1'
        return [argv[0], '--force-renderer-accessibility', *argv[1:]]
    return argv


if __name__ == '__main__':
    forward_activation(os.environ, os.getpid())
    command = browser_command(os.environ, sys.argv[1:])
    os.execv(command[0], command)
