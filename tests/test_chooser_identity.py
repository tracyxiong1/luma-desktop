"""Validate the original chooser decision up to Luma's FileChooser reply."""
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'files'), str(ROOT/'scripts'), *sys.path]):
    from chooser_validate import validate
    from chooser_identity import decision_fingerprint, still_selected


class ChooserIdentityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def approve(self, mode, *paths, **options):
        request = dict(mode=mode, items=[dict(path=str(path)) for path in paths], **options)
        selection = validate(request)
        if selection['status'] == 'confirm':
            selection = validate(dict(request, confirmation=selection['confirmation']))
        self.assertEqual(selection['status'], 'accepted')
        result = selection['uris'], decision_fingerprint(selection)
        self.assertTrue(still_selected(*result))
        return result

    def test_same_bytes_at_same_path_after_open_and_overwrite(self):
        target = self.root/'target'
        target.write_bytes(b'original')
        for mode in ('open', 'save'):
            with self.subTest(mode=mode):
                decision = self.approve(mode, target)
                replacement = self.root/'new'
                replacement.write_bytes(target.read_bytes())
                replacement.replace(target)
                self.assertFalse(still_selected(*decision))

    def test_order_non_utf8_names_and_link_target(self):
        raw = self.root/os.fsdecode(b'raw-\xff % # ?')
        raw.write_bytes(b'file')
        other = self.root/'中文'
        other.write_bytes(b'link target')
        link = self.root/'link'
        link.symlink_to(other.name)
        uris, fingerprint = self.approve('open', raw, link, raw)
        self.assertEqual(uris, [raw.as_uri(), link.as_uri()])
        self.assertFalse(still_selected(uris[::-1], fingerprint))
        self.assertFalse(still_selected(uris[:1], fingerprint))
        self.assertFalse(still_selected(uris, None))
        replacement = self.root/'other'
        replacement.write_bytes(other.read_bytes())
        replacement.replace(other)
        self.assertFalse(still_selected(uris, fingerprint))

    def test_editing_a_directory_preserves_it_but_replacing_it_does_not(self):
        folder = self.root/'folder'
        folder.mkdir()
        link = self.root/'link'
        link.symlink_to(folder.name, target_is_directory=True)
        selections = (self.approve('directory', link), self.approve('save', link/'new'),
                      self.approve('save-files', link, files=['raw', 'raw']))
        (folder/'other').touch()
        for decision in selections:
            self.assertTrue(still_selected(*decision))
        folder.rename(self.root/'previous')
        folder.mkdir()
        for decision in selections:
            self.assertFalse(still_selected(*decision))

    def test_new_file_cannot_implicitly_approve_an_overwrite(self):
        path = self.root/'new'
        decision = self.approve('save', path)
        self.assertFalse(path.exists())
        path.symlink_to('missing')
        self.assertFalse(still_selected(*decision))

    def test_batch_checks_every_new_destination_without_creating_it(self):
        requested = ['中'*78+'.txt'] * 64
        uris, fingerprint = self.approve('save-files', self.root, files=requested)
        self.assertEqual(len(set(uris)), 64)
        self.assertFalse(list(self.root.iterdir()))
        (self.root/requested[0]).touch()
        self.assertFalse(still_selected(uris, fingerprint))
