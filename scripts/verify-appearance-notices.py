#!/usr/bin/env python3
"""Check preference notifications while a failed appearance change awaits retry."""
import fcntl
import os
import tempfile

from PySide6.QtGui import QGuiApplication

from appearance import Appearance


def check(app):
    theme = Appearance(app)
    assert theme.chooseReducedMotion(True)
    saved = theme.path.read_bytes()
    with theme.path.with_name('appearance.lock').open('r+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert not theme.chooseReducedMotion(False)
        failure = theme.error
        assert failure and theme.reduceMotion
    # The shared monitor reports the directory even for unrelated file changes.
    sibling = theme.path.with_name('unrelated')
    sibling.touch()
    theme.watcher.notice(str(sibling.parent))
    assert theme.error == failure, 'an unrelated directory notice cleared the save error'
    assert theme.path.read_bytes() == saved and theme.reduceMotion
    assert theme.chooseReducedMotion(False)
    assert not theme.error and not theme.reduceMotion
    repaired = theme.path.read_bytes()
    theme.path.write_text('{')
    theme.watcher.notice(str(theme.path.parent))
    assert theme.error and not theme.reduceMotion
    theme.path.write_bytes(repaired)
    theme.watcher.notice(str(theme.path.parent))
    assert not theme.error and not theme.reduceMotion
    print('failed save survives sibling changes, retry and same-value repair clear errors')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as directory:
        os.environ.update(HOME=directory, XDG_CONFIG_HOME=directory, XDG_RUNTIME_DIR=directory,
                          QT_QPA_PLATFORM='offscreen', QT_QUICK_BACKEND='software')
        check(QGuiApplication([]))
