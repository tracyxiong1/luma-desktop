#!/usr/bin/env python3
"""Exercise the locked-font record using a private synthetic profile."""
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

import font_profile


def main():
    with tempfile.TemporaryDirectory(prefix='luma-font-profile-check-') as temporary:
        root = Path(temporary)
        directory = root / 'profile'
        directory.mkdir()
        font = directory / 'probe.ttf'
        font.write_bytes(b'original')
        expected = font_profile.file_info(font)
        lock = root / 'source.json'
        lock.write_text(json.dumps(dict(schema='luma.fonts.v1',
                            archives=[dict(members=[dict(path=font.name, **expected)])])))
        with patch.object(font_profile, 'LOCK', lock):
            digest = font_profile.source_lock()[1]
            manifest = directory / 'profile.json'
            manifest.write_text(json.dumps(dict(schema='luma.font-profile.v1',
                                lock_sha256=digest, files={font.name: expected})))
            # The session may only vouch for bytes older than a known tick.
            latest = max((p.stat() for p in (lock, manifest, font)), key=lambda s: s.st_ctime_ns)
            assert font_profile.prepare_verified_profile(directory, session_stamp=latest) is None
            foreign = SimpleNamespace(st_dev=latest.st_dev + 1, st_ctime_ns=latest.st_ctime_ns + 1)
            assert font_profile.prepare_verified_profile(directory, session_stamp=foreign) is None
            print('same-tick and cross-filesystem profiles require independent validation')

            # Only the fixture needs to create a strictly newer session.
            session = root / 'session'
            session.mkdir()
            deadline = time.monotonic() + 3
            while (stamp := session.stat()).st_ctime_ns <= latest.st_ctime_ns:
                if time.monotonic() >= deadline:
                    raise AssertionError('fixture did not reach a new filesystem tick')
                time.sleep(.005)
                os.utime(session)
            serialized = font_profile.prepare_verified_profile(directory, session_stamp=stamp)
            with font_profile.verified_profile_fd(serialized) as fd:
                assert fd is not None
                with patch.object(font_profile, 'file_info', side_effect=AssertionError('unexpected rehash')):
                    for _ in range(2):
                        record = font_profile.read_verified_profile(os.dup(fd))
                        assert record is not None
                        assert font_profile.validate(directory, record)['files'][font.name] == expected
            print('sealed record can be read by successive children without rehashing unchanged fonts')

            before = font.stat()
            font.write_bytes(b'modified')
            os.utime(font, ns=(before.st_atime_ns, before.st_mtime_ns))
            try:
                font_profile.validate(directory, record)
            except ValueError as error:
                assert 'Font asset differs from lock' in str(error)
            else:
                raise AssertionError('accepted changed bytes with the original size and mtime')
            print('same-size edits with restored mtime still require a full check')

            font.write_bytes(b'original')
            with patch.object(font_profile, 'file_info', wraps=font_profile.file_info) as file_info:
                assert font_profile.validate(directory, record)['files'][font.name] == expected
                file_info.assert_called_once_with(font)
            print('valid changed identity is accepted after checking the original bytes again')

            alias = directory / 'alias.ttf'
            os.link(font, alias)
            font.unlink()
            font.symlink_to(alias.name)
            try:
                font_profile.validate(directory, record)
            except ValueError as error:
                assert 'Font assets must be regular' in str(error)
            else:
                raise AssertionError('accepted a symlink to the same inode')
            print('a font path replaced by a symlink to the same inode is rejected')

            fd = os.memfd_create('unsealed-font-record', os.MFD_CLOEXEC)
            os.write(fd, json.dumps(record).encode())
            assert font_profile.read_verified_profile(fd) is None
            print('unsealed records are ignored')

            assert font_profile.read_verified_profile(2**64) is None
            print('an invalid descriptor falls back without terminating startup')


if __name__ == '__main__':
    main()
