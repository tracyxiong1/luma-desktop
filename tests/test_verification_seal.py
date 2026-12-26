from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    import releasectl
    from validation import record_bundle_seal


class VerificationSealTests(unittest.TestCase):
    def setUp(self):
        self.store = self.enterContext(TemporaryDirectory())

    def test_intact_bundle_does_not_erase_failed_acceptance(self):
        report = dict(passed=False, error='chooser timeout')
        expected = (Path('/versions/test'), dict(commit='one'))
        with patch.object(releasectl.Releases, 'validate', return_value=expected) as validate:
            record_bundle_seal(report, self.store, 'test', *expected)
        validate.assert_called_once_with('test')
        self.assertEqual(report, dict(passed=False, error='chooser timeout', sealed_after_run=True))

    def test_changed_or_missing_bundle_fails_otherwise_successful_run(self):
        root = Path('/versions/test')
        for actual in ((root, dict(commit='two')), (root.parent, dict(commit='one')),
                       ValueError('different version'), FileNotFoundError('missing payload')):
            with self.subTest(actual=actual), patch.object(releasectl.Releases, 'validate', side_effect=[actual]):
                report = dict(passed=True)
                record_bundle_seal(report, self.store, 'test', root, dict(commit='one'))
                self.assertFalse(report['passed'])
                self.assertFalse(report['sealed_after_run'])
                if isinstance(actual, Exception):
                    self.assertEqual(report['seal_error'], str(actual))
