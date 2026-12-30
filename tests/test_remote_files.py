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
from remote_files import (
    BLOCK_BYTES, CAPABILITY, FileError, FileTransfer, UploadOffer, blocks, check_upload_offer,
    directory_upload_manifest, revision,
)


class LargeFileTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = FileTransfer(Path(directory.name)/'transfer')
        self.store.prepare()
        self.inbox = self.store.path/'Inbox'
        self.outbox = self.store.path/'Outbox'
        self.staging = self.store.path/'.staging'

    def test_single_file_limits_and_inbox_quota(self):
        size = 128 * 1024 * 1024
        self.assertEqual(CAPABILITY['max_bytes'], size)
        self.assertEqual(CAPABILITY['inbox_bytes'], 2 * size)
        offer = check_upload_offer('a'*32, 'large', size)
        with self.assertRaisesRegex(FileError, 'file_size'):
            check_upload_offer(offer.ticket, offer.name, size + 1)
        for name, length in [('large', size), ('oversized', size + 1)]:
            with (self.outbox/name).open('wb') as stream:
                stream.truncate(length)
        row, = self.store.list_outbox()['files']
        self.assertEqual(row['name'], 'large')
        with self.store.download(row['name'], row['revision']) as (_, length):
            self.assertEqual(length, size)
        with (self.inbox/'existing').open('wb') as stream:
            stream.truncate(size)
            with self.store.directories('Inbox') as (inbox,):
                self.store.check_inbox(inbox, offer.name, size)
                stream.truncate(size + 1)
                with self.assertRaisesRegex(FileError, 'inbox_full'):
                    self.store.check_inbox(inbox, offer.name, size)

    def test_directory_and_zip_limits_stay_independent_of_single_file_limit(self):
        size = 32 * 1024 * 1024
        self.assertEqual(CAPABILITY['member_bytes'], size)
        self.assertEqual(CAPABILITY['batch_bytes'], 4 * size)
        entries = [dict(path=[str(i)], size=size) for i in range(4)]
        self.assertEqual(directory_upload_manifest(dict(name='folder', entries=entries))[-1], 4 * size)
        for invalid in [[dict(path=['big'], size=size + 1)], entries + [dict(path=['extra'], size=1)]]:
            with self.assertRaisesRegex(FileError, 'archive_limits'):
                directory_upload_manifest(dict(name='folder', entries=invalid))
        folder = self.outbox/'folder'
        folder.mkdir()
        (self.outbox/'empty').touch()
        for directory in (self.outbox, folder):
            with (directory/'big').open('wb') as stream:
                stream.truncate(size + 1)
        selection = self.store.list_outbox()['files']
        self.assertEqual(len(selection), 2)
        for bundle in [self.store.archive(selection, lambda **kw: None),
                       self.store.directory_archive('folder', revision(folder.stat()), lambda **kw: None)]:
            with self.assertRaisesRegex(FileError, 'archive_limits'), bundle:
                self.fail('oversized ZIP member accepted')

    def test_resume_beyond_32_mib_uses_bounded_reads_and_keeps_exact_bytes(self):
        offset = 32 * 1024 * 1024 + 17
        offer = check_upload_offer('a'*32, 'large', offset + BLOCK_BYTES + 1)
        expected = sha256()
        position = 0

        def read(length):
            nonlocal position
            self.assertLessEqual(length, BLOCK_BYTES)
            block = bytes([position // BLOCK_BYTES % 251]) * length
            position += length
            expected.update(block)
            return block

        def resume(start, length):
            return self.store.resume_upload(offer, start, length, 1, read, lambda **kw: None,
                                            lease=1, stop=lambda: None)

        self.assertEqual(resume(0, offset), dict(offset=offset, complete=False))
        self.assertFalse((self.inbox/offer.name).exists())
        with self.assertRaisesRegex(FileError, 'file_upload_offset'):
            resume(offset - 1, 1)
        self.assertEqual(resume(offset, offer.size - offset), dict(offset=offer.size, complete=True))
        self.assertFalse(list(self.staging.iterdir()))
        target = (self.inbox/offer.name).rename(self.outbox/offer.name)
        version = revision(target.stat())
        actual = sha256()
        with self.store.download(offer.name, version) as (source, size):
            for block in blocks(source, size, lambda: None):
                self.assertLessEqual(len(block), BLOCK_BYTES)
                actual.update(block)
            self.assertEqual(actual.digest(), expected.digest())
            with target.open('r+b') as writer:
                writer.seek(offset)
                writer.write(b'x')
            with self.assertRaisesRegex(FileError, 'file_changed'):
                self.store.check_download(source, version)
        with self.assertRaisesRegex(FileError, 'file_changed'), self.store.download(offer.name, version):
            self.fail('changed version reopened')

    def test_lock_generation_discards_interrupted_large_upload(self):
        offer = check_upload_offer('a'*32, 'large', 128 * 1024 * 1024)
        with self.assertRaisesRegex(FileError, 'file_incomplete'):
            self.store.resume_upload(offer, 0, offer.size, 1, BytesIO(b'prefix').read,
                                     lambda **kw: None, lease=1, stop=lambda: None)
        self.store.expire_pending_upload(1)
        self.assertEqual(self.store.upload_progress(offer), dict(offset=6, complete=False))
        self.store.expire_pending_upload(2)
        self.assertEqual(self.store.upload_progress(offer), dict(offset=0, complete=False))
        self.assertFalse(list(self.staging.iterdir()))
        self.assertFalse(list(self.inbox.iterdir()))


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
