"""Check what actually reached the viewer before and after pausing a file."""
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    check_paused_download = runpy.run_path(str(SCRIPTS/'verify-remote-files.py'))['check_paused_download']


class DownloadCheckpointTests(unittest.TestCase):
    size = 524288

    def attempts(self, prefix):
        common = dict(same_lease=True, same_file=True, same_revision=True, status=200)
        return [dict(**common, start=0, offset=0, length=self.size, bytes=prefix, complete=False),
                dict(**common, start=prefix, offset=prefix, length=self.size-prefix,
                     bytes=self.size-prefix, complete=True)]

    def test_counts_viewer_bytes_even_when_first_browser_chunk_is_short(self):
        for prefix in (907, 65536):
            check_paused_download(self.attempts(prefix), prefix, self.size)

    def test_does_not_discard_busy_or_interrupted_requests_during_resume(self):
        first, last = self.attempts(65536)
        for retry in (dict(offset=65536, status=409), dict(offset=65536, status=200, bytes=8192)):
            with self.assertRaises(AssertionError):
                check_paused_download([first, retry, last], 65536, self.size)

    def test_rejects_other_versions_wrong_offsets_and_incomplete_reads(self):
        for key, value in (('offset', 0), ('start', 0), ('length', self.size), ('bytes', self.size),
                           ('same_file', False), ('same_lease', False), ('same_revision', False),
                           ('complete', False), ('status', 409)):
            with self.subTest(key=key):
                attempts = self.attempts(907)
                attempts[1][key] = value
                with self.assertRaises(AssertionError):
                    check_paused_download(attempts, 907, self.size)
