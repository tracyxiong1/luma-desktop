"""Trash contents follow nested changes without rescanning on unrelated mount activity."""
from contextlib import redirect_stdout
from io import BytesIO, StringIO
import os
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'files'), *sys.path]):
    import trash_monitor
    from luma.files.directory import DirectoryWatches
    from luma.files.mounts import read_mounts


class TrashMonitor(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.mount = Path(directory.name)
        self.root = self.mount/('.Trash-'+str(os.getuid()))
        self.watcher = DirectoryWatches()
        self.addCleanup(self.watcher.close)

    def refresh(self, expected, *extra):
        roots = [(self.root, self.mount, False), *extra]
        out = StringIO()
        with patch.object(trash_monitor, 'trash_roots', return_value=roots), redirect_stdout(out):
            added = trash_monitor.refresh(self.watcher)
        self.assertEqual(out.getvalue().strip(), expected)
        return added

    def test_worker_does_not_load_the_files_scanner_or_trash_entries(self):
        before = sys.path.copy()
        with patch.dict(sys.modules, {'scan': None, 'trash_entries': None, 'desktop_package': None}), \
                patch.object(sys, 'path', before.copy()):
            worker = runpy.run_path(str(ROOT/'files/trash_monitor.py'))
            self.assertEqual(sys.path, before)
        self.assertIs(worker['trash_roots'], trash_monitor.trash_roots)
        self.assertIs(worker['private_directory'], trash_monitor.private_directory)

    def test_mount_roots_share_the_scanner_rules(self):
        data = self.mount/'data'
        drive = self.mount/'drive with spaces'
        shared = drive/'.Trash'
        shared.mkdir(mode=0o1700, parents=True)
        escaped = os.fsencode(drive).replace(b' ', b'\\040')
        table = BytesIO(b'malformed\n'
                        b'1 0 0:1 / /proc rw - proc proc rw\n'
                        b'2 0 0:2 / '+escaped+b' ro - ext4 disk rw\n'
                        b'3 0 0:3 / '+escaped+b' rw - ext4 disk ro\n')
        mounts = read_mounts(table)
        self.assertEqual(mounts[b'2'], (str(drive), 'ext4', True))
        self.assertEqual(mounts[b'3'], mounts[b'2'])
        with patch.dict(os.environ, XDG_DATA_HOME=str(data)), patch('builtins.open', return_value=table):
            roots = list(trash_monitor.trash_roots())
        uid = str(os.getuid())
        self.assertEqual(roots, [(data/'Trash', data, True), (shared/uid, drive, False),
                                 (drive/('.Trash-'+uid), drive, False)])

    def test_creator_replacement_and_unrelated_paths(self):
        self.assertTrue(self.refresh('empty'))
        self.assertFalse(self.refresh('empty'))
        self.assertFalse(self.root.exists())
        (self.mount/'unrelated').touch()
        self.assertFalse(self.watcher.notified())
        self.root.mkdir(mode=0o700)
        self.assertTrue(self.watcher.notified())
        self.assertTrue(self.refresh('empty'))
        files = self.root/'files'
        files.mkdir(mode=0o700)
        self.assertTrue(self.watcher.notified())
        self.assertTrue(self.refresh('empty'))
        (files/'item').touch()
        self.assertTrue(self.watcher.notified())
        self.refresh('full')
        saved = self.root/'saved'
        files.rename(saved)
        files.symlink_to(saved, target_is_directory=True)
        self.assertTrue(self.watcher.notified())
        self.refresh('empty')
        files.unlink()
        saved.rename(files)
        self.assertTrue(self.watcher.notified())
        self.assertTrue(self.refresh('full'))
        (files/'item').unlink()
        self.assertTrue(self.watcher.notified())
        self.refresh('empty')

    def test_home_and_shared_roots_on_one_mount(self):
        home = (self.mount/'Trash', self.mount, True)
        self.refresh('empty', home)
        home[0].mkdir(mode=0o700)
        self.assertTrue(self.watcher.notified())
        self.refresh('empty', home)
        shared = self.mount/'.Trash'
        shared.mkdir(mode=0o1700)
        self.assertTrue(self.watcher.notified())
        uid = shared/str(os.getuid())
        self.refresh('empty', home, (uid, self.mount, False))
        uid.mkdir(mode=0o700)
        (uid/'files').mkdir(mode=0o700)
        (uid/'files'/'from-share').touch()
        self.assertTrue(self.watcher.notified())
        self.refresh('full', home, (uid, self.mount, False))

    def test_no_inotify_still_reconciles_and_owner_exit_stops_worker(self):
        self.watcher.libc = SimpleNamespace(inotify_init1=lambda flags: -1)
        self.assertFalse(self.refresh('empty'))
        self.assertEqual(self.watcher.fd, -1)
        self.root.mkdir(mode=0o700)
        (self.root/'files').mkdir(mode=0o700)
        (self.root/'files'/'item').touch()
        self.assertFalse(self.refresh('full'))
        read, write = os.pipe()
        os.close(write)
        with os.fdopen(read) as parent, patch.object(sys, 'stdin', parent), \
                patch.object(trash_monitor, 'trash_roots', return_value=[]), redirect_stdout(StringIO()):
            self.assertEqual(trash_monitor.main(), 0)

    def test_bursts_drain_in_one_window_without_delaying_heartbeat_or_shutdown(self):
        # Each tuple represents a separate inotify read, with a matching
        # event in the third block. Never charge a second debounce for it.
        blocks = [(.01, False), (.02, False), (.03, True),
                  (5.04, False), (5.05, True), (5.15, False), (5.16, True)]
        now, stop = 0, 5.17
        reads, refreshes = [], []

        def poll():
            registered = {}

            def wait(timeout):
                nonlocal now
                event = blocks[0][0] if 1 in registered and blocks else stop + 1
                now = max(now, min(now + timeout/1000, event, stop))
                if now >= stop:
                    return [(0, 16)]  # parent closed
                return [(1, 1)] if now >= event else []

            return SimpleNamespace(register=registered.__setitem__, poll=wait)

        def notified():
            reads.append(round(now, 4))
            return blocks.pop(0)[1]

        watcher = SimpleNamespace(fd=1, notified=notified, close=lambda: None)
        with patch.multiple(trash_monitor, DirectoryWatches=lambda: watcher,
                            sys=SimpleNamespace(stdin=SimpleNamespace(fileno=lambda: 0)),
                            select=SimpleNamespace(poll=poll, POLLIN=1),
                            time=SimpleNamespace(monotonic=lambda: now),
                            refresh=lambda w: refreshes.append(round(now, 4))):
            self.assertEqual(trash_monitor.main(), 0)
        self.assertEqual(reads, [.01, .07, .07, 5.04, 5.07, 5.15])
        self.assertEqual(refreshes, [0, .07, 5.07])
        self.assertEqual(now, stop)

    def test_overflow_without_a_watch_descriptor_always_requests_reconciliation(self):
        from luma.files.directory import EVENT, IN_Q_OVERFLOW
        self.assertTrue(self.refresh('empty'))
        with patch('luma.files.directory.os.read', return_value=EVENT.pack(-1, IN_Q_OVERFLOW, 0, 0)):
            self.assertTrue(self.watcher.notified())

    def test_descriptor_aliases_merge_names_and_full_directories(self):
        other = self.mount/'alias'
        other.symlink_to(self.mount, target_is_directory=True)
        self.watcher.update(set(), {self.mount: {b'a'}, other: {b'b'}})
        self.assertEqual(len(self.watcher.watches), 1)
        for name, allowed in (('a', True), ('b', True), ('other', False)):
            (self.mount/name).touch()
            self.assertEqual(self.watcher.notified(), allowed)
        self.watcher.update({other}, {self.mount: {b'a'}})
        (self.mount/'new').touch()
        self.assertTrue(self.watcher.notified())
