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
                settle_end_ns=commands[-1]+1_000_100_000, offset=5760 if direction == 1 else 0,
                events=[dict(ms=1), dict(ms=5)],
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


class InputDelays(unittest.TestCase):
    def setUp(self):
        self.method = 'XTest wheel on the private browser display'
        self.run = dict(commands_ns=[100_000_000, 117_000_000, 134_000_000], direction=1,
                        release_ns=135_000_000, settle_end_ns=200_000_000,
                        clock_anchors=[dict(before_ns=n, browser_ns=n, after_ns=n+2_000_000)
                                       for n in (0, 210_000_000)],
                        before_anchor_count=1, clock_guard_ns=1_000_000, clock_offset_bounds_ns=[-1_000_000, 3_000_000],
                        events=[dict(ms=t, trusted=True, canvas=True, mode=0, delta=d) for t, d in [(102, 60), (145, 120)]],
                        server=dict(seat=[dict(start_us=115000, response_us=116000, events=2)]),
                        settling_server=dict(seat=[dict(start_us=153000, response_us=154000, events=1),
                                                   dict(start_us=155000, response_us=156000, events=3)]))

    def delays(self):
        return REPORT['input_delays'](self.run, self.method)

    def test_weight_by_detent_and_match_press_across_rpc_boundaries(self):
        expected = dict(dom_events=2, cmd_dom_p95_lo_ms=27, cmd_dom_p95_hi_ms=31, dom_press_p95_lo_ms=10,
                        dom_press_p95_hi_ms=14, cmd_press_reply_p95_ms=37)
        self.assertEqual(self.delays(), expected)
        self.run['direction'] = -1
        for event in self.run['events']:
            event.update(mode=1, delta=-event['delta']/10)
        self.assertEqual(self.delays(), expected)

    def test_no_guesses_for_old_wide_or_ambiguous_samples(self):
        for change in [dict(clock_anchors=[]), dict(clock_offset_bounds_ns=[0, 1]), dict(before_anchor_count=2),
                       dict(commands_ns=[100_000_000, 99_000_000, 134_000_000])]:
            with self.subTest(change=change), patch.dict(self.run, change):
                self.assertIsNone(self.delays()['cmd_dom_p95_lo_ms'])
        for change in [dict(delta=90), dict(mode=1), dict(canvas=False), dict(trusted=False), dict(ms=100)]:
            with self.subTest(change=change), patch.dict(self.run['events'][1], change):
                self.assertIsNone(self.delays()['cmd_press_reply_p95_ms'])
        self.assertIsNone(REPORT['input_delays'](self.run, 'trackpad')['cmd_dom_p95_hi_ms'])
        self.run['clock_offset_bounds_ns'][1] = 6_000_000
        for anchor in self.run['clock_anchors']:
            anchor['after_ns'] += 3_000_000
        self.assertIsNone(self.delays()['cmd_dom_p95_lo_ms'])

    def test_incomplete_or_disordered_seat_keeps_only_dom(self):
        for change in [dict(events=2), dict(start_us=153500)]:
            with self.subTest(change=change), patch.dict(self.run['settling_server']['seat'][-1], change):
                data = self.delays()
                self.assertEqual(data['cmd_dom_p95_lo_ms'], 27)
                self.assertIsNone(data['cmd_press_reply_p95_ms'])

    def test_deltas_bound_both_clocks(self):
        samples = {slot: dict(problems=[], down=self.delays()) for slot in REPORT['ORDER']}
        samples['b2']['down'].update(cmd_dom_p95_lo_ms=None, cmd_dom_p95_hi_ms=None)
        data = REPORT['paired'](samples, 'down')['metrics']
        self.assertEqual(data['cmd_dom_p95_lo_ms']['differences'], {'1': -4})
        self.assertEqual(data['cmd_dom_p95_hi_ms']['differences'], {'1': 4})
        self.assertEqual(data['cmd_press_reply_p95_ms']['differences'], {'1': 0, '2': 0})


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

    def report(self, browsers=('chromium',), **options):
        for slot, sample_data in self.samples.items():
            (self.root/('viewer-scroll-'+slot)/'result.json').write_text(json.dumps(sample_data))
        return REPORT['compare'](self.root, '{slot}-{browser}.log', browsers, **options)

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

    def test_same_observer_box_cannot_hide_a_changed_wheel_target(self):
        for item in self.samples.values():
            item['pixel_target'] = dict(pointer_x11=[522, 347], row_height=26)
        self.assertTrue(self.report()['complete'])
        self.samples['b1']['pixel_target']['pointer_x11'][0] += 2
        self.assertFalse(self.report()['complete'])
        del self.samples['b1']['pixel_target']
        self.assertFalse(self.report()['complete'])

    def test_observer_and_input_sources_must_match_even_for_sealed_products(self):
        for key in ('scripts/measurement_window.py', 'scripts/verify-remote-input.py', 'scripts/measurement_clock.py'):
            for sample_data in self.samples.values():
                sample_data['sources'][key] = 'base'
            self.assertTrue(self.report()['complete'])
            with self.subTest(helper=key), patch.dict(self.samples['b1']['sources'], {key: 'changed'}):
                self.assertFalse(self.report()['complete'])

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

    def reverse_block(self):
        for index, (slot, tail) in enumerate(zip(REPORT['ORDER'], [10, 110, 120, 180])):
            run = self.root/('viewer-scroll-r-'+slot)
            run.mkdir(exist_ok=True)
            (self.root/('r-'+slot+'-chromium.log')).write_text(str(run)+'\n')
            arm = 'b' if slot.startswith('a') else 'a'
            self.samples['r-'+slot] = sample(arm, (81+index*20)*1_000_000_000, tail)
        return 'r-{slot}-{browser}.log'

    def gateway_trace(self, slot):
        events = []
        for run in self.samples[slot]['runs']:
            start = run['commands_ns'][0] // 1000
            stop = run['release_ns'] // 1000
            end = run['settle_end_ns'] // 1000
            events.append(['read', start-1, 10, 600, None])
            for at, size in ((start-1, 90), (start, 10), (stop-1, 20), (stop, 40), (end-1, 7), (end, 61)):
                events.append(['sent', at, 10, 100, size])
        path = self.root/('viewer-scroll-'+slot)/'session/remote-delivery.json'
        path.parent.mkdir()
        path.write_text(json.dumps(dict(events=events, seat=[], truncated=False)))
        return path

    def test_successful_payload_bytes_use_half_open_intervals_and_exclude_framing(self):
        reverse = self.reverse_block()
        for slot in self.samples:
            self.gateway_trace(slot)
        self.assertNotIn('input_payload_bytes', self.report()['samples'][0]['down'])
        report = self.report(payload=True, reverse_pattern=reverse)
        self.assertTrue(report['complete'])
        for arm in ('a', 'b'):
            for direction in ('down', 'up'):
                metrics = report['medians']['chromium'][direction][arm]['metrics']
                self.assertEqual(metrics['input_payload_bytes'], 30)
                self.assertEqual(metrics['settling_payload_bytes'], 47)
                self.assertEqual(metrics['bytes_down'], 130000)

    def test_requested_payload_requires_matched_writes_and_disjoint_intervals(self):
        path = self.gateway_trace('a1')
        delivery = json.loads(path.read_bytes())
        delivery['events'] = delivery['events'][:7]
        path.write_text(json.dumps(delivery))
        self.gateway_trace('b1')
        self.gateway_trace('a2')
        down, up = self.samples['b1']['runs']
        down['settle_end_ns'] = up['commands_ns'][0]+1
        self.assertTrue(self.report()['complete'])
        report = self.report(payload=True)
        self.assertFalse(report['complete'])
        self.assertEqual([s['problems'] for s in report['samples']],
                         [['no gateway writes in scroll interval'], ['overlapping settling intervals'],
                          ['missing gateway writes'], []])

    def movement_trace(self, slot):
        report = self.samples[slot]
        report['initial_ink'] = 200
        rows = []

        def mark(ns, moved, diff):
            rows.append(dict(ns=ns, moved=moved, ink=200, difference=diff))

        for run in report['runs']:
            start, stop = run['commands_ns'][0], run['release_ns']
            mark(start-1, False, 0 if run['direction'] == 1 else 80)
            # At 50 and 80 ms equality does not count. A gap starting at
            # exactly 600 ms belongs to the second phase.
            for ms in (0, 50, 130, 211, 600, 681, 761, 811):
                mark(start+ms*1_000_000, True, 80)
            mark(stop, True, 80)
            run.update(visible_changes=9, visible_changes_per_second=4.45, first_ms=0,
                       p95_ms=1212.1, longest_ms=1212.1, gaps_over_50ms=6, last_active_to_release_ms=0)
            if run['tail_ms']:
                mark(stop+run['tail_ms']*1_000_000, True, 60)
            mark(stop+900_000_000, False, 0 if run['direction'] == -1 else 60)
            mark(run['settle_end_ns']+1, True, 0)
        path = self.root/('viewer-scroll-'+slot)/'pixels.jsonl'
        path.write_text(''.join(json.dumps(row)+'\n' for row in rows)+'{"ns":')
        return path

    def test_motion_replay_splits_gaps_by_start_and_checks_tails_in_both_blocks(self):
        reverse = self.reverse_block()
        for slot in self.samples:
            self.movement_trace(slot)
        result = self.report(reverse_pattern=reverse, motion=True)
        self.assertTrue(result['complete'], result['problems'])
        for direction, versions in result['medians']['chromium'].items():
            for group in versions.values():
                metrics = group['metrics']
                self.assertEqual(metrics['opening_gaps_over_50ms'], 3)
                self.assertEqual(metrics['later_gaps_over_50ms'], 3)
                self.assertAlmostEqual(metrics['later_changes_per_second'], 5 / 1.4231)
                self.assertEqual(metrics['later_p95_ms'], 1212.1)
                self.assertEqual(metrics['opening_gaps_over_80ms'], 2)
                self.assertEqual(metrics['later_gaps_over_80ms'], 2)
                if direction == 'up':
                    self.assertEqual(metrics['ink_return_ms'], 900)
        self.samples['r-b1']['runs'][0]['tail_ms'] += 1
        self.samples['b2']['runs'][1]['p95_ms'] -= 1
        self.assertTrue(self.report(reverse_pattern=reverse, ink_return=True)['complete'])
        invalid = self.report(reverse_pattern=reverse, motion=True)
        self.assertFalse(invalid['medians'])
        for label, field in [('forward', 'p95_ms'), ('reverse', 'tail_ms')]:
            self.assertEqual([p for row in invalid[label]['samples'] for p in row['problems']],
                             ['pixel trace disagrees with '+field])

    def test_motion_replay_distinguishes_short_input_from_stalled_later_motion(self):
        start = 78_000_000_000
        movements = [start, start + 120_000_000]
        for duration, rate in ((500, None), (600, None), (700, 0)):
            with self.subTest(duration=duration):
                stop = start + duration * 1_000_000
                run = dict(commands_ns=[start], release_ns=stop, settle_end_ns=stop+100,
                           visible_changes=2, first_ms=0, last_active_to_release_ms=duration-120,
                           tail_ms=0, p95_ms=120, longest_ms=120, gaps_over_50ms=1)
                result = REPORT['verify_movement'](run, movements)
                self.assertEqual(result['later_changes_per_second'], rate)
                self.assertIsNone(result['later_p95_ms'])
                self.assertEqual(result['opening_gaps_over_50ms'], 1)
                self.assertEqual(result['later_gaps_over_50ms'], 0)

    def test_motion_replay_rejects_bad_markers_missing_movements_and_stale_final_mask(self):
        files = {slot: self.movement_trace(slot) for slot in self.samples}
        for slot, marker in [('a1', '1'), ('b1', 'false')]:
            path = files[slot]
            path.write_text(path.read_text().replace('"moved": true', '"moved": '+marker))
        self.samples['a2']['final_text_difference'] = .01
        path = files['b2']
        path.write_text(path.read_text().replace('"moved": false', '"moved": true', 1))
        self.assertTrue(self.report(ink_return=True)['complete'])
        result = self.report(motion=True)
        self.assertFalse(result['complete'])
        self.assertTrue(all(s['problems'] for s in result['samples']))
        self.assertFalse(result['summary']['chromium']['down']['pairs'])

    def ink_trace(self, slot, observations):
        report = self.samples[slot]
        report['initial_ink'] = 200
        down, up = report['runs']
        rows = [dict(ns=down['commands_ns'][0]-1, ink=200, difference=0)]
        rows.extend(dict(ns=up['release_ns']+ms*1_000_000, ink=200, difference=diff)
                    for ms, diff in observations)
        path = self.root/('viewer-scroll-'+slot)/'pixels.jsonl'
        path.write_text(''.join(json.dumps(row)+'\n' for row in rows))
        return path

    def test_exact_ink_return_ignores_temporary_matches_and_changes_beyond_settling(self):
        reverse = self.reverse_block()
        for slot, report in self.samples.items():
            delay = 450 if report['bundle']['commit'].startswith('a') else 580
            self.ink_trace(slot, [(-5, 80), (260, 0), (300, 2), (delay, 0), (970, 0), (1001, 30)])
        data = self.report(reverse_pattern=reverse, ink_return=True)
        self.assertTrue(data['complete'])
        self.assertNotIn('ink_return_ms', data['forward']['samples'][0]['down'])
        self.assertEqual(data['forward']['summary']['chromium']['up']['metrics']['ink_return_ms']['delta'], 130)
        for arm, delay in zip('ab', [450, 580]):
            metrics = data['medians']['chromium']['up'][arm]['metrics']
            self.assertEqual(metrics['ink_return_ms'], delay)
            self.assertNotEqual(metrics['tail_ms'], delay)

    def test_residual_difference_excludes_both_sides_without_hiding_movement(self):
        reverse = self.reverse_block()
        for slot in self.samples:
            self.ink_trace(slot, [(-50, 90), (-10, 0), (650, 0)])
        self.ink_trace('b1', [(-50, 90), (200, 0), (650, 4)])
        report = self.report(reverse_pattern=reverse, ink_return=True)
        self.assertTrue(report['complete'])
        metrics = report['forward']['summary']['chromium']['up']['metrics']
        self.assertEqual(metrics['tail_ms']['n'], 2)
        self.assertEqual(metrics['ink_return_ms']['differences'], {'2': 0})
        for arm in 'ab':
            self.assertNotIn('ink_return_ms', report['medians']['chromium']['up'][arm]['metrics'])

    def test_requested_ink_check_rejects_unusable_traces_only_when_enabled(self):
        self.ink_trace('a1', [(10, 80), (10, 0)])
        self.ink_trace('a2', [(-20, 4), (-1, 0)])
        self.ink_trace('b1', [(5, 800), (15, 0)])
        self.assertTrue(self.report()['complete'])
        checked = self.report(ink_return=True)
        self.assertFalse(checked['complete'])
        self.assertTrue(all(row['problems'] for row in checked['samples']))

    def test_reverse_uses_four_bursts_by_payload_and_preserves_local_paired_means(self):
        reverse = self.reverse_block()
        report = self.report(reverse_pattern=reverse, a='aaaa', b='bbbb')
        self.assertTrue(report['complete'])
        self.assertEqual(report['forward']['summary'], self.report()['summary'])
        self.assertEqual(report['reverse']['summary']['chromium']['down']['metrics']['tail_ms']['delta'], 20)
        for direction, tails in [('down', (105, 45)), ('up', (95, 155))]:
            for arm, tail in zip('ab', tails):
                entry = report['medians']['chromium'][direction][arm]
                self.assertEqual(entry['version'], (arm*40, arm*64))
                self.assertEqual(entry['n'], 4)
                self.assertEqual(tuple(entry['metrics']), REPORT['VISIBLE'])
                self.assertEqual(entry['metrics']['tail_ms'], tail)

    def test_no_medians_for_valid_but_incomparable_blocks(self):
        for key in ('same_order', 'payload', 'target', 'profile', 'time'):
            reverse = self.reverse_block()
            for slot in REPORT['ORDER']:
                row = self.samples['r-'+slot]
                if key == 'same_order':
                    row['bundle'] = self.samples[slot]['bundle']
                if key == 'payload':
                    row['bundle']['payload']['sha256'] = 'c'*64
                if key == 'target':
                    row['pixel_target'] = dict(pointer_x11=[10, 20])
                if key == 'profile':
                    row.update(link='rtt80-5mbps', propagation_rtt_ms=80, bits_per_second_each_direction=5_000_000)
                if key == 'time' and slot == 'a1':
                    row['runs'] = self.samples['a2']['runs']
            with self.subTest(key=key):
                report = self.report(reverse_pattern=reverse)
                self.assertTrue(report['forward']['complete'] and report['reverse']['complete'])
                self.assertFalse(report['complete'])
                self.assertFalse(report['medians'])
                self.assertTrue(report['problems'])

    def test_partial_timing_or_a_failed_forward_slot_cannot_be_pooled(self):
        reverse = self.reverse_block()
        run = self.samples['r-b2']['runs'][0]
        for change in (dict(settle_end_ns=run['release_ns']), dict(tail_ms=2000),
                       dict(settle_end_ns=self.samples['r-b2']['runs'][1]['commands_ns'][0])):
            with patch.dict(run, change):
                self.assertFalse(self.report(reverse_pattern=reverse)['medians'])
        with patch.dict(self.samples['a2'], passed=False):
            report = self.report(reverse_pattern=reverse)
            self.assertFalse(report['complete'])
            self.assertFalse(report['medians'])
            self.assertTrue(report['reverse']['complete'])
        del run['settle_end_ns']
        self.assertFalse(self.report(reverse_pattern=reverse)['medians'])

    def test_no_medians_for_duplicate_or_incomplete_reverse_results(self):
        reverse = self.reverse_block()
        log = self.root/'r-a1-chromium.log'
        log.write_text((self.root/'b1-chromium.log').read_text())
        report = self.report(reverse_pattern=reverse)
        self.assertIn('duplicate result across blocks', report['problems'])
        self.assertFalse(report['medians'])
        log.unlink()
        for pattern in (reverse, 'missing-{slot}-{browser}.log'):
            report = self.report(reverse_pattern=pattern)
            self.assertFalse(report['complete'])
            self.assertTrue(report['forward']['complete'])
            self.assertFalse(report['reverse']['complete'])
            self.assertFalse(report['medians'])

    def test_sequential_browsers_may_have_distinct_regions_but_not_overlap_during_settling(self):
        reverse = self.reverse_block()
        for shift in (10, 9):
            for slot, data in self.samples.items():
                run = self.root/('viewer-scroll-ff-'+slot)
                run.mkdir(exist_ok=True)
                (self.root/(slot+'-firefox.log')).write_text(str(run)+'\n')
                start = data['runs'][0]['commands_ns'][0] + shift*1_000_000_000
                other = sample('a', start, 7)
                other.update(browser='firefox', browser_version='157', pixel_region=[15, 15, 200, 100],
                             bundle=data['bundle'])
                (run/'result.json').write_text(json.dumps(other))
            report = self.report(browsers=REPORT['BROWSERS'], reverse_pattern=reverse)
            if shift == 10:
                self.assertEqual(report['medians']['firefox']['down']['a']['metrics']['tail_ms'], 7)
                self.assertEqual(report['medians']['chromium']['down']['a']['metrics']['tail_ms'], 105)
            else:
                self.assertIn('overlapping browser measurements', report['problems'])
                self.assertFalse(report['medians'])

    def test_release_inference_needs_complete_seat_counts(self):
        window = dict(commands_ns=[1_000_000], release_ns=4_000_000)
        rows = [(1200, 1300, 1), (1400, 1600, 1), (2000, 3000, 2)]
        release = REPORT['split_releases']
        self.assertEqual(release(window, (rows, [1500]), 2),
                         dict(inferred_releases=1, release_p95_ms=.2, release_io_overlap=1))
        self.assertIsNone(release(window, (rows[:-1], [1500]), 2)['release_io_overlap'])


if __name__ == '__main__':
    unittest.main()
