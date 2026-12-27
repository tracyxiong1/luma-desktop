"""Exercise private browser evidence without starting a browser or Playwright."""
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'scripts'), *sys.path]):
    import validation_browser as fixture


class BrowserEvidence(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.driver = Mock()
        self.driver.chromium.launch.return_value.browser_type.name = 'chromium'
        self.driver.firefox.launch.return_value.browser_type.name = 'firefox'

    def proc(self, path, *parts):
        self.assertEqual(path, '/proc')
        return self.root.joinpath(*parts)

    def test_child_is_the_single_new_driver_across_all_tasks(self):
        for n in (1, 2, 3):
            (self.root/'9/task'/str(n)).mkdir(parents=True)
        (self.root/'9/task/2/children').write_text('11 12')
        children = self.root/'9/task/1/children'
        for new in ('11', '11 13 14', '11 13'):
            with self.subTest(new=new), patch.object(fixture, 'Path', self.proc), patch('os.getpid', return_value=9):
                children.write_text('11')
                run = MagicMock()
                def start():
                    children.write_text(new)
                    return self.driver
                run.return_value.__enter__.side_effect = start
                if new == '11 13':
                    with fixture.browser_driver(run) as snapshot:
                        self.assertEqual(snapshot, (self.driver, 13))
                else:
                    with self.assertRaises(ValueError), fixture.browser_driver(run):
                        self.fail('ambiguous driver accepted')
                run.return_value.__exit__.assert_called_once()

    def test_digest_follows_the_process_and_each_engine_gets_a_private_home(self):
        launcher = self.root/'wrapper'
        launcher.write_bytes(b'launcher')
        (self.root/'42').mkdir()
        (self.root/'42/exe').write_bytes(b'actual executable')
        for kind in ('chromium', 'firefox'):
            home = self.root/kind
            launch = getattr(self.driver, kind).launch
            with self.subTest(kind=kind), patch.object(fixture, 'Path', self.proc), \
                    patch.object(fixture, 'direct_children', side_effect=[{8}, {42, 8}]), \
                    patch.dict(os.environ, {'HOME': 'other', 'LANG': 'C'}, clear=True):
                with fixture.headless_browser(self.driver, 13, home, kind, launcher) as (browser, digest):
                    self.assertIs(browser, launch.return_value)
                    self.assertEqual(digest, hashlib.sha256(b'actual executable').hexdigest())
                    self.assertEqual(home.stat().st_mode & 0o777, 0o700)
                    expected = dict(HOME=str(home), LANG='C', XDG_CONFIG_HOME=str(home/'config'),
                                    XDG_CACHE_HOME=str(home/'cache'), XDG_DATA_HOME=str(home/'data'))
                    opts = {} if kind == 'firefox' else dict(chromium_sandbox=True,
                        args=['--disable-gpu', '--disable-background-networking'])
                    launch.assert_called_once_with(executable_path=launcher, env=expected, **opts)
                    self.assertEqual(os.environ['HOME'], 'other')
                    browser.close.assert_not_called()
                browser.close.assert_called_once_with()

    def test_missing_or_ambiguous_process_and_wrong_engine_close_the_browser(self):
        launch = self.driver.chromium.launch
        for children, engine, error in (({8}, 'chromium', ValueError), ({8, 9, 10}, 'chromium', ValueError),
                                        ({8, 9}, 'firefox', AssertionError), ({8, 9}, 'chromium', FileNotFoundError)):
            launch.reset_mock()
            launch.return_value.browser_type.name = engine
            with self.subTest(error=error), patch.object(fixture, 'Path', self.proc), \
                    patch.object(fixture, 'direct_children', side_effect=[{8}, children]):
                with self.assertRaises(error), fixture.headless_browser(
                        self.driver, 13, self.root/f'{error.__name__}-{len(children)}', 'chromium', None):
                    self.fail('browser accepted without unique executable proof')
                launch.return_value.close.assert_called_once_with()

    def test_reused_home_and_mismatched_helper_are_rejected(self):
        with self.assertRaises(FileExistsError), fixture.headless_browser(self.driver, 13, self.root, 'chromium', None):
            self.fail('existing home accepted')
        self.driver.chromium.launch.assert_not_called()
        name = 'validation_browser.py'
        self.assertEqual(fixture.browser_sources(ROOT), {name: hashlib.sha256((ROOT/'scripts'/name).read_bytes()).hexdigest()})
        (self.root/'scripts').mkdir()
        (self.root/'scripts'/name).write_text('different')
        with self.assertRaises(AssertionError):
            fixture.browser_sources(self.root)
