from contextlib import closing
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from appearance_rollback import APPEARANCE, BASELINE, DOCK_PINS, merge, prepare
    from desktop_catalog import SESSION_BROWSER_ID
    from profile_record import write_private_json
    from profilectl import publish
    from session_profile import SessionProfile


class AppearanceRollbackTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root/'current'
        self.branch = self.root/'legacy'
        SessionProfile(self.source).close()
        self.current = self.source/APPEARANCE
        self.old = self.branch/APPEARANCE
        self.current.parent.mkdir(mode=0o700)
        self.base = dict(version=1, scheme='light', reduce_motion=False, dock_indicators=False)
        self.edited = dict(version=1, scheme='light', reduce_motion=True)
        write_private_json(self.current, self.base)

    def test_read_only_branch_leaves_current_file_alone(self):
        (self.source/'state/new').write_text('session state')
        (self.source/'data/document').write_text('content')
        prepare(self.source, self.branch)
        self.assertFalse(self.current.samefile(self.old))
        self.assertEqual(self.current.read_bytes(), self.old.read_bytes())
        self.assertFalse((self.branch/'data/document').exists())
        self.assertFalse((self.branch/'state/new').exists())
        inode = self.current.stat().st_ino
        self.assertEqual(merge(self.source, self.branch), [])
        self.assertEqual(self.current.stat().st_ino, inode)
        self.assertEqual((self.source/'data/document').read_text(), 'content')

    def test_only_rollback_copy_omits_the_temporary_browser_pin(self):
        pins = self.source/DOCK_PINS
        stable = ['chromium.desktop', 'google-chrome.desktop', 'org.luma.Notes.desktop']
        write_private_json(pins, dict(version=1, entries=[stable[0], SESSION_BROWSER_ID, *stable[1:]]))
        original = pins.read_bytes()
        prepare(self.source, self.branch)
        copy = self.branch/DOCK_PINS
        self.assertEqual(json.loads(copy.read_bytes()), dict(version=1, entries=stable))
        self.assertEqual(pins.read_bytes(), original)
        write_private_json(copy, dict(version=1, entries=[]))
        write_private_json(self.old, self.edited)
        self.assertEqual(merge(self.source, self.branch), ['reduce_motion'])
        self.assertEqual(pins.read_bytes(), original)

    def test_stable_pin_file_is_copied_byte_for_byte(self):
        pins = self.source/DOCK_PINS
        write_private_json(pins, dict(version=1, entries=['google-chrome.desktop']))
        pins.write_text(json.dumps(json.loads(pins.read_bytes()), indent=2))
        prepare(self.source, self.branch)
        self.assertEqual((self.branch/DOCK_PINS).read_bytes(), pins.read_bytes())

    def test_pin_filter_write_failure_never_publishes_a_branch(self):
        pins = self.source/DOCK_PINS
        write_private_json(pins, dict(version=1, entries=[SESSION_BROWSER_ID]))
        original = pins.read_bytes()
        with patch('appearance_rollback.write_private_json', side_effect=OSError('disk full')) as save:
            with self.assertRaisesRegex(OSError, 'disk full'):
                prepare(self.source, self.branch)
        self.assertEqual(save.call_args.args[0].name, DOCK_PINS.name)
        self.assertFalse(self.branch.exists())
        self.assertEqual(pins.read_bytes(), original)
        prepare(self.source, self.branch)
        self.assertEqual(json.loads((self.branch/DOCK_PINS).read_bytes()), dict(version=1, entries=[]))

    def test_unknown_pin_format_is_not_rewritten_as_version_one(self):
        pins = self.source/DOCK_PINS
        for doc in (dict(version=2, entries=[SESSION_BROWSER_ID]), dict(version=1, entries=SESSION_BROWSER_ID)):
            write_private_json(pins, doc)
            with self.assertRaisesRegex(ValueError, 'Dock preferences'):
                prepare(self.source, self.branch)
            self.assertFalse(self.branch.exists())
            self.assertEqual(json.loads(pins.read_bytes()), doc)

    def test_prepare_holds_source_lock_until_published(self):
        def publish_while_locked(*args):
            with self.assertRaisesRegex(RuntimeError, 'already in use'):
                SessionProfile(self.source, existing=True)
            return publish(*args)
        with patch('appearance_rollback.publish', side_effect=publish_while_locked) as final:
            prepare(self.source, self.branch)
        final.assert_called_once()
        with closing(SessionProfile(self.source, existing=True)):
            self.assertEqual(self.current.read_bytes(), self.old.read_bytes())

    def test_merge_keeps_new_fields_and_concurrent_edits_and_honors_reset(self):
        start = dict(self.base, dock_auto_hide=True, future_option=42)
        write_private_json(self.current, start)
        prepare(self.source, self.branch)
        write_private_json(self.current, dict(start, scheme='dark'))
        write_private_json(self.old, self.edited)
        self.assertEqual(set(merge(self.source, self.branch)), {'reduce_motion', 'dock_auto_hide'})
        self.assertEqual(json.loads(self.current.read_bytes()),
                         dict(self.base, reduce_motion=True, scheme='dark', future_option=42))
        self.assertEqual(merge(self.source, self.branch), [])
        self.assertEqual(json.loads(self.old.read_bytes()), self.edited)

    def test_initially_missing_file(self):
        self.current.unlink()
        self.current.parent.rmdir()
        prepare(self.source, self.branch)
        self.old.parent.mkdir(mode=0o700)
        write_private_json(self.old, self.edited)
        self.assertEqual(merge(self.source, self.branch), ['reduce_motion'])
        self.assertEqual(json.loads(self.current.read_bytes()), self.edited)

    def test_repeated_merge_does_not_replay_an_edit_over_a_new_choice(self):
        prepare(self.source, self.branch)
        write_private_json(self.old, self.edited)
        self.assertEqual(merge(self.source, self.branch), ['reduce_motion'])
        write_private_json(self.current, self.base)
        self.assertEqual(merge(self.source, self.branch), [])
        self.assertEqual(json.loads(self.current.read_bytes()), self.base)

    def test_baseline_failure_after_import_is_explicit_and_retryable(self):
        prepare(self.source, self.branch)
        write_private_json(self.old, self.edited)

        def fail_baseline(path, value):
            if path.name == BASELINE:
                raise OSError('disk full')
            write_private_json(path, value)

        with patch('appearance_rollback.write_private_json', side_effect=fail_baseline):
            with self.assertRaisesRegex(RuntimeError, 'advance the baseline'):
                merge(self.source, self.branch)
        self.assertEqual(json.loads(self.current.read_bytes()), dict(self.base, reduce_motion=True))
        self.assertEqual(merge(self.source, self.branch), [])
        self.assertEqual(json.loads((self.branch/BASELINE).read_bytes())['appearance'], self.edited)

    def test_conflict_preserves_both_sides_without_a_partial_merge(self):
        prepare(self.source, self.branch)
        for local, remote in ((dict(dock_position='left'), dict(dock_position='right')),
                              (dict(light_at='07:45'), dict(dark_at='20:00'))):
            with self.subTest(local=local):
                write_private_json(self.current, dict(self.base, **local))
                write_private_json(self.old, dict(self.edited, **remote))
                before = self.current.read_bytes(), self.old.read_bytes()
                with self.assertRaisesRegex(ValueError, 'Conflicting'):
                    merge(self.source, self.branch)
                self.assertEqual((self.current.read_bytes(), self.old.read_bytes()), before)

    def test_active_profiles_cannot_be_copied_or_merged(self):
        with closing(SessionProfile(self.source)):
            with self.assertRaisesRegex(RuntimeError, 'already in use'):
                prepare(self.source, self.branch)
        self.assertFalse(self.branch.exists())
        prepare(self.source, self.branch)
        for profile in (self.source, self.branch):
            with closing(SessionProfile(profile)), self.assertRaisesRegex(RuntimeError, 'already in use'):
                merge(self.source, self.branch)

    def test_prepare_never_overwrites_or_publishes_invalid_data(self):
        self.current.write_text('{')
        with self.assertRaises(ValueError):
            prepare(self.source, self.branch)
        self.assertFalse(self.branch.exists())
        write_private_json(self.current, self.base)
        self.branch.mkdir()
        with self.assertRaises(FileExistsError):
            prepare(self.source, self.branch)
        self.assertEqual(list(self.branch.iterdir()), [])
        with self.assertRaises(ValueError):
            prepare(self.source, self.source/'nested')
        self.assertEqual(list(self.root.glob('.rollback-*')), [])

    def test_deleted_corrupt_or_redirected_files_do_not_reset_the_original(self):
        prepare(self.source, self.branch)
        for invalid in (None, dict(self.edited, version=2), dict(self.edited, reduce_motion=1)):
            write_private_json(self.old, invalid)
            with self.assertRaises(ValueError):
                merge(self.source, self.branch)
        self.old.unlink()
        with self.assertRaisesRegex(ValueError, 'removed'):
            merge(self.source, self.branch)
        self.old.symlink_to(self.current)
        with self.assertRaises(OSError):
            merge(self.source, self.branch)
        self.old.unlink()
        self.old.parent.rmdir()
        self.old.parent.symlink_to(self.current.parent)
        with self.assertRaisesRegex(ValueError, 'redirected'):
            merge(self.source, self.branch)
        self.assertEqual(json.loads(self.current.read_bytes()), self.base)

    def test_mismatched_profile_and_bad_baseline_are_rejected(self):
        prepare(self.source, self.branch)
        wrong = self.root/'wrong'
        SessionProfile(wrong).close()
        with self.assertRaisesRegex(ValueError, 'does not match'):
            merge(wrong, self.branch)
        write_private_json(self.branch/BASELINE, {})
        with self.assertRaisesRegex(ValueError, 'does not match'):
            merge(self.source, self.branch)

    def test_failed_save_is_retryable(self):
        prepare(self.source, self.branch)
        write_private_json(self.old, self.edited)
        with patch.object(Path, 'replace', side_effect=OSError('disk full')), self.assertRaises(OSError):
            merge(self.source, self.branch)
        self.assertEqual(json.loads(self.current.read_bytes()), self.base)
        self.assertEqual(list(self.current.parent.iterdir()), [self.current])
        self.assertEqual(merge(self.source, self.branch), ['reduce_motion'])
