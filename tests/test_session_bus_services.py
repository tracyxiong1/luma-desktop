"""No sockets or running daemon needed for these supervisor boundary checks."""
import os
from pathlib import Path
import signal
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    import session_bus_services as services
    from session_profile import SessionProfile

SECOND = 1_000_000_000


class PrivateBusServices(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        profile = SessionProfile(self.base/'profile')
        self.addCleanup(profile.close)
        self.path = profile.path/'data/dbus-1/services'
        self.path.mkdir(parents=True)
        self.watch = services.ServiceFallback(profile.directory)
        self.bus = Mock(pid=9001)
        self.bus.poll.return_value = None
        self.pidfd = self.enterContext(patch.object(os, 'pidfd_open', side_effect=lambda _: os.dup(profile.fd)))
        self.send = self.enterContext(patch.object(signal, 'pidfd_send_signal'))
        self.inotify = self.enterContext(patch.object(services, 'has_inotify', return_value=False))

    def publish(self, name):
        temporary = self.path/'candidate.tmp'
        temporary.write_text('fixture')
        temporary.replace(self.path/(name+'.service'))

    def test_healthy_daemon_never_needs_periodic_work(self):
        self.publish('new')
        self.inotify.return_value = True
        with patch.object(services, 'service_stamp', side_effect=AssertionError):
            self.assertFalse(self.watch.tick(self.bus, SECOND))
        self.send.assert_not_called()
        self.pidfd.assert_not_called()

    def test_startup_gap_burst_delete_and_unchanged_directory(self):
        self.publish('startup')
        self.assertTrue(self.watch.tick(self.bus, SECOND))
        self.pidfd.assert_called_once_with(self.bus.pid)
        handle, sig = self.send.call_args.args
        self.assertEqual(sig, signal.SIGHUP)
        with self.assertRaises(OSError):
            os.fstat(handle)
        for i in range(3):
            self.publish(str(i))
            self.assertTrue(self.watch.tick(self.bus, SECOND+i))
        self.assertEqual(self.send.call_count, 1)
        self.assertTrue(self.watch.tick(self.bus, 2*SECOND))
        self.assertEqual(self.send.call_count, 2)
        (self.path/'2.service').unlink()
        self.assertTrue(self.watch.tick(self.bus, 3*SECOND))
        self.assertEqual(self.send.call_count, 3)
        (self.base/'other.service').touch()
        self.assertTrue(self.watch.tick(self.bus, 4*SECOND))
        self.assertEqual(self.send.call_count, 3)

    def test_late_initial_watch_avoids_unnecessary_reload(self):
        self.assertTrue(self.watch.tick(self.bus, 0))
        self.inotify.return_value = True
        self.publish('start')
        self.assertFalse(self.watch.tick(self.bus, SECOND))
        self.pidfd.assert_not_called()
        self.send.assert_not_called()

    def test_watch_recovers_on_refresh(self):
        self.publish('start')
        self.assertTrue(self.watch.tick(self.bus, 0))
        self.inotify.return_value = True
        self.assertFalse(self.watch.tick(self.bus, SECOND))
        self.assertEqual(self.send.call_count, 1)

    def test_no_signal_after_daemon_loss(self):
        self.publish('start')
        self.bus.poll.return_value = -signal.SIGKILL
        self.watch.tick(self.bus, 0)
        self.pidfd.assert_not_called()
        self.send.assert_not_called()

    def test_errors_retry_without_busy_loop(self):
        self.publish('first')
        self.send.side_effect = [ProcessLookupError(), None]
        self.assertTrue(self.watch.tick(self.bus, 0))
        self.assertTrue(self.watch.tick(self.bus, SECOND-1))
        self.assertEqual(self.send.call_count, 1)
        self.assertTrue(self.watch.tick(self.bus, SECOND))
        self.assertEqual(self.send.call_count, 2)

    def test_neither_directory_nor_parent_symlinks_are_followed(self):
        other = self.base/'outside'
        other.mkdir()
        self.path.rmdir()
        self.path.symlink_to(other, target_is_directory=True)
        self.assertTrue(self.watch.tick(self.bus, 0))
        self.path.unlink()
        self.path.parent.rmdir()
        self.path.parent.symlink_to(other, target_is_directory=True)
        (other/'services').mkdir()
        self.assertTrue(self.watch.tick(self.bus, SECOND))
        self.send.assert_not_called()

    def test_missing_service_directory_is_a_change(self):
        self.path.rmdir()
        self.assertTrue(self.watch.tick(self.bus, SECOND))
        self.assertTrue(self.watch.tick(self.bus, 2*SECOND))
        self.assertEqual(self.send.call_count, 1)
        self.path.mkdir()
        self.assertTrue(self.watch.tick(self.bus, 3*SECOND))
        self.assertEqual(self.send.call_count, 2)


if __name__ == '__main__':
    unittest.main()
