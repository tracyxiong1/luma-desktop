import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from compile_release_qml import compile_qml


class ReleaseQmlTests(unittest.TestCase):
    def test_relocated_bundle_loads_adjacent_bytecode_with_an_empty_user_cache(self):
        from PySide6.QtCore import QLibraryInfo
        compiler = Path(QLibraryInfo.path(QLibraryInfo.LibraryPath.LibraryExecutablesPath)) / 'qmlcachegen'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'build'
            directories = ('shell', 'files', 'settings', 'ui/Luma', 'screen_text', 'portal', 'continuity')
            for index, directory in enumerate(directories):
                source = root / directory / 'Test.qml'
                source.parent.mkdir(parents=True)
                source.write_text('import QtQml\nQtObject { property int answer: %d }\n' % index)
            compile_qml(root, compiler)
            installed = root.rename(Path(tmp) / 'installed')
            subprocess.run([sys.executable, '-IB', '-c', """
from pathlib import Path
from PySide6.QtCore import QCoreApplication, QUrl
from PySide6.QtQml import QQmlComponent, QQmlEngine
app = QCoreApplication([])
engine = QQmlEngine()
import sys
for index, directory in enumerate(sys.argv[1:]):
    source = Path(directory, 'Test.qml').resolve()
    component = QQmlComponent(engine, QUrl.fromLocalFile(str(source)))
    assert component.isReady(), component.errorString()
    obj = component.create()
    assert obj.property('answer') == index
    assert str(source.with_suffix('.qmlc')) in Path('/proc/self/maps').read_text()
""", *directories], cwd=installed, check=True, env=dict(os.environ, XDG_CACHE_HOME=str(Path(tmp) / 'cache')))

    def test_symlink_output_is_not_followed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'files').mkdir()
            source = root / 'files/Test.qml'
            source.touch()
            source.with_suffix('.qmlc').symlink_to(root / 'outside')
            with self.assertRaises(ValueError):
                compile_qml(root, 'unused')
