"""Check the single-desktop precision probe without launching a graphical session."""
from io import BytesIO
import json
from pathlib import Path
import runpy
import tempfile
from types import SimpleNamespace
import unittest

from harness import cli
from harness.criteria import complete_probe
from harness.evaluate import evaluate, status
from harness.metrics import summarize
from harness.report import publish, read_baseline

PROBE = runpy.run_path(str(Path(__file__).resolve().parents[1]/'scripts/verify-precision-scroll.py'))


def gesture():
    start, end, offset = 1200, 3720, 17536
    return dict(seq=2, layers=6, phase_ms=150,
                inputs=[[start+40*i, 0, -24] for i in range(64)],
                axes=[[910+40*i, 2, 0, -2] for i in range(64)],
                samples=[[start-50, 0, 230, 0], [start+100, 50, 201, 18], [start+400, 0, 201, 248],
                         [end-100, 75, 202, 210], [end+20, 90, 0, 238]],
                ready=dict(at=start-150, start=offset, dpr=2),
                done=dict(at=end+2050, end=16000, dpr=2, quiet=True, paints=[start, end+240],
                          events=[start+72, end+88], positions=[offset-240, 16000],
                          wheel=[[start+55, 0, -240], [end+60, 0, -1296]]),
                restoration=[[2000, 0, 0, 4096], [2120, 0, 0, 4096]])


