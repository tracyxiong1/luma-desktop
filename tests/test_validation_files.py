from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from validation_files import gtk_drag_finished


def sample(started, finished, reads):
    return dict(file_drags_started=started, file_drags_finished=finished, file_drag_reads=reads)


class GtkDragTests(unittest.TestCase):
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


if __name__ == '__main__':
    unittest.main()
