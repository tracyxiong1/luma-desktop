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
    import desktop_package
    from validation_remote import supports_remote_fixed_size
    from releasectl import python_runtime_ignore
    from validation import session_python, shell_receipts_source, supervised_shell_entry, trash_monitor_sources


class DesktopPackageTests(unittest.TestCase):
    def test_verifiers_use_the_selected_session_interpreter_and_trash_modules(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            monitor = root/'files/trash_monitor.py'
            monitor.parent.mkdir()
            monitor.write_text('from luma.files.mounts import trash_roots\n')
            self.assertEqual(session_python(root), '/usr/bin/python3')
            names = ('directory.py', 'mounts.py')
            self.assertEqual(trash_monitor_sources(root), tuple('src/luma/files/'+name for name in names))
            (root/'bundle.json').write_text('{}')
            self.assertEqual(session_python(root), str(root/'.local/venv/bin/python'))
            (root/'src/luma/files').mkdir(parents=True)
            with self.assertRaises(ValueError):
                trash_monitor_sources(root)
            package = '.local/venv/lib/python3.11/site-packages/luma/files'
            (root/package).mkdir(parents=True)
            self.assertEqual(trash_monitor_sources(root), tuple(package+'/'+name for name in names))
            monitor.write_text('from trash_entries import trash_roots\n')
            self.assertEqual(trash_monitor_sources(root), ())

    def test_private_site_must_be_unique_and_cannot_follow_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            prefix = root/'.local/venv'
            site = prefix/'lib/python3.11/site-packages'
            other = prefix/'lib/python3.12/site-packages'
            site.mkdir(parents=True)
            with (patch.object(desktop_package, 'ROOT', root), patch.object(sys, 'prefix', str(prefix)),
                  patch('site.getsitepackages') as locations):
                locations.return_value = [str(site), str(site), str(root/'foreign/site-packages')]
                self.assertEqual(desktop_package.site_packages(), site)
                locations.return_value = [str(site), str(other)]
                with self.assertRaisesRegex(RuntimeError, 'install layout'):
                    desktop_package.site_packages()
                locations.return_value = [str(other)]
                other.parent.mkdir()
                other.symlink_to(site, target_is_directory=True)
                with self.assertRaisesRegex(RuntimeError, 'bundled desktop interpreter'):
                    desktop_package.site_packages()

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
            main.write_text('from time import monotonic_ns, process_time_ns, thread_time_ns\n'
                            'loaded, process, gui = monotonic_ns(), process_time_ns(), thread_time_ns()\n'
                            'def main(entry_ns, cpu):\n    assert entry_ns <= loaded\n'
                            '    assert cpu[0] <= process and cpu[1] <= gui\n    return 21\n')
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
            (stage/'files').mkdir()
            shutil.copy(ROOT/'files/scan.py', stage/'files')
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
            # The session imports the shared directory watcher before parsing its options.
            for name in ('env.sh', 'run-session.sh', 'session_entry.py', 'desktop_catalog.py',
                         'application_catalog_watch.py'):
                shutil.copy(ROOT/'scripts'/name, installed/'scripts')
            (installed/'scripts/run-session.py').write_text(
                'from application_catalog_watch import CatalogWatch\nimport luma, sys\n'
                'print("--remote-fixed-size" if "--help" in sys.argv else luma.__file__)\n')
            launched = subprocess.check_output(['bash', installed/'scripts/run-session.sh'], cwd=home, text=True)
            self.assertEqual(Path(launched.strip()), location)
            self.assertTrue(supports_remote_fixed_size(installed))
            worker = [*command[:-1], 'import runpy, sys; scan = runpy.run_path(sys.argv[1]); '
                      'from luma.files import directory; assert scan["display"] is directory.display; '
                      'assert scan["watch"] is directory.watch; print(directory.__file__)',
                      installed/'files/scan.py']
            helper = Path(subprocess.check_output(worker, cwd=home, env=env, text=True).strip())
            self.assertEqual(helper, location.parent/'files/directory.py')
            receipts = location.parent/'shell/input_receipts.py'
            self.assertEqual(installed/shell_receipts_source(installed), receipts)
            probe = [*command[:-1], 'from desktop_package import activate; activate(); '
                     'from importlib.util import find_spec; '
                     'spec = find_spec("luma.shell.input_receipts"); print(spec and spec.origin)']
            self.assertEqual(subprocess.check_output(probe, cwd=home, env=env, text=True).strip(), str(receipts))
            receipts.unlink()
            with self.assertRaises(ValueError):
                shell_receipts_source(installed)
            self.assertEqual(subprocess.check_output(probe, cwd=home, env=env, text=True).strip(), 'None')
            helper.unlink()
            missing = subprocess.run(worker, cwd=home, env=env, capture_output=True, text=True)
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn('luma.files.directory', missing.stderr)
            mixed = subprocess.run([*command[:-1], 'import luma; '+code], cwd=home, env=env,
                                   capture_output=True, text=True)
            self.assertNotEqual(mixed.returncode, 0)
            self.assertIn('another installation', mixed.stderr)
            location.rename(location.with_name('missing'))
            failure = subprocess.run(command, cwd=home, env=env, capture_output=True, text=True)
            self.assertNotEqual(failure.returncode, 0)
            self.assertIn('Missing Luma application package', failure.stderr)

    def test_shell_workers_use_directory_helpers_without_importing_the_files_scanner(self):
        subprocess.run([sys.executable, '-B', '-c', r"""
import errno, os, sys
from pathlib import Path
from unittest.mock import patch
before = sys.path.copy()
import desktop_items_scan
assert sys.path == before
import file_search_worker
from luma.files.directory import display, watch
from luma.shell.search import search_text
assert sys.path == before and 'scan' not in sys.modules and 'catalog_search' not in sys.modules
assert file_search_worker.search_text is search_text
assert search_text('  résumé　ＦＩＬＥＳ　工作区  ') == 'resume files 工作区'
assert desktop_items_scan.display is file_search_worker.display is display
assert desktop_items_scan.watch is watch
assert display(os.fsdecode(b'a\n\r\t\x00\x7f\xff')) == r'a\n\r\t\x00\x7f' + '\ufffd'
with (patch('ctypes.CDLL') as libc, patch('ctypes.get_errno', return_value=errno.ENOSPC),
      patch('os.close') as close):
    libc.return_value.inotify_init1.return_value = 42
    libc.return_value.inotify_add_watch.return_value = -1
    assert watch(Path.cwd()) == (None, errno.ENOSPC)
    close.assert_called_once_with(42)
"""], cwd=ROOT/'scripts', check=True)

    def test_files_load_the_input_bridge_only_for_managed_windows(self):
        subprocess.run([sys.executable, '-B', '-c', r"""
import os, sys
from unittest.mock import patch

reads = []
def record(event, args):
    if event == 'open' and 'input_receipts.' in str(args[0]):
        reads.append(args[0])
sys.addaudithook(record)
os.environ.pop('LUMA_SHELL_INPUT_RECEIPTS', None)
import chooser, main
with patch.object(main, 'QGuiApplication') as plain:
    assert main.create_application(sys.argv) is plain.return_value
    plain.assert_called_once_with(sys.argv)
    assert not reads, reads
    os.environ['LUMA_SHELL_INPUT_RECEIPTS'] = '1'
    from luma.shell import input_receipts
    with patch.object(input_receipts, 'ReceiptApplication') as managed:
        app = main.create_application(sys.argv)
        managed.assert_called_once_with(sys.argv)
        assert app is managed.return_value
        app.install_input_receipts.assert_called_once_with()
    plain.assert_called_once_with(sys.argv)
assert input_receipts.QGuiApplication.instance() is None
"""], cwd=ROOT/'files', check=True)

    def test_standalone_notes_loads_without_the_desktop_services(self):
        for mode in ('probe', 'editor', 'document', 'restore'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                subprocess.run([sys.executable, '-B', '-c', r"""
import json, os, runpy, sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path.cwd().parent / 'scripts'))
from qt_runtime import preload_python_gui
preload_python_gui()
from PySide6.QtGui import QGuiApplication
from PySide6.QtQuick import QQuickItem

mode = sys.argv[1]
sys.argv[:] = ['main.py', '--demo']
expected = ''
if mode != 'probe':
    os.environ['LUMA_APPLICATION_INSTANCE'] = 'test'
if mode in ('document', 'restore'):
    source = Path.home() / 'Example note.txt'
    expected = 'Example note'
    source.write_text(expected, encoding='utf-8')
    if mode == 'document':
        sys.argv.append(str(source))
    else:
        os.environ.update(LUMA_MANAGED_NOTES='restore', XDG_STATE_HOME=str(Path.home()))
        record = Path.home() / 'notes-document.json'
        record.write_text(json.dumps(dict(version=1, document=str(source))))
        record.chmod(0o600)

# Stop just after the application selected the Notes path. Keep the
# launch arguments, the production QML and the built-in models intact.
def verify():
    assert QGuiApplication.applicationName() == 'Luma Notes'
    window, = (w for w in QGuiApplication.topLevelWindows() if w.property('documentMode') is not None)
    assert window.property('documentMode') == (mode != 'probe')
    assert window.findChild(QQuickItem, 'editor').property('text') == expected
    assert not {'dock_trash', 'gtk_menu', 'file_search', 'luma.shell.input_receipts'} & sys.modules.keys()
    return 0

with patch.object(QGuiApplication, 'exec', side_effect=verify) as loop:
    try:
        runpy.run_path('main.py', run_name='__main__')
    except SystemExit as exc:
        assert exc.code == 0
    loop.assert_called_once()
""", mode], cwd=ROOT/'shell', check=True, timeout=20,
                    env=dict(PATH=os.environ['PATH'], HOME=tmp, XDG_RUNTIME_DIR=tmp,
                             QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software'))

    def test_source_models_and_shell_probe(self):
        subprocess.run([sys.executable, '-B', '-c', """
from desktop_package import activate
activate()
from luma.files.models import FavoriteModel, TabModel
from luma.shell.startup import ShellHealth, parse_args, trace_startup
from PySide6.QtCore import QCoreApplication
from contextlib import redirect_stdout
import io, os, socket
with redirect_stdout(io.StringIO()) as trace:
    os.environ.pop('LUMA_SHELL_STARTUP_TRACE', None)
    trace_startup('entry')
    assert trace.getvalue() == ''
    os.environ['LUMA_SHELL_STARTUP_TRACE'] = '1'
    trace_startup('entry', 31, (13, 7))
    assert trace.getvalue().splitlines() == ['Shell startup entry 31', 'Shell cpu entry 13 7']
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
