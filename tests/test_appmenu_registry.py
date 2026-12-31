"""Only the private X11 registrar may request a window-owner proof."""
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


class AppMenuRegistryTests(unittest.TestCase):
    def setUp(self):
        path = str(Path(__file__).resolve().parents[1]/'scripts')
        glib = Mock(IO_HUP=1, IO_ERR=2, IO_NVAL=4, Error=OSError)
        modules = {'gi': Mock(), 'gi.repository': SimpleNamespace(GLib=glib, Gio=Mock()), 'x11_client_identity': None}
        self.enterContext(patch.dict(sys.modules, modules))
        self.enterContext(patch.object(sys, 'path', [path, *sys.path]))
        self.enterContext(patch.dict(os.environ, XDG_RUNTIME_DIR='.'))
        import appmenu_registrar
        self.registry = appmenu_registrar.WindowRegistry
        self.bus = Mock()

    def test_frontend_and_wayland_registry_do_not_load_xres(self):
        for display, authority in ((None, None), (':1', None), (None, 'private')):
            registry = self.registry(self.bus, display, authority, Mock())
            self.assertFalse(registry.authorize(':1.2', 5))
            self.assertEqual(registry.state_path, Path('xwayland-state.json') if display else None)
        self.bus.call_sync.assert_not_called()

    def test_x11_registry_checks_live_identity_and_rejects_errors(self):
        query = Mock(return_value={'pid': 7})
        module = SimpleNamespace(query_x11_client_identity=query, X11IdentityError=ValueError)
        with patch.dict(sys.modules, {'x11_client_identity': module}):
            registry = self.registry(self.bus, ':1', 'private', Mock())
        registry.generation = 2
        self.bus.call_sync.return_value.unpack.return_value = (7,)
        self.assertFalse(registry.authorize(':1.2', 0))
        self.assertTrue(registry.authorize(':1.2', 5))
        query.assert_called_once_with(':1', 'private', window_id=5, window_generation='1',
                                      xwayland_generation='2', challenge='1')
        query.return_value = {'pid': 8}
        self.assertFalse(registry.authorize(':1.2', 5))
        query.side_effect = ValueError
        self.assertFalse(registry.authorize(':1.2', 5))
        self.bus.call_sync.side_effect = OSError
        self.assertFalse(registry.authorize(':1.2', 5))
        registry.authority = None
        with patch.object(self.bus, 'call_sync') as call:
            self.assertFalse(registry.authorize(':1.2', 5))
            call.assert_not_called()

    def test_wayland_frontend_keeps_empty_replies_limits_and_supervisor_lifetime(self):
        import appmenu_registrar as registrar
        from contextlib import redirect_stdout
        from io import StringIO
        from select import select
        import socket

        glib = registrar.GLib
        glib.PRIORITY_DEFAULT, glib.IO_IN = 0, 8
        glib.Variant.side_effect = lambda signature, values: (signature, values)
        registrar.Gio.DBusNodeInfo.new_for_xml.return_value.interfaces = ['appmenu']
        self.bus.call_sync.return_value.unpack.return_value = (1,)
        self.bus.get_unique_name.return_value = ':1.3'
        sources = {}

        def watch(fd, _priority, _conditions, callback):
            sources[fd] = callback
            return fd + 1

        def step():
            readable, _, _ = select(list(sources), [], [], 0)
            self.assertEqual(len(readable), 1)
            fd, = readable
            sources[fd](fd, glib.IO_IN)

        glib.io_add_watch.side_effect = watch
        glib.source_remove.side_effect = lambda source: sources.pop(source - 1)
        loop = Mock()
        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.enterContext(parent)
        parent_watch = child.fileno()

        def exercise():
            dispatch = self.bus.register_object.call_args.args[-1]

            def call(method, *values):
                parameters, invocation = Mock(), Mock()
                parameters.unpack.return_value = values
                dispatch(None, ':1.5', None, None, method, parameters, invocation)
                return invocation

            for method, arguments, expected in (
                    ('RegisterWindow', (45, '/Menu'), None), ('GetMenuForWindow', (45,), ('(so)', ['', '/'])),
                    ('GetRegistration', (45,), ('(tso)', [0, '', '/'])), ('GetMenus', (), ('(a(uso))', [[]])),
                    ('UnregisterWindow', (45,), ('()', []))):
                invocation = call(method, *arguments)
                self.assertFalse(invocation.mock_calls)
                step()
                step()
                if expected is None:
                    invocation.return_dbus_error.assert_called_once_with(
                        registrar.ERROR_PREFIX+'AccessDenied', 'X11 window owner required')
                else:
                    invocation.return_value.assert_called_once_with(expected)
            self.bus.emit_signal.assert_not_called()
            for _ in range(registrar.MAX_PENDING):
                self.assertFalse(call('GetMenus').mock_calls)
            call('GetMenus').return_dbus_error.assert_called_once_with(
                registrar.ERROR_PREFIX+'LimitsExceeded', 'AppMenu request limit reached')
            parent.close()
            sources[parent_watch](parent_watch, glib.IO_HUP)

        loop.run.side_effect = exercise
        with redirect_stdout(StringIO()) as output:
            registrar.run_wayland_frontend(self.bus, loop, child.detach())
        self.assertEqual(output.getvalue(), 'READY :1.3\n')
        loop.quit.assert_called_once_with()
        self.assertEqual(sources, {})

    def test_supervisor_starts_the_private_registry_only_for_x11_and_preserves_it_on_restart(self):
        import appmenu_supervision
        import socket
        import tempfile

        for environment, expected in (({}, ['--wayland-fd']),
                                      ({'DISPLAY': ':9', 'XAUTHORITY': 'private'}, ['--registry-fd', '--frontend-fd'])):
            root = Path(self.enterContext(tempfile.TemporaryDirectory()))
            children = []

            def spawn(argv, _name, env, pass_fds):
                self.assertIs(env, environment)
                self.assertEqual(argv[1:3], ['--pdeathsig', 'TERM'])
                self.assertEqual(pass_fds, (int(argv[-1]),))
                worker = Mock(mode=argv[-2])
                worker.poll.return_value = None
                worker.channel = self.enterContext(socket.socket(fileno=os.dup(pass_fds[0])))
                children.append(worker)
                return worker

            service = appmenu_supervision.AppMenuSupervisor(root, root, spawn, children, environment)
            self.addCleanup(service.close)
            self.assertEqual([child.mode for child in children], expected)
            registry, frontend = service.registry, service.frontend
            for owner in (':1.7', ':1.8'):
                service.log.write_text('READY '+owner+'\n')
                service.tick()
                self.assertEqual(service.path.read_text(), owner+'\n')
                self.assertIs(service.registry, registry)
                service.frontend.kill.assert_not_called()
                if owner == ':1.7':
                    frontend.poll.return_value = 1
                    service.tick()
                    self.assertIsNot(service.frontend, frontend)
                    self.assertEqual([child.mode for child in children], expected)
                    self.assertEqual(service.path.read_text(), '\n')
            service.close()
            if registry is None:
                self.assertEqual(service.frontend.channel.recv(1, socket.MSG_DONTWAIT), b'')
