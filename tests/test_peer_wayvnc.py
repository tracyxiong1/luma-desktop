"""Offline checks for the private WayVNC installer and isolated launch commands."""
from contextlib import ExitStack, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from scripts import peer_wayvnc as peer


class WayVNC(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.root = self.folder/'packages'
        self.payloads = {'alpha': b'first', 'beta': b'second'}
        packages = {name: ('1:1.0-1', hashlib.sha256(data).hexdigest()) for name, data in self.payloads.items()}
        self.files = {'usr/bin/sway': b's', 'usr/bin/swaymsg': b'm', 'usr/bin/wayvnc': b'v',
                      'usr/lib/x86_64-linux-gnu/libfake.so.0': b'x'}
        digest = hashlib.sha256()
        for name, data in self.files.items():
            digest.update(name.encode() + b'\0' + hashlib.sha256(data).digest())
        for key, value in {'ROOT': self.root, 'PACKAGES': packages, 'BINARIES_SHA256': digest.hexdigest()}.items():
            stack.enter_context(patch.object(peer, key, value))
        # Even if a mock below is accidentally bypassed, do not start a process or open a connection.
        stack.enter_context(patch.object(peer.subprocess, 'Popen', side_effect=AssertionError('real process')))
        self.command_runner = stack.enter_context(patch.object(peer.subprocess, 'run', side_effect=self.command))
        self.http = stack.enter_context(patch.object(peer, 'HTTPConnection'))
        self.calls = []

    def tree(self, root):
        for name, body in self.files.items():
            path = root/name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
            path.chmod(0o700)

    def command(self, command, **kwargs):
        self.calls.append(command)
        if command[0] == 'apt-get':
            self.assertEqual(command[-3:], ['download', 'alpha:amd64=1:1.0-1', 'beta:amd64=1:1.0-1'])
            self.assertEqual(kwargs['cwd'], kwargs['env']['TMPDIR'])
            for name, data in self.payloads.items():
                (Path(kwargs['cwd'])/f'{name}_1%3a1.0-1_amd64.deb').write_bytes(data)
        elif command[:2] == ['dpkg-deb', '-x']:
            self.tree(command[-1])
        elif command[:2] == [peer.LOADER, '--list']:
            self.assertEqual(kwargs['env'], {'LD_LIBRARY_PATH': str(self.root/peer.LIB)})
            return SimpleNamespace(returncode=0)
        else:
            self.fail(command[0])

    def test_pinned_download_and_offline_reuse(self):
        peer.prepare(self.root)
        self.assertEqual([cmd[0] for cmd in self.calls], ['apt-get', 'dpkg-deb', 'dpkg-deb'])
        self.calls.clear()
        peer.prepare(self.root)
        self.assertFalse(self.calls)
        with patch.object(peer.os, 'access', return_value=True), redirect_stdout(io.StringIO()):
            peer.main(['--check'])
        self.assertEqual([cmd[-1].name for cmd in self.calls], ['sway', 'swaymsg', 'wayvnc'])
        self.assertEqual(list(self.folder.iterdir()), [self.root])

    def test_verify_every_archive_before_extraction(self):
        self.payloads['beta'] = b'wrong'
        with self.assertRaisesRegex(RuntimeError, 'beta'):
            peer.prepare(self.root)
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(list(self.folder.iterdir()))

    def test_concurrent_publication_verifies_winner(self):
        def race(_):
            self.tree(self.root)
            raise FileExistsError(peer.errno.EEXIST, 'already prepared')
        with patch.object(Path, 'rename', side_effect=race):
            peer.prepare(self.root)
        self.assertEqual(list(self.folder.iterdir()), [self.root])
        (self.root/peer.LIB/'libfake.so.0').write_bytes(b'changed')
        with self.assertRaisesRegex(RuntimeError, 'Unexpected'):
            peer.prepare(self.root)
        self.assertEqual(len(self.calls), 3)

    def test_benchmark_never_downloads_or_repairs(self):
        starter = Mock()
        with self.assertRaisesRegex(RuntimeError, 'scripts/peer_wayvnc.py'):
            peer.start_wayvnc(starter, self.folder, 10001)
        with self.assertRaisesRegex(RuntimeError, 'scripts/peer_wayvnc.py'):
            peer.main(['--check'])
        self.tree(self.root)
        (self.root/'usr/bin/wayvnc').unlink()
        with self.assertRaisesRegex(RuntimeError, 'executable'):
            peer.start_wayvnc(starter, self.folder, 10001)
        starter.assert_not_called()
        self.command_runner.assert_not_called()

    def test_report_host_requirements(self):
        with patch.object(peer.os, 'access', side_effect=lambda p, mode: 'rfb.js' not in p):
            with self.assertRaisesRegex(RuntimeError, 'novnc'):
                peer.check_runtime(self.root)
        self.command_runner.return_value = SimpleNamespace(returncode=1, stderr='libinput.so.10 missing')
        self.command_runner.side_effect = None
        with patch.object(peer.os, 'access', return_value=True):
            with self.assertRaisesRegex(RuntimeError, 'libinput.so.10'):
                peer.check_runtime(self.root)

    def simulate(self, *, ours=True):
        self.tree(self.root)
        commands = []
        bridge = self.http.return_value
        bridge.getresponse.return_value.status = 401

        class FakeBasic:
            def __init__(self, credential):
                self.credential = credential

            def authenticate(self, headers, target_host, target_port):
                raise PermissionError  # Exercise the wrapped challenge without a server.

        def start(command, *, isolated):
            commands.append((command, isolated))
            if command[0] == '/usr/bin/websockify':
                password = command[command.index('--auth-source') + 1]
                self.assertEqual(password.stat().st_mode & 0o777, 0o600)
                plugin = peer.private_basic(password)
                self.assertEqual(plugin.credential, 'benchmark:' + password.read_text())

                def request(method, path, headers):
                    if ours:
                        with self.assertRaises(PermissionError):
                            plugin.authenticate(headers, None, None)

                bridge.request.side_effect = request
            if Path(command[0]).name == 'sway':
                (Path(isolated['XDG_RUNTIME_DIR'])/'wayland-1').touch()
            return SimpleNamespace(pid=42, poll=lambda: None)

        output = dict(name='HEADLESS-1', active=True, scale=2, rect=dict(width=1120, height=704),
                      current_mode=dict(width=2240, height=1408, refresh=60000))
        with patch.object(peer, 'check_runtime'), patch.object(Path, 'is_socket', return_value=True), \
                patch.object(peer.os, 'fsencode', return_value=b'short'), \
                patch.dict(peer.sys.modules, {'websockify.auth_plugins': SimpleNamespace(BasicHTTPAuth=FakeBasic)}), \
                patch.object(peer.subprocess, 'check_output', return_value=json.dumps([output])):
            result = peer.start_wayvnc(start, self.folder, 10001)
            # Reconstruct the plugin after readiness as a fresh handler might.
            reloaded = peer.private_basic(self.folder/'sway/password')
            self.assertEqual(reloaded.credential, 'benchmark:' + result[0])
        return commands, result

    def test_private_launch_boundary_and_cleanup(self):
        commands, (password, versions, _, guest) = self.simulate()
        self.assertNotIn(password, repr((commands, versions, guest)))
        self.assertNotIn('LD_LIBRARY_PATH', guest)
        self.assertNotIn('DISPLAY', guest)
        self.assertEqual(guest['WAYLAND_DISPLAY'], 'wayland-1')
        self.assertEqual(versions['alpha'], '1:1.0-1')
        self.assertEqual(commands[1][1]['WLR_BACKENDS'], 'headless')
        self.assertNotIn('scroll_factor', (self.folder/'sway/sway.conf').read_text())
        vnc, bridge = commands[2][0], commands[3][0]
        self.assertIn('-u', vnc)
        self.assertEqual(vnc[-1], self.folder/'sway/run/rfb')
        self.assertEqual(vnc[-1].parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(bridge[bridge.index('--unix-target') + 1], vnc[-1])
        self.assertIn('--web-auth', bridge)
        self.assertEqual(bridge[-1], '127.0.0.1:10001')
        secret = self.folder/'sway/password'
        self.assertEqual(secret.read_text(), password)
        self.assertEqual(secret.stat().st_mode & 0o777, 0o600)
        self.assertFalse(secret.with_suffix('.ready').exists())

    def test_unrelated_local_401_is_not_a_ready_bridge(self):
        with self.assertRaisesRegex(RuntimeError, 'authenticated websockify'):
            self.simulate(ours=False)
        self.assertFalse(list((self.folder/'sway').glob('password*')))
