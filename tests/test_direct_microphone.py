"""Check microphone verification without starting a desktop, browser or sound server."""
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from collections import deque
import io
import json
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch


SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    MIC = runpy.run_path(str(SCRIPTS/'verify-remote-microphone.py'))
    from microphone_recovery import _gateway_interval, _trace_resize, check_windows
AUDIO = MIC['AUDIO']
BUNDLE = ['--installed-bundle', 'store', 'sealed']
DIRECT = [*BUNDLE, '--direct-desktop']
SHARED = ['--shape-desktop', '--shared-link', '--bits-per-second', '2000000']


class ResizeTraceTests(unittest.TestCase):
    def test_failed_resize_stops_its_own_trace_and_keeps_timing_evidence(self):
        control = Mock()
        control.request.side_effect = [
            dict(frame_trace=dict(enabled=False, generation=4)), dict(status='accepted'),
            dict(frame_trace=dict(enabled=True, generation=5, session_epoch_us=700, total=1,
                                  samples=[dict(index=1)])), dict(status='accepted')]
        report = {}
        with patch('microphone_recovery._clock_offset_us', side_effect=[190, 200]), \
                self.assertRaisesRegex(RuntimeError, 'resize'):
            with _trace_resize(control, report):
                raise RuntimeError('resize')
        self.assertEqual(control.request.call_args_list, [call('metrics'), call('trace_frames', enabled=True),
                                                         call('metrics'), call('trace_frames', enabled=False)])
        self.assertTrue(report['frame_trace']['complete'])
        self.assertEqual(report['frame_trace']['session_monotonic_us'], 500)
        self.assertEqual(report['frame_trace']['clock_offsets_us'], [190, 200])

    def test_existing_trace_excludes_old_frames_and_detects_gaps_without_resetting_it(self):
        for indices, complete in (((4, 5, 6), True), ((6,), False), ((5, 5), False), ((), False)):
            with self.subTest(indices=indices):
                control = Mock()
                control.request.side_effect = [
                    dict(frame_trace=dict(enabled=True, generation=3, total=4)),
                    dict(frame_trace=dict(enabled=True, generation=3, session_epoch_us=100, total=6,
                                          samples=[dict(index=i) for i in indices]))]
                report = {}
                with _trace_resize(control, report):
                    pass
                self.assertEqual(control.request.call_args_list, [call('metrics'), call('metrics')])
                self.assertEqual(report['frame_trace']['complete'], complete)
                self.assertEqual(report['frame_trace']['samples'], [dict(index=i) for i in indices if i > 4])

    def test_replaced_generation_is_neither_read_as_ours_nor_stopped(self):
        control = Mock()
        control.request.side_effect = [
            dict(frame_trace=dict(enabled=False, generation=1)), dict(status='accepted'),
            dict(frame_trace=dict(enabled=True, generation=3))]
        report = {}
        with _trace_resize(control, report):
            pass
        self.assertEqual(control.request.call_count, 3)
        self.assertFalse(report['frame_trace']['complete'])
        self.assertEqual(report['frame_trace']['samples'], [])


