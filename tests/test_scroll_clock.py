"""Exercise the production sampling callback against virtual time without a browser."""
from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/measure-preview-scroll.py'
probe = runpy.run_path(str(SCRIPT))


class ScrollClockTest(unittest.TestCase):
    def test_timer_is_only_for_the_long_calibrated_pair(self):
        for args in ([], ['--peer', 'wayvnc'], ['--peer', 'wayvnc', '--scroll-cycles', '4'],
                     ['--peer', 'wayvnc', '--scroll-cycles', '4', '--wayvnc-scroll-factor', '2/3']):
            with self.subTest(args=args), patch.object(sys, 'argv', [str(SCRIPT), '--scroll-clock', 'timer', *args]), \
                    patch.dict(sys.modules, {'playwright.sync_api': None}), redirect_stderr(StringIO()) as error, \
                    self.assertRaises(SystemExit):
                probe['main']()
            self.assertIn('--scroll-clock timer requires', error.getvalue())

    def test_short_pacing_requires_fixed_matched_x11_pair(self):
        from harness import cli
        for endpoint, pixel in [('pair', False), ('x11vnc', False), ('pair', True), ('x11vnc', True), ('kasm', True)]:
            args = cli.probe_command(endpoint, fixed_travel=True, pixel_notch=pixel, scroll_clock='paced')[3:]
            with self.subTest(endpoint=endpoint, pixel=pixel), patch.dict(sys.modules, {'playwright.sync_api': None}):
                # Stop at the first import after argument validation, before setup.
                with patch.object(sys, 'argv', [str(SCRIPT), *args]), self.assertRaises(ModuleNotFoundError):
                    probe['main']()
                for flag in ('--disable-smooth-scrolling', '--matched-pane', '--trace-reversals', '--web-input'):
                    invalid = [arg for arg in args if arg != flag]
                    with patch.object(sys, 'argv', [str(SCRIPT), *invalid]), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                        probe['main']()

    def test_short_dispatch_stamps_require_all_120_paced_inputs(self):
        inputs = [40*i for i in range(120)]
        def timing(values, steps=120, clock='paced', tail=640):
            timeline = dict(inputs=values, ticks=[values[-1] + tail], scroll_clock=clock)
            return probe['wheel_timing'](timeline, steps=steps)
        info = timing(inputs)
        self.assertEqual((info['intervals'], info['reversals'], info['active_ms']), (119, 5, 4760))
        self.assertEqual(info['dispatch_ms'], inputs)
        for args in ((inputs[:-1],), (inputs, 480), (inputs, 120, 'timer'), (inputs, 120, 'paced', 639)):
            with self.assertRaises(AssertionError):
                timing(*args)
        inputs[59] += 6.8
        with self.assertRaises(AssertionError):
            timing(inputs)

    def test_dropped_or_bunched_input_and_short_observation_fail(self):
        inputs = [40*i for i in range(480)]
        for bad, tail in ((inputs[:-1], 640), ([0, 39, *inputs[2:]], 640), (inputs, 639)):
            with self.assertRaises(AssertionError):
                probe['wheel_timing'](dict(inputs=bad, ticks=[bad[-1] + tail]))

    def test_paced_dispatch_keeps_full_turns_and_never_anticipates_input(self):
        inputs = [40*i + 2 for i in range(480)]
        def timing(values):
            return probe['wheel_timing'](dict(inputs=values, ticks=[values[-1] + 640], scroll_clock='paced'))
        self.assertEqual(timing(inputs)['reversal_min_ms'], 40)
        for index, delay in ((19, 1), (20, -1), (21, -1), (21, 9)):
            bad = inputs.copy()
            bad[index] += delay
            with self.assertRaises(AssertionError):
                timing(bad)
        inputs[20] += 8
        summary = timing(inputs)
        self.assertEqual((summary['min_ms'], summary['lateness_max_ms'], summary['reversals']), (32, 8, 23))

    @unittest.skipUnless(shutil.which('node'), 'viewer tests require Node')
    def test_real_callback_with_virtual_timers_and_frame_stalls(self):
        callback, = (s for s in probe['measure'].__code__.co_consts
                     if isinstance(s, str) and 'function tick() {' in s)
        code = """
        const assert = require('node:assert/strict');
        async function simulate(useTimer, blocked, stopFrames = false, steps = 480, line = false) {
            const timers = new Map(), wheels = [], window = {};
            let now = 0, id = 0;
            const performance = {now: () => now};
            function setTimeout(fn, wait) {
                timers.set(++id, {fn, due: now + wait});
                return id;
            }
            const clearTimeout = key => timers.delete(key);
            window.scheduler = {postTask(fn, {delay, priority}) {
                assert.equal(priority, 'user-blocking');
                assert(delay >= 0);
                setTimeout(fn, delay);
                return Promise.resolve();
            }};
            const cancelAnimationFrame = clearTimeout;
            function requestAnimationFrame(fn) {
                if (stopFrames) return 0;
                // Delayed rendering alone must not change timer cadence.
                return setTimeout(fn, now >= 5000 && now < 5300 ? 310 : 17);
            }
            class WheelEvent {
                static DOM_DELTA_PIXEL = 0;
                static DOM_DELTA_LINE = 1;
                constructor(name, init) {
                    if (blocked === 'tail' && wheels.length === 479) now += 3;
                    if (blocked === 'construct' && wheels.length === 59) now += 9;
                    Object.assign(this, init);
                }
            }
            const canvas = {
                width: 2240, getBoundingClientRect: () => ({left:0, top:0}),
                getContext: () => ({getImageData() {
                    const moving = blocked === 'tail' &&
                        ((now > 100 && now < 18100) || (now > 19400 && now < 19600));
                    return {data: [moving ? 1 + now % 253 : 0, 0, 0, 255]};
                }}),
                dispatchEvent(e) { wheels.push([now, e.deltaY, e.deltaMode]); }
            };
            const sample = """ + callback + """;
            let result, failure;
            sample(canvas, [400,300,0,true,false,line,false,steps,false,false,true,!line,useTimer])
                .then(value => result = value, error => failure = error);
            for (let n=0; !result && !failure; n++) {
                assert(n < 6000 && timers.size);
                const [key, task] = [...timers].sort((a,b) => a[1].due - b[1].due)[0];
                timers.delete(key);
                now = Math.max(now, task.due);
                if (blocked === true && now >= 8000 && now < 8888) now = 8888;
                // The viewer resumes after the last scheduled sample, with
                // several inputs still pending in the frame callback.
                if (blocked === 'late' && now >= 18800 && now < 20100) now = 20100;
                task.fn();
                await Promise.resolve();
            }
            if (failure) throw failure;
            const {inputs, ticks} = result.timeline;
            assert.equal(wheels.length, steps);
            if (blocked === 'tail') {
                const {changes, last_dispatch_ms, last_visible_ms} = result.timeline;
                assert.equal(last_dispatch_ms, wheels.at(-1)[0]);
                assert.equal(last_dispatch_ms - inputs.at(-1), 3);
                assert.equal(last_visible_ms, changes.filter(t => t < last_dispatch_ms).at(-1));
                assert(last_dispatch_ms - last_visible_ms > 1000 && changes.at(-1) > last_dispatch_ms);
                assert(ticks.at(-1) - last_dispatch_ms >= 640);
                assert.equal(result.elapsedAfterInput, 4000);
                return;
            }
            assert.deepEqual(inputs, wheels.map(([t]) => t));
            assert(wheels.every(([,dy,mode],i) =>
                dy === (i%40 < 20 ? 1 : -1) * (line ? 3 : 50) && mode === (line ? 1 : 0)));
            assert.equal(result.elapsedAfterInput, 4000);
            assert.equal(result.exact, true);
            assert(ticks.at(-1) - inputs.at(-1) >= 640);
            if (!useTimer) {
                const original = [];
                for (const t of ticks) if (original.length < 480 && t >= original.length*40) original.push(t);
                assert.deepEqual(inputs, original);
                if (blocked === 'late') {
                    assert(inputs.at(-1) > 20100);
                    assert(inputs.some((t,i) => i && t - inputs[i-1] > 1200));
                }
                return;
            }
            assert(inputs.some(t => !ticks.includes(t)));
            if (useTimer === 'paced') {
                assert(inputs.every((t,i) => t >= inputs[0] + i*40));
                assert(inputs.every((t,i) => !i || t - inputs[i-1] >= (i%20 ? 32 : 40)));
                if (steps === 120) {
                    assert.deepEqual(inputs.slice(58,63), [2320,2369,2409,2441,2480]);
                    assert.equal(inputs.at(-1) - inputs[0], 4760);
                    assert.equal(result.timeline.last_dispatch_ms, inputs.at(-1));
                    return;
                }
                if (blocked) assert.deepEqual(inputs.slice(199,202), [7960,8888,8920]);
                assert.equal(inputs.at(-1) - inputs[0], 19160);
                return;
            }
            assert(inputs.slice(1).every((t,i) => t - inputs[i] >= 40));
            if (blocked) assert.deepEqual(inputs.slice(199,202), [7960,8888,8928]);
            else assert(inputs.every((t,i) => t === i*40));
            return {inputs, ticks};
        }
        (async () => {
            for (const mode of [false, 'timer', 'paced']) await simulate(mode, 'tail');
            await simulate(false, true);
            await simulate(false, 'late');
            await assert.rejects(simulate(false, false, true), /timed out waiting/);
            await simulate('timer', false);
            await simulate('paced', false);
            for (const line of [true, false]) await simulate('paced', 'construct', false, 120, line);
            await simulate('paced', true);
            await assert.rejects(simulate('timer', false, true), /timed out waiting/);
            await assert.rejects(simulate('paced', false, true), /timed out waiting/);
            console.log(JSON.stringify(await simulate('timer', true)));
        })().catch(error => {console.error(error); process.exitCode = 1;});
        """
        result = subprocess.run(['node', '-e', code], check=True, stdout=subprocess.PIPE, timeout=10)
        timing = probe['wheel_timing'](json.loads(result.stdout))
        self.assertEqual((timing['target_ms'], timing['intervals'], timing['active_ms']), (40, 479, 20048))
        self.assertEqual((timing['min_ms'], timing['p95_ms'], timing['max_ms']), (40, 40, 928))


if __name__ == '__main__':
    unittest.main()
