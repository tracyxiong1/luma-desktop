"""Session proxy defaults and per-process desktop compatibility."""
import os
from pathlib import Path

PROXY_NAMES = ('http_proxy', 'https_proxy', 'all_proxy', 'no_proxy')
GTK_THEME_DIR = Path(__file__).resolve().parents[1] / 'ui/gtk'
QT5_PLUGINS = Path(__file__).resolve().parents[1] / '.local/compat/usr/lib/x86_64-linux-gnu/qt5/plugins'
OFFICE_LAUNCHERS = frozenset('/usr/bin/' + name for name in ('wps', 'wpp', 'et', 'wpspdf'))


def adopts_components(session, executable):
    """The WPS suite's resident Bash wrappers wait for a multi-process host.

    Its embedded editors double-fork into their own sessions. The wrapper can
    reap them and keep their real ancestry observable for launch ownership.
    Avoid changing SIGCHLD semantics for regular applications.
    """
    if executable not in OFFICE_LAUNCHERS or not session.get('DISPLAY') or not session.get('XAUTHORITY'):
        return False
    if not Path('/opt/kingsoft/wps-office/office6/wpsoffice').is_file() or not Path(executable).is_file():
        return False
    try:
        fd = os.open(executable, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            return os.read(fd, 64).partition(b'\n')[0].strip() == b'#!/bin/bash'
        finally:
            os.close(fd)
    except OSError:
        return False


def proxy_environment(source):
    """Copy only the standard proxy variables, preserving explicit empty values."""
    proxies = {}
    for name in PROXY_NAMES:
        upper = name.upper()
        if upper in source:
            proxies[upper] = source[upper]
            # Some clients only read lower case. A CGI HTTP_PROXY may come
            # from a request header, so never promote it to http_proxy.
            if name != 'http_proxy' or 'REQUEST_METHOD' not in source:
                proxies[name] = source[upper]
        if name in source:
            proxies[name] = source[name]
    return proxies


def agent_browser_environment(session, home, defaults):
    """Use Luma's GTK window controls in the managed Chromium's private home."""
    # Only include the generated desktop defaults, bundled theme and system
    # paths. The user's XDG search paths can include profile-specific data.
    env = {key: session[key] for key in ('WAYLAND_DISPLAY', 'XDG_RUNTIME_DIR', 'LANG', 'USER') if key in session}
    env.update(HOME=str(home), PATH='/usr/local/bin:/usr/bin:/bin', XDG_SESSION_TYPE='wayland',
               XDG_CURRENT_DESKTOP='Luma:GNOME', XDG_CONFIG_DIRS=f'{defaults}:/etc/xdg',
               XDG_DATA_DIRS=f'{defaults}:{GTK_THEME_DIR}:/usr/local/share:/usr/share')
    return env


def external_environment(session, *, with_ime, qt5_plugins=None):
    """Give Exec and D-Bus clients the same Qt defaults, separate from the shell."""
    environment = dict(session)
    # The shell's raster scene graph cannot host OpenGL textures. Applications
    # choose their own scene graph while still using the session's software GL.
    if environment.get('QT_QUICK_BACKEND') == 'software':
        environment.pop('QT_QUICK_BACKEND')
    if with_ime:
        paths = environment.get('QT_PLUGIN_PATH', '').split(os.pathsep)
        # Use the private Qt 5 client only for the session default. Keep
        # explicit input methods, user plugins and the XCB backend intact.
        if 'QT_IM_MODULE' not in environment:
            if (qt5_plugins and environment.get('QT_QPA_PLATFORM') == 'wayland'
                    and not any(key.startswith('FCITX_QT_') for key in environment)):
                paths.append(str(qt5_plugins))
            environment['QT_IM_MODULE'] = 'fcitx'
            environment.setdefault('QT_IM_MODULES', 'wayland;fcitx')
        if (QT5_PLUGINS / 'platforminputcontexts/libfcitx5platforminputcontextplugin.so').is_file():
            paths.append(str(QT5_PLUGINS))
        if any(paths):
            environment['QT_PLUGIN_PATH'] = os.pathsep.join(dict.fromkeys(filter(None, paths)))
    return environment


def application_environment(session, entry, executable, *, browser_gtk, with_ime=False, qt5_plugins=None):
    """Apply per-executable compatibility only to the child being launched."""
    if entry.desktop_id.startswith('org.luma.'):
        return dict(session)
    # SMPlayer embeds mpv using an X11 window id (--wid). A wl_surface handle
    # is not an XID. Only select xcb when our private X server is available.
    if (executable in ('smplayer', '/usr/bin/smplayer') and session.get('DISPLAY')
            and session.get('XAUTHORITY') and session.get('QT_QPA_PLATFORM') == 'wayland'):
        session = dict(session, QT_QPA_PLATFORM='xcb')
    environment = external_environment(session, with_ime=with_ime, qt5_plugins=qt5_plugins)
    if (browser_gtk and session.get('XDG_CURRENT_DESKTOP') == 'Luma'
            and entry.public().get('system_browser_launcher')
            and executable == entry.command.split()[0]):
        # Chromium selects GTK for both hints. GNOME's GSettings can select
        # direct networking ahead of the session's proxy environment.
        environment['XDG_CURRENT_DESKTOP'] = (
            'Luma:XFCE' if proxy_environment(session) else 'Luma:GNOME')
    return environment
