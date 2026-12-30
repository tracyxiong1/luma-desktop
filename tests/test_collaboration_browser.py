"""Session browser activation, launch ownership and AT-SPI projection."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    import collaboration_browser as browser
    from browser_activation import browser_command


def check_browser_reader(path):
    """Run in a child so even a regression spinning at EOF has a hard deadline."""
    check = unittest.TestCase()
    address = f'unix:path={path}'
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(path)
        listener.listen(0)
        listener.settimeout(2)
        with socket.socket(socket.AF_UNIX) as queued:
            queued.connect(path)
            with check.assertRaises(BlockingIOError):
                browser._reader.submit(browser.read_browser, address, 80).result(timeout=2)
            listener.accept()[0].close()
        # Both attempts must reach authentication on the same single worker.
        for partial in (b'OK ', b''):
            pending = browser._reader.submit(browser.read_browser, address, 80)
            peer, _ = listener.accept()
            with peer:
                peer.settimeout(2)
                with peer.makefile('rb') as stream:
                    check.assertTrue(stream.readline().endswith(b'\r\n'))
                peer.sendall(partial)
                peer.shutdown(socket.SHUT_WR)
                with check.assertRaises(EOFError):
                    pending.result(timeout=2)


class BrowserSession(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix=f'luma-{os.getuid()}-', dir='/tmp')
        self.addCleanup(temp.cleanup)
        self.run = Path(temp.name)
        (self.run/'at-spi').mkdir()
        for name in ('bus', 'at-spi/bus_17'):
            peer = socket.socket(socket.AF_UNIX)
            self.addCleanup(peer.close)
            peer.bind(str(self.run/name))
        self.bus = f'unix:path={self.run}/bus'

    def test_saturated_queue_and_auth_eof_do_not_strand_the_reader(self):
        try:
            browser.dbus_client()
        except RuntimeError as error:
            if 'not prepared' in str(error):
                self.skipTest('Requires the pinned portal runtime')
            raise
        # The hosted suite runs from stdin, so multiprocessing spawn cannot
        # re-import its main module. Give the isolated reader a real entry point.
        subprocess.run([sys.executable, '-B', str(Path(__file__).resolve()), '--check-reader',
                        str(self.run/'test-bus')], check=True, timeout=6)

    def test_only_the_opted_in_session_launcher_enables_accessibility(self):
        env = dict(XDG_CURRENT_DESKTOP='Luma', XDG_RUNTIME_DIR=str(self.run), DBUS_SESSION_BUS_ADDRESS=self.bus)
        argv = ['/usr/bin/chromium', '--ozone-platform=wayland']
        opted = ['--collaboration-browser', *argv]
        self.assertEqual(browser_command(env, argv), argv)
        self.assertNotIn('ACCESSIBILITY_ENABLED', env)
        for change in (dict(XDG_CURRENT_DESKTOP='other'), dict(AT_SPI_BUS_ADDRESS='unix:path=/host'),
                       dict(DBUS_SESSION_BUS_ADDRESS='unix:path=/host')):
            host = env | change
            self.assertEqual(browser_command(host, opted), argv)
            self.assertNotIn('ACCESSIBILITY_ENABLED', host)
        self.assertEqual(browser_command(env, opted), [argv[0], '--force-renderer-accessibility', argv[1]])
        self.assertEqual(env['ACCESSIBILITY_ENABLED'], '1')

    def test_inactive_stale_ambiguous_and_unrelated_windows_do_not_query_the_bus(self):
        active = dict(app_id='chromium', active=True, pid=80, id=11, launch_instance_generation='3')
        launch = dict(desktop_id='org.luma.Chromium.desktop', pid=80, window_ids=[11], instance_generation='3')
        state = self.run/'application-service-state.json'
        state.write_text(json.dumps(dict(launches=[launch])))
        session = dict(remote=dict(collaboration=True), runtime=str(self.run), dbus_address=self.bus)
        manifest = self.run/'session.json'
        with patch.object(browser, 'read_browser', return_value={'kind': 'browser'}) as read:
            manifest.write_text(json.dumps(session))
            self.assertEqual(browser.context(self.run, active), {})
            manifest.write_text(json.dumps(session | dict(collaboration_browser=True)))
            for change in (dict(active=False), dict(app_id='other'), dict(pid=81), dict(id=12),
                           dict(blocked_by=12), dict(launch_instance_generation='5')):
                self.assertEqual(browser.context(self.run, active | change), {})
            for rows in ([launch, launch], [launch | dict(window_ids=[11, 12])]):
                state.write_text(json.dumps(dict(launches=rows)))
                self.assertEqual(browser.context(self.run, active), {})
            read.assert_not_called()
            state.write_text(json.dumps(dict(launches=[launch])))
            self.assertEqual(browser.context(self.run, active), {'kind': 'browser'})
            read.assert_called_once_with(f'unix:path={self.run}/at-spi/bus_17', 80)
            read.side_effect = TimeoutError()
            self.assertEqual(browser.context(self.run, active), {})


class BrowserProjection(unittest.IsolatedAsyncioTestCase):
    async def project(self, *, owner=80, selected=(2, 2), focus=(4,), modal=False, after_role=None):
        tabs = iter(selected)
        state = dict(focus=focus, modal=(7,) if modal else (), documents=(3,))

        def refs(*nodes):
            return [(':1.9', f'/org/a11y/atspi/accessible/{node}') for node in nodes]

        async def call(name, path, interface, member, expected, signature='', body=None):
            if member == 'GetChildren' and name == 'org.a11y.atspi.Registry':
                return [(':1.9', browser.ROOT)]
            if member == 'GetConnectionUnixProcessID':
                return owner
            self.assertEqual(name, ':1.9')
            if member == 'GetChildren':
                return refs(1, 99)
            if member == 'GetRole':
                state.update(after_role or {})
                return {'3': 95, '4': 79, '5': 79, '6': 43}[path.rsplit('/', 1)[1]]
            self.assertEqual(member, 'GetMatches')  # No names, text, values or attributes.
            rule = body[0]
            if rule == browser.match_rule(23, 37):
                return [] if path.endswith('/99') else refs(next(tabs))
            self.assertTrue(path.endswith('/1'))
            if rule == browser.match_rule(16, None):
                return refs(*state['modal'])
            if rule == browser.match_rule(25, 95):
                return refs(*state['documents'])
            self.assertEqual(rule, browser.match_rule(12, None))
            return refs(*state['focus'])

        return await browser.project(call, 80)

    async def test_same_role_fields_and_same_title_tabs_have_distinct_identities(self):
        first = await self.project()
        self.assertEqual(first, dict(kind='browser', tab=':1.9/2', field=':1.9/4',
                                     document=':1.9/3', focus='entry', modal=None))
        second = await self.project(focus=(5,))
        self.assertEqual(first['focus'], second['focus'])
        self.assertNotEqual(first['field'], second['field'])
        self.assertNotEqual(first['tab'], (await self.project(selected=(8, 8)))['tab'])
        self.assertEqual(await self.project(focus=(3, 4)), first)
        dialog = await self.project(focus=(6,), modal=True)
        self.assertEqual((dialog['focus'], dialog['modal']), ('button', 'dialog'))

    async def test_no_projection_across_switch_or_unrelated_process(self):
        self.assertEqual(await self.project(selected=(2, 8)), {})
        with self.assertRaises(ValueError):
            await self.project(owner=81)

    async def test_same_tab_requires_stable_focus_documents_and_dialog(self):
        for change in (dict(focus=(5,)), dict(focus=()), dict(documents=(8,)), dict(modal=(7,))):
            with self.subTest(change=change):
                self.assertEqual(await self.project(after_role=change), {})
        self.assertEqual(await self.project(modal=True, after_role=dict(modal=(8,))), {})


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--check-reader':
        check_browser_reader(sys.argv[2])
    else:
        unittest.main()
