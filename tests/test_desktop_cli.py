"""Check desktop presets without starting a session or changing the release."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import shlex
import unittest
from unittest.mock import patch

from harness import cli


class DesktopCommand(unittest.TestCase):
    def test_temporary_session(self):
        with patch.object(cli.os, 'execv') as execute:
            cli.main(['desktop'])
        command, argv = execute.call_args.args
        self.assertEqual(command, str(cli.ROOT/'scripts/run-session.sh'))
        self.assertEqual(argv, [command, '--profile', 'release', '--direct-desktop',
                                '--with-xwayland', '--with-ime', '--with-x11-ime'])

    def test_named_bundle_paths_and_opt_in(self):
        result = StringIO()
        with redirect_stdout(result), patch.object(cli.os, 'execv') as execute:
            self.assertEqual(cli.main(['desktop', '--installed-bundle', 'my releases', 'candidate',
                                       '--session-profile', 'private profile', '--output-dir', 'new run',
                                       '--clipboard', '--files', '--audio', '--dry-run']), 0)
        execute.assert_not_called()
        argv = shlex.split(result.getvalue())
        self.assertEqual(argv[2:8], ['--store', str(Path.cwd()/'my releases'), 'launch',
                                     '--bundle', 'candidate', '--'])
        self.assertEqual(argv[argv.index('--session-profile') + 1], str(Path.cwd()/'private profile'))
        self.assertEqual(argv[argv.index('--output-dir') + 1], str(Path.cwd()/'new run'))
        self.assertEqual(argv[-3:], ['--with-remote-clipboard', '--with-remote-files', '--with-remote-audio'])
        self.assertNotIn('--with-remote-microphone', argv)

    def test_low_bandwidth_is_optional_for_source_and_bundle(self):
        for options in ([], ['--installed-bundle', 'store', 'example']):
            with self.subTest(options=options), patch.object(cli.os, 'execv') as execute:
                cli.main(['desktop', *options, '--low-bandwidth'])
                argv = execute.call_args.args[1]
                self.assertEqual(argv.count('--low-bandwidth'), 1)
                self.assertGreater(argv.index('--low-bandwidth'), argv.index('--direct-desktop'))
                self.assertNotIn('--with-remote-files', argv)
