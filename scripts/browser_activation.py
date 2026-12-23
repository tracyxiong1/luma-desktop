"""Pass the current GIO launch's Wayland activation token to the session browser."""
import os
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


if __name__ == '__main__':
    forward_activation(os.environ, os.getpid())
    os.execv(sys.argv[1], sys.argv[1:])
