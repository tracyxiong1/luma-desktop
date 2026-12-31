"""Build the release workspace's Shell, Settings and Notes bytecode once, seed each private Qt cache separately."""
import hashlib
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import zipfile


ARCHIVE = Path('.local/shell-qml.zip')
COMPONENTS = ('shell/Shell.qml', 'settings/Displays.qml', 'shell/Probe.qml')
CACHE_FILE = re.compile(r'[0-9a-f]{40}\.qmlc')
SIZE_LIMIT = 16 * 1024 * 1024
OVERRIDES = ('QML_DISK_CACHE_PATH', 'QML_DISK_CACHE', 'QML_DISABLE_DISK_CACHE', 'QML_FORCE_DISK_CACHE')


def inputs(root):
    # Qt's file URLs are absolute. Include the contents as well as the
    # timestamps so a restored checkout cannot revive stale bytecode.
    digest = hashlib.sha256(os.fsencode(root))
    for source in COMPONENTS:
        digest.update(os.fsencode(source) + b'\0')
    # The Notes picker imports ../files, including PlaceSymbol.qml. Cover
    # nested local components and changes to the set of compiled roots too.
    for folder in ('shell', 'settings', 'ui/Luma', 'files'):
        for path in sorted((root/folder).rglob('*')):
            if path.name not in ('qmldir', 'requirements.txt') and path.suffix not in ('.qml', '.js', '.mjs'):
                continue
            digest.update(os.fsencode(path.relative_to(root)) + b'\0')
            digest.update(path.stat().st_mtime_ns.to_bytes(8, "big", signed=True))
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest().encode('ascii')


def seed(root, run, environment):
    """Only Shell, Settings and Notes use the session cache. Respect overrides and installed releases."""
    archive = root/ARCHIVE
    if (any(name in environment for name in OVERRIDES)
            or (root/'shell/Shell.qmlc').exists() or not archive.is_file()):
        return False
    try:
        fd = os.open(archive, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or info.st_size > SIZE_LIMIT):
                return False
            with zipfile.ZipFile(stream) as bundle:
                files = bundle.infolist()
                if (bundle.comment != inputs(root) or not files or sum(f.file_size for f in files) > SIZE_LIMIT
                        or any(f.compress_type != zipfile.ZIP_STORED or not CACHE_FILE.fullmatch(f.filename)
                               for f in files)):
                    return False
                folder = Path(tempfile.mkdtemp(prefix='shell-qml-', dir=run))
                for entry in files:
                    with (folder/entry.filename).open('xb') as output:
                        output.write(bundle.read(entry))
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile):
        # Cache misses and corrupt archives must not block the source path.
        return False
    environment['QML_DISK_CACHE_PATH'] = str(folder)
    return True


def build(root):
    if (root/'shell/Shell.qmlc').exists() or not (root/'.git').exists():
        return
    key = inputs(root)
    archive = root/ARCHIVE
    with tempfile.TemporaryDirectory(dir=archive.parent) as directory:
        work = Path(directory)
        cache = work/'cache'
        os.environ.update(HOME=str(work), XDG_CONFIG_HOME=str(work/'config'), XDG_DATA_HOME=str(work/'data'),
                          QML_DISK_CACHE_PATH=str(cache), XDG_CACHE_HOME=str(work), XDG_RUNTIME_DIR=str(work),
                          QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software')
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QGuiApplication
        from PySide6.QtQml import QQmlComponent, QQmlEngine
        app = QGuiApplication(sys.argv)
        app.setApplicationName('Luma')
        engine = QQmlEngine()
        # Loading components compiles their dependencies without creating
        # windows, reading preferences or starting the applications.
        for source in COMPONENTS:
            component = QQmlComponent(engine, QUrl.fromLocalFile(str(root/source)))
            if not component.isReady():
                raise RuntimeError(component.errorString() or f'{source} is not ready')
        files = sorted(cache.glob('*.qmlc'))
        if not files or any(not CACHE_FILE.fullmatch(f.name) for f in files) or inputs(root) != key:
            raise RuntimeError('No stable workspace QML cache was produced')
        staged = work/'cache.zip'
        with zipfile.ZipFile(staged, 'x') as bundle:
            bundle.comment = key
            for path in files:
                bundle.write(path, path.name)
        if staged.stat().st_size > SIZE_LIMIT:
            raise RuntimeError('Workspace QML cache exceeded its size budget')
        staged.chmod(0o600)
        staged.replace(archive)
        print(f'Prepared {len(files)} workspace Shell, Settings and Notes QML components')


if __name__ == '__main__':
    if not any(name in os.environ for name in OVERRIDES):
        build(Path(__file__).resolve().parents[1])
