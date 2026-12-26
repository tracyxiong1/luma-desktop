from pathlib import Path
import runpy
import sys
import tempfile
import unittest


SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
sys.path.insert(0, str(SCRIPTS))
SCROLL = runpy.run_path(str(SCRIPTS/'measure-viewer-scroll.py'))


class ViewerScrollTests(unittest.TestCase):
    def test_source_identity_follows_the_product_canvas_and_pull_code(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ('remote/viewer.js', 'remote/gateway.py', 'remote/transport.py', 'scripts/run-session.py',
                         'files/Files.qml', 'files/main.py', 'ui/Luma/PixelScroll.qml'):
                path = root/name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            previous = SCROLL['sources'](root)
            for name in ('canvas-damage.js', 'connection-health.js', 'style.css', 'index.html', 'wheel-input.js',
                         'headless_capture.c'):
                relative = 'remote/' + name
                self.assertNotIn(relative, previous)
                (root/relative).write_text('first')
                original = SCROLL['sources'](root)
                (root/relative).write_text('second')
                changed = SCROLL['sources'](root)
                self.assertNotEqual(original[relative], changed[relative])

    def test_coalesced_events_need_the_same_trusted_wheel_distance(self):
        check = SCROLL['check_inputs']
        pair = dict(trusted=True, canvas=True, mode=0, delta=24)
        events = [pair]*(SCROLL['STEPS']//2-1) + [dict(pair, delta=12)]*2
        check(events, 1)
        for item in (dict(pair, trusted=False), dict(pair, canvas=False), dict(pair, mode=1), dict(pair, delta=-24),
                     dict(pair, delta=25)):
            with self.assertRaises(ValueError):
                check([item, *events[1:]], 1)
        with self.assertRaises(ValueError):
            check(events[:-1], 1)

    def test_only_changes_inside_the_burst_contribute_intervals(self):
        observations = [dict(ns=n*1_000_000, moved=n != 250) for n in (50, 120, 140, 220, 250, 280, 520)]
        result = SCROLL['movement'](observations, 100_000_000, 300_000_000)
        self.assertEqual(result['visible_changes'], 4)
        self.assertEqual(result['visible_changes_per_second'], 20)
        self.assertEqual(result['p95_ms'], 80)
        self.assertEqual(result['longest_ms'], 80)
        self.assertEqual(result['first_ms'], 20)
        self.assertEqual(result['gaps_over_50ms'], 2)
        self.assertEqual(result['last_active_to_release_ms'], 20)
        self.assertEqual(result['tail_ms'], 220)
        with self.assertRaises(ValueError):
            SCROLL['movement'](observations, 200_000_000, 260_000_000)
