from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile
import unittest
from types import SimpleNamespace


metrics = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                              'scripts/measure-preview-scroll.py'))
summarize = metrics['summarize_delivery']


class DeliveryTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'viewer tests require Node')
    def test_thumbnail_motion_ignores_compression_noise_and_tracks_the_last_move(self):
        script = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts/peer_input.py'))
        code = 'const window = {}; (' + script['CARD_MOTION'] + ')();' + """
        const assert = require('node:assert/strict');
        for (const scale of [1, 2]) {
            const sample = window.trackCardMotion(scale);
            const pixels = new Uint8ClampedArray(240*68*scale*scale*4);
            assert.equal(sample(pixels), 0);
            pixels.fill(2);
            assert.equal(sample(pixels), 2);
            pixels.fill(255, 0, 30*scale*4);
            assert.equal(sample(pixels), 2);
            const row = 4*(240*(68*scale-1) + 30)*scale;
            const end = row + 80*scale*4;
            pixels.fill(32, row, end);
            assert.equal(sample(pixels), 32);
            pixels.fill(33, row, end);
            assert.equal(sample(pixels), 33);
            assert.equal(sample(pixels), 0);
            pixels.fill(0, row, end);
            assert.equal(sample(pixels), 33);
        }
        """
        subprocess.run(['node', '-e', code], check=True)

    @unittest.skipUnless(shutil.which('node'), 'viewer tests require Node')
    def test_card_setup_requires_a_full_quiet_interval_before_dock_entry(self):
        script = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts/peer_input.py'))
        code = 'const setup = ' + script['CARD_PANE_SETUP'] + ';' + """
        import assert from 'node:assert/strict';
        let now, frames, timer, value;
        const performance = {now: () => now};
        const setTimeout = (fire, ms) => timer = {fire, due: now + ms};
        const clearTimeout = t => { assert.equal(t, timer); timer = null; };
        const cancelAnimationFrame = () => {};
        const requestAnimationFrame = callback => queueMicrotask(() => {
            if (!frames.length) {
                now = timer.due;
                timer.fire();
                return;
            }
            const [time, next = value] = frames.shift();
            now = time;
            value = next;
            callback();
        });
        const window = {lineProbe: {modes: [], slow: []}, wireQualities: [],
                        sampleFrame: () => ({previewQuality: 0})};
        const canvas = {width: 2240, getContext: () => ({getImageData(...rect) {
            assert.deepEqual(rect, [20, 40, 480, 136]);
            if (now === 700) {
                window.lineProbe.modes.push(6, -1);
                window.wireQualities.push(6);
            }
            return {data: [0, 0, 0, 0, value, 0, 0, 0]};
        }})};
        function run(samples, trace = false) {
            now = value = 0;
            frames = samples;
            return setup(canvas, [120, 130, trace]);
        }
        assert.deepEqual(await run([[125], [250]]),
                         {pane_stability: {initial_changes: 0, changes: 0, extra_ms: 0}});
        // A late paint followed by a visually quiet 249 ms is insufficient.
        assert.deepEqual(await run([[120], [180, 1], [250], [429], [430]]),
                         {pane_stability: {initial_changes: 1, changes: 1, extra_ms: 180}});
        assert.equal(now, 430);
        // The first window ends on the sample that crosses 250 ms.
        assert.deepEqual(await run([[240], [300, 1], [500], [550]]),
                         {pane_stability: {initial_changes: 1, changes: 1, extra_ms: 250}});
        const failed = /Card pane not stable before input/;
        await assert.rejects(run([[100]], true), failed);
        assert.equal(now, 350);
        await assert.rejects(run([[250]], true), failed);
        await assert.rejects(run([[150, 1], [300, 0], [450, 1], [600, 0], [750, 1], [900], [1000]], true),
                             /"changes":5/);
        assert.equal(now, 1000);
        assert.deepEqual(window.lineProbe.modes, []);
        const result = await run([[100, 1], [249, 0], [250], [450, 1], [500], [699], [700]], true);
        assert.equal(now, 700);
        assert.deepEqual(result.pane_stability, {initial_changes: 2, changes: 3, extra_ms: 450});
        assert.deepEqual(result.line_setup, {modes: [6, -1], slow: [], count: 1, preview: 0});
        assert.equal(window.lineProbe, null);
        assert.equal(timer, null);
        """
        subprocess.run(['node', '--input-type=module', '-e', code], check=True)

    def test_active_p95_uses_nearest_rank_for_twenty_intervals(self):
        active = metrics['active_scroll_metrics'](dict(inputs=[0, 200], changes=[*range(20), 200],
                                                     last_dispatch_ms=201, last_visible_ms=202))
        self.assertEqual(active['p95_ms'], 1)
        self.assertEqual(active['longest_ms'], 181)
        self.assertEqual(active['release_clock']['tail_ms'], 0)

    def test_active_gaps_exclude_first_response_and_refinement(self):
        active = metrics['active_scroll_metrics'](dict(inputs=[100, 1100], changes=[0, 320, 470, 621, 1240],
                                                     last_dispatch_ms=1100.5, last_visible_ms=622))
        self.assertEqual(active['active_ms'], 1000)
        self.assertEqual(active['active_gaps_ms'], [150, 151])
        self.assertEqual(active['release_clock']['tail_ms'], 478.5)
        self.assertEqual(active['longest_ms'], 151)

    def test_adaptive_wheel_requires_matching_hd_pressure_trace(self):
        levels = ['6', '3', '0', '3']
        trace = [dict(wire=int(n), requested=3, pressure=True, hd=True, fast=True) for n in levels]
        normalize = metrics['wheel_levels']
        self.assertEqual(normalize(levels, trace), ['6', '3', '3', '3'])
        for change in (dict(pressure=False), dict(hd=False), dict(fast=False), dict(requested=1), dict(wire=3)):
            with self.subTest(change), self.assertRaises(AssertionError):
                normalize(levels, [*trace[:2], dict(trace[2], **change), trace[3]])
        with self.assertRaises(AssertionError):
            normalize(levels, trace[:-1])

    def test_exporter_modes_include_lossless_and_reject_ambiguous_negotiations(self):
        parse = metrics['exporter_modes']
        start = 'Client Protocol Version 3.8\n'
        compress = 'Using compression level 3 for client localhost\n'
        q3 = 'Using image quality level 3 for client localhost\n'
        self.assertEqual(parse(start + compress * 2 + q3 + compress), [-1, 3, -1])
        for log in (start + q3, start + compress + q3 * 2, start * 2 + compress,
                    start + compress.replace('level 3', 'level 1'), compress + q3):
            self.assertIsNone(parse(log))

    def test_line_setup_supports_both_viewers_without_fabricating_pressure(self):
        observe = metrics['observe_line_setup']
        source = (Path(__file__).resolve().parents[1] / 'remote/viewer.js').read_text()
        self.assertEqual(observe(source).count('window.lineProbe?.modes.push('), 1)
        send = '    RFB.messages.clientEncodings(this._sock, ['
        legacy = 'const fast = level === 1 && this.fastWheel;'
        slow = '        this.previewMotion(SLOW_SCROLL_QUALITY, 500);'
        pressure = 'if (this.hdPressure) {'
        self.assertNotIn('window.lineProbe?.slow.push(', observe(legacy + send))
        self.assertEqual(observe(pressure + slow + send).count('window.lineProbe?.slow.push('), 1)
        for broken in (send, legacy, legacy + send * 2, pressure + send, pressure + slow * 2 + send,
                       legacy + pressure + slow + send, legacy + slow + send):
            with self.subTest(broken=broken), self.assertRaises(AssertionError):
                observe(broken)

    def test_line_setup_has_its_own_boundary_and_must_recover(self):
        verify = metrics['verify_quality_levels']
        args = SimpleNamespace(verify_adaptive_wheel=True, line_wheel=True, pixel_notch=False,
                               matched_pane=True, feed=False, check_refinement=3, resume_wheel=False)

        def row(setup, gesture='6303', preview=0):
            modes = [-1 if q == 'L' else int(q) for q in setup]
            prefix = setup.replace('L', '')
            levels = prefix + gesture
            trace = [dict(wire=int(q), requested=3 if q == '0' else int(q), hd=True, fast=q == '0',
                          pressure=q in '30') for q in levels]
            slow = [dict(at=i, bytes=100000, ms=200) for i, q in enumerate(setup)
                    if q == '3' and (not i or setup[i-1] != '3')]
            return dict(quality_levels=list(levels), viewer_qualities=trace,
                        line_modes=modes + list(map(int, gesture)) + [-1],
                        line_setup=dict(count=len(prefix), preview=preview, modes=modes, slow=slow))

        for setup in ('L', 'LL66L', 'LLL6L3L', 'LLL3L', 'LLL3L6L', 'LLL3L6L3L'):
            verify(args, row(setup))
            verify(args, row(setup, '64630'))
            for gesture in ('', '3', '303', '463', '6', '6363', '643', '646363', '636', '613'):
                with self.subTest(setup=setup, gesture=gesture), self.assertRaises(AssertionError):
                    verify(args, row(setup, gesture))
        for gesture in ('303', '463', '6303'):
            verify(args, row('LL66', gesture, 6))
        data = row('LL66', '303', 6)
        data['line_modes'].insert(4, -1)
        with self.assertRaises(AssertionError):
            verify(args, data)
        for setup, preview in (('', 0), ('6L', 0), ('L6', 0), ('L6L', 6), ('L3', 3),
                               ('L63L', 0), ('L3L6', 6), ('L6L3L6L', 0), ('L3L3L', 0),
                               ('L4L', 0), ('L0L', 0), ('L1L', 0)):
            with self.subTest(setup=setup, preview=preview), self.assertRaises(AssertionError):
                verify(args, row(setup, preview=preview))
        for change in (dict(count=True), dict(preview=False), dict(count=2), dict(count=-1),
                       dict(count=99), dict(modes=[-1,3]), dict(slow=[]), dict(slow=[None])):
            data = row('L3L')
            data['line_setup'].update(change)
            with self.subTest(change=change), self.assertRaises(AssertionError):
                verify(args, data)
        for change in (dict(at=0), dict(at=True), dict(bytes=98303), dict(ms=179), dict(ms=float('inf')),
                       dict(bytes=175000, ms=200)):
            data = row('L3L')
            data['line_setup']['slow'][0].update(change)
            with self.subTest(change=change), self.assertRaises(AssertionError):
                verify(args, data)
        for change in (dict(pressure=False), dict(hd=False), dict(fast=True), dict(requested=6), dict(wire=6)):
            data = row('L3L')
            data['viewer_qualities'][0].update(change)
            with self.assertRaises(AssertionError):
                verify(args, data)
        data = row('L3L6L')
        data['viewer_qualities'][4]['pressure'] = False
        with self.assertRaises(AssertionError):
            verify(args, data)
        for change in (dict(line_setup=None), dict(line_setup={}), dict(line_modes=None),
                       dict(line_modes=[-1, 3, 6, 3, 0, 3]), dict(line_modes=[-1, 3, -1, 6, 3])):
            with self.assertRaises(AssertionError):
                verify(args, dict(row('L3L'), **change))
        # Prefix splitting must never be inferred from saved levels alone.
        for mode in (dict(feed=True), dict(matched_pane=False), dict(verify_adaptive_wheel=False)):
            with self.subTest(mode=mode), self.assertRaises(AssertionError):
                verify(SimpleNamespace(**{**vars(args), **mode}), row('L6L3L'))

    def test_pixel_header_and_resume_quality_rules_are_unchanged(self):
        verify = metrics['verify_quality_levels']
        args = SimpleNamespace(verify_adaptive_wheel=True, pixel_notch=True, line_wheel=False,
                               matched_pane=True, feed=False, check_refinement=3, resume_wheel=False)
        levels = list('606463')
        data = dict(quality_levels=levels, pre_gesture_levels=2,
                    viewer_qualities=[dict(wire=int(q), requested=3, pressure=True, hd=True, fast=True)
                                      for q in levels])
        verify(args, data)
        with self.assertRaises(AssertionError):
            verify(args, dict(data, pre_gesture_levels=0))
        args.verify_adaptive_wheel = False
        args.resume_wheel = True
        args.check_refinement = 0
        verify(args, dict(quality_levels=list('6010')))
        with self.assertRaises(AssertionError):
            verify(args, dict(quality_levels=list('60')))

    def test_partial_frames_across_pauses(self):
        timeline = dict(inputs=[0, 700], changes=[200, 350, 400, 600, 850])
        frames = [dict(start=10, end=220), dict(start=300, end=450),
                  dict(start=500, end=800)]
        self.assertEqual(summarize(timeline, frames),
                         dict(count=2, duration_ms=350, fragmented_ms=220, remaining_ms=130,
                              fragmented_by_update_ms=dict(copy_rect=0, other=0, unclassified=220),
                              gaps_200ms=[dict(start_ms=400, duration_ms=200, updates=2,
                                               before_ms=0, fragmented_ms=150, between_ms=50, after_ms=0)]))

    def test_mixed_update_counts_once_and_clips_to_visible_pause(self):
        timeline = dict(inputs=[0, 800], changes=[100, 400, 500, 710])
        frames = [dict(start=130, end=200, rectangles=[dict(encoding=7), dict(encoding=1)]),
                  dict(start=220, end=370, rectangles=[dict(encoding=5)]),
                  dict(start=375, end=395, rectangles=[])]
        self.assertEqual(summarize(timeline, frames),
                         dict(count=2, duration_ms=510, fragmented_ms=240, remaining_ms=270,
                              fragmented_by_update_ms=dict(copy_rect=70, other=150, unclassified=20),
                              gaps_200ms=[dict(start_ms=100, duration_ms=300, updates=3,
                                               before_ms=30, fragmented_ms=240, between_ms=25, after_ms=5),
                                          dict(start_ms=500, duration_ms=210, updates=0)]))

    def test_no_stall(self):
        self.assertEqual(summarize(dict(inputs=[0, 900], changes=[400, 549]), [])['count'], 0)

    def test_panel_during_scroll(self):
        timeline = dict(epoch_ms=58000, inputs=[0, 4700])
        log = ('capture 59999 592 16 1616 1172 0 0 0 1\n'
               'capture 60123 592 314 1376 874 0 0 0 1\n'
               'capture 60400 592 16 1616 1172 0 0 0 1\n'
               'capture 62701 2150 16 58 30 0 0 0 1\n')
        self.assertEqual(metrics['panel_rollover'](timeline, log),
                         dict(boundary_ms=2000, captures=[dict(ms=2400, rect=[592, 16, 1616, 1172])]))
        timeline['inputs'] = [0, 1900]
        self.assertFalse(metrics['panel_rollover'](timeline, log)['captures'])

    def test_panel_attribution_stops_on_send_or_next_capture(self):
        timeline = dict(epoch_ms=58000, inputs=[0, 4700])
        log = ('capture 60000 592 16 1616 1172 1 0 0 1\n'
               'damage 40000 40000 20\nsparse 10 80000 180000\nsend 60010 3 12 1234 -1\n'
               'sparse 2 100 200\ncapture 60100 2150 16 58 30 0 0 0 1\n'
               'capture 60120 592 314 1376 874 0 0 0 1\ndamage 0 11200 0\n')
        first, second = metrics['panel_rollover'](timeline, log)['captures']
        self.assertEqual(first['sparse'], dict(pieces=10, pixels=80000, bounds=180000))
        self.assertEqual((first['copied_pixels'], first['quality']), (40000, 3))
        self.assertNotIn('copied_pixels', second)

    def test_page_samples_keep_fractional_offsets_and_exclude_previous_burst(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / 'luma-scroll.txt'
            log.write_text('16000\n16120\n16000.5')
            log.with_suffix('.events').write_text('100\n120\n140')
            self.assertEqual(metrics['page_samples'](log, 1), [[120, 16120], [140, 16000.5]])
            with self.assertRaises(AssertionError):
                metrics['page_samples'](log, 3)
            log.write_text('16000\n16120')
            with self.assertRaises(AssertionError):
                metrics['page_samples'](log)

    def test_reverse_segments_expose_cancellation_with_zero_net_input(self):
        wheel = [[i, 0, dy] for i, dy in enumerate((120, 0, 240, -240, 120, -240))]
        self.assertEqual(metrics['wheel_segments'](wheel), [360, -240, 120, -240])
