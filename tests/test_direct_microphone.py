"""Check microphone verification without starting a desktop, browser or sound server."""
from array import array
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from collections import deque
import io
import json
import math
import os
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
    import validation_duplex as duplex
    from microphone_recovery import _gateway_interval, trace_frames, check_windows
AUDIO = MIC['AUDIO']
BUNDLE = ['--installed-bundle', 'store', 'sealed']
DIRECT = [*BUNDLE, '--direct-desktop']
SHARED = ['--shape-desktop', '--shared-link', '--bits-per-second', '2000000']


class InstallationCheckTests(unittest.TestCase):
    def test_original_failure_survives_teardown_and_revalidation(self):
        expected = (Path('product'), {'commit': 'one'})
        for same in (True, False):
            with self.subTest(same=same):
                result = {'installed_bundle': {'name': 'sealed', 'sealed_after_run': False}}
                releases = Mock()
                releases.validate.side_effect = [expected if same else ValueError('private fixture path')]
                with self.assertRaisesRegex(AssertionError, 'dropped frames'):
                    with MIC['check_installation_on_exit'](result, releases, expected):
                        releases.validate.assert_not_called()
                        raise AssertionError('dropped frames')
                releases.validate.assert_called_once_with('sealed')
                self.assertEqual(result['installed_bundle']['sealed_after_run'], same)
                self.assertNotIn('private fixture path', str(result))
                if not same:
                    self.assertEqual(result['installed_bundle']['validation_error'], 'ValueError')

    def test_modified_or_inaccessible_installation_cannot_pass(self):
        expected = (Path('product'), {'commit': 'one'})
        for observed in ((Path('other'), expected[1]), (expected[0], {'commit': 'two'}), OSError()):
            with self.subTest(observed=observed):
                result = {'installed_bundle': {'name': 'sealed', 'sealed_after_run': False}}
                releases = Mock()
                releases.validate.side_effect = [observed]
                with self.assertRaisesRegex(AssertionError, 'revalidation'):
                    with MIC['check_installation_on_exit'](result, releases, expected):
                        pass
                self.assertFalse(result['installed_bundle']['sealed_after_run'])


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
            with trace_frames(control, report):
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
                with trace_frames(control, report):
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
        with trace_frames(control, report):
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
    def test_queue_tracing_is_opt_in_and_requires_a_shared_link(self):
        trace = '--trace-microphone-queue'
        self.assertFalse(MIC['parse_args'](SHARED).trace_microphone_queue)
        for options in (SHARED, [*DIRECT, *SHARED, '--recording-overview']):
            self.assertTrue(MIC['parse_args']([*options, trace]).trace_microphone_queue)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            MIC['parse_args'](['--shape-desktop', '--bits-per-second', '2000000', trace])

    def test_recording_overview_requires_shared_desktop_traffic(self):
        overview = ['--recording-overview']
        self.assertFalse(MIC['parse_args'](SHARED).recording_overview)
        for options in (SHARED, [*DIRECT, *SHARED]):
            self.assertTrue(MIC['parse_args']([*options, *overview]).recording_overview)
        for options in ([], ['--bits-per-second', '2000000'], ['--shape-desktop', '--bits-per-second', '2000000']):
            with self.subTest(options=options), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                MIC['parse_args']([*options, *overview])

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
            self.assertEqual(release.validate.call_args_list, [call('sealed'), call('sealed')])
            options = launch.call_args.kwargs
            self.assertFalse(options['remote'])
            self.assertIn('--direct-desktop', options['extra_args'])
            self.assertEqual(options['launcher'][-4:], ['launch', '--bundle', 'sealed', '--'])
            report, = base.glob('remote-microphone-*/result.json')
            result = json.loads(report.read_text())
            self.assertFalse(result['passed'])
            self.assertTrue(result['installed_bundle']['sealed_after_run'])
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


