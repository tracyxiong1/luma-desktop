"""Cancellation receipts for file tasks queued behind another window's lock."""
import fcntl
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'files'), str(ROOT/'scripts'), *sys.path]):
    import file_queue
    import task_worker


class QueueCancellation(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.directory = task_worker.secure_dir(self.base/'luma/file-tasks')
        self.batch = str(uuid.uuid4())
        self.request = dict(operation='run_batch', target_id=self.batch, parent_pid=os.getpid())
        folder = dict(name='cancelled', folder=str(self.base), folder_identity=task_worker.identity(self.base))
        file_queue.enqueue(dict(id=self.batch, file_operation='mkdir', items=[folder]), Mock(), self.directory)

    def test_another_window_cancels_while_the_worker_waits_for_the_lock(self):
        try:
            from PySide6.QtCore import QCoreApplication, QObject, QTimer
        except ImportError:
            self.skipTest('Requires the Files Qt runtime')
        with patch.object(sys, 'path', [str(ROOT/'files'), str(ROOT/'scripts'), *sys.path]):
            from tasks import FileTasks

        app = QCoreApplication.instance() or QCoreApplication([])
        windows = [QObject(), QObject()]
        for window in windows:
            window.navigationRevision = '1'
            window.refresh = Mock()
        with patch.object(QTimer, 'singleShot'):  # No unrelated startup history queries.
            owner, peer = [FileTasks(window, None) for window in windows]
        with patch.dict(os.environ, XDG_STATE_HOME=str(self.base)), (self.directory/'.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            owner.begin_operation('mkdir', self.batch)
            owner.launch(self.request)
            worker = owner.process
            self.assertTrue(worker.waitForStarted(5000))
            if worker.bytesToWrite():
                self.assertTrue(worker.waitForBytesWritten(5000))
            # The runner reserves its own dispatch slot before attempting the lock.
            deadline = time.monotonic() + 5
            with file_queue.connect(self.directory) as db:
                while not db.execute('SELECT 1 FROM dispatch WHERE batch=? AND pid=?',
                                     (self.batch, worker.processId())).fetchone():
                    self.assertLess(time.monotonic(), deadline, 'Worker never reserved the queued batch')
                    time.sleep(.01)
            peer.reloadQueue()
            self.assertTrue(next(iter(peer._sidecars)).waitForFinished(5000))
            peer.cancelBatch(self.batch)
            self.assertTrue(next(iter(peer._sidecars)).waitForFinished(5000))
            self.assertTrue(worker.waitForFinished(5000))
            app.processEvents()
            self.assertEqual(owner.operation_state(), dict(operation=None, result=dict(
                id=self.batch, operation='mkdir', status='error', code='cancelled')))
            self.assertEqual(peer.operation_state(), dict(operation=None, result=None))
            self.assertFalse((self.base/'cancelled').exists())

    def test_cancellation_after_dispatch_before_the_first_item(self):
        channel = Mock()
        with (self.directory/'.lock').open('a') as lock:
            self.assertTrue(file_queue.wait_for_dispatch(self.request, channel, self.directory, lock))
            file_queue.cancel(self.request, Mock(), self.directory)
            file_queue.run(self.request, channel, self.directory)
        self.assert_cancelled(channel)

    def test_local_cancel_arrives_after_the_peer_already_cancelled(self):
        channel = Mock()
        channel.poll.side_effect = task_worker.Cancelled
        file_queue.cancel(self.request, Mock(), self.directory)
        with (self.directory/'.lock').open('a') as lock:
            self.assertFalse(file_queue.wait_for_dispatch(self.request, channel, self.directory, lock))
        self.assert_cancelled(channel)

    def assert_cancelled(self, channel):
        channel.emit.assert_called_once()
        receipt = channel.emit.call_args.kwargs
        self.assertEqual(receipt['event'], 'batch')
        self.assertEqual(receipt['batch']['id'], self.batch)
        self.assertEqual(receipt['batch']['state'], 'cancelled')
        self.assertIsNone(receipt['batch']['dispatch_order'])
        self.assertEqual(receipt['batch']['counts'], {'cancelled': 1})
        self.assertFalse((self.base/'cancelled').exists())
