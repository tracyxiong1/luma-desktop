from datetime import date, datetime, timedelta
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from application_service import ApplicationService, EntryError
from usage_store import UsageStore

FILES = 'org.luma.Files.desktop'
NOTES = 'org.luma.Notes.desktop'


class LaunchPass(unittest.TestCase):
    def setUp(self):
        profile = TemporaryDirectory()
        self.addCleanup(profile.cleanup)
        self.service = SimpleNamespace(usage_state=profile.name)
        self.store = UsageStore(profile.name)
        self.addCleanup(self.store.close)
        self.store.enable(True)
        today = date.today()
        self.noon = datetime.combine(today, datetime.min.time()).replace(hour=12).timestamp()
        self.midnight = datetime.combine(today + timedelta(days=1), datetime.min.time()).timestamp()
        self.store.record(self.store.mode()[1], [
            (day.isoformat(), app, app, 60000)
            for app in (FILES, NOTES) for day in (today, today + timedelta(days=1))])
        for app in (FILES, NOTES):
            self.store.set_launch_limit(app, 1)

    def launch(self, app=FILES):
        ApplicationService.require_launch_budget(self.service, app)

    def test_pass_is_per_app_and_cannot_renew_before_expiry(self):
        with patch('usage_store.time.time', return_value=self.noon) as now:
            self.store.allow_launch_briefly(FILES)
            self.launch()
            with self.assertRaises(EntryError):
                self.launch(NOTES)
            now.return_value += 899
            self.launch()
            self.store.allow_launch_briefly(FILES)
            now.return_value += 1
            with self.assertRaisesRegex(EntryError, '15 minutes'):
                self.launch()

    def test_rollover_and_backwards_clock(self):
        with patch('usage_store.time.time', return_value=self.midnight - 5) as now:
            self.store.allow_launch_briefly(FILES)
            self.launch()
            for instant in (self.midnight - 6, self.midnight):
                now.return_value = instant
                with self.assertRaises(EntryError):
                    self.launch()

    def test_revoke_and_recreate_limit(self):
        self.store.allow_launch_briefly(FILES)
        self.store.set_launch_exception(FILES, False)
        with self.assertRaises(EntryError):
            self.launch()
        self.store.allow_launch_briefly(FILES)
        self.store.set_launch_limit(FILES, 0)
        self.launch()
        self.store.set_launch_limit(FILES, 1)
        with self.assertRaises(EntryError):
            self.launch()


if __name__ == '__main__':
    unittest.main()
