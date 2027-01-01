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
from harness.report import page_travel, publish, scroll_rows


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

    def test_grid_fixture_is_scoped_and_changes_comparison_identity(self):
        self.assertIn('--fixture-grid', cli.probe_command('grid'))
        self.assertNotIn('--fixture-grid', cli.probe_command('recovery'))
        icons = self.root/'ui/icons'
        icons.mkdir(parents=True)
        with patch.object(cli, 'ROOT', self.root):
            grid, recovery = (cli.inputs(name)['fixtures_sha256'] for name in ('grid', 'recovery'))
            (icons/'sample.png').write_bytes(b'icon')
            self.assertNotEqual(grid, cli.inputs('grid')['fixtures_sha256'])
            self.assertEqual(recovery, cli.inputs('recovery')['fixtures_sha256'])

    def read(self, data, code=None):
        self.path.write_text(json.dumps(data))
        return evaluate(self.path, code)

    def fixed_pair(self):
        data = pair_result()
        for name, row in data.items():
            row.update(wheel_delta=3, disable_smooth_scrolling=True, scroll_events=8,
                       wheel_segments=[2400, -2400] * 3, page_wheel=dict(count=7, total=0, distance=14400))
            positions = [16000, 16000, 18400, 16000, 18400, 16000, 18400, 16000]
            if name == 'luma':
                positions[-2] -= 120
            samples = [[max(0, n-1)*10, y] for n, y in enumerate(positions)]
            wheel = [[0, 0, 0]] + [[10*i, 0, delta] for i, delta in enumerate(row['wheel_segments'], 1)]
            row['excursions'] = [dict(delta=delta, events=1, min_px=y-16000, max_px=y-16000)
                                 for delta, y in zip(row['wheel_segments'], positions[2:])]
            (self.root / f'{name}-wheel.json').write_text(json.dumps(wheel))
            (self.root / f'{name}-positions.json').write_text(json.dumps(samples))
        return self.read(data, 0)

    def test_compare_observed_positions_and_dom_without_changing_verdict(self):
        report = self.fixed_pair()
        original = json.loads(json.dumps(report))
        cli.record_travel(report)
        traces = report.pop('page_travel')
        self.assertEqual(report, original)
        self.assertEqual(traces['Luma']['positions'], [2400, -2400, 2400, -2400, 2280, -2280])
        self.assertEqual(traces['Luma']['wheel'], [2400, -2400] * 3)
        self.assertEqual(traces['TigerVNC']['positions'], traces['TigerVNC']['wheel'])
        self.assertNotEqual(traces['Luma']['sha256'], traces['TigerVNC']['sha256'])
        with patch.object(cli, 'ROOT', self.root), redirect_stdout(io.StringIO()) as messages:
            self.assertEqual(cli.main(['report', str(self.path)]), 2)
        self.assertIn('wheel 14400 CSS px, positions 14160 CSS px', messages.getvalue())
        output, = self.root.glob('.local/harness/*/report.json')
        self.assertEqual(json.loads(output.read_text())['reports'][0]['page_travel'], traces)
        html = output.with_name('index.html').read_text()
        self.assertIn('14,160', html)
        self.assertIn('14,400', html)
        self.assertIn('分段不同', html)

    def test_setup_paints_are_diagnostic_only_and_follow_the_recorded_endpoint(self):
        before = self.fixed_pair()
        data = json.loads(self.path.read_text())
        valid = dict(initial_changes=1, changes=2, extra_ms=310.5)
        data['tiger']['pane_stability'] = valid
        for bad in (None, 'invalid', {}, dict(valid, extra_ms=-1), dict(valid, extra_ms=750),
                    dict(valid, changes=True), dict(valid, initial_changes=3), dict(valid, extra_ms=float('inf'))):
            with self.subTest(setup=bad):
                data['luma']['pane_stability'] = bad
                report = self.read(data, 0)
                cli.record_travel(report)
                self.assertEqual(report['metrics'], before['metrics'])
                self.assertEqual(report['issues'], before['issues'])
                self.assertNotIn('pane_stability', report['page_travel']['Luma'])
                self.assertEqual(report['page_travel']['TigerVNC']['pane_stability'], valid)
                html = ''.join(page_travel([report]))
                self.assertIn('输入前画面稳定检查 · 1 个端点记录，1 个检测到变化', html)
                self.assertIn('首次观察变化帧数', html)
                self.assertIn('310.5', html)

    def test_position_archive_must_match_the_measured_run(self):
        report = self.fixed_pair()
        trace = self.root / 'tiger-positions.json'
        valid = json.loads(trace.read_bytes())
        for samples in (None, 'not samples', valid[:-1], valid[::-1], valid[:-1] + [[4, 16001]],
                        [[0, False]] + valid[1:], valid[:3] + [[1, float('nan')]] + valid[4:],
                        valid[:3] + [[1, 20000]] + valid[4:]):
            with self.subTest(samples=samples):
                if samples is None:
                    trace.unlink()
                else:
                    trace.write_text(json.dumps(samples))
                inspected = dict(report)
                cli.record_travel(inspected)
                self.assertIsNone(inspected['page_travel']['TigerVNC']['positions'])
                self.assertIsNotNone(inspected['page_travel']['Luma']['positions'])
        self.path.write_text('{}')
        cli.record_travel(report)
        self.assertNotIn('page_travel', report)

    def test_other_trial_with_equal_sample_count_span_and_offset_is_unavailable(self):
        report = self.fixed_pair()
        trace = self.root / 'tiger-positions.json'
        valid = json.loads(trace.read_bytes())
        for samples in (json.loads((self.root / 'luma-positions.json').read_bytes()),
                        [[t + 1000, y] for t, y in valid]):
            trace.write_text(json.dumps(samples))
            cli.record_travel(report)
            self.assertIsNone(report['page_travel']['TigerVNC']['positions'])
        trace.write_text(json.dumps(valid))
        (self.root / 'tiger-wheel.json').unlink()
        cli.record_travel(report)
        self.assertIsNone(report['page_travel']['TigerVNC']['positions'])

    def test_native_smooth_scroll_has_no_fixed_position_target(self):
        report = self.fixed_pair()
        report['fixed_travel'] = False
        cli.record_travel(report)
        self.assertNotIn('page_travel', report)

    def test_position_and_wheel_files_from_another_trial_are_rejected_together(self):
        self.fixed_pair()
        data = json.loads(self.path.read_bytes())
        data['luma'].update(onset=dict(epoch_ms=5), idle=[dict(epoch_ms=70)])
        report = self.read(data, 0)
        wheel = self.root / 'luma-wheel.json'
        events = json.loads(wheel.read_bytes())
        events[0][0] = 6
        wheel.write_text(json.dumps(events))
        cli.record_travel(report)
        self.assertIsNotNone(report['page_travel']['Luma']['positions'])
        for path in [wheel, self.root / 'luma-positions.json']:
            rows = json.loads(path.read_bytes())
            for row in rows:
                row[0] += 1000
            path.write_text(json.dumps(rows))
        cli.record_travel(report)
        self.assertIsNone(report['page_travel']['Luma']['positions'])

    def test_equal_absolute_travel_does_not_hide_different_turns(self):
        self.fixed_pair()
        offsets = [16000, 16000, 17200, 16000, 17200, 16000, 18400, 16000, 18400, 16000]
        data = json.loads(self.path.read_bytes())
        data['luma']['scroll_events'] = len(offsets)
        data['luma']['excursions'][0].update(min_px=0, max_px=1200)
        data['luma']['excursions'][-2].update(min_px=2400, max_px=2400)
        report = self.read(data, 0)
        times = [0, 0, 10, 11, 12, 20, 30, 40, 50, 60]
        (self.root / 'luma-positions.json').write_text(json.dumps(list(zip(times, offsets))))
        cli.record_travel(report)
        trace = report['page_travel']['Luma']
        self.assertEqual(sum(map(abs, trace['wheel'])), sum(map(abs, trace['positions'])))
        self.assertIn('分段不同', ''.join(page_travel([report])))

    def test_paced_pair_requires_six_complete_signed_legs_on_both_sides(self):
        data = pair_result()
        for row in data.values():
            row.update(wheel_delta=3, wheel_segments=[2400, -2400]*3, page_wheel=dict(total=0, distance=14400),
                       disable_smooth_scrolling=True, scroll_clock='paced', motion_detection='thumbnail-rows',
                       scroll_pane=[848, 436, 833, 436, 101000], network=dict(rtt_ms=90, mbps=4), bytes=1024,
                       scroll_start=dict(first_change_ms=180), changes=92,
                       wheel_timing=dict(target_ms=40, intervals=119, min_ms=40, p95_ms=40, max_ms=40,
                                         active_ms=4760, sample_after_release_ms=640, reversals=5, reversal_min_ms=40,
                                         early_inputs=0, lateness_p95_ms=0, lateness_max_ms=0,
                                         dispatch_ms=[i*40 for i in range(120)]),
                       while_scrolling=dict(active_gaps_ms=[50]*91, active_ms=4760,
                                            release_clock=dict(input_tick_ms=4760, visible_tick_ms=4730,
                                                               last_dispatch_ms=4760, last_visible_ms=4730, tail_ms=30)))
        self.assertEqual(status(self.read(data, 0)), 0)
        for side in ('luma', 'tiger'):
            original = data[side]
            for segments in ([2400, -2400, 2280, -2280, 2400, -2400], [2280, -2280, 2520, -2520, 2400, -2400]):
                data[side] = dict(original, wheel_segments=segments, page_wheel=dict(total=0, distance=sum(map(abs, segments))))
                report = self.read(data, 0)
                self.assertEqual(status(report), 2)
                self.assertIn('unmatched wheel travel', report['missing'][0])
            data[side] = dict(original, scroll_clock='raf')
            self.assertEqual(status(self.read(data, 0)), 2)
            data[side] = dict(original, inputs=119)
            self.assertEqual(status(self.read(data, 0)), 2)
            data[side] = original

    def test_pair_final_input_checks_actual_timestamps_and_ignores_late_refinement(self):
        data = pair_result()
        for row in data.values():
            row.update(scroll_pane=[848, 436, 833, 436, 101000], network=dict(rtt_ms=90, mbps=4),
                       bytes=1000, scroll_start=dict(first_change_ms=180),
                       while_scrolling=dict(active_gaps_ms=[50] * 12, active_ms=930,
                                            release_clock=dict(input_tick_ms=940, visible_tick_ms=790,
                                                               last_dispatch_ms=941, last_visible_ms=791, tail_ms=150)))
        self.assertEqual(status(self.read(data, 0)), 0)
        for name in ('tiger', 'luma'):
            data[name]['while_scrolling']['release_clock'].update(last_dispatch_ms=942, tail_ms=151)
            current = self.read(data, 0)
            self.assertEqual(status(current), 1 if name == 'luma' else 0)
        self.assertIn('151 ms before release', current['issues'][0])
        self.assertEqual(list(scroll_rows(current))[0][2:4], [50, 50])
        data['luma']['while_scrolling']['release_clock']['tail_ms'] = 50
        self.assertEqual(status(self.read(data, 0)), 2)
        del data['luma']['while_scrolling']['release_clock']
        self.assertEqual(status(self.read(data, 0)), 2)

    def test_one_off_pair_uses_unrounded_intervals_for_its_stall_budget(self):
        data = pair_result()
        for name, gap in [('luma', 150.4), ('tiger', 201)]:
            data[name].update(while_scrolling=dict(active_gaps_ms=[50, gap], active_ms=900),
                              scroll_start=dict(first_change_ms=data[name]['first_ms']), bytes=1024,
                              motion_p95_ms=round(gap), longest_during_scroll_ms=round(gap))
        self.assertEqual(status(self.read(data, 0)), 1)
        data['luma']['while_scrolling']['active_gaps_ms'][-1] = 150
        self.assertEqual(status(self.read(data, 0)), 0)

    def test_motion_median_excludes_first_response(self):
        data = pair_result()
        data['luma'].update(changes=7, gaps=[183, 10, 12, 20, 40, 84, 127],
                            motion_p95_ms=127)
        result = self.read(data, 0)
        self.assertEqual(result['samples'][0][4:], [30, 7])
        self.assertEqual(result['samples'][1][4:], [None, 40])
        data['luma']['changes'] = 8
        self.assertEqual(status(self.read(data, 0)), 2)

    def test_pair_median_uses_only_active_changes_and_keeps_dispatch_clock(self):
        data = pair_result()
        for row in data.values():
            row.update(changes=7, gaps=[row['first_ms'], 50, 50, 80, 110, 150, 180],
                       motion_p95_ms=50, longest_during_scroll_ms=50,
                       while_scrolling=dict(active_gaps_ms=[50.25, 50.25], active_ms=900, changes=3),
                       scroll_start=dict(first_change_ms=row['first_ms'] - 2), bytes=1024)
        report = self.read(data, 0)
        self.assertEqual(status(report), 0)
        self.assertEqual(report['samples'][0], ['Luma', 181, 50, 50, 50.25, 3])
        self.assertEqual(list(scroll_rows(report))[0], ['Luma', 181, 50.25, 50.25, 50.25, 3])
        for invalid in (dict(active_gaps_ms=[], changes=0), dict(active_gaps_ms=[], changes=1),
                        dict(active_gaps_ms=[50.25], changes=3),
                        dict(active_gaps_ms=[50.25] * 7, changes=8)):
            with self.subTest(invalid=invalid):
                data['luma']['while_scrolling'] = dict(invalid, active_ms=900)
                self.assertEqual(status(self.read(data, 0)), 2)

    def test_render_scroll_uses_scored_intervals_and_marks_incomplete_runs(self):
        data = pair_result()
        for row in data.values():
            row.update(while_scrolling=dict(active_gaps_ms=[80, 40, 50, 55], active_ms=500),
                       scroll_start=dict(first_change_ms=150), bytes=1024)
        report = self.read(data, 0)
        rows = list(scroll_rows(report))
        self.assertEqual(rows, [[side, 150, 80, 80, 52.5, 5] for side in ('Luma', 'TigerVNC')])
        legacy = self.read(pair_result(), 0)
        self.assertEqual(list(scroll_rows(legacy)), legacy['samples'])
        publish(self.root, '2026', [self.read(data, 1)], planned=2)
        html = (self.root / 'index.html').read_text()
        self.assertIn('采集尚未完成', html)
        self.assertIn('探针发现问题 1 次', html)

    def test_score_requires_equal_card_viewports_and_a_real_response(self):
        data = pair_result()
        for row in data.values():
            row.update(scroll_pane=[848, 436, 833, 436, 101000], network=dict(rtt_ms=90, mbps=4),
                       scroll_start=dict(first_change_ms=row['first_ms'] - 2))
        self.assertEqual(self.read(data, 0)['samples'][0][1], 181)
        for change in (dict(scroll_pane=[848, 436, 848, 436, 101000]), dict(scroll_pane=[1]),
                       dict(scroll_start=dict(first_change_ms=53)), dict(peer_desktop='Xfce'),
                       dict(guest_background='disabled'),
                       dict(idle=[dict(first_ms=88)]), dict(web_input=[dict(ms=65)])):
            with self.subTest(change):
                trial = dict(data, tiger=dict(data['tiger'], **change))
                self.assertEqual(status(self.read(trial, 0)), 2)

    def test_first_response_checks_share_the_dispatch_clock(self):
        data = pair_result()
        data['luma']['scroll_start'] = dict(first_change_ms=181)
        self.assertEqual(status(self.read(data, 0)), 2)
        data['tiger'].update(first_ms=185, scroll_start=dict(first_change_ms=177))
        self.assertIn('first_ms exceeds TigerVNC by 4 ms', self.read(data, 0)['issues'])
        data['luma']['scroll_start']['first_change_ms'] = 173
        self.assertEqual(status(self.read(data, 0)), 0)

    def test_sway_requires_recorded_calibration_and_matching_real_scroll_distances(self):
        data = pair_result()
        data['wayvnc'] = data.pop('tiger')
        for row in data.values():
            row.update(wheel_unit='pixel', wheel_delta=50, peer_desktop='Sway',
                       wheel_segments=[2400, -2400] * 3, sway_scroll_factor='2/3')
        data['wayvnc']['sway_windows'] = [dict(width=1048, height=578)]
        self.assertEqual(status(self.read(data, 0)), 0)
        for change in (dict(wheel_segments=[3600, -3600] * 3), dict(sway_windows=[]),
                       dict(sway_scroll_factor='native'), dict(peer_desktop='Xfce')):
            changed = dict(data, wayvnc=dict(data['wayvnc'], **change))
            self.assertEqual(status(self.read(changed, 0)), 2)

    def test_native_idle_requires_both_guests_and_each_service(self):
        data = pair_result()
        data['wayvnc'] = data.pop('tiger')
        for order, (name, row) in enumerate(data.items(), 1):
            roles = ('session', 'guest') if name == 'luma' else ('dbus-daemon', 'sway', 'wayvnc', 'websockify', 'guest')
            parts = {role: dict(cpu_percent_of_one_core=1, pss_final_kib=1024) for role in roles}
            idle = dict(seconds=15, guest_age_s=80 + order, sent_down=480, components=parts,
                        desktop_totals=dict(cpu_percent_of_one_core=len(parts), pss_final_kib=len(parts) * 1024))
            row.update(inputs=480, scroll_cycles=4, wheel_unit='pixel', wheel_delta=50, order=order,
                       peer_desktop='Sway', wheel_segments=[2400, -2400] * 12, sway_scroll_factor='2/3',
                       guest_background='disabled', disable_smooth_scrolling=True, idle_resources=idle)
        data['wayvnc'].update(sway_windows=[dict(width=1048, height=598)], novnc_quality=6)
        trial = self.read(data, 0)
        self.assertEqual(status(trial), 0)
        self.assertTrue(trial['peer_resources'])
        self.assertEqual(trial['guest_age_s'], {'Luma': 81, 'WayVNC': 82})
        for name, row in data.items():
            idle = row['idle_resources']
            for role in idle['components']:
                components = {k: v for k, v in idle['components'].items() if k != role}
                n = len(components)
                replacement = dict(idle, components=components, desktop_totals=dict(
                    cpu_percent_of_one_core=n, pss_final_kib=n * 1024))
                broken = dict(data, **{name: dict(row, idle_resources=replacement)})
                self.assertEqual(status(self.read(broken, 0)), 2)
            for change in (dict(order=3 - row['order']), dict(guest_background='default'),
                           dict(disable_smooth_scrolling=False),
                           dict(idle_resources=dict(idle, guest_age_s=0)),
                           dict(idle_resources={k: v for k, v in idle.items() if k != 'guest_age_s'})):
                self.assertEqual(status(self.read(dict(data, **{name: dict(row, **change)}), 0)), 2)
            missing = {k: v for k, v in row.items() if k != 'idle_resources'}
            self.assertEqual(status(self.read(dict(data, **{name: missing}), 0)), 2)

    def test_long_sway_trial_requires_all_four_continuous_paths_on_both_ends(self):
        data = pair_result()
        data['wayvnc'] = data.pop('tiger')
        for row in data.values():
            row.update(inputs=480, scroll_cycles=4, wheel_unit='pixel', wheel_delta=50,
                       peer_desktop='Sway', wheel_segments=[2400, -2400] * 12, sway_scroll_factor='2/3')
        data['wayvnc'].update(sway_windows=[dict(width=1048, height=598)], novnc_quality=6)
        trial = self.read(data, 0)
        self.assertEqual(status(trial), 0)
        self.assertEqual(trial['scroll_cycles'], 4)
        for key in data:
            for change in (dict(scroll_cycles=1), dict(scroll_cycles=4.0), dict(inputs=120),
                           dict(changes=5), dict(wheel_segments=[2400, -2400] * 11)):
                with self.subTest(key=key, change=change):
                    broken = dict(data)
                    broken[key] = dict(data[key], **change)
                    self.assertEqual(status(self.read(broken, 0)), 2)
        for row in data.values():
            row.update(scroll_pane=[848, 436, 833, 436, 102680], network=dict(rtt_ms=90),
                       scroll_start=dict(first_change_ms=row['first_ms']))
        data['wayvnc']['wheel_segments'][19:21] = [-2280, 2280]
        rejected = self.read(data, 1)
        self.assertEqual(status(rejected), 1)
        self.assertEqual(rejected['metrics'], [])
        self.assertEqual(rejected['scroll_pane'], data['luma']['scroll_pane'])
        self.assertEqual(rejected['missing'], [
            'unmatched wheel travel for WayVNC (segment 20 got -2280, expected -2400, '
            'segment 21 got 2280, expected 2400)'])
        self.assertEqual(status(self.read(data, 0)), 2)
        data['wayvnc']['wheel_segments'] = data['luma']['wheel_segments']
        data['tiger'] = data.pop('wayvnc')
        self.assertEqual(status(self.read(data, 0)), 2)

    def test_sway_timer_requires_matched_clocks_and_full_cadence(self):
        data = pair_result()
        data['wayvnc'] = data.pop('tiger')
        timing = dict(target_ms=40, intervals=479, min_ms=40, p95_ms=41, max_ms=59,
                      active_ms=19495, sample_after_release_ms=651)
        for row in data.values():
            row.update(inputs=480, scroll_cycles=4, wheel_unit='pixel', wheel_delta=50,
                       peer_desktop='Sway', wheel_segments=[2400, -2400] * 12, sway_scroll_factor='2/3',
                       disable_smooth_scrolling=True, scroll_clock='timer', wheel_timing=timing)
        data['wayvnc'].update(sway_windows=[dict(width=1048, height=598)], novnc_quality=6)
        trial = self.read(data, 0)
        self.assertEqual(status(trial), 0, trial)
        self.assertEqual(trial['wheel_timing'], {'Luma': timing, 'WayVNC': timing})
        for key in data:
            for change in (dict(scroll_clock='raf'), dict(wheel_timing=None), dict(wheel_timing=[]),
                           *(dict(wheel_timing=dict(timing, **bad)) for bad in (
                               dict(min_ms=39), dict(active_ms=20119), dict(intervals=478),
                               dict(p95_ms=61), dict(sample_after_release_ms=639)))):
                with self.subTest(key=key, change=change):
                    broken = dict(data)
                    broken[key] = dict(data[key], **change)
                    self.assertEqual(status(self.read(broken, 0)), 2)

    def test_paced_wayvnc_requires_a_common_time_grid_and_all_reversals(self):
        data = pair_result()
        data['wayvnc'] = data.pop('tiger')
        timing = dict(target_ms=40, intervals=479, min_ms=32, p95_ms=48, max_ms=60,
                      active_ms=19165, sample_after_release_ms=641, reversals=23, reversal_min_ms=40,
                      early_inputs=0, lateness_p95_ms=11, lateness_max_ms=20)
        for row in data.values():
            row.update(inputs=480, scroll_cycles=4, wheel_unit='pixel', wheel_delta=50,
                       peer_desktop='Sway', wheel_segments=[2400, -2400] * 12, sway_scroll_factor='2/3',
                       disable_smooth_scrolling=True, scroll_clock='paced', wheel_timing=timing)
        data['wayvnc'].update(sway_windows=[dict(width=1048, height=598)], novnc_quality=6)
        self.assertEqual(status(self.read(data, 0)), 0)
        for bad in (dict(reversals=22), dict(min_ms=31.9), dict(early_inputs=1), dict(reversal_min_ms=39.9),
                    dict(lateness_p95_ms=41, lateness_max_ms=42), dict(lateness_max_ms=19),
                    dict(lateness_max_ms=151), dict(active_ms=19159), dict(active_ms=19181)):
            with self.subTest(bad=bad):
                peer = dict(data['wayvnc'], wheel_timing=dict(timing, **bad))
                self.assertEqual(status(self.read(dict(data, wayvnc=peer), 0)), 2)

    def test_cold_delivery_and_delayed_pixels_are_independent(self):
        data = pair_result()
        data['kasm'] = data.pop('tiger')
        for row in data.values():
            row.update(wheel_unit='pixel', wheel_delta=50, motion_detection='thumbnail-rows',
                       while_scrolling=dict(active_gaps_ms=[50, 55], active_ms=500),
                       scroll_start=dict(first_change_ms=150), first_wheel_delivered=True,
                       bytes_at_deadline=1024, bytes=3072, drain_ms=400,
                       exact=True, after_drain=dict(rgbDiff=0))
        data['kasm'].update(first_wheel_delivered=False, exact=False)
        result = self.read(data, 0)
        self.assertEqual(status(result), 0)
        metrics = {m['key']: m for m in result['metrics'] if m['scope'] == 'KasmVNC · KasmVNC'}
        self.assertEqual(metrics['cold_wheel']['count'], 0)
        self.assertEqual(metrics['exact']['count'], 0)
        self.assertEqual(metrics['settled_exact']['count'], 1)
        self.assertEqual(metrics['traffic']['values'], [3])
        self.assertEqual(metrics['tail_traffic']['values'], [2])
        for change in (dict(first_wheel_delivered=False), dict(after_drain=dict(rgbDiff=1))):
            self.assertEqual(status(self.read(dict(data, luma=dict(data['luma'], **change)), 0)), 1)
        for change in (dict(first_wheel_delivered=1), dict(bytes=512),
                       dict(wheel_delta=60), dict(motion_detection='hash')):
            self.assertEqual(status(self.read(dict(data, kasm=dict(data['kasm'], **change)), 0)), 2)

    def test_guest_events_have_an_equal_schedule_and_no_gaps(self):
        data = pair_result()
        for row in data.values():
            row.update(while_scrolling=dict(active_gaps_ms=[50, 55], active_ms=500),
                       scroll_start=dict(first_change_ms=150), bytes=1024,
                       web_input=[dict(sequence=i+1, kind='pointer' if i % 2 else 'key', ms=110,
                                       dispatch_delay_ms=(i // 2 * 7) % 17) for i in range(48)])
        result = self.read(data, 0)
        self.assertEqual(status(result), 0)
        self.assertEqual([len(m['values']) for m in result['metrics'] if m['key'].startswith('web_')], [24] * 4)
        for change in (dict(sequence=1), dict(kind='key'), dict(dispatch_delay_ms=99)):
            with self.subTest(change):
                events = data['luma']['web_input']
                old = events[1]
                events[1] = dict(old, **change)
                self.assertEqual(status(self.read(data, 0)), 2)
                events[1] = old

    def test_slow_observer_is_reported_without_excusing_a_stall(self):
        data = grid_result()
        sample = data['hd_grid'][1]['animation']
        sample['longest_gap'] = dict(start_ms=1340, callback_pause_ms=255, input_pause_ms=211)
        result = self.read(data, 0)
        self.assertEqual(status(result), 1)
        self.assertIn('canvas gap 278 ms > 150 ms at +1340 ms', result['issues'][0])
        self.assertIn('callback pause 255 ms, input pause 211 ms', result['issues'][0])
        sample['longest_gap']['input_pause_ms'] = 279
        self.assertEqual(status(self.read(data, 0)), 2)

    def test_independent_grid_median_when_available(self):
        data = grid_result()
        data['hd_grid'][0]['animation']['median_ms'] = 42.5
        samples = self.read(data)['samples']
        self.assertEqual(samples[0][4:], [42.5, 97])
        self.assertEqual(samples[1][4:], [None, 91])

    def test_settled_grid_uses_independent_frames_and_checks_the_link(self):
        data = grid_result()
        data.update(settle_grid=True, rtt_ms=90)
        for row in data['hd_grid']:
            row.update(initial_queue_bytes=0)
            row['animation']['first_ms'] = 113
        self.assertEqual(self.read(data)['samples'][0][1], 113)
        first = data['hd_grid'][0]
        first['initial_queue_bytes'] = 1
        self.assertEqual(status(self.read(data)), 2)
        first['initial_queue_bytes'] = 0
        first['animation']['first_ms'] = 26
        self.assertEqual(status(self.read(data)), 2)

    def test_post_release_repaint_is_not_an_active_grid_stall(self):
        data = grid_result()
        # First response at 120, last active change at 3960. The next
        # visible change is at 4130, after the last input at 4100.
        row = data['hd_grid'][1]
        row['animation'].update(changes=98, active_ms=4100, active_gaps_ms=[40] * 96,
                                median_ms=40, p95_ms=40, max_gap_ms=170)
        row['rgb']['first_ms'] = 120
        report = self.read(data)
        self.assertEqual(status(report), 0)
        self.assertEqual(list(scroll_rows(report))[1][3], 40)
        row['animation'].update(changes=97, active_ms=4120)
        row['animation']['active_gaps_ms'][-1] = 170
        self.assertEqual(status(self.read(data)), 1)

    def test_grid_cannot_stop_updating_before_release(self):
        data = grid_result()
        data.update(settle_grid=True, rtt_ms=90)
        for row in data['hd_grid']:
            row.update(initial_queue_bytes=0)
            row['animation'].update(changes=97, first_ms=120, active_ms=4110, active_gaps_ms=[40] * 96,
                                    median_ms=40, p95_ms=40, max_gap_ms=40)
        self.assertEqual(status(self.read(data)), 0)
        row['animation']['active_ms'] += 1
        self.assertEqual(status(self.read(data)), 1)
        row['animation']['active_ms'] = 3900
        self.assertEqual(status(self.read(data)), 2)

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
        self.fixed_pair()
        for path in self.root.glob('*.json'):
            path.rename(own / path.name)
        (runs / 'scroll-pair-another').mkdir()
        (scripts / 'measure-preview-scroll.py').write_text(f'print({str(own)!r})\nraise SystemExit(7)\n')
        with patch.object(cli, 'ROOT', self.root), patch.object(cli, 'RUNS', runs), \
             patch.object(cli, 'checkout', return_value=dict(head='abc', dirty=False)):
            output = self.root / 'out'
            output.mkdir()
            result = cli.launch('pair', output)
        self.assertEqual(result['exit_code'], 7)
        self.assertEqual(result['execution'], 'failed')
        self.assertEqual(Path(result['probe_log']), output / 'probe.log')
        self.assertEqual(len(result['samples']), 2)
        self.assertEqual(result['page_travel']['Luma']['positions'][-1], -2280)

    def test_failed_assertion_keeps_metrics_and_only_publishes_its_location(self):
        scripts = self.root / 'scripts'
        scripts.mkdir()
        (scripts / 'python').symlink_to(sys.executable)
        (scripts / 'env.sh').write_text('export PATH="$PWD/scripts:$PATH"\n')
        runs = self.root / '.local/verification'
        own = runs / 'scroll-pair-own'
        own.mkdir(parents=True)
        (own / 'result.json').write_text(json.dumps(pair_result()))
        verifier = scripts / 'measure-preview-scroll.py'
        verifier.write_text(f'print({str(own)!r}, flush=True)\nraise AssertionError("private details")\n')
        output = self.root / 'out'
        output.mkdir()
        with patch.object(cli, 'ROOT', self.root), patch.object(cli, 'RUNS', runs), \
             patch.object(cli, 'checkout', return_value=dict(head='abc', dirty=False)):
            for recovered in (False, True):
                result = cli.launch('pair', output)
                self.assertEqual(bool(result.get('recovered_exit')), recovered)
                self.assertEqual((result['exit_code'], result['execution'], status(result)), (1, 'failed', 1))
                self.assertEqual(len(result['samples']), 2)
                self.assertIn('probe assertion failed at measure-preview-scroll.py:2', result['issues'])
                self.assertNotIn('private details', json.dumps(result))
        log = Path(result['probe_log'])
        self.assertIn('private details', log.read_text())
        self.assertIsNone(cli.probe_assertion(log, scripts / 'other.py'))
        log.write_text(log.read_text() + 'unrelated failure\n')
        self.assertIsNone(cli.probe_assertion(log, verifier))

    def test_failed_probe_before_result_points_to_private_log(self):
        scripts = self.root / 'scripts'
        scripts.mkdir()
        (scripts / 'verify-preview-motion.py').touch()
        output = self.root / 'result & logs'
        output.mkdir()
        with patch.object(cli, 'ROOT', self.root), patch.object(cli, 'RUNS', self.root / 'runs'), \
             patch.object(cli, 'checkout', return_value=dict(head='abc', dirty=False)), \
             patch.object(cli.subprocess, 'run') as run:
            run.return_value.returncode = 1
            result = cli.launch('sharpness', output)
        self.assertEqual(status(result), 1)
        self.assertEqual(result['metrics'], [])
        Path(result['probe_log']).write_text('private diagnostic text')
        cli.publish(output, 'test', [result])
        html = (output / 'index.html').read_text()
        self.assertIn('result &amp; logs/probe.log', html)
        self.assertNotIn('private diagnostic text', html)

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
