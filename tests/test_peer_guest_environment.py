"""Verify both Chrome launch environments without a browser or a display."""
from contextlib import ExitStack, nullcontext, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
SCROLL = runpy.run_path(str(SCRIPTS/'measure-preview-scroll.py'))
CHROME_LISTS = SCROLL['chrome_lists']


class GuestEnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.private = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(sys, 'path', [str(SCRIPTS), *sys.path]))
        self.session = dict(runtime='/private/luma', wayland_display='luma-1', dbus_address='unix:path=/private/luma/bus')
        self.xfce = dict(XDG_RUNTIME_DIR='/private/xfce', DBUS_SESSION_BUS_ADDRESS='unix:path=/private/xfce/bus',
                         XDG_CURRENT_DESKTOP='XFCE', GDK_SCALE='2', HOME='/not-for-the-browser',
                         HTTP_PROXY='http://not-for-the-browser')

    def test_peer_display_reserved_before_any_x_server_starts(self):
        start = Mock()
        other = self.private / 'other'
        other.mkdir()
        with patch.object(subprocess, 'run') as run, ExitStack() as stack:
            left, auth, launch = SCROLL['peer_display'](stack, self.private, start)
            right, _, _ = SCROLL['peer_display'](stack, other, start)
            self.assertNotEqual(left, right)
            self.assertEqual(run.call_args_list[0].args[0][:5], ['xauth', '-f', auth, 'add', left])
            self.assertEqual(Path(auth).stat().st_mode & 0o777, 0o600)
            start.assert_not_called()
            launch(['Xtigervnc', left])
            fd, = start.call_args.kwargs['pass_fds']
            os.fstat(fd)
        with self.assertRaises(OSError):
            os.fstat(fd)

    def test_mirror_does_not_inherit_the_x_server_lease(self):
        start, display = Mock(), Mock()
        display.return_value.poll.return_value = None
        with patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0)):
            SCROLL['start_peer'](start, display, 'x11vnc', ':345', 'auth', 'pwd', 5678, 2)
        self.assertEqual(display.call_args.args[0][0], 'Xvfb')
        self.assertEqual(start.call_args.args[0][0], 'x11vnc')

    def launch(self, *, desktop=None, scale=2, trace=True, local=True):
        start, server = Mock(), Mock(server_port=9001)
        host = dict(HOME='/host', DISPLAY=':123', XAUTHORITY='/host/auth', WAYLAND_DISPLAY='host-display',
                    XDG_RUNTIME_DIR='/host/run', DBUS_SESSION_BUS_ADDRESS='unix:path=/host/session',
                    DBUS_SYSTEM_BUS_ADDRESS='unix:path=/host/system', FONTCONFIG_FILE='/host/fonts.conf',
                    WAYLAND_DEBUG='host', PULSE_SERVER='unix:/host/audio', HTTP_PROXY='http://host')
        with patch.dict(os.environ, host), ExitStack() as stack, redirect_stdout(StringIO()), \
                patch.dict(CHROME_LISTS.__globals__, HTTPServer=Mock(return_value=nullcontext(server)), Thread=Mock()), \
                patch.object(subprocess, 'check_output', return_value='Chrome fixture') as version:
            CHROME_LISTS(stack, start, self.private, self.private, self.session, ':440', '/private/auth',
                         tab=True, chrome='/usr/bin/chromium', sidebar=0, large_window=True, row_height=36,
                         cards=False, scale=scale, trace_pointer=trace, feed=False, check_cursor=False,
                         changing_title=False, two_axis=False, disable_smooth=True, local_guest=local, desktop_env=desktop)
        self.assertEqual(start.call_count, 2)
        x11, wayland = [item.kwargs['isolated'] for item in start.call_args_list]
        probe = version.call_args.kwargs['env']
        self.assertEqual(len({env['HOME'] for env in (probe, x11, wayland)}), 3)
        for env in (probe, x11, wayland):
            self.assertFalse(set(host.values()).intersection(env.values()))
            self.assertNotIn('HTTP_PROXY', env)
            self.assertNotIn('FONTCONFIG_FILE', env)
            home = Path(env['HOME'])
            self.assertEqual(home.parent, self.private)
            for key in ('XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_DATA_HOME', 'XDG_STATE_HOME', 'TMPDIR'):
                self.assertEqual(Path(env[key]).parent, home)
                self.assertEqual(Path(env[key]).stat().st_mode & 0o777, 0o700)
        for key in ('LANG', 'PATH', 'XDG_DATA_DIRS', 'XDG_CONFIG_DIRS'):
            self.assertEqual(x11[key], wayland[key])
        for call, platform in zip(start.call_args_list, ('x11', 'wayland')):
            command, = call.args
            self.assertIn('--ozone-platform=' + platform, command)
            self.assertEqual('--force-device-scale-factor=2' in command, scale == 2 and platform == 'x11')
            for flag in ('--disable-background-networking', '--disable-component-update'):
                self.assertEqual(flag in command, local)
        self.assertNotIn('DISPLAY', wayland)
        self.assertNotIn('XAUTHORITY', wayland)
        self.assertNotIn('WAYLAND_DISPLAY', x11)
        self.assertNotIn('WAYLAND_DEBUG', x11)
        self.assertEqual(wayland.get('WAYLAND_DEBUG'), 'client' if trace else None)
        self.assertEqual(wayland['WAYLAND_DISPLAY'], 'luma-1')
        self.assertEqual(wayland['DBUS_SESSION_BUS_ADDRESS'], 'unix:path=/private/luma/bus')
        self.assertEqual((x11['DISPLAY'], x11['XAUTHORITY']), (':440', '/private/auth'))
        return x11

    def test_native_resource_pair_defers_two_distinct_wayland_guests(self):
        start, queue = Mock(), Mock()
        sway = dict(XDG_RUNTIME_DIR='/private/sway', DBUS_SESSION_BUS_ADDRESS='unix:path=/private/sway/bus',
                    WAYLAND_DISPLAY='wayland-0')
        with ExitStack() as stack, redirect_stdout(StringIO()), \
                patch.dict(CHROME_LISTS.__globals__, HTTPServer=Mock(return_value=nullcontext(Mock(server_port=9001))),
                           Thread=Mock()), patch.object(subprocess, 'check_output', return_value='Chrome fixture'):
            CHROME_LISTS(stack, start, self.private, self.private, self.session, None, None, tab=True,
                         chrome='/usr/bin/chromium', sidebar=0, large_window=True, row_height=36,
                         cards=True, scale=2, trace_pointer=True, feed=False, check_cursor=True,
                         changing_title=False, two_axis=False, disable_smooth=True, local_guest=True,
                         desktop_env=sway, peer='wayvnc', queue_guest=queue)
        start.assert_not_called()
        self.assertEqual([c.args[0] for c in queue.call_args_list], ['wayvnc', 'luma'])
        for call, desktop, display in zip(queue.call_args_list, ('sway', 'Luma'), ('wayland-0', 'luma-1')):
            endpoint, command = call.args
            env = call.kwargs['isolated']
            self.assertEqual((env['XDG_CURRENT_DESKTOP'], env['WAYLAND_DISPLAY']), (desktop, display))
            self.assertIn('--ozone-platform=wayland', command)
            self.assertIn(f'--user-data-dir={self.private/endpoint}', command)
            self.assertIn('--disable-background-networking', command)
            self.assertNotIn('DISPLAY', env)
            self.assertNotIn('XAUTHORITY', env)

    def test_xfce_and_luma_only_use_their_own_display_and_session_bus(self):
        x11 = self.launch(desktop=self.xfce)
        self.assertEqual(x11['DBUS_SESSION_BUS_ADDRESS'], self.xfce['DBUS_SESSION_BUS_ADDRESS'])
        self.assertEqual(x11['GDK_SCALE'], '2')

    def test_standalone_x11_has_no_bus_and_older_manifest_uses_luma_runtime(self):
        del self.session['dbus_address']
        x11 = self.launch(scale=1, trace=False, local=False)
        runtime = Path(x11['XDG_RUNTIME_DIR'])
        self.assertEqual(runtime.parent, Path(x11['HOME']))
        self.assertEqual(x11['DBUS_SESSION_BUS_ADDRESS'], 'unix:path=' + str(runtime/'no-session-bus'))

    def test_mismatched_runtime_and_bus_are_rejected(self):
        self.session['dbus_address'] = self.xfce['DBUS_SESSION_BUS_ADDRESS']
        with self.assertRaisesRegex(ValueError, 'private runtime'):
            self.launch(desktop=self.xfce)
