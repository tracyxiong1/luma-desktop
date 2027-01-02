import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
sys.path.insert(0, str(SCRIPTS))
from remote_measurement import (IdleRecoveryPhase, check_viewer, compact_echo, grid_motion,
                                health_reply, launch_flags, link_mode, negotiation)

M4 = runpy.run_path(str(SCRIPTS/'verify-m4-software.py'))


def connected(mode):
    direct = mode != 'rfb'
    return dict(connected=True, interactive=direct, hd=mode == 'hd', bandwidth_mode='automatic',
                dpr=2, width=2560, height=1600)


def handshake(mode):
    return dict(interactive=mode != 'rfb', receipt=True, images=3 if mode != 'rfb' else 0)


class GridMotionTests(unittest.TestCase):
    def test_launcher_fixture_needs_no_host_applications(self):
        from desktop_catalog import scan_catalog
        from preview_grid import grid_catalog

        with tempfile.TemporaryDirectory() as temp:
            data = grid_catalog(Path(temp), SCRIPTS.parent)
            entries, errors = scan_catalog(dict(XDG_DATA_HOME=str(Path(temp)/'empty'),
                                                XDG_DATA_DIRS=str(data), XDG_CURRENT_DESKTOP='Luma'))
            self.assertEqual(errors, [])
            self.assertEqual(len(entries), 48)
            self.assertTrue(all(Path(e.icon).is_file() for e in entries.values()))
            self.assertGreater(len({e.icon for e in entries.values()}), 1)

    def test_clock_diagnostics_stay_inside_the_first_longest_active_gap(self):
        result = grid_motion([100, 200, 500, 800, 1400], [0, 195, 225, 480, 810],
                             callbacks=iter([100, 200, 225, 490, 500, 800, 1400]))
        self.assertEqual(result['active_gaps_ms'], [100, 300, 300])
        self.assertEqual(result['longest_gap'], dict(start_ms=200, callback_pause_ms=265, input_pause_ms=255))
        self.assertEqual(result['max_gap_ms'], 300)

    def test_raw_percentile_uses_the_same_interval_as_the_gate(self):
        # A short repaint after release changes the rank for 19 active gaps.
        ticks = [120 + 40*i for i in range(19)] + [1007, 1022]
        self.assertEqual(grid_motion(ticks, [0, 1007]),
                         dict(changes=20, first_ms=120, active_ms=1007, active_gaps_ms=[40]*18+[167],
                              median_ms=40, p95_ms=167, max_gap_ms=167))

    def test_too_few_changes_cannot_gain_a_sample_after_release(self):
        row = grid_motion([95, 210, 270], [100, 220])
        self.assertEqual((row['changes'], row['first_ms'], row['active_gaps_ms']), (1, 110, []))
        self.assertIsNone(row['p95_ms'])
        self.assertIsNone(grid_motion([400], [100, 220])['first_ms'])


