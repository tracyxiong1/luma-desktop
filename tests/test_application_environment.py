"""Session proxy inheritance and the installed browser's GTK compatibility hint."""
from dataclasses import replace
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from application_environment import (adopts_components, agent_browser_environment, application_environment,
                                         external_environment, proxy_environment)
    from desktop_catalog import DesktopEntry, SYSTEM_BROWSER_COMMANDS


class ApplicationEnvironment(unittest.TestCase):
    def test_only_resident_office_wrappers_adopt_components(self):
        session = dict(DISPLAY=':290', XAUTHORITY='/private/authority')
        with patch.object(Path, 'is_file', return_value=True) as installed, \
                patch('application_environment.os.open', return_value=42) as opened, \
                patch('application_environment.os.read', return_value=b'#!/bin/bash\n') as read, \
                patch('application_environment.os.close') as close:
            for executable in ('/opt/test/wps', '/usr/bin/bash', 'wpp', '/usr/bin/writer'):
                self.assertFalse(adopts_components(session, executable))
            self.assertFalse(adopts_components({}, '/usr/bin/wps'))
            self.assertFalse(adopts_components(dict(DISPLAY=':1'), '/usr/bin/wps'))
            installed.return_value = False
            self.assertFalse(adopts_components(session, '/usr/bin/et'))
            opened.assert_not_called()
            installed.return_value = True
            for name in ('wps', 'wpp', 'et', 'wpspdf'):
                self.assertTrue(adopts_components(session, '/usr/bin/'+name))
            read.return_value = b'\x7fELF'
            self.assertFalse(adopts_components(session, '/usr/bin/wps'))
            read.side_effect = PermissionError()
            self.assertFalse(adopts_components(session, '/usr/bin/wps'))
            self.assertEqual(close.call_count, opened.call_count)

    def test_external_qt_defaults_are_shared_with_dbus_and_do_not_reach_the_shell(self):
        session = dict(QT_QUICK_BACKEND='software', LIBGL_ALWAYS_SOFTWARE='1',
                       QT_QPA_PLATFORM='wayland', QT_PLUGIN_PATH='/custom')
        app = DesktopEntry('org.example.App.desktop', Path('app.desktop'), 'Test', '', '', 'app', '', (), '')
        with tempfile.TemporaryDirectory() as root, patch('application_environment.QT5_PLUGINS', Path(root)):
            enabled = external_environment(session, with_ime=True)
            self.assertEqual(enabled['QT_PLUGIN_PATH'], '/custom')
            plugin = Path(root)/'platforminputcontexts/libfcitx5platforminputcontextplugin.so'
            plugin.parent.mkdir()
            plugin.touch()
            enabled = external_environment(session, with_ime=True)
            self.assertEqual(enabled['QT_PLUGIN_PATH'], '/custom:'+root)
            self.assertEqual(enabled['QT_IM_MODULE'], 'fcitx')
            self.assertEqual(enabled['QT_IM_MODULES'], 'wayland;fcitx')
            private = Path(root)/'private'
            wayland = dict(session, QT_QPA_PLATFORM='wayland')
            bus = external_environment(wayland, with_ime=True, qt5_plugins=private)
            self.assertEqual(bus['QT_PLUGIN_PATH'], f'/custom:{private}:{root}')
            self.assertEqual(bus, application_environment(wayland, app, 'app', browser_gtk=False,
                                                          with_ime=True, qt5_plugins=private))
            for override in (dict(QT_QPA_PLATFORM='xcb'), dict(QT_IM_MODULE='fcitx'),
                             dict(QT_IM_MODULE='custom'), dict(FCITX_QT_ENABLE_SURROUNDING_TEXT='0')):
                env = external_environment(wayland | override, with_ime=True, qt5_plugins=private)
                self.assertEqual(env['QT_PLUGIN_PATH'], '/custom:' + root)
            self.assertEqual(enabled, external_environment(enabled, with_ime=True))
            self.assertEqual(enabled, application_environment(session, app, 'app', browser_gtk=False, with_ime=True))
            self.assertNotIn('QT_QUICK_BACKEND', enabled)
            self.assertEqual(enabled['LIBGL_ALWAYS_SOFTWARE'], '1')
            disabled = external_environment(session, with_ime=False)
            self.assertNotIn('QT_IM_MODULE', disabled)
            self.assertNotIn('QT_IM_MODULES', disabled)
            self.assertEqual(disabled['QT_PLUGIN_PATH'], '/custom')
            builtin = replace(app, desktop_id='org.luma.Notes.desktop')
            self.assertEqual(application_environment(session, builtin, 'app', browser_gtk=False, with_ime=True), session)
            self.assertEqual(application_environment(session, builtin, 'app', browser_gtk=False,
                                                     with_ime=True, qt5_plugins=private), session)
            self.assertEqual(external_environment(session, with_ime=False, qt5_plugins=private), disabled)
        self.assertEqual(session['QT_QUICK_BACKEND'], 'software')
        override = external_environment(dict(QT_IM_MODULE='custom', QT_QUICK_BACKEND='custom'), with_ime=True)
        self.assertEqual(override['QT_IM_MODULE'], 'custom')
        self.assertNotIn('QT_IM_MODULES', override)
        self.assertEqual(override['QT_QUICK_BACKEND'], 'custom')

    def test_xid_embedding_requires_the_private_x_display(self):
        session = dict(DISPLAY=':290', XAUTHORITY='/private/authority', QT_QPA_PLATFORM='wayland')
        entry = DesktopEntry('smplayer.desktop', Path('smplayer.desktop'), 'Player', '', '', 'smplayer', '', (), '')
        def platform(argv, **extra):
            return application_environment({**session, **extra}, entry, argv, browser_gtk=False)['QT_QPA_PLATFORM']
        self.assertEqual(platform('smplayer'), 'xcb')
        self.assertEqual(platform('/usr/bin/smplayer'), 'xcb')
        self.assertEqual(platform('smplayer', DISPLAY=''), 'wayland')
        self.assertEqual(platform('smplayer', XAUTHORITY=''), 'wayland')
        self.assertEqual(platform('smplayer', QT_QPA_PLATFORM='other'), 'other')
        self.assertEqual(platform('/opt/vendor/smplayer'), 'wayland')
        self.assertEqual(platform('mpv'), 'wayland')

    def test_proxy_defaults_preserve_case_and_explicit_opt_out(self):
        session = dict(HTTP_PROXY='http://a', http_proxy='', HTTPS_PROXY='http://b',
                       ALL_PROXY='socks5://c', NO_PROXY='localhost,.example.test',
                       no_proxy='localhost', UNRELATED='not for a restricted launch')
        self.assertEqual(proxy_environment(session), dict(
            HTTP_PROXY='http://a', http_proxy='', HTTPS_PROXY='http://b', https_proxy='http://b',
            ALL_PROXY='socks5://c', all_proxy='socks5://c', NO_PROXY='localhost,.example.test',
            no_proxy='localhost'))
        self.assertNotIn('http_proxy', proxy_environment(dict(HTTP_PROXY='header', REQUEST_METHOD='GET')))
        self.assertEqual(proxy_environment({}), {})

    def test_agent_browser_uses_luma_controls_without_inheriting_the_session_profile(self):
        session = dict(WAYLAND_DISPLAY='wayland-1', XDG_RUNTIME_DIR='/runtime', LANG='C.UTF-8', USER='agent',
                       HOME='/personal', PATH='/personal/bin', XDG_CURRENT_DESKTOP='Luma',
                       XDG_CONFIG_HOME='/personal/config', XDG_CONFIG_DIRS='/personal/config-dirs',
                       XDG_DATA_DIRS='/personal/data', GTK_THEME='other', DBUS_SESSION_BUS_ADDRESS='private',
                       CHROME_USER_DATA_DIR='/personal/chrome', HTTPS_PROXY='http://proxy.test')
        original = session.copy()
        defaults = Path('/runtime/desktop-defaults')
        theme = Path(__file__).resolve().parents[1] / 'ui/gtk'
        env = agent_browser_environment(session, Path('/fresh'), defaults)
        self.assertEqual(session, original)
        self.assertEqual(env, dict(WAYLAND_DISPLAY='wayland-1', XDG_RUNTIME_DIR='/runtime', LANG='C.UTF-8',
                                   USER='agent', HOME='/fresh', PATH='/usr/local/bin:/usr/bin:/bin',
                                   XDG_SESSION_TYPE='wayland', XDG_CURRENT_DESKTOP='Luma:GNOME',
                                   XDG_CONFIG_DIRS=f'{defaults}:/etc/xdg',
                                   XDG_DATA_DIRS=f'{defaults}:{theme}:/usr/local/share:/usr/share'))

    def test_browser_hint_does_not_change_the_session_or_other_launches(self):
        for identity, command in SYSTEM_BROWSER_COMMANDS.items():
            path = Path('/usr/share/applications') / identity
            entry = DesktopEntry(identity, path, 'Browser', '', '', command, '', (), '')
            executable = command.split()[0]
            session = dict(XDG_CURRENT_DESKTOP='Luma', https_proxy='http://proxy.test:8080',
                           no_proxy='localhost,127.0.0.1')
            env = application_environment(session, entry, executable, browser_gtk=True)
            self.assertEqual(env, dict(session, XDG_CURRENT_DESKTOP='Luma:XFCE'))
            self.assertEqual(session['XDG_CURRENT_DESKTOP'], 'Luma')
            self.assertEqual(application_environment(session, entry, executable, browser_gtk=False), session)
            for override, binary in ((replace(entry, path=Path('/tmp') / identity), executable),
                                     (entry, '/usr/bin/another-program')):
                self.assertEqual(application_environment(session, override, binary, browser_gtk=True), session)
            standalone = dict(XDG_CURRENT_DESKTOP='Luma')
            self.assertEqual(application_environment(standalone, entry, executable, browser_gtk=True),
                             dict(XDG_CURRENT_DESKTOP='Luma:GNOME'))
