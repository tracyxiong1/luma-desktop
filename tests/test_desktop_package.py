from pathlib import Path
import os
import py_compile
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import venv


ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'scripts'), *sys.path]):
    from releasectl import python_runtime_ignore
    from validation import supervised_shell_entry


class DesktopPackageTests(unittest.TestCase):
    def test_supervised_shell_reads_only_its_own_main_and_checks_the_source(self):
        with tempfile.TemporaryDirectory() as directory:
            product = Path(directory)
            self.assertEqual(supervised_shell_entry(product), 'shell/main.py')
            shell = product/'shell'
            shell.mkdir()
            entry = shell/'launch.py'
            shutil.copyfile(ROOT/'shell/launch.py', entry)
            self.assertEqual(supervised_shell_entry(product), 'shell/launch.py')
            (product/'main.py').write_text('raise SystemExit(45)\n')
            main = shell/'main.py'
            main.write_text('from time import monotonic_ns\nloaded = monotonic_ns()\n'
                            'def main(entry_ns):\n    assert entry_ns <= loaded\n    return 21\n')
            cache = Path(py_compile.compile(str(main), doraise=True,
                                           invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH))

            def launch():
                return subprocess.run([sys.executable, '-B', str(entry)], cwd=product,
                                      env=dict(os.environ, PYTHONPATH=str(product)), capture_output=True)

            self.assertEqual(launch().returncode, 21)
            # Keep size and timestamp so only the source hash detects the edit.
            original = main.stat()
            main.write_text(main.read_text().replace('return 21', 'return 22'))
            os.utime(main, ns=(original.st_atime_ns, original.st_mtime_ns))
            self.assertEqual(main.stat().st_size, original.st_size)
            self.assertEqual(launch().returncode, 22)
            cache.unlink()
            self.assertEqual(launch().returncode, 22)
            main.unlink()
            self.assertIn(b'FileNotFoundError', launch().stderr)

    def test_producer_packages_and_editable_hooks_are_not_copied(self):
        source = Path('/producer/venv')
        ignore = python_runtime_ignore(source, ROOT/'dependencies/desktop-python-exclusions.txt',
                                       shutil.ignore_patterns('__pycache__'))
        foreign = {'luma', 'luma_desktop-0.1.0.dist-info', '__editable__.luma_desktop-0.1.0.pth',
                   '__editable___luma_desktop_0_1_0_finder.py'}
        self.assertEqual(ignore(source/'lib/python3.11/site-packages', [*foreign, 'PySide6', 'shiboken6']), foreign)
        self.assertFalse(ignore(source/'bin', ['luma']))

    def test_relocation_cannot_fall_back_to_another_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            stage = home/'.build-stage-test'
            stage.mkdir()
            (stage/'scripts').mkdir()
            shutil.copy(ROOT/'scripts/desktop_package.py', stage/'scripts')
            shutil.copytree(ROOT/'src/luma', stage/'src/luma')
            venv.EnvBuilder(symlinks=True).create(stage/'.local/venv')
            subprocess.run([stage/'.local/venv/bin/python', '-IB', stage/'scripts/desktop_package.py'], check=True)
            installed = stage.rename(home/'installed')
            (installed/'bundle.json').write_text('{}')
            self.assertFalse((installed/'src/luma').exists())
            code = ('import sys; from desktop_package import activate; '
                    'before = sys.path.copy(); activate(); import luma; activate(); '
                    'assert sys.path == before and luma is sys.modules["luma"]; print(luma.__file__)')
            command = [installed/'.local/venv/bin/python', '-B', '-c', code]
            env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, (installed/'scripts', ROOT/'src'))))
            location = Path(subprocess.check_output(command, cwd=home, env=env, text=True).strip())
            self.assertTrue(location.is_relative_to(installed/'.local/venv'))
            mixed = subprocess.run([*command[:-1], 'import luma; '+code], cwd=home, env=env,
                                   capture_output=True, text=True)
            self.assertNotEqual(mixed.returncode, 0)
            self.assertIn('another installation', mixed.stderr)
            location.rename(location.with_name('missing'))
            failure = subprocess.run(command, cwd=home, env=env, capture_output=True, text=True)
            self.assertNotEqual(failure.returncode, 0)
            self.assertIn('Missing Luma application package', failure.stderr)

    def test_source_models_and_shell_probe(self):
        subprocess.run([sys.executable, '-B', '-c', """
from desktop_package import activate
activate()
from luma.files.models import FavoriteModel, TabModel
from luma.shell.startup import ShellHealth, parse_args
from PySide6.QtCore import QCoreApplication
import socket
app = QCoreApplication([])
assert parse_args(['--demo']).demo and not parse_args([]).demo
peer, channel = socket.socketpair()
with peer, channel:
    peer.settimeout(1)
    health = ShellHealth(channel, app)
    peer.send(b'P')
    app.processEvents()
    assert peer.recv(1) == b'A'
    health.close()
tabs = TabModel([], app)
tabs.update([{'id': 1}, {'id': 2}])
tabs.move(0, 1)
assert tabs.data(tabs.index(0), tabs.EntryRole)['id'] == 2
favorites = FavoriteModel([], app)
favorites.update([{'key': 'a'}, {'key': 'b'}])
favorites.update([{'key': 'b'}, {'key': 'a'}])
assert favorites.data(favorites.index(0), favorites.EntryRole)['key'] == 'b'
"""], cwd=ROOT/'scripts', check=True)
