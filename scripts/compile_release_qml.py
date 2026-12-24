"""Build adjacent Qt bytecode in a private release staging tree before sealing."""
from pathlib import Path
import subprocess
import sys


def compile_qml(root, compiler):
    # Keep the sources for Qt's fallback. Relative paths allow the finished
    # tree to move from the build directory into the installation store.
    for directory in ('shell', 'files', 'settings', 'ui/Luma', 'screen_text', 'portal', 'continuity'):
        for source in sorted((root / directory).glob('*.qml')):
            relative = source.relative_to(root)
            output = relative.with_suffix('.qmlc')
            if source.is_symlink() or (root / output).is_symlink():
                raise ValueError(f'Unexpected QML link: {relative}')
            subprocess.run([compiler, '--only-bytecode', '-o', output, relative], cwd=root, check=True)


if __name__ == '__main__':
    root = Path(__file__).resolve().parents[1]
    if (not root.name.startswith('.build-stage-') or Path(sys.prefix).resolve() != root / '.local/venv'
            or not (root / 'target/release/luma-compositor').is_file()):
        raise SystemExit('Use the staged release interpreter and compositor')
    from PySide6.QtCore import QLibraryInfo
    tools = Path(QLibraryInfo.path(QLibraryInfo.LibraryPath.LibraryExecutablesPath))
    compile_qml(root, tools / 'qmlcachegen')
