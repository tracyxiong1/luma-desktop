"""Keep setup dependencies out of the per-session portal checks."""
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile


RUNTIME = Path(__file__).resolve().parents[1]/'scripts/portal_runtime.py'


class PortalRuntime(unittest.TestCase):
    def test_ready_runtime_still_verifies_every_file_without_downloader(self):
        with TemporaryDirectory() as tmp, patch.dict(sys.modules, {'urllib.request': None, 'zipfile': None}):
            prepare = runpy.run_path(str(RUNTIME))['prepare']
            target = Path(tmp)/'.local/portal-runtimes/test'
            target.mkdir(parents=True)
            lock = dict(sha256='test', files={'code.py': sha256(b'valid').hexdigest()})
            with patch.dict(prepare.__globals__, ROOT=Path(tmp), load_lock=lambda: lock):
                code = target/'code.py'
                code.write_bytes(b'valid')
                self.assertEqual(prepare(), target)
                code.write_bytes(b'changed')
                with self.assertRaisesRegex(RuntimeError, 'dependency lock'):
                    prepare()

    def test_bootstrap_still_downloads_and_extracts_verified_wheel(self):
        wheel = BytesIO()
        with ZipFile(wheel, 'w') as archive:
            archive.writestr('dbus_next/test.py', b'valid')
        lock = dict(sha256=sha256(wheel.getvalue()).hexdigest(), wheel='test.whl',
                    url='https://example.invalid/test.whl', files={'dbus_next/test.py': sha256(b'valid').hexdigest()})
        wheel.seek(0)
        prepare = runpy.run_path(str(RUNTIME))['prepare']
        with TemporaryDirectory() as tmp, patch.dict(prepare.__globals__, ROOT=Path(tmp), load_lock=lambda: lock), \
                patch('urllib.request.urlopen', return_value=wheel) as fetch:
            target = prepare()
            fetch.assert_called_once_with(lock['url'], timeout=60)
            self.assertEqual((target/'dbus_next/test.py').read_bytes(), b'valid')