class MicrophoneQueueTests(unittest.TestCase):
    def test_only_slow_authorizations_contribute_to_the_stage_totals(self):
        rows = [[0, 5, 7, True, 9], [10, 40010, 40011, False, 40012],
                [40100, 85100, 85102, True, 85104], [85200, 130000, 130010, False, None]]
        stamps = [[1, 3], [11, 13], [44900, 45100], [85250, 85280]]
        report = _gateway_interval(dict(rows=rows, authorization_us=stamps), 10, 85200)
        self.assertEqual(report, dict(received=2, pipe_full=1, median_auth_ms=42.5, max_auth_ms=45,
                                     slow_auth=dict(count=1, total_us=45000, owner_wait_us=4800,
                                                    request_us=200, reply_us=40000)))
        old = _gateway_interval(dict(rows=rows), 10, 85200)
        self.assertEqual(old, dict(report, slow_auth=dict(count=1, total_us=45000)))

    def test_missing_or_reordered_stage_timestamps_cannot_explain_a_pause(self):
        rows = [[12, 20, 25, False, 30]]
        for marks in (None, [], [[11, 13]], [[15, 14]], [[13, 21]], [[12, 20], [12, 20]]):
            with self.subTest(marks=marks), self.assertRaises(AssertionError):
                _gateway_interval(dict(rows=rows, authorization_us=marks), 12, 30)

    def test_restoration_checks_both_windows_and_rejects_incomplete_traces(self):
        low, high = 256 * 1024, 512 * 1024
        trace = dict(events=[['read', 10], ['sent', 11], ['read', 12], ['sent', 13]],
                     unconfirmed=[low, high], truncated=False)
        self.assertEqual(check_windows(trace, high, 13), dict(impaired=low, restored=high))
        for override, peak, at in ((dict(unconfirmed=[low+1, high]), high, 13),
                                   (dict(unconfirmed=[low, high+1]), high+1, 13),
                                   (dict(unconfirmed=[low]), low, 13), (dict(truncated=True), high, 13),
                                   ({}, high, 11), ({}, high, 14), ({}, high-1, 13)):
            with self.subTest(override=override, peak=peak, at=at), self.assertRaises(AssertionError):
                check_windows({**trace, **override}, peak, at)

    def test_queue_wait_excludes_serialization_and_propagation(self):
        trace = deque(maxlen=3)
        self.assertEqual(MIC['queue_delay'](trace), {'chunks': 0})
        trace.append((1000, 3848, 0, .016))
        trace.append((1001, 3848, .04, .056))
        self.assertEqual(MIC['queue_delay'](trace),
                         dict(chunks=2, at_limit=False, median_ms=20, max_ms=40))
        trace.append((1002, 1, .08, .081))
        self.assertEqual(MIC['queue_delay'](trace),
                         dict(chunks=3, at_limit=True, median_ms=40, max_ms=80))


class MicrophoneOptionsTests(unittest.TestCase):
    def test_restore_requires_a_shared_slow_link_on_a_sealed_hd_desktop(self):
        restore = ['--restore-shared-link', '--one-way-delay-ms', '75']
        self.assertTrue(MIC['parse_args']([*DIRECT, *SHARED, *restore]).restore_shared_link)
        for options in ([*SHARED, *restore], [*DIRECT, *restore], [*DIRECT, *SHARED, '--restore-shared-link'],
                        [*DIRECT, *SHARED[:-1], '5000000', *restore]):
            with self.subTest(options=options), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                MIC['parse_args'](options)

    def test_launch_targets_the_named_bundle_and_does_not_log_its_authenticated_link(self):
        release = Mock()
        release.validate.return_value = (SCRIPTS.parent, dict(profile='release', commit='build',
                                                              payload=dict(sha256='digest')))
        launch = Mock(side_effect=RuntimeError('private-link'))
        with TemporaryDirectory() as tmp:
            release.store = base = Path(tmp)
            with patch.object(sys, 'argv', ['verify', '--installed-bundle', tmp, 'sealed', '--direct-desktop']), \
                    patch.dict(MIC['main'].__globals__, Releases=Mock(return_value=release),
                               verification_root=lambda _: base, sync_playwright=nullcontext), \
                    patch.dict(AUDIO['LOCK'], build_fixture=lambda _: ('fixture', None)), \
                    patch.dict(AUDIO, LAUNCH=launch), patch.object(runpy, 'run_path', return_value={'check_release': Mock()}), \
                    patch('subprocess.Popen') as spawn, redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                MIC['main']()
            spawn.assert_not_called()
            release.validate.assert_called_once_with('sealed')
            options = launch.call_args.kwargs
            self.assertFalse(options['remote'])
            self.assertIn('--direct-desktop', options['extra_args'])
            self.assertEqual(options['launcher'][-4:], ['launch', '--bundle', 'sealed', '--'])
            report, = base.glob('remote-microphone-*/result.json')
            result = json.loads(report.read_text())
            self.assertFalse(result['passed'] or result['installed_bundle']['sealed_after_run'])
            self.assertEqual(result['error']['kind'], 'RuntimeError')
            self.assertNotIn('private-link', report.read_text())

    def test_direct_uses_2x_and_follows_the_viewport(self):
        flags = MIC['session_flags']
        for options in (DIRECT, [*DIRECT, *SHARED, '--firefox-executable', __file__]):
            args = MIC['parse_args'](options)
            self.assertEqual(args.dpr, 2)
            with patch.dict(flags.__globals__, supports_remote_fixed_size=None):
                self.assertEqual(flags(args, 'release', 'locker', None), [
                    '--profile', 'release', '--with-remote-audio', '--with-remote-microphone',
                    '--session-locker', 'locker', '--direct-desktop'])

    def test_legacy_launch_and_shaping_are_preserved(self):
        flags = MIC['session_flags']
        for options, scale in (([], 1), ([*BUNDLE, *SHARED, '--expect-automatic'], 1),
                               ([*BUNDLE, *SHARED, '--expect-bandwidth', '--firefox-executable', 'unused',
                                 '--dpr', '2', '--resize-bits-per-second', '3000000'], 2)):
            args = MIC['parse_args'](options)
            self.assertEqual(args.dpr, scale)
            self.assertFalse(args.direct_desktop)
            for fixed in (True, False):
                with patch.dict(flags.__globals__, supports_remote_fixed_size=lambda _: fixed):
                    actual = flags(args, 'release', 'locker', None)
                    self.assertEqual('--remote-fixed-size' in actual, fixed)
                    self.assertNotIn('--direct-desktop', actual)

    def test_unsupported_modes_fail_before_startup(self):
        for options in (['--direct-desktop'], [*DIRECT, '--dpr', '1'],
                        [*DIRECT, '--degrade-desktop'], [*DIRECT, '--bandwidth-saving'],
                        [*DIRECT, *SHARED, '--expect-automatic'], [*DIRECT, *SHARED, '--expect-bandwidth'],
                        [*DIRECT, '--system-firefox-executable', 'unused'], [*DIRECT, '--shape-desktop'],
                        [*DIRECT, *SHARED, '--native-tab-visibility', '--firefox-executable', __file__]):
            with self.subTest(options=options), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                MIC['parse_args'](options)
            self.assertEqual(error.exception.code, 2)


