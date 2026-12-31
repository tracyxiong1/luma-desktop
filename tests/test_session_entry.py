"""Check the long-lived Python services' entry points with inert siblings."""
import json
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
SERVICES = [('scripts/session_entry.py', 'scripts/run-session.py', []),
            ('remote/gateway_entry.py', 'remote/gateway.py', ['-B', '-S'])]


class SessionEntryTests(unittest.TestCase):
    def test_sibling_runs_as_main_in_the_original_process(self):
        for entry, service, flags in SERVICES:
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as temp:
                folder = Path(temp).resolve()
                script = folder/service
                script.parent.mkdir()
                shutil.copyfile(ROOT/entry, folder/entry)
                script.write_text(
                    'import json, os, sys\n'
                    'print(json.dumps([__name__, __file__, sys.argv, os.getpid(), sys.path[0], '
                    'os.read(int(sys.argv[-1]), 1).decode()]))\n'
                    'raise SystemExit(17)\n')
                with tempfile.TemporaryFile() as stream:
                    stream.write(b'x')
                    stream.seek(0)
                    args = ['--output-dir', 'path with spaces', str(stream.fileno())]
                    with subprocess.Popen(['/usr/bin/python3', *flags, str(folder/entry), service, *args],
                                          cwd=folder.parent, stdout=subprocess.PIPE,
                                          pass_fds=(stream.fileno(),)) as child:
                        output, _ = child.communicate(timeout=10)
                    self.assertEqual(child.returncode, 17)
                    self.assertEqual(json.loads(output), ['__main__', str(script), [str(script), *args],
                                                          child.pid, str(script.parent), 'x'])

    def test_entry_rejects_an_unrelated_target(self):
        for entry, service, flags in SERVICES:
            with self.subTest(entry=entry):
                result = subprocess.run(['/usr/bin/python3', *flags, str(ROOT/entry), 'other.py'],
                                        capture_output=True, text=True, timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f'Expected {service}', result.stderr)

    def test_optional_heap_trim(self):
        release = runpy.run_path(str(ROOT/'scripts/session_memory.py'))['release_startup_heap']
        with patch('ctypes.CDLL', return_value=object()):
            release()
        with patch('ctypes.CDLL', side_effect=OSError):
            release()
        trim = Mock()
        with patch('ctypes.CDLL', return_value=Mock(malloc_trim=trim)):
            release()
        trim.assert_called_once_with(0)
