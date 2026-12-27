from pathlib import Path
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from validation import verifier_session_env


class VerifierSessionEnvironment(unittest.TestCase):
    def test_inherit_only_for_the_session_and_read_pid_at_launch(self):
        with patch.dict(os.environ, {'HOME': '/test', 'LUMA_VERIFIER_PID': '1'}, clear=True):
            with patch('validation.os.getpid', side_effect=[20, 30]):
                self.assertEqual(verifier_session_env(), {'HOME': '/test', 'LUMA_VERIFIER_PID': '20'})
                self.assertEqual(verifier_session_env()['LUMA_VERIFIER_PID'], '30')
            self.assertEqual(os.environ['LUMA_VERIFIER_PID'], '1')

    def test_preserve_explicit_filtering_and_sibling_environment(self):
        environment = {'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1', 'HOME': '/fixture'}
        with patch.dict(os.environ, {'DISPLAY': ':unrelated'}, clear=True):
            self.assertEqual(verifier_session_env(environment),
                             {**environment, 'LUMA_VERIFIER_PID': str(os.getpid())})
            self.assertEqual(verifier_session_env({}), {'LUMA_VERIFIER_PID': str(os.getpid())})
        self.assertEqual(environment, {'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1', 'HOME': '/fixture'})
