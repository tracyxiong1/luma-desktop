import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    REPORT = runpy.run_path(str(SCRIPTS/'report-viewer-scroll.py'))


def burst(start, direction, tail):
    # One probe and one post-input update must not affect motion statistics.
    commands = [start + i*17_000_000 for i in range(120)]
    updates = [dict(complete_ms=at, active_ms=active, input_pulls=1, rectangles=[rect],
                    gateway=dict(rfb_bytes=size, gateway_window_ms=3))
               for at, active, rect, size in ((2, 4, [0, 0, 32, 32], 300), (3, 9, [0, 0, 1, 1], 20),
                                                (7, 20, [0, 0, 32, 32], 300))]
    return dict(direction=direction, commands_ns=commands, release_ns=commands[-1]+100_000,
                offset=5760 if direction == 1 else 0, events=[dict(ms=1), dict(ms=5)],
                input_duration_ms=2023.1, visible_changes=20, visible_changes_per_second=9.89,
                p95_ms=105, longest_ms=121, last_active_to_release_ms=14, gaps_over_50ms=5,
                tail_ms=tail, first_ms=88, bytes_down=130000, trace_overflow=False, updates=updates,
                server=dict(seat=[], exports=[], requests=[], captures=[dict(damage=None)]))


def sample(slot, start, tail):
    return dict(passed=True, backend='headless', viewer_mode='hd', browser='chromium',
                browser_version='151', browser_sha256='1'*64, delivery_timing=True,
                link='rtt20-50mbps', propagation_rtt_ms=20, bits_per_second_each_direction=50_000_000,
                viewer=dict(mode='hd', connected=True, interactive=True, hd=True, dpr=2, width=2560, height=1600),
                endpoint='text', input_method='wheel', pixel_region=[10, 10, 200, 100],
                interval_ns=17_000_000, notches=120, framebuffer_updates='pull', encodings=['tight'],
                bundle=dict(commit=slot[0]*40, payload=dict(sha256=slot[0]*64)), sealed_after_run=True,
                sources={k: 'hash' for k in REPORT['FIXTURES']}, sources_unchanged=True,
                full_down_distance=True, returned_to_start=True, final_text_difference=0,
                cleanup=True, reconnections=0,
                runs=[burst(start, 1, tail), burst(start+6_000_000_000, -1, 200-tail)])


class ScrollReport(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.samples = {}
        for index, (slot, tail) in enumerate(zip(REPORT['ORDER'], [0, 20, 70, 100])):
            run = self.root/('viewer-scroll-'+slot)
            run.mkdir()
            (self.root/(slot+'-chromium.log')).write_text(str(run)+'\n1 5760.0 20 105 121\n')
            self.samples[slot] = sample(slot, (1+index*20)*1_000_000_000, tail)

    def report(self, **options):
        for slot, sample_data in self.samples.items():
            (self.root/('viewer-scroll-'+slot)/'result.json').write_text(json.dumps(sample_data))
        return REPORT['compare'](self.root, '{slot}-{browser}.log', ['chromium'], **options)

    def test_paired_directions_and_zero_tail(self):
        report = self.report(a='aaaa', b='bbbb')
        self.assertTrue(report['complete'])
        summary = report['summary']['chromium']
        down = summary['down']['metrics']
        self.assertEqual(down['tail_ms'], dict(n=2, a=50, b=45, delta=-5, differences={'1': 20, '2': -30}))
        self.assertEqual(summary['up']['metrics']['tail_ms']['delta'], 5)
        self.assertEqual(down['viewer_active_p95_ms']['a'], 4)
        self.assertEqual(down['dom_updates']['b'], 1)
        self.assertIsNone(down['inferred_releases']['a'])
        self.assertIsNone(down['copy_pixels']['delta'])

    def test_failed_pair_cannot_help_or_hurt_means(self):
        self.samples['b2'].update(passed=False, failure='TimeoutError', runs=[])
        report = self.report()
        self.assertFalse(report['complete'])
        self.assertEqual(report['samples'][2]['failure'], 'TimeoutError')
        self.assertEqual(report['samples'][2]['bits_per_second_each_direction'], 50_000_000)
        down = report['summary']['chromium']['down']
        self.assertEqual(down['pairs'], ['1'])
        self.assertEqual(down['metrics']['tail_ms']['delta'], 20)

    def test_diagnostic_absence_excludes_both_sides_only_for_that_metric(self):
        self.samples['b1']['runs'][0]['server']['requests'] = None
        self.samples['b2']['runs'][0]['server']['requests'] = [dict(reason='copy_drained')]
        data = self.report()['summary']['chromium']['down']['metrics']
        self.assertEqual(data['copy_drained']['differences'], {'2': 1})
        self.assertEqual(data['tail_ms']['n'], 2)

    def test_rejects_mixed_link_and_retains_actual_profile(self):
        self.samples['b1'].update(link='rtt80-5mbps', propagation_rtt_ms=80, bits_per_second_each_direction=5_000_000)
        report = self.report()
        self.assertFalse(report['complete'])
        self.assertEqual(report['samples'][1]['propagation_rtt_ms'], 80)
        self.assertFalse(report['summary']['chromium']['down']['pairs'])

    def test_rejects_wrong_order_direction_version_and_incomplete_measurements(self):
        for change in (dict(bits_per_second_each_direction=5_000_000), dict(sealed_after_run=False),
                       dict(runs=self.samples['b2']['runs']), dict(runs=self.samples['b1']['runs'][::-1]),
                       dict(bundle=self.samples['a1']['bundle']), dict(reconnections=1),
                       dict(browser='firefox'), dict(delivery_timing=False), dict(browser_sha256='another')):
            with self.subTest(change=list(change)), patch.dict(self.samples['b1'], change):
                self.assertFalse(self.report()['complete'])
        self.assertFalse(self.report(a='cccc')['complete'])

    def test_duplicate_failure_and_missing_slot_are_visible(self):
        first = self.root/'a1-chromium.log'
        (self.root/'a2-chromium.log').write_text(first.read_text())
        (self.root/'b2-chromium.log').unlink()
        self.samples['a1'].update(passed=False, failure='RuntimeError')
        report = self.report()
        self.assertFalse(report['complete'])
        self.assertEqual(report['samples'][0]['failure'], 'RuntimeError')
        self.assertIn('duplicate result', report['samples'][0]['problems'])
        self.assertTrue(report['samples'][2]['problems'])
        self.assertFalse(report['summary']['chromium']['up']['pairs'])

    def test_release_inference_needs_complete_seat_counts(self):
        window = dict(commands_ns=[1_000_000], release_ns=4_000_000)
        rows = [(1200, 1300, 1), (1400, 1600, 1), (2000, 3000, 2)]
        release = REPORT['split_releases']
        self.assertEqual(release(window, (rows, [1500]), 2),
                         dict(inferred_releases=1, release_p95_ms=.2, release_io_overlap=1))
        self.assertIsNone(release(window, (rows[:-1], [1500]), 2)['release_io_overlap'])


if __name__ == '__main__':
    unittest.main()
