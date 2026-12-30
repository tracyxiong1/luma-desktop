"""Preference hints trigger local configuration reads. No session bus required."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication, QObject

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from desktop_preferences import DesktopVisibilityPreference
    import preference_watch as watch
    from wallpaper import Wallpaper


class PreferenceHints(unittest.TestCase):
    def setUp(self):
        self.app = QCoreApplication.instance() or QCoreApplication([])
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.owner = QObject()
        self.monitor = watch._Monitor(self.owner)
        self.bus = Mock()
        self.bus.baseService.return_value = ':1.2'
        self.bus.isConnected.return_value = True
        self.bus.connect.return_value = True
        private = patch.dict(os.environ, XDG_CONFIG_HOME=folder.name, XDG_RUNTIME_DIR=folder.name,
                             XDG_CURRENT_DESKTOP='Luma', DBUS_SESSION_BUS_ADDRESS=f'unix:path={folder.name}/bus')
        private.start()
        self.addCleanup(private.stop)
        shared = patch.object(watch, '_monitor', return_value=self.monitor)
        shared.start()
        self.addCleanup(shared.stop)
        self.items = DesktopVisibilityPreference(self.owner, 'items', editable=True)
        self.changed = Mock()
        self.items.changed.connect(self.changed)

    def hint(self, member='DesktopItems', sender=':1.4', signature=''):
        signal = Mock()
        signal.member.return_value = member
        signal.service.return_value = sender
        signal.signature.return_value = signature
        self.monitor.hint(signal)

    def flush(self):
        self.monitor.timer.stop()
        self.monitor.flush()

    def test_only_borrows_an_open_private_bus_once(self):
        watch.enable_preference_hints(None)
        for key, value in [('XDG_CURRENT_DESKTOP', 'Other'), ('XDG_RUNTIME_DIR', ''),
                           ('DBUS_SESSION_BUS_ADDRESS', 'unix:path=/other')]:
            with patch.dict(os.environ, {key: value}):
                watch.enable_preference_hints(self.bus)
        self.bus.isConnected.return_value = False
        watch.enable_preference_hints(self.bus)
        self.bus.connect.assert_not_called()
        self.bus.isConnected.return_value = True
        self.bus.connect.return_value = False
        watch.enable_preference_hints(self.bus)
        self.items.setShown(True)
        self.bus.send.assert_not_called()
        self.assertTrue(self.items.shown)
        self.bus.connect.return_value = True
        watch.enable_preference_hints(self.bus)
        watch.enable_preference_hints(self.bus)
        self.assertEqual(self.bus.connect.call_count, 2)
        self.assertTrue(callable(self.monitor.sender))

    def test_reloads_only_interested_readers_and_never_writes_back(self):
        watch.enable_preference_hints(self.bus)
        calendar = DesktopVisibilityPreference(self.owner, 'calendar')
        unrelated = watch.PreferenceWatch(self.owner, self.root/'other', watch_file=True)
        unexpected = Mock()
        calendar.watcher.changed.connect(unexpected)
        unrelated.changed.connect(unexpected)
        reads = Mock()
        self.items.watcher.changed.connect(reads)
        self.hint('Unknown')
        self.hint(sender=':1.2')
        self.hint(signature='s')
        self.assertFalse(self.monitor.timer.isActive())
        self.items.path.write_bytes(b'1\n')
        for _ in range(20):
            self.hint()
        self.assertTrue(self.monitor.timer.isActive())
        self.flush()
        reads.assert_called_once()
        self.assertTrue(self.items.shown)
        unexpected.assert_not_called()
        self.hint()
        self.items.watcher.notice(str(self.root))  # File notification arrived first.
        self.flush()
        self.assertEqual(reads.call_count, 2)
        self.changed.assert_called_once()
        self.bus.send.assert_not_called()

    def wallpaper(self):
        path = self.root/'wallpaper.png'
        path.write_bytes(b'old')
        path.chmod(0o600)
        return Wallpaper(self.owner, dict(name='winit'))

    def test_wallpaper_replacement_emits_only_the_new_image(self):
        wallpaper = self.wallpaper()
        path = wallpaper.path
        initial = wallpaper.source
        changes = []
        wallpaper.changed.connect(lambda: changes.append(wallpaper.source))

        with path.open('rb') as old:
            pending = path.with_suffix('.pending')
            pending.write_bytes(b'new')
            pending.chmod(0o600)
            pending.replace(path)
            # A lookup started before rename can finish on the unlinked inode.
            stale = os.fstat(old.fileno())
            self.assertEqual(stale.st_nlink, 0)
            with patch.object(Path, 'lstat', side_effect=[stale, path.lstat()]):
                wallpaper.watcher.notice(str(self.root))
        self.assertFalse(wallpaper.source.isEmpty())
        self.assertNotEqual(wallpaper.source, initial)
        wallpaper.reload()  # The following directory notification is a no-op.
        self.assertEqual(changes, [wallpaper.source])

    def test_wallpaper_keeps_current_image_if_both_lookups_race(self):
        wallpaper = self.wallpaper()
        path = wallpaper.path
        initial = wallpaper.source
        with path.open('rb') as old:
            path.unlink()
            stale = os.fstat(old.fileno())
            with patch.object(Path, 'lstat', side_effect=[stale, stale]):
                wallpaper.reload()
            self.assertEqual(wallpaper.source, initial)
        wallpaper.watcher.notice(str(self.root))
        self.assertTrue(wallpaper.source.isEmpty())

    def test_wallpaper_rechecks_the_replacement_before_accepting_it(self):
        wallpaper = self.wallpaper()
        path = wallpaper.path
        with path.open('rb') as old:
            path.unlink()
            stale = os.fstat(old.fileno())
            with patch.object(Path, 'lstat', side_effect=[stale, FileNotFoundError()]):
                wallpaper.reload()
            self.assertTrue(wallpaper.source.isEmpty())
            path.write_bytes(b'new')
            path.chmod(0o644)
            with patch.object(Path, 'lstat', side_effect=[stale, path.lstat()]) as lookup:
                wallpaper.reload()
            self.assertEqual(lookup.call_count, 2)
            self.assertTrue(wallpaper.source.isEmpty())

    def test_bad_record_retains_state_until_file_notification_repairs_it(self):
        watch.enable_preference_hints(self.bus)
        self.items.setShown(True)
        self.items.path.write_bytes(b'invalid')
        self.hint()
        self.flush()
        self.assertTrue(self.items.shown and self.items.message)
        self.items.path.write_bytes(b'0\n')
        self.items.watcher.notice(str(self.root))
        self.assertFalse(self.items.shown)
        self.assertFalse(self.items.message)
        self.bus.send.assert_called_once()

    def test_empty_hint_only_after_commit_and_no_bus_required_to_save(self):
        watch.enable_preference_hints(self.bus)
        self.items.path.mkdir()
        self.items.setShown(True)
        self.assertTrue(self.items.message)
        self.bus.send.assert_not_called()
        self.items.path.rmdir()
        self.bus.send.return_value = False
        self.items.setShown(True)
        self.bus.send.assert_called_once()
        signal, = self.bus.send.call_args.args
        self.assertEqual((signal.path(), signal.interface(), signal.member(), signal.arguments()),
                         ('/org/luma/Preferences', 'org.luma.Preferences', 'DesktopItems', []))
        self.assertEqual(self.items.path.read_bytes(), b'1\n')
        self.assertFalse(self.items.message)
        self.bus.isConnected.return_value = False
        self.items.setShown(False)
        self.bus.send.assert_called_once()
        self.assertEqual(self.items.path.read_bytes(), b'0\n')
        self.assertFalse(self.items.message)
