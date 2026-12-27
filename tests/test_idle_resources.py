from pathlib import Path
import runpy
import sys
import threading
from types import SimpleNamespace
import unittest


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
IDLE = runpy.run_path(str(SCRIPTS / 'measure-idle-resources.py'))
WINDOWS = runpy.run_path(str(SCRIPTS / 'measure-idle-windows.py'))


def process(start, own, waited=0):
    return dict(start_ticks=start, cpu_ticks=own, waited_child_ticks=waited, pss_kib=128)


class IdleCpuTests(unittest.TestCase):
    def test_installed_measurement_separates_harness_from_runtime(self):
        product = Path('/sealed')
        workspace = Path('/workspace')
        paths = IDLE['measured_sources'](workspace, product, True)
        for name in ('scripts/measure-idle-resources.py', 'scripts/validation_remote.py',
                     'scripts/releasectl.py', 'scripts/verify-release-bundle.py'):
            self.assertEqual(paths[name], workspace/name)
        for name in ('scripts/run-session.py', 'shell/Shell.qml', 'scripts/remote_exporter.py'):
            self.assertEqual(paths[name], product/name)

    def test_native_measurement_omits_remote_tools(self):
        root = SCRIPTS.parent
        paths = IDLE['measured_sources'](root, root, False)
        self.assertIn('crates/luma-compositor/src/backend/target.rs', paths)
        self.assertNotIn('scripts/browser_fixture.py', paths)
        self.assertNotIn('scripts/releasectl.py', paths)

    def test_waited_child_cpu_replaces_live_ticks_without_double_counting(self):
        groups = [
            {5: process(14, 10, 3), 6: process(16, 22, 8)},
            {5: process(14, 15, 40)},
        ]
        self.assertEqual(IDLE['cpu_accounting'](groups), (12, 1, 'observed_with_waited_children'))

    def test_worker_reaped_between_samples_contributes_cpu(self):
        groups = [{5: process(14, 10, 3)}, {5: process(14, 11, 9)}]
        self.assertEqual(IDLE['cpu_accounting'](groups), (7, 0, 'observed_with_waited_children'))

    def test_missing_retired_worker_cpu_is_not_replaced_with_a_partial_total(self):
        groups = [
            {5: process(14, 10, 3), 6: process(16, 22)},
            {5: process(14, 50, 9), 6: process(25, 6)},
        ]
        self.assertEqual(IDLE['cpu_accounting'](groups), (None, 1, 'unaccounted_child_exit'))

    def test_stable_process_set_covers_the_intermediate_samples(self):
        groups = [
            {5: process(14, 10, 3)},
            {5: process(14, 11, 3), 6: process(16, 5)},
            {5: process(14, 12, 8)},
        ]
        readings = [dict(components={'browser': group}, coherent={'browser': True},
                         monotonic=index * 10, rendered_frames=0)
                    for index, group in enumerate(groups)]
        summary = IDLE['summarize'](readings)['components']['browser']
        self.assertFalse(summary['stable_process_set'])
        self.assertEqual(summary['cpu_ticks'], 7)
        self.assertEqual(summary['retired_processes'], 1)
        readings[1]['coherent']['browser'] = False
        summary = IDLE['summarize'](readings)['components']['browser']
        self.assertEqual(summary['cpu_accounting'], 'inconsistent_snapshot')
        self.assertIsNone(summary['cpu_percent_of_one_core'])

    def test_thread_changes_never_become_negative_or_partial_wakeups(self):
        def group(count, thread='12:100'):
            return {12: dict(wakeups={thread: count})}
        delta = IDLE['wakeup_delta']
        self.assertEqual(delta([group(8), group(19)]), 11)
        self.assertIsNone(delta([group(8), group(7)]))
        self.assertIsNone(delta([group(8), group(11, '12:130'), group(19)]))
        self.assertIsNone(delta([group(8), {12: dict(wakeups=None)}]))

    def test_viewer_does_not_contribute_to_desktop_resources(self):
        def sample(i):
            desktop = dict(process(12, i), wakeups={'12:100': 3*i})
            components = dict(session={12: desktop}, viewer_browser={24: process(24, 100*i)})
            return dict(components=components, coherent=dict.fromkeys(components, True),
                        monotonic=i*10, rendered_frames=0)
        summary = IDLE['summarize']([sample(0), sample(1)])
        total = summary['desktop_totals']
        self.assertEqual(total['pss_final_kib'], 128)
        self.assertEqual(total['wakeups'], 3)
        self.assertEqual(summary['wakeups_unavailable'], ['viewer_browser'])
        self.assertEqual(total['cpu_percent_of_one_core'], summary['components']['session']['cpu_percent_of_one_core'])

    def test_anonymous_pss_requires_every_desktop_process_at_each_endpoint(self):
        def sample(i):
            session = {pid: dict(process(pid, i), pss_anon_kib=amount) for pid, amount in ((12, 0), (13, i))}
            components = dict(session=session, viewer_browser={24: process(24, 0)})
            return dict(components=components, coherent=dict.fromkeys(components, True),
                        monotonic=i*10, rendered_frames=0)

        rows = [sample(0), sample(1)]
        summary = IDLE['summarize'](rows)
        self.assertEqual(summary['desktop_totals']['pss_anon_initial_kib'], 0)
        self.assertEqual(summary['desktop_totals']['pss_anon_final_kib'], 1)
        self.assertIsNone(summary['components']['viewer_browser']['pss_anon_final_kib'])
        rows[1]['components']['session'][12]['pss_anon_kib'] = None
        summary = IDLE['summarize'](rows)
        self.assertIsNone(summary['desktop_totals']['pss_anon_final_kib'])
        self.assertEqual(summary['desktop_totals']['pss_final_kib'], 256)


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        self.proxy = SimpleNamespace(lock=threading.Lock(), connections=[
            dict(websocket=True, closed=False, sent_down=305, sent_up=48),
            dict(websocket=True, closed=True, sent_down=5021, sent_up=1092),
            dict(websocket=False, closed=False)])
        self.remote = dict(phase='active', browser_lease='one', allows_input=True,
                           lease_generation=1, terminal_count=0)
        self.trace = dict(enabled=True, generation=3, total=2, overwritten=0,
                          samples=[{}, dict(headless_export=dict(pixels=42))])

    def observe(self, lease):
        return IDLE['remote_counters'](dict(remote_input=self.remote, frame_trace=self.trace), self.proxy, lease)

    def test_active_socket_and_matching_lease_required(self):
        result = self.observe('one')
        self.assertEqual((result['connections'], result['sent_up'], result['sent_down']), (1, 48, 305))
        self.assertEqual((result['exported_frames'], result['readback_bytes']), (1, 168))
        self.assertNotIn('browser_lease', result)
        with self.assertRaises(ValueError):
            self.observe('two')
        self.trace.update(overwritten=1, total=3)
        with self.assertRaises(ValueError):
            self.observe('one')

    def test_evicted_exports_are_counted_once_in_the_same_generation(self):
        self.trace.update(headless_totals=dict(frames=1, pixels=42))
        before = self.observe('one')
        self.trace.update(overwritten=200, total=202, headless_totals=dict(frames=51, pixels=442))
        after = self.observe('one')
        delta = IDLE['remote_delta']([before, after])
        self.assertEqual((delta['exported_frames'], delta['readback_bytes']), (50, 1600))
        for frames, pixels in ((0, 42), (202, 442), (1, 43), (51, 43), (1.0, 42), (1, False)):
            with self.subTest(frames=frames, pixels=pixels), self.assertRaises(ValueError):
                self.trace.update(headless_totals=dict(frames=frames, pixels=pixels))
                self.observe('one')

    def test_resets_and_missing_samples_are_rejected(self):
        before = self.observe('one')
        for change in (dict(trace_generation=5), dict(trace_total=1), dict(sent_up=0),
                       dict(exported_frames=0), dict(readback_bytes=0)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                IDLE['remote_delta']([before, dict(before, **change), before])
        self.trace.update(total=5, headless_totals=dict(frames=1, pixels=42))
        with self.assertRaises(ValueError):
            self.observe('one')

    def test_retired_lease_may_be_retained_only_when_fenced(self):
        with self.assertRaises(ValueError):
            self.observe(None)
        self.proxy.connections[0]['closed'] = True
        with self.assertRaises(ValueError):
            self.observe(None)
        self.remote.update(phase='fenced', terminal_count=1, allows_input=False)
        self.assertEqual(self.observe(None)['connections'], 0)
        self.assertEqual(self.observe(None)['sent_down'], 0)


class IdleWindowTests(unittest.TestCase):
    def test_grouped_measurement_requires_the_same_foreground_roots_and_background_editor(self):
        rows = [dict(id=i, pid=101 if i else 100, role='application', title='😀'*512 if i else 'Notes',
                     mapped=True, buffer=True, parent=None, blocked_by=None, minimized=False,
                     fullscreen=False, visible=i != 0) for i in range(26)]
        group = dict(anchor=1, cards=[dict(window=0)])
        state = dict(windows=rows, grouped_work=group)
        scene = WINDOWS['grouped_scene'](state, 100, 101)
        self.assertEqual(scene, dict(windows=list(range(26)), anchor=1, background=0))
        result = dict(grouped_26=scene)
        sample = WINDOWS['measured_ids']
        self.assertEqual(sample(dict(state, windows=rows[::-1]), 100, 101, result), scene['windows'])
        self.assertIsNone(sample(state, 100, 101, {}))  # The default fixture still expects 22 extra windows.
        for changed in (None, dict(group, anchor=2), dict(group, cards=[dict(window=1)])):
            with self.subTest(group=changed), self.assertRaises(ValueError):
                sample(dict(state, grouped_work=changed), 100, 101, result)
        for change in (dict(visible=False), dict(parent=1), dict(blocked_by=1), dict(minimized=True),
                       dict(fullscreen=True), dict(mapped=False), dict(id=1), dict(title='changed')):
            with self.subTest(change=change), self.assertRaises(ValueError):
                sample(dict(state, windows=[*rows[:-1], dict(rows[-1], **change)]), 100, 101, result)

    def test_control_latency_keeps_snapshot_and_metrics_tails_separate(self):
        rows = [dict(snapshot_ns=i*1_000_000, metrics_ns=500_000) for i in range(20, 0, -1)]
        summary = WINDOWS['control_latency'](rows)
        self.assertEqual(summary['snapshot'], dict(median_ms=10.5, p95_ms=19, max_ms=20))
        self.assertEqual(summary['metrics'], dict(median_ms=.5, p95_ms=.5, max_ms=.5))
        self.assertEqual(rows[0]['snapshot_ns'], 20_000_000)
        self.assertEqual(WINDOWS['control_latency'](rows[:1])['snapshot']['p95_ms'], 20)
        for invalid in ([], [dict(rows[0], metrics_ns=-1)], [dict(rows[0], snapshot_ns=True)]):
            with self.assertRaises(ValueError):
                WINDOWS['control_latency'](invalid)

    def test_control_sampling_requires_a_fresh_reply_of_the_right_size_and_identity(self):
        state = dict(windows=[dict(role='application', pid=100, mapped=True, buffer=True, id=42)])
        remote = dict(phase='fenced', allows_input=False, lease_generation=2, terminal_count=2)
        metrics = dict(remote_input=remote, frame_trace=dict(enabled=True, generation=1, total=0,
                                                          samples=[], overwritten=0))
        result = dict(windows=[42], after=WINDOWS['counters'](metrics))
        control = SimpleNamespace(snapshot=None, state=lambda: dict(state=state), request=lambda command: metrics)
        sample = WINDOWS['control_round_trips']
        sample(control, 100, None, result, 2)
        self.assertEqual(len(result['control_round_trips']), 2)
        self.assertEqual(result['control_latency']['count'], 2)
        self.assertTrue(all(r['snapshot_bytes'] < 65536 for r in result['control_round_trips']))
        control.snapshot = control.state()
        control.state = lambda: control.snapshot
        with self.assertRaisesRegex(ValueError, 'fresh snapshot'):
            sample(control, 100, None, result, 1)
        self.assertNotIn('control_latency', result)
        control.state = lambda: dict(state=state, padding='x'*65536)
        with self.assertRaisesRegex(ValueError, 'budget'):
            sample(control, 100, None, result, 1)
        state['windows'][0]['id'] = 43
        with self.assertRaisesRegex(ValueError, 'original windows'):
            sample(control, 100, None, result, 1)

    def test_sampling_a_streamed_snapshot_rejects_a_new_lease(self):
        app = dict(role='application', mapped=True, buffer=True)
        windows = [dict(app, pid=100, id=42)] + [dict(app, id=i, pid=101, title='😀'*512) for i in range(22)]
        remote = dict(phase='fenced', allows_input=False, lease_generation=2, terminal_count=2)
        metrics = dict(remote_input=remote, frame_trace=dict(enabled=True, generation=1, total=0,
                                                          samples=[], overwritten=0))
        result = dict(windows=[*range(22), 42], after=WINDOWS['counters'](metrics))
        control = SimpleNamespace(snapshot=None, state=lambda: dict(state=dict(windows=windows), padding='x'*24000),
                                  request=lambda command: metrics)
        sample = WINDOWS['control_round_trips']
        sample(control, 100, 101, result, 1)
        self.assertGreater(result['control_round_trips'][0]['snapshot_bytes'], 65536)
        remote['lease_generation'] += 1
        with self.assertRaisesRegex(ValueError, 'ownership'):
            sample(control, 100, 101, result, 1)

    def test_count_only_the_original_editor_and_buffered_fixture_windows(self):
        app = dict(role='application', mapped=True, buffer={'width': 80})
        state = dict(windows=[dict(app, id=42, pid=100), dict(app, id=43, pid=102, role='shell')])
        read = WINDOWS['window_ids']
        self.assertEqual(read(state, 100, None), [42])
        state['windows'].extend(dict(app, id=i, pid=101, title='😀'*512) for i in range(22))
        self.assertIsNone(read(state, 100, None))
        self.assertEqual(read(state, 100, 101), [*range(22), 42])
        last = state['windows'][-1]
        for change in (dict(id=42), dict(pid=102), dict(title='😀'*511), dict(buffer=None), dict(mapped=False)):
            state['windows'][-1] = dict(last, **change)
            self.assertIsNone(read(state, 100, 101))

    def test_idle_counters_allow_damage_but_detect_export_or_new_lease(self):
        read = WINDOWS['counters']
        remote = dict(phase='fenced', allows_input=False, lease_generation=2, terminal_count=2)
        trace = dict(enabled=True, generation=1, total=0, samples=[], overwritten=0)
        metrics = dict(remote_input=remote, frame_trace=trace)
        before = read(metrics)
        trace.update(total=1, samples=[{'index': 1}])
        self.assertEqual(read(metrics), before)
        for field in ('lease_generation', 'terminal_count'):
            self.assertNotEqual(read(dict(metrics, remote_input=dict(remote, **{field: 3}))), before)
        trace['samples'][0]['headless_export'] = dict(pixels=512)
        self.assertNotEqual(read(metrics), before)
        for change in (dict(phase='active'), dict(allows_input=True)):
            with self.assertRaises(ValueError):
                read(dict(metrics, remote_input=dict(remote, **change)))