class MicrophoneCaptureTests(unittest.TestCase):
    def setUp(self):
        self.current = dict(lease_generation=3)
        self.desk = SimpleNamespace(direct=dict(connections=[self.current], browser=dict(pid=70)),
                                    speaker=object(), leases=['private'], measurement=Mock(), errors=[])
        self.sources = [dict(name=MIC['MICROPHONE_SOURCE'], index=3)]
        self.stream = dict(source=3, properties={'application.process.id': '71'})

    def capture(self, streams, parent_pid):
        query = Mock(side_effect=[self.sources, streams])
        with patch.dict(AUDIO, audio_call=query, direct_connection=lambda _: self.current), \
                patch.object(Path, 'read_text', return_value=f'71 (audio child) S {parent_pid} 7'):
            MIC['check_direct_capture'](self.desk)

    def test_each_lease_needs_a_browser_recording(self):
        self.capture([self.stream], 70)
        self.desk.leases.append('reconnected')
        self.current = dict(lease_generation=4)
        self.desk.direct['connections'].append(self.current)
        with patch.dict(AUDIO, direct_connection=lambda _: self.current):
            with self.assertRaises(AssertionError):
                MIC['check_direct_connections'](self.desk, 2)
            self.capture([self.stream], 70)
            MIC['check_direct_connections'](self.desk, 2)
            self.desk.measurement.close.assert_called_once()
            self.assertEqual(self.desk.direct['recordings'][-1], dict(connection=2, stream_pid=71))
            self.assertNotIn('private', json.dumps(self.desk.direct))
            self.desk.leases[1] = self.desk.leases[0]
            with self.assertRaises(AssertionError):
                MIC['check_direct_connections'](self.desk, 2)

    def test_missing_wrong_or_duplicate_recording_cannot_pass(self):
        for streams in ([], [dict(self.stream, source=8)], [self.stream, self.stream]):
            with self.subTest(streams=streams), self.assertRaises(ValueError):
                self.capture(streams, 70)
        with self.assertRaises(AssertionError):
            self.capture([self.stream], 1)
        self.assertNotIn('recordings', self.desk.direct)

    def test_changed_connection_is_rejected_before_sampling(self):
        with patch.dict(AUDIO, direct_connection=lambda _: dict(lease_generation=4), audio_call=None), \
                self.assertRaises(AssertionError):
            MIC['check_direct_capture'](self.desk)

    def test_legacy_capture_has_no_additional_runtime_dependencies(self):
        self.desk.direct = None
        with patch.dict(AUDIO, audio_call=None, direct_connection=None):
            MIC['check_direct_capture'](self.desk)
            MIC['check_direct_connections'](self.desk, 2)


if __name__ == '__main__':
    unittest.main()
