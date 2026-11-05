"""Independent Qt Quick process; Wayland owns all native surfaces and input."""
import argparse
import os
from pathlib import Path
import sys

from PySide6.QtCore import QObject, Slot, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine


class Probe(QObject):
    @Slot(str)
    def record(self, text):
        # This is the dedicated input fixture, never ordinary application content.
        if os.environ.get("LUMA_TEST_INPUT_LOG"):
            Path(os.environ["LUMA_TEST_INPUT_LOG"]).write_text(text)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--demo", action="store_true")
    args = parser.parse_args()
    app = QGuiApplication(sys.argv)
    app.setDesktopFileName("org.luma.Probe" if args.demo else "org.luma.Shell")
    app.setApplicationName("Luma Notes" if args.demo else "Luma")
    engine = QQmlApplicationEngine()
    probe = Probe()
    engine.rootContext().setContextProperty("probe", probe)
    engine.load(QUrl.fromLocalFile(str(Path(__file__).with_name("Probe.qml" if args.demo else "Shell.qml"))))
    if not engine.rootObjects():
        return 1
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())

