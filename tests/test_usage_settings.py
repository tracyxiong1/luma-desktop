from contextlib import closing
from datetime import date
from pathlib import Path
import os
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication


ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'settings'), str(ROOT/'scripts')]
from usage_settings import UsageTime
from usage_store import UsageStore


class UsageSettingsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QCoreApplication.instance() or QCoreApplication([])

    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory()))
        self.state = base/'state'
        runtime = base/'runtime'
        runtime.mkdir(mode=0o700)
        (runtime/'usage-time.ready').touch()
        self.enterContext(patch.dict(os.environ, LUMA_USAGE_TIME='1', XDG_STATE_HOME=str(self.state),
                                     XDG_RUNTIME_DIR=str(runtime)))
        self.settings = UsageTime(None)
        self.addCleanup(self.settings.close)

    def test_contended_refresh_keeps_rows_until_the_next_successful_read(self):
        sample = (date.today().isoformat(), 'org.luma.Files.desktop', 'Files', 1000)
        with closing(UsageStore(self.state)) as writer:
            writer.enable(True)
            writer.record(writer.mode()[1], [sample])
            self.settings.refresh()
            original = self.settings.model
            self.assertTrue(original['enabled'])
            self.assertEqual(self.settings.rows.rowCount(), 1)
            with closing(sqlite3.connect(self.state/'application-usage.sqlite3')) as lock:
                lock.execute('BEGIN EXCLUSIVE')
                self.settings.refresh()
                self.assertEqual(self.settings.model, original)
                self.assertEqual(self.settings.rows.rowCount(), 1)
                lock.rollback()
            writer.record(writer.mode()[1], [sample])
            self.settings.refresh()
            self.assertEqual(self.settings.model['total'], 2000)

    def test_unsupported_schema_reports_unavailable(self):
        with closing(UsageStore(self.state)) as writer:
            writer.db.execute('PRAGMA user_version = 999')
        self.settings.refresh()
        self.assertFalse(self.settings.model['usable'])
        self.assertTrue(self.settings.model['message'])