class ViewerTests(unittest.TestCase):
    def test_recovery_fault_follows_both_idle_replies(self):
        phase = IdleRecoveryPhase()
        self.assertFalse(phase.ready(0))
        phase.record('luma-health:first', True, 1)
        phase.record('luma-health:first', False, 1.09)
        phase.record(bytes((3, 1, 0, 0, 0, 0, 0, 1, 0, 1)), True, 1.10)
        phase.record(b'update', False, 1.105)
        self.assertFalse(phase.ready(1.11))
        phase.record(phase.pixel_request, True, 1.11)
        self.assertFalse(phase.ready(1.12))
        phase.record(b'update', False, 1.215)
        self.assertTrue(phase.ready(1.23))
        self.assertEqual(phase.snapshot(1.23), dict(probe_age_ms=230, echo_age_ms=140,
                                                     pixel_age_ms=120, frame_age_ms=15))
        self.assertFalse(phase.ready(1.251))
        phase.record('luma-health:next', True, 1.26)
        self.assertFalse(phase.ready(1.27))

    def test_recovery_waits_for_the_matching_echo_in_either_format(self):
        for prefix in ('luma-health:', 'h:'):
            with self.subTest(prefix=prefix):
                phase = IdleRecoveryPhase()
                first, second = prefix + 'A' * 22, prefix + 'B' * 21 + 'A'
                phase.record(first, True, 1)
                phase.record(phase.pixel_request, True, 1.01)
                phase.record(b'update', False, 1.10)
                phase.record(second, False, 1.11)
                self.assertFalse(phase.ready(1.11))
                self.assertEqual(phase.snapshot(1.11), dict(probe_age_ms=110, pixel_age_ms=100, frame_age_ms=10))
                phase.record(first, False, 1.12)
                self.assertTrue(phase.ready(1.12))
                phase.record(second, True, 1.12)
                phase.record(first, False, 1.14)
                self.assertFalse(phase.ready(1.14))
                phase.record(second, False, 1.15)
                self.assertTrue(phase.ready(1.15))

    def test_binary_echo_needs_one_explicit_opt_in_on_the_desktop_socket(self):
        base = 'ws://fixture/websocket?'
        flags = ['images=3', 'interactive=1', 'receipt=1', 'echo=1']
        url = base + '&'.join(flags)
        self.assertTrue(compact_echo(url))
        self.assertTrue(compact_echo(url.replace('ws:', 'wss:') + '&pixel=2'))
        self.assertFalse(compact_echo(url.replace('/websocket', '/microphone')))
        self.assertFalse(compact_echo(url.replace('images=3', 'images=2')))
        for index, flag in enumerate(flags):
            with self.subTest(flag=flag):
                self.assertFalse(compact_echo(base + '&'.join(flags[:index] + flags[index+1:])))
                self.assertFalse(compact_echo(url + '&' + flag))
                self.assertFalse(compact_echo(url + '&' + flag[:-1]))
                self.assertFalse(compact_echo(url.replace(flag, flag[:-1] + '0')))

    def test_compact_echo_is_not_an_idle_pixel_even_with_the_wrong_challenge(self):
        raw = b'\x42' + b'\xff'*16
        expected = 'h:' + '/'*21 + 'w'
        self.assertIsNone(health_reply(raw))
        self.assertEqual(health_reply(raw, True), expected)
        self.assertEqual(health_reply(expected, True), expected)
        for invalid in (raw[:-1], raw + b'\0'):
            with self.assertRaises(ValueError):
                health_reply(invalid, True)
        phase = IdleRecoveryPhase(compact=True)
        phase.record(expected, True, 1)
        phase.record(phase.pixel_request, True, 1.01)
        phase.record(raw, True, 1.02)
        phase.record(b'\x42' + bytes(16), False, 1.03)
        self.assertEqual(phase.snapshot(1.03), dict(probe_age_ms=30, pixel_age_ms=20))
        phase.record(raw, False, 1.04)
        self.assertFalse(phase.ready(1.04))
        self.assertNotIn('frame_age_ms', phase.snapshot(1.04))
        for frame in (b'\x40' + bytes(5), b'\x41'):
            self.assertIsNone(health_reply(frame, True))
            phase.record(frame, False, 1.05)
            self.assertTrue(phase.ready(1.05))

    def test_launch_modes(self):
        self.assertEqual(launch_flags('headless', 'hd'), ['--direct-desktop'])
        self.assertEqual(launch_flags('headless', 'low-bandwidth'), ['--direct-desktop', '--low-bandwidth'])
        self.assertEqual(launch_flags('headless', 'rfb'), ['--with-remote', '--headless'])
        self.assertEqual(launch_flags('x11', 'rfb'), ['--with-remote'])
        with self.assertRaises(ValueError):
            launch_flags('x11', 'hd')
        for query, mode in [('', 'rfb'), ('lite=1', 'low-bandwidth'), ('lite=1&hd=0', 'low-bandwidth'),
                            ('hd=1&lite=1', 'hd')]:
            self.assertEqual(link_mode(f'http://localhost/?{query}#token=fixture'), mode)
        with self.assertRaises(ValueError):
            link_mode('http://localhost/?lite=1&hd=1&hd=0')

    def test_check_handshake_without_recording_credentials(self):
        self.assertIsNone(negotiation('ws://localhost/audio?lease=secret'))
        flags = negotiation('ws://localhost/websocket?lease=secret&interactive=1&receipt=1&images=3')
        self.assertEqual(flags, handshake('hd'))
        self.assertNotIn('secret', json.dumps(check_viewer('hd', connected('hd'), [flags])))
        for mode in ('hd', 'low-bandwidth', 'rfb'):
            self.assertEqual(check_viewer(mode, connected(mode), [handshake(mode)])['mode'], mode)

    def test_mismatched_or_unstable_mode_cannot_pass(self):
        for sockets in ([], [handshake('rfb')], [handshake('hd')]*2, [dict(handshake('hd'), images=0)],
                        [dict(handshake('hd'), receipt=False)]):
            with self.assertRaises(ValueError):
                check_viewer('hd', connected('hd'), sockets)
        for fields in (dict(hd=False), dict(bandwidth_mode='manual'), dict(connected=False)):
            with self.assertRaises(ValueError):
                check_viewer('hd', dict(connected('hd'), **fields), [handshake('hd')])


