"""Only a separate Notes content instance accepts a document argument."""
from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'src'), *sys.path]):
    from luma.shell.startup import parse_args


class NotesStartupTests(unittest.TestCase):
    def test_one_absolute_file(self):
        path = '/tmp/记录 100%.txt'
        with patch.dict(os.environ, {'LUMA_APPLICATION_INSTANCE': 'fixture'}, clear=True):
            self.assertEqual(parse_args(['--demo', path]).document, path)
            self.assertIsNone(parse_args(['--demo']).document)
            self.assertIsNone(parse_args([]).document)

    def test_shell_probe_and_managed_drafts_never_take_a_filename(self):
        instance = {'LUMA_APPLICATION_INSTANCE': 'fixture'}
        for environment, args in (
                ({}, ['--demo', '/tmp/one.txt']),
                (instance, ['/tmp/one.txt']),
                (dict(instance, LUMA_MANAGED_NOTES='save'), ['--demo', '/tmp/one.txt']),
                (dict(instance, LUMA_MANAGED_NOTES='restore'), ['--demo', '/tmp/one.txt']),
                (instance, ['--demo', 'one.txt']),
                (instance, ['--demo', 'https://example.invalid/one.txt']),
                (instance, ['--demo', '/tmp/one.txt', '/tmp/two.txt']),
                (instance, ['--demo', os.fsdecode(b'/tmp/\xff.txt')])):
            with (self.subTest(environment=environment, args=args),
                  patch.dict(os.environ, environment, clear=True), redirect_stderr(io.StringIO()),
                  self.assertRaises(SystemExit) as error):
                parse_args(args)
            self.assertEqual(error.exception.code, 2)
