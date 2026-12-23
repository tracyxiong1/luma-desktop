"""Offline regression tests. No displays or browser sessions are acquired."""
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from harness import cli
from harness.evaluate import evaluate, status


def grid_result():
    # Selected fields from preview-recovery-3lotzqrc. The 40 ms timer and
    # independent canvas probe disagree about the longest second-round gap.
    return dict(passed=True, vary_link=True, sockets=1, hd_grid=[
        dict(bps=bps, rgb=dict(first_ms=first), max_gap_ms=timer,
             animation=dict(changes=count, p95_ms=p95, max_gap_ms=gap))
        for bps, first, timer, count, p95, gap in [
            (30_000_000, 166, 166, 97, 65, 73),
            (1_500_000, 124, 266, 91, 96, 278),
            (4_000_000, 50, 135, 99, 68, 92),
        ]])


def pair_result():
    return {name: dict(inputs=120, changes=40, scale=2, page_dpr=2, cards=True,
                       wheel_unit='line', span=2400, offset=0, rgbDiff=0,
                       first_ms=first, motion_p95_ms=p95, longest_during_scroll_ms=gap)
            for name, first, p95, gap in [('luma', 183, 84, 127), ('tiger', 567, 446, 446)]}


class ScrollHarness(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / 'result.json'

    def read(self, data, code=None):
        self.path.write_text(json.dumps(data))
        return evaluate(self.path, code)

    def test_motion_median_excludes_first_response(self):
        data = pair_result()
        data['luma'].update(changes=7, gaps=[183, 10, 12, 20, 40, 84, 127],
                            motion_p95_ms=127)
        result = self.read(data, 0)
        self.assertEqual(result['samples'][0][4:], [30, 7])
        self.assertEqual(result['samples'][1][4:], [None, 40])
        data['luma']['changes'] = 8
        self.assertEqual(status(self.read(data, 0)), 2)

    def test_independent_grid_median_when_available(self):
        data = grid_result()
        data['hd_grid'][0]['animation']['median_ms'] = 42.5
        samples = self.read(data)['samples']
        self.assertEqual(samples[0][4:], [42.5, 97])
        self.assertEqual(samples[1][4:], [None, 91])

    def test_recovery_can_pass_during_a_stall(self):
        result = self.read(grid_result())
        self.assertEqual(result['execution'], 'passed')
        self.assertEqual(status(result), 1)
        self.assertIn('278 ms', result['issues'][0])

    def test_first_response_is_separate_and_missing_probe_is_inconclusive(self):
        data = grid_result()
        sample = data['hd_grid'][1]
        sample['animation']['max_gap_ms'] = 150
        self.assertEqual(status(self.read(data)), 0)
        del sample['animation']
        self.assertEqual(status(self.read(data)), 2)

    def test_pair_requires_final_exit_code(self):
        data = pair_result()
        self.assertEqual(status(self.read(data)), 2)
        self.assertEqual(status(self.read(data, 0)), 0)
        self.assertEqual(status(self.read(data, 1)), 1)

    def test_absolute_stall_even_when_faster(self):
        data = pair_result()
        data['luma']['longest_during_scroll_ms'] = 334
        self.assertEqual(status(self.read(data, 0)), 1)

    def test_relative_regression_even_without_stall(self):
        data = pair_result()
        data['tiger']['motion_p95_ms'] = 65
        self.assertIn('motion_p95_ms', self.read(data, 0)['issues'][0])

    def test_invalid_comparisons(self):
        for change in [dict(changes=5), dict(scale=1), dict(offset=40),
                       dict(span=800), dict(first_ms=float('nan'))]:
            with self.subTest(change):
                data = pair_result()
                data['tiger'].update(change)
                self.assertEqual(status(self.read(data, 0)), 2)

    def test_malformed_result(self):
        self.path.write_text('{')
        self.assertEqual(status(evaluate(self.path)), 2)
        self.assertEqual(status(evaluate(self.path, 1)), 1)

    def test_launch_captures_late_failure_and_picks_own_result(self):
        scripts = self.root / 'scripts'
        scripts.mkdir()
        (scripts / 'python').symlink_to(sys.executable)
        (scripts / 'env.sh').write_text('export PATH="$PWD/scripts:$PATH"\n')
        runs = self.root / '.local/verification'
        own = runs / 'scroll-pair-own'
        own.mkdir(parents=True)
        (own / 'result.json').write_text(json.dumps(pair_result()))
        (runs / 'scroll-pair-another').mkdir()
        (scripts / 'measure-preview-scroll.py').write_text(f'print({str(own)!r})\nraise SystemExit(7)\n')
        with patch.object(cli, 'ROOT', self.root), patch.object(cli, 'RUNS', runs), \
             patch.object(cli, 'checkout', return_value=dict(head='abc', dirty=False)):
            output = self.root / 'out'
            output.mkdir()
            result = cli.launch('pair', output)
        self.assertEqual(result['exit_code'], 7)
        self.assertEqual(result['execution'], 'failed')
        self.assertEqual(len(result['samples']), 2)

    def test_offline_report_does_not_overwrite(self):
        self.read(grid_result())
        with patch.object(cli, 'ROOT', self.root), redirect_stdout(io.StringIO()):
            for _ in range(2):
                self.assertEqual(cli.main(['report', str(self.path)]), 1)
        outputs = list(self.root.glob('.local/harness/*/report.json'))
        self.assertEqual(len(outputs), 2)
        for output in outputs:
            self.assertIn('278 ms', output.with_name('index.html').read_text())
            self.assertEqual(json.loads(output.read_text())['reports'][0]['diagnosis'], 'flagged')
