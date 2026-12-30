"""Exercise the real desktop and session parsers without launching a desktop."""
import argparse
from contextlib import redirect_stderr
from io import StringIO
import runpy
import sys
import unittest
from unittest.mock import patch

from harness import cli
from scripts.remote_idle_options import add_idle_options, idle_seconds


SCRIPTS = cli.ROOT/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    session = runpy.run_path(str(SCRIPTS/'run-session.py'))['main']


def gateway_flags(argv):
    with patch.object(sys, 'argv', argv), patch.dict('os.environ', LUMA_VERIFIER_PID='0'), \
            patch.dict(session.__globals__, launch_generation=lambda parser, args: args.gateway_idle_flags):
        return session()


class RemoteIdleOptions(unittest.TestCase):
    def test_desktop_to_gateway(self):
        gateway = argparse.ArgumentParser()
        add_idle_options(gateway, gateway=True)
        cases = [
            ([], (0, 0)),
            (['--remote-idle-timeout', '0'], (0, 0)),
            (['--remote-idle-timeout', '1'], (1, 0)),
            (['--remote-idle-timeout', '7'], (7, 3)),
            (['--remote-idle-timeout', '2147483647'], (2147483647, 60)),
            (['--remote-idle-timeout', '30', '--remote-idle-warning', '0'], (30, 0)),
            (['--remote-idle-timeout', '30', '--remote-idle-warning', '29'], (30, 29)),
        ]
        for options, expected in cases:
            with self.subTest(options=options), patch.object(cli.os, 'execv') as execute:
                cli.main(['desktop', *options])
                flags = gateway_flags(execute.call_args.args[1])
                self.assertEqual(flags, gateway_flags(['run-session', '--with-remote', *options]))
                self.assertEqual(idle_seconds(gateway, gateway.parse_args(flags), gateway=True), expected)
                if expected[0]:
                    self.assertEqual(flags, ('--idle-timeout', str(expected[0]), '--idle-warning', str(expected[1])))
                else:
                    self.assertFalse(flags)

    def test_reject_invalid_policy_before_launch(self):
        for options in (['--remote-idle-timeout', '-1'], ['--remote-idle-timeout', '2147483648'],
                        ['--remote-idle-timeout', '1.5'], ['--remote-idle-warning', '1'],
                        ['--remote-idle-timeout', '5', '--remote-idle-warning', '-1'],
                        ['--remote-idle-timeout', '5', '--remote-idle-warning', '5'],
                        ['--remote-idle-timeout', '5', '--remote-idle-warning', '6']):
            with self.subTest(options=options), redirect_stderr(StringIO()), patch.object(cli.os, 'execv') as execute:
                with self.assertRaises(SystemExit) as error:
                    cli.main(['desktop', *options])
                self.assertEqual(error.exception.code, 2)
                execute.assert_not_called()
                with self.assertRaises(SystemExit) as error:
                    gateway_flags(['run-session', '--direct-desktop', *options])
                self.assertEqual(error.exception.code, 2)

    def test_options_require_remote_session(self):
        with redirect_stderr(StringIO()) as errors, self.assertRaises(SystemExit):
            gateway_flags(['run-session', '--remote-idle-timeout', '10'])
        self.assertIn('require --with-remote or --direct-desktop', errors.getvalue())