class DuplexFixture(unittest.TestCase):
    def setUp(self):
        self.desk = Mock(leases=['first'], direct=None)
        self.page = self.desk.page
        self.requests = 1
        self.page.evaluate.side_effect = lambda key: self.requests if key == 'micRequests' else 'live'
        self.owner = dict(phase='active', source_epoch=5, owner_generation=2, lease_generation=8,
                          browser_lease='first', terminal_count=7, expected_terminal=8)
        self.new = dict(self.owner, lease_generation=9, browser_lease='next', terminal_count=8, expected_terminal=9)
        self.desk.owner.return_value = self.owner
        self.writer, self.monitor = Mock(return_value=True), Mock(return_value=True)
        self.source, self.remote = Mock(), Mock()
        self.source.client_environment.return_value = self.remote.client_environment.return_value = {}
        log = SimpleNamespace(name=Path(self.enterContext(TemporaryDirectory()))/'recording.log')
        self.command = Mock()
        helpers = dict(AUDIO, command=self.command, remote_capture=self.monitor, wait_for_stereo=Mock())
        self.probe = duplex.DuplexCheck(self.desk, self.source, self.remote, log, self.writer, helpers)
        self.audio = Mock(url='http://fixture/audio', post_data_json={'lease': 'first'})
        self.socket = Mock(url='ws://fixture/microphone?lease=first')
        self.socket.is_closed.return_value = False
        self.handlers = {name: fn for name, fn in (c.args for c in self.page.on.call_args_list)}
        self.handlers['request'](self.audio)
        self.handlers['websocket'](self.socket)
        self.probe.playbacks = 1
        self.prefix = b''
        self.process = Mock()
        self.process.poll.return_value = None
        self.recorder = self.enterContext(patch.object(duplex, 'owned_process', return_value=nullcontext(self.process)))
        self.enterContext(patch.object(duplex, 'wait', self.fill))

    def fill(self, check, description, timeout=None):
        # Write into the same files as the external PCM monitors would.
        for event in self.recorder.call_args_list:
            pcm = event.kwargs['stdout']
            if not pcm.closed:
                channels = 1 if '--channels=1' in event.args[0] else 2
                os.write(pcm.fileno(), self.prefix + bytes(3 * duplex.WINDOW * channels * 2))
        self.assertTrue(check(), description)


