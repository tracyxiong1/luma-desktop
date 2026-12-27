from pathlib import Path
import signal
import sys
import unittest
from unittest.mock import MagicMock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from validation_files import (collect_drag_frames, confirmed_x11_copy, gtk_drag_finished, pause_files_for_drag,
                              press_gtk_source, reveal_drop_tab)


class DropTab(unittest.TestCase):
    def setUp(self):
        self.strip = dict(x=88, y=4, width=172, height=36)
        self.tab = dict(x=204, y=4, width=112, height=36)
        self.ui = dict(tabs=self.strip, tabTargets=[dict(index=1, geometry=self.tab)])

    def test_two_tiled_tabs_aim_between_the_control_and_the_clip(self):
        wheel = MagicMock()
        self.assertEqual(reveal_drop_tab(lambda: self.ui, 1, wheel), dict(x=204, y=4, width=56, height=36))
        wheel.assert_not_called()

    def test_restore_hidden_tabs_from_either_end(self):
        for x, delta, button, expected in ((436, -108, 5, 220), (-160, 108, 4, 88)):
            self.tab['x'] = x
            wheel = MagicMock(side_effect=lambda *_: self.tab.update(x=self.tab['x'] + delta))
            box = reveal_drop_tab(lambda: self.ui, 1, wheel)
            self.assertEqual(wheel.call_args_list, [call(self.strip, button)] * 2)
            self.assertEqual(box['x'], expected)
            self.assertGreaterEqual(box['width'], 8)
            self.assertLessEqual(box['x'] + box['width'], 260)

    def test_repeated_wheel_positions_cannot_select_an_unrelated_control(self):
        self.tab['x'] = 260

        def overshoot(*args):
            self.tab['x'] = -112 if self.tab['x'] == 260 else 260

        with self.assertRaisesRegex(AssertionError, 'cannot be exposed'):
            reveal_drop_tab(lambda: self.ui, 1, overshoot)


class DropFrames(unittest.TestCase):
    def test_overlapping_snapshots_and_evictions_are_explicit(self):
        result = {}

        def sample(*indices, generation=13):
            collect_drag_frames(result, dict(
                enabled=True, generation=generation, total=indices[-1],
                samples=[dict(index=i, start_us=50*i, bind_render_us=3, submit_us=2,
                              post_submit_us=1, total_us=6, render={'ignored': True}) for i in indices]))

        sample(1, 2)
        sample(2, 3)
        sample(6, 7)
        self.assertEqual([s['index'] for s in result['samples']], [1, 2, 3, 6, 7])
        self.assertNotIn('render', result['samples'][0])
        self.assertEqual(result['missing'], [[4, 5]])
        with self.assertRaises(AssertionError):
            sample(7, generation=14)
        with self.assertRaises(AssertionError):
            sample(4, 5)


def sample(started, finished, reads):
    return dict(file_drags_started=started, file_drags_finished=finished, file_drag_reads=reads)


class GtkDragTests(unittest.TestCase):
    def test_gtk_source_requires_a_new_press_before_motion(self):
        send = MagicMock()
        probe = MagicMock(side_effect=[dict(file_drag_presses=n) for n in (3, 3, 4)])
        with patch('validation.time.sleep') as pause:
            press_gtk_source(send, (10, 15), probe)
        send.assert_called_once_with('mousemove', 10, 15, 'mousedown', 1)
        pause.assert_called_once()
        self.assertEqual(probe.call_count, 3)

    def test_gtk_source_rejects_a_skipped_or_lost_press(self):
        for count in (2, 5):
            send = MagicMock()
            probe = MagicMock(side_effect=[dict(file_drag_presses=3), dict(file_drag_presses=count)])
            with self.subTest(count=count), self.assertRaises(AssertionError):
                press_gtk_source(send, (10, 15), probe)
            send.assert_called_once_with('mousemove', 10, 15, 'mousedown', 1)

    def test_older_gtk_probe_keeps_its_original_gesture(self):
        send = MagicMock()
        probe = MagicMock(return_value={})
        press_gtk_source(send, (10, 15), probe)
        send.assert_called_once_with('mousemove', 10, 15, 'mousedown', 1)
        probe.assert_called_once_with()

    def test_late_drag_end_cannot_finish_the_next_gesture(self):
        previous = sample(1, 0, 1)
        late = sample(2, 1, 1)
        self.assertGreater(late['file_drags_finished'], previous['file_drags_finished'])
        self.assertFalse(gtk_drag_finished(previous, late, delivered=False))
        self.assertTrue(gtk_drag_finished(previous, sample(2, 2, 1), delivered=False))

    def test_each_breadcrumb_drag_waits_for_its_own_source(self):
        previous = sample(0, 0, 0)
        for drag, delivered in enumerate((True, False, False, False, True), 1):
            reads = previous['file_drag_reads'] + int(delivered)
            self.assertFalse(gtk_drag_finished(previous, sample(drag, drag-1, reads), delivered=delivered))
            current = sample(drag, drag, reads)
            self.assertTrue(gtk_drag_finished(previous, current, delivered=delivered))
            previous = current

    def test_unexpected_gestures_and_payload_reads_fail(self):
        for delivered, current in ((False, sample(2, 1, 0)), (False, sample(1, 2, 0)),
                                   (False, sample(1, 1, 1)), (True, sample(1, 1, 0)),
                                   (True, sample(1, 1, 2))):
            with self.subTest(delivered=delivered, current=current), self.assertRaises(AssertionError):
                gtk_drag_finished(sample(0, 0, 0), current, delivered=delivered)


class OutgoingDragTests(unittest.TestCase):
    @patch('validation_files.time.monotonic_ns', return_value=500)
    def test_only_confirm_a_synchronized_copy_at_the_current_target(self, _):
        destination = [917, 365]
        status = dict(copy=True, point=destination, motion_ns=300, sync_ns=450)
        self.assertTrue(confirmed_x11_copy(status, 200, destination))
        for change in (dict(motion_ns=199), dict(sync_ns=550), dict(sync_ns=250),
                       dict(leave_ns=475), dict(copy=False), dict(point=[915, 365])):
            with self.subTest(change=change):
                self.assertFalse(confirmed_x11_copy(status | change, 200, destination))
        self.assertFalse(confirmed_x11_copy({}, 200, destination))

    def test_resume_only_the_held_process_even_on_timeouts(self):
        for stopped in (False, True):
            with self.subTest(stopped=stopped):
                handle = MagicMock()
                handle.fileno.return_value = 91
                with patch('validation_files.os.pidfd_open', return_value=91) as open_pid, \
                     patch('validation_files.os.fdopen') as stream, \
                     patch('validation_files.signal.pidfd_send_signal') as send, \
                     patch('validation_files.wait', side_effect=None if stopped else AssertionError('stop')):
                    stream.return_value.__enter__.return_value = handle
                    with self.assertRaisesRegex(AssertionError, 'cross' if stopped else 'stop'):
                        with pause_files_for_drag(33):
                            raise AssertionError('cross')
                    open_pid.assert_called_once_with(33)
                    self.assertEqual(send.call_args_list, [call(91, signal.SIGSTOP), call(91, signal.SIGCONT)])
                    stream.return_value.__exit__.assert_called_once()


if __name__ == '__main__':
    unittest.main()
