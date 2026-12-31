"""Release bytecode must never create a shared, writable Qt cache between desktops."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import workspace_qml


class WorkspaceQmlTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.qml = self.root/'shell/Shell.qml'
        for name in ('shell', 'settings', 'ui/Luma', 'files', '.local', 'run'):
            (self.root/name).mkdir(parents=True)
        self.run = self.root/'run'
        self.qml.write_text('import QtQml\nQtObject {}\n')
        self.settings = self.root/'settings/Displays.qml'
        self.settings.write_text(self.qml.read_text())
        self.shared = self.root/'ui/Luma/Label.qml'
        self.shared.write_text('import QtQml\nQtObject {}\n')
        self.notes = self.root/'shell/Probe.qml'
        self.place = self.root/'files/PlaceSymbol.qml'
        for component in (self.notes, self.place):
            component.write_text(self.qml.read_text())
        self.archive = self.root/workspace_qml.ARCHIVE
        self.name = 'a' * 40 + '.qmlc'
        self.write_bundle(self.name)

    def write_bundle(self, name):
        with zipfile.ZipFile(self.archive, 'w') as z:
            z.comment = workspace_qml.inputs(self.root)
            z.writestr(name, b'original')
        self.archive.chmod(0o600)

    def seed(self, **settings):
        before = settings.copy()
        if workspace_qml.seed(self.root, self.run, settings):
            return Path(settings['QML_DISK_CACHE_PATH'])/self.name
        self.assertEqual(settings, before)

    def test_private_sessions(self):
        first = self.seed()
        first.write_bytes(b'changed')
        second = self.seed()
        self.assertNotEqual(first.parent, second.parent)
        self.assertEqual(second.read_bytes(), b'original')
        self.assertEqual(second.parent.stat().st_mode & 0o077, 0)

    def test_updated_content_even_when_timestamps_are_preserved(self):
        for source in (self.qml, self.settings, self.shared, self.notes, self.place):
            with self.subTest(source=source):
                self.write_bundle(self.name)
                timestamp = source.stat().st_mtime_ns
                source.write_text('import QtQml\nQtObject { property bool value: true }\n')
                os.utime(source, ns=(timestamp, timestamp))
                self.assertIsNone(self.seed())

    def test_roots_and_local_component_structure_are_part_of_the_cache_key(self):
        self.assertIn('shell/Probe.qml', workspace_qml.COMPONENTS)
        with patch.object(workspace_qml, 'COMPONENTS', ('shell/Shell.qml', 'settings/Displays.qml')):
            self.assertIsNone(self.seed())
        helper = self.root/'files/places/Label.qml'
        helper.parent.mkdir()
        helper.write_text(self.place.read_text())
        self.assertIsNone(self.seed())
        self.write_bundle(self.name)
        helper.rename(helper.with_name('Symbol.qml'))
        self.assertIsNone(self.seed())
        self.write_bundle(self.name)
        self.place.unlink()
        self.assertIsNone(self.seed())

    def test_ignore_override_and_installed_release(self):
        self.assertIsNone(self.seed(QML_DISABLE_DISK_CACHE='1'))
        self.assertIsNone(self.seed(QML_DISK_CACHE='readonly'))
        self.assertIsNone(self.seed(QML_DISK_CACHE_PATH='/private'))
        self.qml.with_suffix('.qmlc').write_bytes(b'bundled')
        self.assertIsNone(self.seed())

    def test_bad_archives_fall_back_to_source(self):
        self.archive.write_bytes(b'truncated')
        self.assertIsNone(self.seed())
        self.write_bundle('../outside.qmlc')
        self.assertIsNone(self.seed())
        self.assertFalse((self.run/'outside.qmlc').exists())
        self.write_bundle(self.name)
        self.archive.chmod(0o666)
        self.assertIsNone(self.seed())
        other = self.archive.rename(self.root/'other.zip')
        other.chmod(0o600)
        self.archive.symlink_to(other)
        self.assertIsNone(self.seed())
        self.archive.unlink()
        self.assertIsNone(self.seed())
