from dataclasses import replace
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))

from application_content import ContentIntent, FIELDS, current_identity, entry_plan
from desktop_catalog import DesktopEntry, EntryError


class DockFileCapabilityTests(unittest.TestCase):
    def test_only_a_bound_drop_requires_the_original_mime_declarations(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            path = folder/'example.txt'
            path.write_text('example file')
            identity = dict(zip(FIELDS, current_identity(path.stat())))
            selection = dict(version=1, sources=[dict(uri=path.as_uri(), identity=identity, target_identity=identity)])
            entry = DesktopEntry('org.luma.Test.desktop', folder/'test.desktop', 'Test', '', '', '/usr/bin/true %F',
                                 '', (), '', ('text/plain', 'text/markdown'))
            changed = replace(entry, mime_types=('image/png',))
            reordered = replace(entry, mime_types=tuple(reversed(entry.mime_types)))
            ordinary = ContentIntent.parse(selection)
            dock = ContentIntent.parse(dict(selection, dock_drop_capability=entry.file_drop_capability))
            self.assertEqual(dock, ContentIntent.parse(dock.public()))
            self.assertEqual(entry_plan(entry, {}, ordinary), entry_plan(changed, {}, ordinary))
            self.assertEqual(entry_plan(entry, {}, dock), entry_plan(reordered, {}, dock))
            self.assertEqual(entry_plan(entry, {}), entry_plan(changed, {}))
            with self.assertRaisesRegex(EntryError, 'Dock application changed'):
                entry_plan(changed, {}, dock)

    def test_only_local_drop_versions_can_carry_a_capability(self):
        for version, capability in ((1, ''), (2, 'Z'*64), (5, 'a'*64)):
            with self.subTest(version=version, capability=capability):
                with self.assertRaisesRegex(EntryError, 'Invalid Dock file-drop capability'):
                    ContentIntent.parse(dict(version=version, sources=[], dock_drop_capability=capability))
