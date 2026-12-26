"""Exercise the file search worker through a transient inotify shortage."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    import file_search_worker as worker


class FileSearchWatch(unittest.TestCase):
    def test_same_worker_polls_then_listens_on_replaced_directory(self):
        with TemporaryDirectory() as temporary:
            home = Path(temporary).resolve()
            root = home/'Documents'
            child = root/'folder'
            child.mkdir(parents=True)
            (child/'hit-old').touch()
            reader, writer = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
            self.addCleanup(os.close, reader)
            self.addCleanup(os.close, writer)
            libc = Mock()
            libc.prctl.return_value = 0
            libc.inotify_init1.side_effect = [-1, -1, reader]
            now = 0

            def add_watch(fd, path, mask):
                self.assertEqual(fd, reader)
                return {root: 7, child: 8}[Path(os.fsdecode(path)).resolve()]

            libc.inotify_add_watch.side_effect = add_watch

            def wakeups():
                nonlocal now
                yield [0]
                (child/'hit-old').rename(child/'hit-poll')
                now += 5
                yield []
                child.rename(home/'retired')
                child.mkdir()
                (child/'hit-restored').touch()
                now += 5
                yield []
                (child/'hit-live').touch()
                os.write(writer, worker.EVENT.pack(8, 0x100, 0, 0))  # IN_CREATE
                yield [reader]
                now += 5
                yield []
                yield [0]

            events = wakeups()

            def wait(reads, writes, errors, timeout):
                self.assertEqual(reads, [0] if now < 10 else [0, reader])
                self.assertIn(timeout, (0, 5))
                return next(events), [], []

            commands = iter((b'{"id":1,"query":"hit"}\n', b''))
            read = os.read
            argv = ['file_search_worker.py', str(os.getppid()), str(home), 'names', str(root)]
            with (patch.object(sys, 'argv', argv), patch.object(worker.resource, 'setrlimit'),
                  patch.object(worker.ctypes, 'CDLL', return_value=libc), patch.object(os, 'set_blocking'),
                  patch.object(os, 'read', side_effect=lambda fd, n: next(commands) if fd == 0 else read(fd, n)),
                  patch.object(worker.time, 'monotonic', side_effect=lambda: now),
                  patch.object(worker.select, 'select', side_effect=wait), redirect_stdout(StringIO()) as output):
                self.assertEqual(worker.main(), 0)
            rows = [json.loads(line)['rows'] for line in output.getvalue().splitlines()]
            self.assertEqual([[row['name'] for row in batch] for batch in rows],
                             [['hit-old'], ['hit-poll'], ['hit-restored'], ['hit-live', 'hit-restored']])
            self.assertEqual(libc.inotify_init1.call_count, 3)
