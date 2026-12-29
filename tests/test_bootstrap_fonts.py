import io
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    bootstrap = runpy.run_path(str(SCRIPTS / 'bootstrap-fonts.py'))['bootstrap']
download = bootstrap.__globals__['download']
ARCHIVE = dict(id='test', url='https://example.invalid/font', bytes=4, sha256='0' * 64)


def failure(code):
    return HTTPError(ARCHIVE['url'], code, 'test', {}, io.BytesIO())


@patch('time.sleep')
@patch('urllib.request.urlopen')
class FontDownloadTest(unittest.TestCase):
    def test_service_recovers_and_read_remains_bounded(self, fetch, sleep):
        fetch.side_effect = [failure(503), io.BytesIO(b'123456789')]
        self.assertEqual(download(ARCHIVE), b'12345')
        self.assertEqual(fetch.call_count, 2)
        sleep.assert_called_once_with(2)

    def test_bounded_retries(self, fetch, sleep):
        fetch.side_effect = [failure(503) for _ in range(3)]
        with self.assertRaises(HTTPError):
            download(ARCHIVE)
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_missing_file_fails_immediately(self, fetch, sleep):
        fetch.side_effect = failure(404)
        with self.assertRaises(HTTPError):
            download(ARCHIVE)
        fetch.assert_called_once()
        sleep.assert_not_called()

    def test_wrong_hash_is_never_retried_or_cached(self, fetch, sleep):
        fetch.return_value = io.BytesIO(b'abcd')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            lock = dict(archives=[ARCHIVE])
            with patch.dict(bootstrap.__globals__, ROOT=root, source_lock=lambda: (lock, 'test')):
                with self.assertRaisesRegex(ValueError, 'differs from lock'):
                    bootstrap(root / 'cache')
            self.assertEqual(list((root / 'cache').iterdir()), [])
            fetch.assert_called_once()
            sleep.assert_not_called()
