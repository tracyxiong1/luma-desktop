"""Check desktop presets without starting a session or changing the release."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import shlex
import unittest
from unittest.mock import patch

from harness import cli


class DesktopCommand(unittest.TestCase):
    def test_collaboration_browser_is_explicit_and_scoped_to_the_session(self):
        with patch.object(cli.os, 'execv') as execute:
            cli.main(['desktop', '--collaboration-browser', 'local browsers/chromium'])
        argv = execute.call_args.args[1]
        self.assertEqual(argv[-3:], ['--chromium-executable', str(Path.cwd()/'local browsers/chromium'),
                                     '--collaboration-browser'])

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

    def test_transfer_directions_do_not_enable_the_bidirectional_options(self):
        for bundle in ([], ['--installed-bundle', 'store', 'example']):
            for options in (['--file-upload', '--clipboard-receive'], ['--file-download', '--clipboard-send']):
                with self.subTest(bundle=bundle, options=options), patch.object(cli.os, 'execv') as execute:
                    cli.main(['desktop', *bundle, *options])
                    argv = execute.call_args.args[1]
                    self.assertCountEqual([arg for arg in argv if arg.startswith('--with-remote-')],
                                          ['--with-remote-' + flag[2:] for flag in options])

    def test_low_bandwidth_is_optional_for_source_and_bundle(self):
        for options in ([], ['--installed-bundle', 'store', 'example']):
            with self.subTest(options=options), patch.object(cli.os, 'execv') as execute:
                cli.main(['desktop', *options, '--low-bandwidth'])
                argv = execute.call_args.args[1]
                self.assertEqual(argv.count('--low-bandwidth'), 1)
                self.assertGreater(argv.index('--low-bandwidth'), argv.index('--direct-desktop'))
                self.assertNotIn('--with-remote-files', argv)

    def test_recovery_requires_explicit_profile(self):
        for flag in ('--restore-apps', '--restore-documents'):
            with self.subTest(flag=flag), redirect_stderr(StringIO()) as errors, patch.object(cli.os, 'execv') as execute:
                with self.assertRaises(SystemExit) as error:
                    cli.main(['desktop', flag])
                self.assertEqual(error.exception.code, 2)
                self.assertIn(flag + ' requires --session-profile', errors.getvalue())
                execute.assert_not_called()

    def test_capture_recovery_requires_explicit_opt_in(self):
        for bundle in ([], ['--installed-bundle', 'store', 'test']):
            for options in ([], ['--recover-exporter']):
                with self.subTest(bundle=bundle, options=options), patch.object(cli.os, 'execv') as execute:
                    cli.main(['desktop', *bundle, *options])
                    argv = execute.call_args.args[1]
                    self.assertEqual(argv.count('--recover-exporter'), len(options))
                    self.assertNotIn('--restore-apps', argv)

    def test_recovery_options_are_independent(self):
        flags = ['--restore-apps', '--restore-documents']
        for selected in ([], flags[:1], flags[1:], flags):
            for bundle in ([], ['--installed-bundle', 'store', 'test']):
                with self.subTest(selected=selected, bundle=bundle), patch.object(cli.os, 'execv') as execute:
                    cli.main(['desktop', *bundle, '--session-profile', 'private', *selected])
                    argv = execute.call_args.args[1]
                    self.assertEqual([arg for arg in argv if arg in flags], selected)
                    self.assertNotIn('--with-remote-files', argv)

    def test_desktop_extras_are_independent(self):
        for option in ('widgets', 'screen-keyboard', 'usage-time'):
            with self.subTest(option=option), patch.object(cli.os, 'execv') as execute:
                cli.main(['desktop', '--' + option])
                argv = execute.call_args.args[1]
                self.assertEqual(argv[argv.index('--with-x11-ime') + 1:], ['--with-' + option])
