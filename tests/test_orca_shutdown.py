from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))
from orca_runtime import READER_STOP_GRACE, ScreenReader


class ScreenReaderShutdownTests(unittest.TestCase):
    def test_dispatcher_grace_period_leaves_synthesizer_shutdown_to_daemon(self):
        dispatcher = Mock(spec=subprocess.Popen)
        dispatcher.pid = 1234
        dispatcher.poll.return_value = None
        bundle = Mock()
        bundle.speech_environment.return_value = {'PULSE_SERVER': 'unix:/test'}

        with TemporaryDirectory() as directory:
            runtime = Path(directory)
            reader = ScreenReader(runtime, bundle, {'XDG_CONFIG_HOME': str(runtime)}, Mock(), Mock())
            reader.speech = dispatcher
            reader.stop()
            clock = [100, 100 + READER_STOP_GRACE / 2, 100 + READER_STOP_GRACE]
            with patch('orca_runtime.time.monotonic', side_effect=clock), patch('orca_runtime.os.killpg') as kill_group:
                reader.advance_stop()
                dispatcher.terminate.assert_called_once_with()
                kill_group.assert_not_called()

                reader.advance_stop()
                dispatcher.terminate.assert_called_once_with()
                kill_group.assert_not_called()

                reader.advance_stop()
                kill_group.assert_called_once_with(dispatcher.pid, signal.SIGKILL)
                self.assertEqual(reader.forced, ['speech_dispatcher'])
