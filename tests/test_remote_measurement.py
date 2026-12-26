import json
from pathlib import Path
import runpy
import sys
import unittest

SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
sys.path.insert(0, str(SCRIPTS))
from remote_measurement import check_viewer, launch_flags, link_mode, negotiation

M4 = runpy.run_path(str(SCRIPTS/'verify-m4-software.py'))


def connected(mode):
    direct = mode != 'rfb'
    return dict(connected=True, interactive=direct, hd=mode == 'hd', bandwidth_mode='automatic',
                dpr=2, width=2560, height=1600)


def handshake(mode):
    return dict(interactive=mode != 'rfb', receipt=True, images=3 if mode != 'rfb' else 0)


class ViewerTests(unittest.TestCase):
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