class DuplexRetirementTests(DuplexFixture):
    def test_optional_both_desktops_without_bypassing_the_shaped_scenario(self):
        self.assertFalse(MIC['parse_args']([]).duplex_retirement)
        for options in ([], DIRECT):
            self.assertTrue(MIC['parse_args']([*options, '--duplex-retirement']).duplex_retirement)
            args = MIC['parse_args']([*options, '--duplex-retirement', '--duplex-live-reference'])
            self.assertTrue(args.duplex_live_reference)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            MIC['parse_args'](['--duplex-live-reference'])
        for options in (SHARED, ['--one-way-delay-ms', '1']):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                MIC['parse_args']([*options, '--duplex-retirement'])

    def test_optional_repeat_playback_requires_unshaped_duplex(self):
        self.assertEqual(MIC['parse_args'](['--duplex-retirement']).duplex_repeat_playback, 0)
        for options in ([], DIRECT):
            args = MIC['parse_args']([*options, '--duplex-retirement', '--duplex-repeat-playback'])
            self.assertEqual(args.duplex_repeat_playback, 6)
        for options in ([], ['--duplex-retirement', '--one-way-delay-ms', '1']):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                MIC['parse_args']([*options, '--duplex-repeat-playback'])

    def test_repeat_needs_a_stopped_microphone_and_a_fresh_playback_request(self):
        with self.assertRaises(AssertionError):
            self.probe.repeat_playback()
        self.desk.button.click.assert_not_called()
        self.socket.is_closed.return_value = True
        self.writer.return_value = False
        self.desk.button.click.side_effect = self.retire

        def start():
            self.assertFalse(self.monitor.return_value)
            self.audio = Mock(url=self.audio.url, post_data_json={'lease': 'first'})
            self.handlers['request'](self.audio)
            self.monitor.return_value = True

        self.desk.start.side_effect = start
        for _ in range(2):
            self.probe.repeat_playback()
        self.assertEqual([r['channel'] for r in self.probe.restarts], ['speaker', 'speaker'])
        self.assertEqual(self.probe.playbacks, 3)
        self.assertEqual(self.probe.captures, 1)
        self.assertIs(self.probe.channels()[0], self.audio)

    def test_repeat_rejects_sound_before_the_new_click(self):
        self.socket.is_closed.return_value = True
        self.writer.return_value = False
        self.desk.button.click.side_effect = self.retire
        self.prefix = b'\x14\0'
        with self.assertRaisesRegex(AssertionError, 'before consent'):
            self.probe.repeat_playback()
        self.desk.start.assert_not_called()

    def test_active_channels_must_both_match_the_current_lease(self):
        self.assertEqual(self.probe.active(), self.owner)
        for target, changes in ((self.audio, dict(post_data_json={'lease': 'former'})),
                                (self.socket, dict(url='ws://fixture/microphone?lease=former'))):
            with patch.multiple(target, **changes), self.assertRaises(AssertionError):
                self.probe.active()
        self.page.evaluate.side_effect = None
        self.page.evaluate.return_value = 2
        with self.assertRaises(AssertionError):
            self.probe.check_clicks()

    def retire(self, event='requestfinished'):
        self.socket.is_closed.return_value = True
        self.handlers[event](self.audio)
        self.monitor.return_value = self.writer.return_value = False

    def test_lock_waits_for_both_old_channels_and_rejects_a_new_unsolicited_playback(self):
        self.monitor.return_value = self.writer.return_value = False
        with self.assertRaises(AssertionError):
            self.probe.retired(self.owner, reconnect=False)
        self.socket.is_closed.return_value = True
        with self.assertRaises(AssertionError):
            self.probe.retired(self.owner, reconnect=False)
        self.retire()
        self.assertEqual(self.probe.retired(self.owner, reconnect=False)['terminal_count'], 7)
        self.handlers['request'](self.audio)
        with self.assertRaises(AssertionError):
            self.probe.check_clicks()

    def test_reconnect_needs_a_new_grant_after_exactly_one_terminal(self):
        self.retire('requestfailed')
        self.desk.leases.append('next')
        self.desk.owner.return_value = self.new
        self.assertEqual(self.probe.retired(self.owner, reconnect=True)['lease_generation'], 9)
        for change in (dict(browser_lease='first'), dict(lease_generation=8), dict(terminal_count=7),
                       dict(expected_terminal=10), dict(owner_generation=3), dict(source_epoch=6)):
            self.desk.owner.return_value = dict(self.new, **change)
            with self.subTest(change=change), self.assertRaises(AssertionError):
                self.probe.retired(self.owner, reconnect=True)

    def test_residual_audio_cannot_wait_for_a_later_silent_window(self):
        self.retire()
        self.prefix = b'\x14\0'
        for observe in (self.probe.microphone_silent, self.probe.speaker_silent):
            with self.assertRaisesRegex(AssertionError, 'before consent'):
                observe()
        self.prefix = b''
        with patch.dict(self.probe.audio, tone_powers=lambda data: [[0, 0], [0, 40]]), \
                self.assertRaisesRegex(AssertionError, 'desktop tone'):
            self.probe.speaker_silent()

    def test_noisy_first_window_reports_frame_offsets_without_pcm(self):
        self.desk.direct = {}
        self.retire()
        self.prefix = array('h', [0, 19, 0, -20, 32, -35, 17, 0, -21, 1]).tobytes()
        with self.assertRaisesRegex(AssertionError, 'before consent'):
            self.probe.speaker_silent()
        with self.assertRaisesRegex(AssertionError, 'before consent'):
            self.probe.microphone_silent()
        speaker, microphone = self.desk.direct['quiet_windows']
        for report, first, last, count, channel, tone in (
                (speaker, 1, 4, 3, 'speaker', 'desktop'),
                (microphone, 3, 8, 4, 'microphone', 'microphone')):
            self.assertEqual(set(report), {'channel', 'frames', 'peak', 'playbacks', tone,
                                           'first', 'last', 'hot_frames'})
            self.assertEqual((report['channel'], report['peak'], report['frames'], report['playbacks']),
                             (channel, 35, duplex.WINDOW, 1))
            self.assertEqual((report['first'], report['last'], report['hot_frames']), (first, last, count))

    def test_first_window_reports_silence_without_fabricating_an_offset(self):
        self.retire()
        self.probe.speaker_silent()
        self.probe.microphone_silent()
        for index, channel in enumerate(('speaker', 'microphone')):
            report = self.probe.quiet_windows[index]
            self.assertEqual(report['channel'], channel)
            self.assertEqual(report['peak'], 0)
            self.assertNotIn('first', report)

    def test_duplex_drivers_include_the_actual_validator_and_locker(self):
        hashes = MIC['driver_hashes']()
        for filename in ('validation_duplex.py', 'validation.py', 'verify-remote-microphone.py', 'verify-remote-audio.py'):
            self.assertEqual(hashes[filename], AUDIO['digest'](SCRIPTS/filename))
        self.assertEqual(hashes['tests/clients/session-lock.c'], AUDIO['digest'](AUDIO['LOCK']['CLIENT']))