class PrecisionScroll(unittest.TestCase):
    def test_four_rounds_cover_every_phase_and_eight_cover_both_directions(self):
        phases = {(n, t) for n in (0, 2, 6) for t in range(0, 1200, 150)}
        schedule = [PROBE['timing'](i) for i in range(1, 49)]
        for block in (schedule[:24], schedule[24:], schedule[::2], schedule[1::2]):
            self.assertEqual(set(block), phases)

    def test_axis_source_is_per_pointer_and_frame(self):
        self.assertEqual(PROBE['axis_events'](b"""
          wl_pointer#2.axis_source(2)
          wl_pointer@3.axis_source(0)
          wl_pointer#2.axis(100, 0, -2.000)
          wl_pointer#2.frame()
          wl_pointer@3.axis(101, 1, 2.000)
          wl_pointer#2.axis(103, 0, 2.000)
        """), [[100, 2, 0, -2.0], [101, 0, 1, 2.0], [103, None, 0, 2.0]])

    def test_visible_gaps_include_edges_and_allow_guest_coalescing(self):
        row = gesture()
        result = PROBE['summarize'](row, 17536)
        self.assertEqual(result['failures'], [])
        self.assertEqual(result['first_guest_ms'], 72)
        self.assertEqual(result['first_mark_ms'], 400)
        self.assertEqual(result['first_wheel_ms'], 55)
        self.assertEqual(result['viewer32'], dict(count=2, first_ms=100, max_gap_ms=2320))
        self.assertEqual(result['viewer72'], dict(count=1, first_ms=2420, max_gap_ms=2420))
        self.assertEqual(result['travel'], dict(wayland=-1536, dom=-1536, offset=-1536))

    def test_only_the_primary_threshold_is_required(self):
        row = gesture()
        row['samples'][3][1] = 72
        result = PROBE['summarize'](row, 17536)
        empty = dict(count=0, first_ms=None, max_gap_ms=2520)
        self.assertEqual(result['viewer72'], empty)
        self.assertFalse(result['failures'])
        row['samples'][1][1] = row['samples'][3][1] = 32
        result = PROBE['summarize'](row, 17536)
        self.assertEqual(result['viewer32'], empty)
        self.assertTrue(result['failures'])

    def test_missing_or_inconsistent_evidence_fails(self):
        for mutate in (lambda r: r['inputs'].pop(), lambda r: r['axes'].pop(),
                       lambda r: r['axes'][0].__setitem__(1, 0), lambda r: r.update(samples=[]),
                       lambda r: r['ready'].update(dpr=1), lambda r: r['ready'].update(at=1450),
                       lambda r: r['done'].update(wheel=[]), lambda r: r['done'].update(quiet=False),
                       lambda r: r['done']['wheel'][0].__setitem__(2, -216),
                       lambda r: r['done'].update(paints=[]), lambda r: r['done'].update(end=15999),
                       lambda r: r['done'].update(positions=[], events=[]), lambda r: r['restoration'].pop(),
                       lambda r: r['restoration'][-1].__setitem__(0, 6001),
                       lambda r: r['restoration'][-1].__setitem__(0, 2005),
                       lambda r: r['restoration'][-1].__setitem__(1, 4),
                       lambda r: r['restoration'][-2].__setitem__(2, 1),
                       lambda r: r['restoration'][-1].__setitem__(3, 4100)):
            with self.subTest(line=mutate.__code__.co_firstlineno):
                row = gesture()
                mutate(row)
                self.assertTrue(PROBE['summarize'](row, 17536)['failures'])

    def test_old_frame_or_transient_brightness_cannot_confirm_scroll(self):
        samples = [[0, 0, 2, 240], [200, 84, 54, 194], [216, 95, 240, 237], [232, 33, 0, 212],
                   [248, 44, 235, 211], [264, 65, 245, 240], [480, 95, 219, 11]]
        failures = []
        self.assertEqual(PROBE['marker_change'](samples, 100, 450, True, failures), 148)
        self.assertFalse(failures)
        for changed in [samples[2:], samples[:-1], samples[:4], []]:
            failures = []
            PROBE['marker_change'](changed, 100, 450, True, failures)
            self.assertTrue(failures)
        failures = []
        PROBE['marker_change'](samples, 200, 450, True, failures)
        self.assertTrue(failures)

    def test_paint_during_input_does_not_hide_response_after_release(self):
        row = gesture()
        row['samples'] = [[1100, 0, 245, 4], [1500, 88, 235, 14],
                          [3800, 96, 219, 247], [3840, 0, 5, 229]]
        result = PROBE['summarize'](row, 17536)
        self.assertEqual(result['viewer32']['first_ms'], 300)
        self.assertEqual(result['first_mark_ms'], 2600)
        self.assertEqual(result['failures'], ['scroll mark moved only after the last input'])

    def test_guest_commands_do_not_queue_empty_polls(self):
        guest = PROBE['Guest']()
        guest.command = dict(seq=1, phase=150, layers=2)
        for report in (None, dict(stage='ready', seq=1)):
            data = json.dumps(report).encode()
            request = SimpleNamespace(headers={'Content-Length': str(len(data))}, rfile=BytesIO(data),
                                      wfile=BytesIO(), send_response=lambda code: self.assertEqual(code, 200),
                                      send_header=lambda k, v: None, end_headers=lambda: None)
            guest.post(request)
            self.assertEqual(json.loads(request.wfile.getvalue()), guest.command)
        self.assertEqual(guest.receive(1, 'ready'), dict(stage='ready', seq=1))
        self.assertTrue(guest.reports.empty())


