"""The recovery checks must reject stale leases, held input and unbounded queues."""
import json
from pathlib import Path
import runpy
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    check = runpy.run_path(str(SCRIPTS/'verify-direct-recovery.py'))


class DirectRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.old = dict(phase='active', delivery='control', source_epoch='source-a', owner_generation=1,
                        lease_generation=1, terminal_count=0, expected_terminal=1, browser_lease='private-a')
        self.reconnected = dict(self.old, browser_lease='private-b', lease_generation=2,
                                terminal_count=1, expected_terminal=2)

    def test_report_omits_secrets(self):
        report = check['check_lease'](self.old, self.reconnected)
        self.assertEqual(report, dict(owner_generation=1, terminal_count=1, lease_generation=2))
        self.assertNotIn('private', json.dumps(report))

    def test_retirement_keeps_only_the_relevant_reason_and_phase(self):
        retired = check['retired_stream']
        self.assertEqual(retired(dict(reason='private', output_timeout_phase='private')), dict(reason='other'))
        self.assertEqual(retired(dict(reason='pong_timeout', output_timeout_phase='queue')), dict(reason='pong_timeout'))
        self.assertEqual(retired(dict(reason='output_timeout', output_timeout_phase='private')), dict(reason='output_timeout'))
        for phase in ('receipt', 'queue'):
            public = dict(reason='output_timeout', output_timeout_phase=phase)
            self.assertEqual(retired(dict(public, token='private')), public)

    def test_first_handoff_events_drop_query_and_ignore_unrelated_sockets(self):
        desk = check['Desktop'].__new__(check['Desktop'])
        desk.start, desk.step = 1, {}
        socket = SimpleNamespace(url='ws://localhost/websocket?lease=private')
        response = SimpleNamespace(url='http://localhost/disconnect?lease=private', status=202)
        desk.socket_created(socket)
        desk.response(response)
        self.assertEqual(desk.step, {})
        desk.step['handoff'] = {}
        desk.socket_created(SimpleNamespace(url='ws://localhost/audio?lease=private'))
        self.assertEqual(desk.step['handoff'], {})
        with patch.object(check['time'], 'monotonic_ns', return_value=desk.start+26_000_000):
            desk.response(response)
            desk.socket_created(socket)
        response.status = 409
        desk.response(response)
        desk.socket_created(socket)
        self.assertEqual(desk.step['handoff'], dict(socket_observed_ms=26, retirement=dict(status=202, headers_ms=26)))

    def test_page_clock_uses_retry_as_origin_and_limits_resource_details(self):
        fixture = SCRIPTS.parent/'tests/fixtures/recovery-clock.mjs'
        subprocess.run(['node', fixture], input=check['RECOVERY_CLOCK'], text=True, check=True, timeout=10)

    def test_same_page_requires_a_new_lease_on_the_same_source_and_owner(self):
        for fields in (dict(phase='fenced'), dict(delivery='host'), dict(browser_lease='private-a'),
                       dict(source_epoch='source-b'), dict(owner_generation=2), dict(terminal_count=0),
                       dict(terminal_count=2), dict(lease_generation=1)):
            with self.subTest(fields=fields), self.assertRaises(AssertionError):
                check['check_lease'](self.old, dict(self.reconnected, **fields))

    def test_replacement_gateway_requires_a_new_owner(self):
        with self.assertRaises(AssertionError):
            check['check_lease'](self.old, self.reconnected, gateway_changed=True)
        check['check_lease'](self.old, dict(self.reconnected, owner_generation=2), gateway_changed=True)

    def test_releasing_only_the_mouse_is_not_sufficient(self):
        metrics = dict(keyboard_pressed_count=0, keyboard_forwarded_pressed_count=0,
                       pointer_internal_pressed_count=0, pointer_buttons_pressed=0, pointer_grabbed=False,
                       keyboard_modifiers=dict(serialized=dict(depressed=0, locked=0)))
        self.assertTrue(check['clean_seat'](metrics))
        for key in metrics.keys()-{'keyboard_modifiers'}:
            self.assertFalse(check['clean_seat'](dict(metrics, **{key: 1})))
        metrics['keyboard_modifiers']['serialized']['locked'] = 1
        self.assertFalse(check['clean_seat'](metrics))

    def test_gateway_peak_must_stay_within_each_limit(self):
        peaks = dict(peak_input_bytes=100, peak_output_bytes=400, peak_unconfirmed_bytes=200,
                     peak_input_chunks=8, peak_output_chunks=8)
        limits = dict(input_bytes=100, output_bytes=400, interactive_window_bytes=200, queue_chunks=8)
        check['check_queues'](dict(limits=limits, last=peaks))
        for name in peaks:
            with self.subTest(metric=name), self.assertRaises(AssertionError):
                check['check_queues'](dict(limits=limits, last=dict(peaks, **{name: peaks[name]+1})))