class DuplexRestartTests(DuplexFixture):
    def restart(self, microphone=True, *, wire=duplex.ZERO_FRAME, change=None):
        if microphone:
            self.socket.is_closed.return_value = True
            self.writer.return_value = False
            self.probe.microphone_click()
        else:
            self.handlers['requestfinished'](self.audio)
            self.monitor.return_value = False
            self.probe.playbacks += 1
        with self.probe.silent_restart(microphone=microphone):
            if microphone:
                self.requests += 1
                self.socket = Mock(url=self.socket.url)
                self.socket.is_closed.return_value = False
                self.handlers['websocket'](self.socket)
                self.writer.return_value = True
                if wire is not None:
                    self.socket.on.call_args.args[1](wire)
            else:
                self.audio = Mock(url=self.audio.url, post_data_json={'lease': 'first'})
                self.handlers['request'](self.audio)
                self.monitor.return_value = True
            if change:
                change()
        return self.probe.restarts[-1]

    RESPONSE = (b'HTTP/1.0 200 OK\r\nContent-Type: application/octet-stream\r\n'
                b'Connection: close\r\nPrivate: omit-me\r\n\r\n')
    AUDIO_FRAME = duplex.SILENT_STEREO

    def test_optional_unshaped_playback_relay_requires_duplex(self):
        self.assertFalse(MIC['parse_args']([]).duplex_playback_wire)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            MIC['parse_args'](['--duplex-playback-wire'])
        self.assertTrue(MIC['parse_args']([*DIRECT, '--duplex-retirement',
                                          '--duplex-playback-wire']).duplex_playback_wire)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            MIC['parse_args']([*DIRECT, '--duplex-retirement', '--duplex-playback-wire',
                               '--one-way-delay-ms', '1'])

    def test_playback_observer_accepts_fragmented_stereo_and_ignores_retired_readers(self):
        observer = self.probe.playback_wire = duplex.PlaybackWire()
        self.assertIsNone(observer.attach())
        with observer.window() as previous:
            old = observer.attach()
            old(self.RESPONSE + b'\xff')
        def send():
            new = observer.attach()
            old(b'\x80' * len(self.AUDIO_FRAME))
            new(self.RESPONSE[:-1])
            new(self.RESPONSE[-1:] + self.AUDIO_FRAME[:-3])
            new(self.AUDIO_FRAME[-3:] + self.AUDIO_FRAME)
        report = self.restart(False, change=send)
        self.assertEqual(report['wire']['frames'], 2)
        self.assertEqual(report['wire']['peak'], 0)
        self.assertNotIn('omit-me', json.dumps(report))
        self.assertFalse(previous['frames'])
        self.assertFalse(observer.pending)
        self.assertIsNone(observer.attach())

    def test_playback_wire_rejects_hot_downlink_even_if_both_monitors_report_silence(self):
        observer = self.probe.playback_wire = duplex.PlaybackWire()
        self.desk.direct = {}
        def send():
            callback = observer.attach()
            callback(self.RESPONSE + self.AUDIO_FRAME + b'\xa1')
            callback(b'\xd2' + self.AUDIO_FRAME[2:])
        with self.assertRaisesRegex(AssertionError, 'unexpected playback samples'):
            self.restart(False, change=send)
        record, = self.desk.direct['restart_observations']
        self.assertEqual(record['wire']['peak'], 11615)
        self.assertEqual(record['wire']['first_hot_frame'], 2)
        self.assertEqual(record['wire']['last_hot_frame'], 2)
        self.assertLessEqual(record['wire']['first_frame_ns'], record['wire']['first_hot_ns'])
        self.assertEqual(record['wire']['last_frame_ns'], record['wire']['first_hot_ns'])
        self.assertEqual(record['peak'], 0)
        self.assertEqual(record['sent']['peak'], 0)

    def test_playback_wire_requires_one_complete_valid_response(self):
        observer = self.probe.playback_wire = duplex.PlaybackWire()
        for header in (self.RESPONSE.replace(b'200', b'409'), self.RESPONSE.replace(
                b'Connection: close', b'Transfer-Encoding: chunked'), b'x'*65537):
            with observer.window() as stats:
                observer.attach()(header + self.AUDIO_FRAME)
                self.assertTrue(stats['invalid'])
                self.assertEqual(stats['frames'], 0)
        with self.assertRaisesRegex(AssertionError, 'malformed playback'):
            self.restart(False, change=lambda: observer.attach()(self.RESPONSE + self.AUDIO_FRAME[:-1]))
        self.assertIsNone(observer.active)
        with observer.window() as stats:
            callback = observer.attach()
            observer.attach()
            callback(self.RESPONSE + self.AUDIO_FRAME)
            self.assertEqual(stats['requests'], 2)
            self.assertEqual(stats['frames'], 0)

    def test_reference_tracks_the_live_request_instead_of_a_playback_count(self):
        report = self.restart()
        self.assertTrue(report['playback_muted'])
        self.assertEqual(report['wire'], dict(frames=1, peak=0, tone=0))
        self.assertEqual(self.command.call_args_list, [
            call(self.source, 'set-sink-mute', duplex.MICROPHONE_SINK, '1'),
            call(self.remote, 'set-sink-mute', duplex.SINK, '1'),
            call(self.remote, 'set-sink-mute', duplex.SINK, '0'),
            call(self.source, 'set-sink-mute', duplex.MICROPHONE_SINK, '0')])
        self.socket.remove_listener.assert_called_once_with(*self.socket.on.call_args.args)
        self.handlers['requestfailed'](self.audio)
        self.monitor.return_value = False
        self.assertFalse(self.restart()['playback_muted'])
        self.assertEqual(self.command.call_count, 6)
        self.assertTrue(all(event.kwargs['stdout'].closed for event in self.recorder.call_args_list))

    def test_live_reference_control_still_rejects_the_575_peak_even_without_the_617_hz_tone(self):
        self.desk.direct = {}
        self.probe.live_reference = True
        with self.assertRaisesRegex(AssertionError, 'wire'):
            self.restart(wire=b'\x3f\x02' + duplex.ZERO_FRAME[2:])
        report, = self.desk.direct['restart_observations']
        self.assertEqual((report['sent']['peak'], report['peak'], report['wire']['peak']), (0, 0, 575))
        self.assertFalse(report['playback_muted'])
        self.assertEqual(self.command.call_count, 2)

    def test_both_monitors_cover_the_click_and_reject_one_nonzero_sample_at_the_limit(self):
        self.desk.direct = {}
        for microphone in (True, False):
            for offset in (-2, -1):
                with self.subTest(microphone=microphone, offset=offset):
                    def inject():
                        fd = self.recorder.call_args_list[offset].kwargs['stdout'].fileno()
                        os.write(fd, b'\xec\xff' + bytes(2))
                    message = 'signal source' if offset == -2 else 'non-silent output'
                    with self.assertRaisesRegex(AssertionError, message):
                        self.restart(microphone, change=inject)
                    report = self.desk.direct['restart_observations'][-1]
                    point = report['sent'] if offset == -2 else report
                    self.assertEqual((point['before_peak'], point['starting_peak'], point['ready_peak']), (0, 20, 0))
                    self.assertEqual(point['peak_frame'], point['before'])
                    self.assertEqual('peak_window' in point, not microphone and offset == -1)
                    self.assertEqual(point['first'], point['before'])
                    self.assertEqual(point['first'], point['last'])
                    self.assertLess(point['last'], point['ready'])
                    self.assertEqual(self.command.call_args.args[-1], '0')
                    self.assertIsNone(self.probe.observe_wire)
        self.assertFalse(self.probe.restarts)

    def test_muted_restart_failure_preserves_both_reference_levels_without_audio(self):
        self.desk.direct = {}
        samples = array('h', (round(11000*math.sin(math.tau*hz*i/duplex.RATE))
                              for i in range(duplex.WINDOW) for hz in (440, 617)))
        samples[duplex.WINDOW+1] = -11615
        def inject():
            os.write(self.recorder.call_args_list[-1].kwargs['stdout'].fileno(), samples.tobytes())
        with self.assertRaisesRegex(AssertionError, 'non-silent output'):
            self.restart(False, change=inject)
        report, = self.desk.direct['restart_observations']
        self.assertEqual(report['starting_peak'], 11615)
        window = report['peak_window']
        self.assertEqual((window['start'], window['frames']), (report['before'], duplex.WINDOW))
        self.assertGreater(window['desktop'][0][0], 10000)
        self.assertLess(window['desktop'][1][0], 300)
        self.assertGreater(window['microphone'][1], 10000)
        self.assertLess(window['microphone'][0], 300)
        json.dumps(report)

    def test_peak_window_includes_first_and_last_frames_even_with_no_click_samples(self):
        before = duplex.WINDOW
        end = before + 3*duplex.WINDOW
        for frame, start, levels in ((0, 0, (20, 0, 0)), (end-1, end-duplex.WINDOW, (0, 0, 20))):
            samples = array('h', [0]) * (2*end)
            samples[2*frame+1] = -20
            monitor = SimpleNamespace(width=4, read=lambda _: samples)
            report = duplex.Monitor.summary(monitor, end, before, stereo_tones=AUDIO['tone_powers'])
            self.assertEqual(report['peak_frame'], frame)
            self.assertEqual(report['peak_window']['start'], start)
            self.assertEqual((report['before_peak'], report['starting_peak'], report['ready_peak']), levels)

    def test_silence_needs_an_open_transport_and_real_frames(self):
        for frame in (None, b'', b'bad'):
            with self.subTest(frame=frame), self.assertRaisesRegex(AssertionError, 'microphone frames'):
                self.restart(wire=frame)
        with self.assertRaisesRegex(AssertionError, 'playback changed'):
            self.restart(change=lambda: self.handlers['requestfinished'](self.audio))
        with self.assertRaisesRegex(AssertionError, 'microphone changed'):
            self.restart(False, change=lambda: setattr(self.socket.is_closed, 'return_value', True))

    def test_speaker_restart_preserves_the_microphone_and_needs_the_desktop_monitor(self):
        self.assertEqual(self.restart(False)['channel'], 'speaker')
        with self.assertRaises(AssertionError):
            self.restart(False, change=lambda: setattr(self.monitor, 'return_value', False))
        self.assertEqual(len(self.probe.restarts), 1)

    def test_failed_monitor_restores_both_sinks_before_the_click(self):
        self.process.poll.return_value = 1
        with self.assertRaisesRegex(AssertionError, 'monitor exited'):
            self.restart()
        self.assertEqual([c.args[-1] for c in self.command.call_args_list], ['1', '1', '0', '0'])
        self.assertFalse(self.probe.restarts)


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