class PrecisionBenchmark(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'result.json'
        self.rows = []
        for seq in range(1, 25):
            layers, phase = PROBE['timing'](seq)
            distance = 1536 if seq % 2 else -1536
            row = dict(seq=seq, layers=layers, phase_ms=phase, duration_ms=2520, failures=[],
                       first_wheel_ms=49, first_guest_ms=83, first_mark_ms=510,
                       travel=dict(wayland=distance, dom=distance, offset=distance),
                       viewer32=dict(count=5, max_gap_ms=620))
            if not seq % 2:
                row['restored_ms'] = 2850
            self.rows.append(row)
        self.result = dict(diagnostic='Luma precision scroll', rounds=4, steps=64, step_px=24, period_ms=40,
                           mbps=4, scale=2, rtt_ms=90, gestures=self.rows, passed=True,
                           compositor_sha256='test-core', browser_version='viewer', guest_browser='guest')

    def read(self, code=0, expected='precision'):
        self.path.write_text(json.dumps(self.result))
        report = evaluate(self.path, code, expected)
        report['probe'] = 'precision'
        return report

    def test_complete_sweep_and_aggregation(self):
        self.assertIn('precision', cli.SUITES['all'])
        self.assertNotIn('precision', cli.SUITES['ci-full'])
        self.assertEqual(cli.probe_command('precision')[-3:], ['scripts/verify-precision-scroll.py', '--rounds', '4'])
        report = self.read()
        self.assertEqual(status(report), 0)
        self.assertTrue(complete_probe(report))
        self.assertEqual(report['metrics'], self.read(None, None)['metrics'])
        self.assertEqual((report['core'], report['guest_browser']), ('test-core', 'guest'))
        rows = summarize([report])
        self.assertEqual(len(rows), 18)
        for row in rows:
            if row['key'] == 'precision_valid':
                self.assertEqual((row['count'], row['total']), (8, 8))
            else:
                self.assertEqual(row['n'], 4 if row['key'] == 'precision_restore' else 8)
        report['metrics'][-1]['values'].pop()
        self.assertFalse(complete_probe(report))

    def test_saved_timings_require_the_same_physical_bounds_as_the_raw_probe(self):
        for name, good, bad in (('wheel', 44, 43), ('guest', 44, 43), ('mark', 89, 88),
                                ('mark', 2769, 2770), ('gap', 1, 0), ('gap', 2769, 2770),
                                ('restore', 120, 119), ('restore', 6000, 6001)):
            with self.subTest(name=name, value=bad):
                report = self.read()
                values = next(r['values'] for r in report['metrics'] if r['key'] == 'precision_' + name)
                values[0] = good
                self.assertTrue(complete_probe(report))
                values[0] = bad
                self.assertFalse(complete_probe(report))

    def test_missing_evidence_and_wrong_trajectory(self):
        for change in (dict(layers=2), dict(seq=3), dict(phase_ms=0), dict(first_mark_ms=88),
                       dict(first_mark_ms=2521), dict(restored_ms=6001), dict(duration_ms=1900),
                       dict(travel=dict(wayland=-1536, dom=-1536, offset=-1534))):
            with self.subTest(change=change):
                original = self.rows[1]
                self.rows[1] = dict(original, **change)
                self.assertEqual(status(self.read()), 2)
                self.rows[1] = original
        self.result['guest_browser'] = ''
        self.assertEqual(status(self.read()), 2)
        self.assertFalse(complete_probe(self.read(None, None)))
        self.rows.pop()
        self.assertEqual(status(self.read(None, None)), 2)

    def test_failed_gesture_blocks_latency_comparisons(self):
        self.rows[7].update(first_mark_ms=None, failures=['missing scroll response'])
        for passed, code in ((False, 1), (True, 0)):
            self.result['passed'] = passed
            report = self.read(code)
            self.assertEqual(status(report), 1)
            self.assertFalse(complete_probe(report))
            self.assertEqual([r['count'] for r in report['metrics']], [8, 8, 7])
            self.assertFalse(any('values' in r for r in report['metrics']))

    def test_replay_compares_both_browsers_and_detects_a_slower_first_mark(self):
        def save(label, baseline=None):
            out = self.path.parent / label
            out.mkdir()
            report = self.read()
            checkout = dict(head=label, dirty=False)
            report.update(verifier_sha256='probe', fixtures_sha256='page', runtime_sha256=label,
                          command=cli.probe_command('precision'), checkout_before=checkout, checkout_after=checkout)
            publish(out, label, [report], dict(cpu='test', kernel='linux', logical_cpus=4),
                    baseline=baseline, selection='precision', strict=bool(baseline))
            self.assertIn('precision_mark', (out/'metrics.csv').read_text(encoding='utf-8-sig'))
            return read_baseline(out)

        baseline = save('baseline')
        for row in self.rows:
            row['first_mark_ms'] = 515
        self.assertEqual(save('stable', baseline)['gate']['code'], 0)
        for row in self.rows:
            if row['layers'] == 6:
                row['first_mark_ms'] = 760
        self.assertEqual(save('slower', baseline)['gate']['code'], 1)
        self.result['guest_browser'] = 'other'
        self.assertEqual(save('changed-guest', baseline)['gate']['code'], 2)
        self.result.update(guest_browser='guest', browser_version='other')
        self.assertEqual(save('changed-viewer', baseline)['gate']['code'], 2)
