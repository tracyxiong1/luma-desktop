"""Keep Files' input runtime in the parent and use the wheel for image workers."""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication, QLibraryInfo, QProcess

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'files'), str(ROOT/'scripts'), *sys.path]):
    import desktop_package
    import preview_worker
    import qt_runtime


class PreviewQtTests(unittest.TestCase):
    def test_conflict_text_checks_both_items_and_skips_media_decoders(self):
        def entry(path):
            return dict(path=str(path), identity=preview_worker.identity(path.lstat()))

        with TemporaryDirectory() as directory, patch.object(preview_worker, 'image_reader') as decoder:
            source = Path(directory)/'Budget.txt'
            existing = Path(directory)/'Briefs'/source.name
            existing.parent.mkdir()
            source.write_text('Sample cost: 42')
            existing.write_text('Sample cost: 25')
            os.utime(existing, ns=(source.stat().st_atime_ns, source.stat().st_mtime_ns))
            request = dict(entry(source), compare_with=entry(existing))
            self.assertEqual(preview_worker.preview(request)['texts'], ['Sample cost: 42', 'Sample cost: 25'])
            existing.write_text('Sample cost: 241')
            with self.assertRaises(ValueError):
                preview_worker.preview(request)
            for data in (b'x' * (preview_worker.CONFLICT_TEXT_BYTES + 1), b'a\0b', b'\xff'):
                existing.write_bytes(data)
                with self.assertRaises(ValueError):
                    preview_worker.preview(dict(entry(source), compare_with=entry(existing)))
            existing.unlink()
            existing.symlink_to(source)
            with self.assertRaises(ValueError):
                preview_worker.preview(dict(entry(source), compare_with=entry(existing)))
            existing.unlink()
            os.mkfifo(existing)
            with self.assertRaises(ValueError):
                preview_worker.preview(dict(entry(existing), compare_with=entry(source)))
            decoder.assert_not_called()

    def test_preview_and_thumbnail_do_not_inherit_the_gui_selection(self):
        app = QCoreApplication.instance() or QCoreApplication([])
        before = app.libraryPaths()
        with TemporaryDirectory() as directory:
            path = Path(directory)/'test.ppm'
            path.write_bytes(b'P6\n2 1\n255\n\xff\x00\x00\x00\xff\x00')
            identity = preview_worker.identity(path.stat())
            private = dict(LUMA_QT_GUI_LIBRARY='/gui/lib/libQt6Gui.so.6', LUMA_QT_RUNTIME_PREFIX='/gui',
                           LUMA_QT_GUI_LIBRARY_SHA256='bad', LUMA_GUI_NOTIFY_SHA256='bad',
                           LUMA_QT_XDG_SHELL_PLUGIN='/gui/plugins/wayland-shell-integration/libxdg-shell.so',
                           LUMA_QT_XDG_SHELL_PLUGIN_SHA256='bad', LUMA_SHELL_INPUT_RECEIPTS='1',
                           QT_QPA_PLATFORM_PLUGIN_PATH='/gui/plugins/platforms', WAYLAND_DISPLAY='unused',
                           WAYLAND_SOCKET='123', DISPLAY=':9999', XAUTHORITY='/unused')
            for thumbnail in (False, True):
                process = QProcess()
                process.setWorkingDirectory(directory)
                with patch.dict(os.environ, **private, LD_LIBRARY_PATH='/gui/lib:/other',
                                QT_PLUGIN_PATH='/gui/plugins', QT_QPA_PLATFORM='wayland'):
                    preview_worker.start_preview_worker(process, thumbnail=thumbnail)
                    self.assertEqual(os.environ['QT_PLUGIN_PATH'], '/gui/plugins')
                try:
                    self.assertTrue(process.waitForStarted(3000))
                    request = dict(parent_pid=os.getpid(), path=str(path), identity=identity, thumbnail=thumbnail,
                                   listed_target_identity=identity, width=256, height=256)
                    process.write(json.dumps(request).encode()+b'\n')
                    process.closeWriteChannel()
                    self.assertTrue(process.waitForFinished(10000))
                    self.assertEqual(process.exitCode(), 0)
                    self.assertEqual(json.loads(bytes(process.readAllStandardOutput()))['status'], 'ready')
                    env = process.processEnvironment()
                    self.assertFalse(private.keys() & set(env.keys()))
                    self.assertEqual(env.value('QT_QPA_PLATFORM'), 'offscreen')
                    self.assertEqual(env.value('QT_PLUGIN_PATH'), QLibraryInfo.path(QLibraryInfo.PluginsPath))
                    self.assertEqual(env.value('LD_LIBRARY_PATH'), QLibraryInfo.path(QLibraryInfo.LibrariesPath)+':/other')
                    self.assertEqual('-B' in process.arguments(), thumbnail)
                finally:
                    if process.state() != QProcess.NotRunning:
                        process.kill()
                        process.waitForFinished(3000)
        self.assertEqual(app.libraryPaths(), before)

    def test_refuse_wrong_runtime_before_loading_image_plugins(self):
        with patch.object(sys, 'path', sys.path.copy()):
            with patch.object(qt_runtime, 'VERSION', '0'), self.assertRaisesRegex(RuntimeError, 'PySide6'):
                preview_worker.image_reader()
            mapped = qt_runtime.mapped_qt_libraries
            for module in ('Core', 'Gui'):
                def wrong_location(name):
                    return set() if name == f'libQt6{module}.so' else mapped(name)

                with patch.object(qt_runtime, 'mapped_qt_libraries', wrong_location):
                    with self.assertRaisesRegex(RuntimeError, 'Qt ' + module):
                        preview_worker.image_reader()
            with TemporaryDirectory() as directory, patch.object(preview_worker, 'ROOT', Path(directory)):
                (Path(directory)/'bundle.json').touch()
                with patch.object(desktop_package, 'site_packages', return_value=Path(directory)):
                    with self.assertRaisesRegex(RuntimeError, 'PySide6'):
                        preview_worker.image_reader()
