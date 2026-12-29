from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import stat
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from remote_files import FileTransfer, UploadOffer, revision


class InboxReceiptTests(unittest.TestCase):
    def test_completed_upload_keeps_original_revision_after_lost_reply_and_replacement(self):
        for folder in (False, True):
            with self.subTest(folder=folder), TemporaryDirectory() as directory:
                root = Path(directory)
                transfer = FileTransfer(root/'transfer')
                transfer.prepare()
                manifest = b'{"name":"report","entries":[{"path":["one"],"size":4}]}' if folder else b''
                data = manifest + b'text'
                offer = UploadOffer('ticket', 'report', len(data), len(manifest),
                                    sha256(manifest).hexdigest() if folder else None)

                def resume(contents):
                    return transfer.resume_upload(offer, 0, len(data), 1, BytesIO(contents).read,
                                                  lambda **kwargs: None, lease=1, stop=lambda: None)

                reply = resume(data)
                self.assertEqual(reply, dict(offset=len(data), complete=True))
                original = revision(transfer.inbox_entry(offer.name)[1])
                self.assertEqual(transfer.find_upload(offer).published_revision, original)
                path = transfer.path/'Inbox'/offer.name
                path.rename(root/'original')
                if folder:
                    path.mkdir()
                else:
                    path.write_bytes(b'next')
                self.assertNotEqual(revision(transfer.inbox_entry(offer.name)[1]), original)
                self.assertEqual(transfer.upload_progress(offer), reply)
                self.assertEqual(resume(b''), reply)
                self.assertEqual(transfer.find_upload(offer).published_revision, original)


class OutboxListingTests(unittest.TestCase):
    def test_zip_members_have_explicit_types_and_private_file_modes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)/'transfer'
            transfer = FileTransfer(root)
            transfer.prepare()
            folder = root/'Outbox'/'docs'
            folder.mkdir()
            names = ['a file.txt', '报告.txt']
            selection = []
            for name in names:
                file = root/'Outbox'/name
                file.write_bytes(name.encode())
                file.chmod(0o755)
                selection.append(dict(name=name, revision=revision(file.stat())))
                (folder/name).write_bytes(file.read_bytes())

            def authorize(**kwargs):
                pass

            for prefix, bundle in [
                ('', transfer.archive(selection, authorize)),
                ('docs/', transfer.directory_archive('docs', revision(folder.stat()), authorize)),
            ]:
                with self.subTest(prefix=prefix), bundle as (stream, _), ZipFile(stream) as archive:
                    if prefix:
                        self.assertTrue(stat.S_ISDIR(archive.getinfo(prefix).external_attr >> 16))
                    for name in names:
                        info = archive.getinfo(prefix+name)
                        self.assertEqual(info.create_system, 3)
                        self.assertEqual(info.external_attr >> 16, stat.S_IFREG | 0o600)
                        self.assertEqual(archive.read(info), name.encode())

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
