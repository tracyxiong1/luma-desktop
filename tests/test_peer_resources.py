"""Coverage, grouping and pairing rules for the optional matched idle window."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from harness.cli import main
from harness.metrics import peer_resources
from scripts.peer_resources import PeerResources


class PeerIdle(unittest.TestCase):
    def test_plan_keeps_idle_and_xfce_on_comparable_endpoints(self):
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(['bench', 'all', '--kasm', '--peer-resources', '--dry-run']), 0)
        commands = out.getvalue().splitlines()
        self.assertEqual(sum('--peer-resources' in s for s in commands), 3)
        for command in commands:
            self.assertEqual('--peer-resources' in command, 'measure-preview-scroll.py' in command)
            self.assertEqual('--xfce' in command, '--peer-resources' in command)
            self.assertEqual('--memory-trace' in command, '--peer-resources' in command)
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            main(['bench', 'ci', '--peer-resources', '--dry-run'])

    def test_coverage_and_totals(self):
        desktop = dict(cpu_percent_of_one_core=4.2, pss_final_kib=10240)
        chrome = dict(cpu_percent_of_one_core=1.0, pss_final_kib=20480)
        sample = dict(seconds=15, sent_down=150, components=dict(server=desktop, guest=chrome),
                      desktop_totals=dict(cpu_percent_of_one_core=5.2, pss_final_kib=30720))
        report = dict(metrics=[])
        peer_resources(sample, report, 'A')
        values = {(m['key'], m['scope']): m['values'][0] for m in report['metrics']}
        self.assertEqual(values['pss', 'A'], 30)
        self.assertEqual(values['component_pss', 'A · desktop'], 10)
        self.assertEqual(values['component_cpu', 'A · Chrome'], 1.0)
        self.assertEqual(values['downlink', 'A'], 10)
        for change in (dict(seconds=10), dict(components=dict(guest=chrome)),
                       dict(components=dict(server=dict(desktop, pss_final_kib=None), guest=chrome)),
                       dict(components=dict(server=desktop, guest=desktop))):
            with self.assertRaises(ValueError):
                peer_resources(dict(sample, **change), dict(metrics=[]), 'A')

    def test_changed_roots_and_closed_connections(self):
        record = SimpleNamespace(pid=1)

        def snapshot(pid):
            return ({'session': {1: dict(start_ticks=pid)}, 'guest': {5: dict(start_ticks=10)}},
                    {'session': True, 'guest': True})

        with patch('scripts.peer_resources.runpy.run_path', return_value={}):
            meter = PeerResources(record, 'x11vnc')
        meter.record(['Xvfb'], SimpleNamespace(pid=2))
        meter.record(['x11vnc'], SimpleNamespace(pid=3))
        meter.record(['google-chrome', '--ozone-platform=x11'], SimpleNamespace(pid=4), guest='x11vnc')
        meter.record(['google-chrome', '--ozone-platform=wayland'], SimpleNamespace(pid=5), guest='luma')
        self.assertEqual(meter.roots, {'x11vnc': {'Xvfb': 2, 'x11vnc': 3, 'guest': 4},
                                       'luma': {'session': 1, 'guest': 5}})
        stream = dict(closed=False, sent_down=128)
        proxy = SimpleNamespace(latest=lambda: stream)
        page = SimpleNamespace(wait_for_timeout=lambda ms: None)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'stats'
            readings = iter([snapshot(20), snapshot(21), snapshot(21)])
            meter.meter['snapshot_process_groups'] = lambda roots: next(readings)
            with self.assertRaisesRegex(RuntimeError, 'root changed'):
                meter.measure('luma', page, proxy, path)
            stream['closed'] = True
            with self.assertRaisesRegex(RuntimeError, 'disconnected'):
                meter.measure('luma', page, proxy, path)
            self.assertFalse(path.exists())


class GuestLifetime(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.events = []
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch('scripts.peer_resources.time.monotonic', side_effect=lambda: self.now))
        self.pidfd = self.enterContext(patch('scripts.peer_resources.os.pidfd_open', side_effect=ProcessLookupError))
        fixture = dict(CLOCK_TICKS=100, process_groups=lambda roots: {'guest': {41: dict(start_ticks=11)}},
                       snapshot_process_groups=self.snapshot, summarize=lambda samples: {})
        with patch('scripts.peer_resources.runpy.run_path', return_value=fixture):
            self.meter = PeerResources(SimpleNamespace(pid=1), 'tiger')
        self.meter.record(['Xtigervnc'], SimpleNamespace(pid=2))
        for name, platform in (('tiger', 'x11'), ('luma', 'wayland')):
            self.meter.queue_guest(name, ['chrome', '--ozone-platform=' + platform], isolated={'HOME': name})

    def snapshot(self, roots):
        groups = {role: {pid: dict(start_ticks=pid)} for role, pid in roots.items()}
        groups['guest'][42] = dict(start_ticks=12)
        return groups, dict.fromkeys(groups, True)

    def start(self, command, *, isolated, cleanup, guest):
        name = isolated['HOME']
        self.assertEqual(name, guest)
        self.events.append(('start', name))
        cleanup.callback(self.events.append, ('stop', name))
        process = SimpleNamespace(pid=43 if name == 'wayvnc' else 40, poll=lambda: None)
        self.meter.record(command, process, guest=guest)
        return process

    def test_two_wayland_guests_use_their_own_desktops_in_either_order(self):
        chrome = ['chrome', '--ozone-platform=wayland']
        for order in (('luma', 'wayvnc'), ('wayvnc', 'luma')):
            with patch('scripts.peer_resources.runpy.run_path', return_value=self.meter.meter):
                self.meter = PeerResources(SimpleNamespace(pid=1), 'wayvnc')
            for pid, role in enumerate(('dbus-daemon', 'sway', 'wayvnc', 'websockify'), 2):
                self.meter.record([Path('/bin')/role], SimpleNamespace(pid=pid))
            with self.assertRaisesRegex(ValueError, 'unknown Chrome endpoint'):
                self.meter.queue_guest('tiger', chrome, isolated={})
            with self.assertRaisesRegex(ValueError, 'missing Chrome endpoint'):
                self.meter.record(chrome, SimpleNamespace(pid=6))
            for name in ('wayvnc', 'luma'):
                self.meter.queue_guest(name, chrome, isolated={'HOME': name})
            with self.assertRaisesRegex(ValueError, 'duplicate Chrome'):
                self.meter.queue_guest('wayvnc', chrome, isolated={})
            for name in order:
                with self.meter.guest(name, self.start):
                    self.assertEqual(self.meter.roots[name]['guest'], 43 if name == 'wayvnc' else 40)
                    if name == order[0]:
                        self.assertNotIn('guest', self.meter.roots[order[1]])
            self.assertEqual(self.meter.roots['luma'], {'session': 1, 'guest': 40})
            self.assertEqual(self.meter.roots['wayvnc'], {'dbus-daemon': 2, 'sway': 3, 'wayvnc': 4,
                                                         'websockify': 5, 'guest': 43})

    def test_each_guest_starts_on_its_turn_and_stops_before_the_next(self):
        stream = dict(closed=False, sent_down=0)
        def wait(ms):
            self.now += ms / 1000
        self.assertEqual(self.events, [])
        for name in ('luma', 'tiger'):
            with self.meter.guest(name, self.start):
                self.now += 56
                stats = self.meter.measure(name, SimpleNamespace(wait_for_timeout=wait),
                                           SimpleNamespace(latest=lambda: stream), self.folder/name)
                self.assertEqual((stats['guest_age_s'], stats['clock_ticks']), (60, 100))
                self.now += 34 if name == 'luma' else 0
        self.assertEqual(self.events, [('start', 'luma'), ('stop', 'luma'), ('start', 'tiger'), ('stop', 'tiger')])
        self.assertEqual({call.args[0] for call in self.pidfd.call_args_list}, {40, 41, 42})

    def test_failed_trial_also_stops_the_active_guest(self):
        with self.assertRaisesRegex(RuntimeError, 'probe'):
            with self.meter.guest('tiger', self.start):
                raise RuntimeError('probe')
        self.assertEqual(self.events, [('start', 'tiger'), ('stop', 'tiger')])

    def test_lingering_worker_invalidates_pair_but_reused_pid_is_ignored(self):
        self.pidfd.side_effect = None
        self.pidfd.return_value = 99
        self.meter.meter['process_stat'] = lambda pid: dict(start_ticks=11)
        with patch('scripts.peer_resources.os.close') as close, patch('scripts.peer_resources.select.poll') as poll:
            poll.return_value.poll.return_value = []
            with self.assertRaisesRegex(RuntimeError, 'did not exit'):
                with self.meter.guest('tiger', self.start):
                    pass
            self.meter.meter['process_stat'] = lambda pid: dict(start_ticks=21)
            with self.meter.guest('luma', self.start):
                pass
            poll.return_value.poll.assert_called_once()
            self.assertEqual(close.call_count, 2)
