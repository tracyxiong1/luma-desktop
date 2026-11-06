"""Use the session's selected Gui before PySide's wheel RPATH takes effect."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
from qt_runtime import preload_python_gui


def prepare_python_qt():
    preload_python_gui()
