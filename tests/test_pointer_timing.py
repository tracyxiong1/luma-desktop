from pathlib import Path
import random
import runpy
import sys
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    RELEASE = runpy.run_path(str(SCRIPTS / 'report-pointer-release.py'))
M4 = RELEASE['M4']
check_timing = M4['check_pointer_timing']


def measurement(hold=None):
    rng = random.Random(20261106)
    result = dict(input_kind='pointer', spacing_seed=20261106, spacing_range_ms=[350, 650],
                  clock_guard_ns=1_000_000, clock_max_width_ns=6_000_000, cases=[], warmup_count=10)
    if hold is not None:
        result.update(input_kind='pointer-release', requested_hold_ms=hold)
    ms = 1_000_000
    offset = 50_000 * ms
    for link in range(2):
        base = 140_000 * link
        anchors = [dict(browser_ns=t, before_ns=t+offset-ms, after_ns=t+offset+ms)
                   for batch in (base, base+120_000) for t in (ms*(batch+3*i) for i in range(12))]
        samples = []
        for i in range(110):
            start = base + 1000 * (i+1)
            pointer = start*ms + offset + 15*ms
            marks = dict(pointer_ns=pointer, frame_swapped_ns=pointer+2*ms)
            sample = dict(sequence=110*link+i+1, start_ms=start, trusted=True, qt_marks=marks,
                          dom_to_qt_pointer_ms=[13, 17], qt_pointer_to_swap_ms=2,
                          dom_to_browser_window_ms=[53, 57], browser_window_observed_ns=pointer+40*ms,
                          requested_idle_before_pointer_ms=rng.uniform(350, 650))
            if hold is not None:
                marks.update(pressed_ns=pointer-(hold+1)*ms)
                sample.update(qt_hold_ms=hold+1, browser_hold_ms=hold+2)
            samples.append(sample)
        result['cases'].append(dict(clock_anchors_before=12, clock_anchors_after=12, clock_anchors=anchors,
                                    clock_offset_bounds_ns=[offset-2*ms, offset+2*ms],
                                    warmup=samples[:10], samples=samples[10:]))
    return result


class PointerTiming(unittest.TestCase):
    def test_distinct_workload_windows_and_animated_background(self):
        windows = {name: [i, 22, str(i), 'x11' if name == 'Luma X11 Probe' else 'wayland']
                   for i, name in enumerate(M4['LOAD_TITLES'], 1)}
        colors = ['206,34,34', '31,158,65', '40,65,198']
        frame = dict(points=[[100, 200], [100, 300]], colors=[colors, colors])
        animation = dict(before=frame, after=frame)
        case = dict(workload_animation=animation)
        run = dict(workload_windows=windows, cases=[case])
        check = M4['check_pointer_workload']
        check(run)
        for invalid in ({}, {**windows, 'Luma Notes': windows['Luma GTK Probe']}):
            with self.assertRaises(ValueError):
                check(dict(run, workload_windows=invalid))
        for evidence in (dict(frame, points=[[1, 1]]*2), dict(frame, colors=[colors, ['206,34,34']*3]),
                         dict(frame, colors=[colors, ['0,0,0', '0,0,1', '0,0,2']])):
            animation['after'] = evidence
            with self.assertRaises(ValueError):
                check(run)

    def test_release_tail_is_reported_without_imposing_the_press_budget(self):
        case = measurement(0)['cases'][0]
        case['samples'][0]['dom_to_browser_window_ms'] = [120, 124]
        case.update(remote_pointer_redraw_enabled=True, remote_pointer_redraw_requests=109,
                    summary=dict(count=100, min_ms=57, p50_ms=57, p95_ms=57, p99_ms=57,
                                 max_ms=124, mean_ms=57.67, percentile_method='nearest rank'))
        fields, upper = RELEASE['summarize_release'](case)
        self.assertEqual(upper, [124] + [57] * 99)
        self.assertEqual(fields['above120'], 1)
        self.assertEqual(fields['median_hold'], 2)
        self.assertEqual(fields['median_to_qt'], 17)
        self.assertEqual(fields['median_to_swap'], 2)
        case['summary']['max_ms'] = 57
        with self.assertRaises(ValueError):
            RELEASE['summarize_release'](case)

    def test_replay_across_links_with_and_without_hold(self):
        for hold in (None, 0, 128):
            check_timing(measurement(hold), hold_ms=hold)

    def test_calibration_must_be_complete_ordered_and_consistent(self):
        for field in ('missing', 'split', 'reordered', 'disjoint', 'bounds', 'settings'):
            with self.subTest(field=field), self.assertRaises(ValueError):
                result = measurement()
                case = result['cases'][1]
                anchors = case['clock_anchors']
                if field == 'missing':
                    anchors.pop()
                elif field == 'split':
                    case.update(clock_anchors_before=13, clock_anchors_after=11)
                elif field == 'reordered':
                    anchors.reverse()
                elif field == 'disjoint':
                    anchors[-1]['browser_ns'] += 10_000_000
                elif field == 'bounds':
                    case['clock_offset_bounds_ns'][0] += 1
                else:
                    result['clock_guard_ns'] = 0
                check_timing(result)

    def test_warmups_and_continuous_input_sequence(self):
        for field in ('shift', 'gap', 'untrusted', 'delay', 'warmup', 'links'):
            with self.subTest(field=field), self.assertRaises(ValueError):
                result = measurement()
                case = result['cases'][1]
                if field == 'shift':
                    for sample in case['warmup'] + case['samples']:
                        sample['sequence'] -= 110
                elif field == 'gap':
                    case['samples'][0]['sequence'] -= 1
                elif field == 'untrusted':
                    case['warmup'][-1]['trusted'] = False
                elif field == 'delay':
                    case['warmup'][1]['requested_idle_before_pointer_ms'] = 500
                elif field == 'warmup':
                    case['warmup'].pop()
                else:
                    result['cases'].reverse()
                check_timing(result)

    def test_replay_rejects_inconsistent_observations(self):
        for field, value in [('dom_to_qt_pointer_ms', [12, 17]), ('qt_pointer_to_swap_ms', 1),
                             ('dom_to_browser_window_ms', [53, 55]), ('browser_window_observed_ns', 1),
                             ('start_ms', float('nan')), ('start_ms', 1000), ('browser_hold_ms', 0)]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                result = measurement()
                result['cases'][0]['samples'][23][field] = value
                check_timing(result)

    def test_hold_diagnostics_cannot_mix_inputs_or_invent_pressed_time(self):
        with self.assertRaises(ValueError):
            check_timing(measurement(128))
        with self.assertRaises(ValueError):
            check_timing(measurement(128), hold_ms=0)
        for field, value in [('qt_hold_ms', 100), ('browser_hold_ms', -1), ('browser_hold_ms', float('inf'))]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                result = measurement(128)
                result['cases'][1]['samples'][0][field] = value
                check_timing(result, hold_ms=128)
        result = measurement(0)
        sample = result['cases'][0]['samples'][0]
        sample['qt_marks']['pressed_ns'] = sample['qt_marks']['pointer_ns'] - 2_000_000_000
        sample['qt_hold_ms'] = 2000
        with self.assertRaises(ValueError):
            check_timing(result, hold_ms=0)
