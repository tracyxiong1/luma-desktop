"""Session proxy inheritance and the installed browser's GTK compatibility hint."""
from dataclasses import replace
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from application_environment import application_environment, proxy_environment
    from desktop_catalog import DesktopEntry, SYSTEM_BROWSER_COMMANDS


class ApplicationEnvironment(unittest.TestCase):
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
