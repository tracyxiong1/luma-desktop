from pathlib import Path
import runpy
import sys
import unittest


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
ENDURANCE = runpy.run_path(str(SCRIPTS / 'verify-endurance.py'))
memory_summary = ENDURANCE['memory_summary']
require_memory_budget = ENDURANCE['require_memory_budget']


def samples(*totals):
    return [dict(elapsed_seconds=index * 60, pss_kib=total) for index, total in enumerate(totals)]


class EnduranceMemoryTests(unittest.TestCase):
    def test_budget_floor_allows_the_exact_limit(self):
        limit = 128 * 1024
        result = memory_summary(samples(500_000, 500_000 + limit))
        self.assertEqual(result['growth_budget_kib'], limit)
        self.assertEqual(result['budget_status'], 'within_budget')
        require_memory_budget(result)

    def test_larger_initial_total_uses_ten_percent_and_rejects_growth_above_it(self):
        result = memory_summary(samples(2_000_000, 2_200_001))
        self.assertEqual(result['growth_budget_kib'], 200_000)
        self.assertEqual(result['budget_status'], 'over_budget')
        with self.assertRaisesRegex(AssertionError, 'grew by 200001 KiB against a budget of 200000 KiB'):
            require_memory_budget(result)

    def test_incomplete_pss_never_passes_the_required_budget(self):
        for totals in ((), (500_000,), (500_000, None, 501_000)):
            with self.subTest(totals=totals):
                result = memory_summary(samples(*totals))
                self.assertEqual(result['samples_with_total_pss'], sum(value is not None for value in totals))
                self.assertEqual(result['budget_status'], 'insufficient_samples')
                self.assertNotIn('within_growth_budget', result)
                with self.assertRaisesRegex(AssertionError, 'do not establish complete session PSS'):
                    require_memory_budget(result)

    def test_window_medians_ignore_individual_transient_peaks(self):
        totals = (400_000, 450_000, 800_000, 440_000, 445_000, 455_000, 452_000, 1_200_000, 448_000, 451_000)
        result = memory_summary(samples(*totals))
        self.assertEqual(result['median_window_samples'], 5)
        self.assertEqual(result['initial_kib'], 445_000)
        self.assertEqual(result['final_kib'], 452_000)
        self.assertEqual(result['growth_kib'], 7_000)
        require_memory_budget(result)
