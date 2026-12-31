"""An optional private Xfce desktop for the X11 side of a VNC comparison."""
from pathlib import Path
import shutil
import subprocess
import sysconfig
import time


PACKAGES = ('xfwm4', 'xfce4-panel', 'xfce4-settings', 'xfdesktop4', 'xfconf')


def guest_environment(home, *, runtime=None, address=None):
    """Give each browser private state and only its own desktop's session bus."""
    home.mkdir(mode=0o700)
    paths = dict(XDG_CONFIG_HOME=home/'.config', XDG_CACHE_HOME=home/'.cache', XDG_DATA_HOME=home/'data',
                 XDG_STATE_HOME=home/'state', TMPDIR=home/'tmp')
    for path in paths.values():
        path.mkdir(mode=0o700)
    if runtime is None:
        # A standalone X server (and the version probe) has no session bus.
        # A missing private socket prevents D-Bus from autolaunching one.
        runtime = home/'runtime'
        runtime.mkdir(mode=0o700)
        bus = 'unix:path=' + str(runtime/'no-session-bus')
    else:
        bus = 'unix:path=' + str(Path(runtime)/'bus')
    if address is not None and address != bus:
        raise ValueError('Guest D-Bus address does not match the private runtime')
    return dict(HOME=str(home), PATH='/usr/bin:/bin', LANG='C.UTF-8',
                XDG_CONFIG_DIRS='/etc/xdg', XDG_DATA_DIRS='/usr/local/share:/usr/share',
                XDG_RUNTIME_DIR=str(runtime), DBUS_SESSION_BUS_ADDRESS=bus,
                DBUS_SYSTEM_BUS_ADDRESS='unix:path=' + str(home/'no-system-bus'),
                PULSE_SERVER='unix:' + str(home/'no-pulse'), NO_AT_BRIDGE='1',
                **{key: str(path) for key, path in paths.items()})


def start_desktop(start, home, display, auth, scale):
    # Run only the desktop components. A login session could run the host's
    # autostart entries or use its session bus, config or display.
    home.mkdir(mode=0o700)
    runtime = home / 'runtime'
    runtime.mkdir(mode=0o700)
    config = home / '.config'
    panels = config / 'xfce4/xfconf/xfce-perchannel-xml'
    panels.mkdir(parents=True)
    shutil.copyfile('/etc/xdg/xfce4/panel/default.xml', panels / 'xfce4-panel.xml')
    address = runtime / 'bus'
    env = dict(HOME=str(home), PATH='/usr/bin:/bin', LANG='C.UTF-8',
               DISPLAY=display, XAUTHORITY=auth, GDK_BACKEND='x11', GDK_SCALE=str(scale),
               XDG_RUNTIME_DIR=str(runtime), XDG_CONFIG_HOME=str(config), XDG_CURRENT_DESKTOP='XFCE',
               XDG_SESSION_TYPE='x11', DBUS_SESSION_BUS_ADDRESS='unix:path=' + str(address),
               DBUS_SYSTEM_BUS_ADDRESS='unix:path=' + str(runtime / 'no-system-bus'),
               NO_AT_BRIDGE='1')
    workers = {}

    def launch(name, *args):
        workers[name] = start([name, *args], isolated=env)

    def running():
        for name, process in workers.items():
            if process.poll() is not None:
                raise RuntimeError(f'Xfce reference lost {name} (exit {process.returncode})')
        return True

    def wait(condition, part):
        until = time.monotonic() + 12
        while time.monotonic() < until:
            if running() and condition():
                return
            time.sleep(.1)
        raise RuntimeError('Xfce reference did not initialize ' + part)

    def output(*command):
        return subprocess.check_output(command, env=env, timeout=3, text=True, errors='replace')

    launch('dbus-daemon', '--session', '--nofork', '--nopidfile', '--address=' + env['DBUS_SESSION_BUS_ADDRESS'])
    wait(address.is_socket, 'session bus')
    # Own the settings daemon so it finishes flushing the temporary config
    # before the enclosing desktop fixture removes its private directory.
    multiarch = sysconfig.get_config_var('MULTIARCH')
    launch(f'/usr/lib/{multiarch}/xfce4/xfconf/xfconfd')
    wait(lambda: 'boolean true' in output('dbus-send', '--session', '--print-reply',
                                          '--dest=org.freedesktop.DBus', '/org/freedesktop/DBus',
                                          'org.freedesktop.DBus.NameHasOwner', 'string:org.xfce.Xfconf'),
         'settings service')
    launch('xfwm4', '--compositor=off')
    wait(lambda: '_NET_SUPPORTING_WM_CHECK(WINDOW)' in output('xprop', '-root', '_NET_SUPPORTING_WM_CHECK'),
         'window manager')
    launch('xfsettingsd')
    launch('xfdesktop')
    launch('xfce4-panel')

    def desktop_ready():
        tree = output('xwininfo', '-root', '-tree').lower()
        return 'xfce4-panel' in tree and 'xfdesktop' in tree
    wait(desktop_ready, 'panel and desktop')
    return running, env