class BudgetTests(unittest.TestCase):
    def test_both_browsers_need_valid_hd_baselines(self):
        budget = M4['click_budget']
        firefox = dict(browser='firefox', tcp_loss_percent=None, valid=True, latency_mode='hd', devbox_budget_met=True)
        chromium = dict(firefox, browser='chromium')
        self.assertTrue(budget([firefox, chromium, dict(firefox, tcp_loss_percent=1)]))
        self.assertFalse(budget([firefox, dict(chromium, devbox_budget_met=False)]))
        for cases in ([], [firefox], [chromium, chromium], [firefox, dict(chromium, valid=False)],
                      [firefox, dict(chromium, latency_mode='x11-rfb')], [firefox, dict(chromium, tcp_loss_percent=1)],
                      [firefox, dict(chromium, devbox_budget_met=None)]):
            self.assertIsNone(budget(cases))

    def test_window_pixels_are_recomputed_from_trusted_samples(self):
        valid = M4['valid_clicks']
        summary = dict(p95_ms=95, p99_ms=99, count=100)
        case = dict(viewer=check_viewer('hd', connected('hd'), [handshake('hd')]),
                    output=dict(scale=2, physical_width=2560, physical_height=1600),
                    canvas=dict(width=2560, height=1600, dpr=2), server_transport=dict(browser_receipt_count=10),
                    encoding='tight', summary=summary, segments=dict(dom_to_browser_window_ms=dict(upper=summary)),
                    samples=[dict(sequence=i, trusted=True, dom_to_browser_window_ms=[i-1, i]) for i in range(1, 101)])
        self.assertTrue(valid(case, 'hd'))
        self.assertFalse(valid(case, 'rfb'))
        self.assertFalse(valid(dict(case, summary=dict(summary, p95_ms=94)), 'hd'))
        self.assertFalse(valid(dict(case, encoding='hextile'), 'hd'))
        self.assertFalse(valid(dict(case, samples=case['samples'][:-1]), 'hd'))
        self.assertFalse(valid(dict(case, samples=case['samples'][::-1]), 'hd'))
        for bounds in ([2, 1], [True, 1], [0, float('nan')], [0, 1, 2]):
            sample = dict(case['samples'][0], dom_to_browser_window_ms=bounds)
            self.assertFalse(valid(dict(case, samples=[sample, *case['samples'][1:]]), 'hd'))
        case['samples'][0]['trusted'] = False
        self.assertFalse(valid(case, 'hd'))
        case['samples'][0].update(trusted=True, dom_to_browser_window_ms=[160, 164])
        self.assertFalse(valid(case, 'hd'))
