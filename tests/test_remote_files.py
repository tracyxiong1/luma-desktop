from contextlib import contextmanager
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from remote_files import FileTransfer


class OutboxListingTests(unittest.TestCase):
    def test_visible_file_and_retained_selection_share_the_same_revision(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            transfer = FileTransfer(root/'transfer')
            transfer.prepare()
            name = 'report.txt'
            entry = transfer.path/'Outbox'/name
            entry.write_bytes(b'old report')
            original, = transfer.list_outbox()['files']
            replacement = root/'replacement'
            replacement.write_bytes(b'new report')
            scandir = os.scandir

            @contextmanager
            def scan_with_replacement(fd):
                with scandir(fd) as entries:
                    def replace_on_iteration():
                        replacement.replace(entry)
                        yield from entries

                    yield replace_on_iteration()

            with patch('remote_files.os.scandir', scan_with_replacement):
                listing = transfer.list_outbox('report', [name])

            visible, = listing['files']
            tracked, = listing['tracked']
            self.assertNotEqual(original['revision'], visible['revision'])
            self.assertEqual(visible, tracked)
