"""Local viewer protocol, including unavailability and frame-free requests."""
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'scripts'), *sys.path]):
    import collaborate


class CollaborationClientTests(unittest.TestCase):
    def test_different_session_in_same_directory_is_not_followed(self):
        viewer = collaborate.Viewer(Path('chosen'), Mock())
        viewer.identity = (123, '456')
        later = dict(session_pid=123, session_start_ticks='789')
        with patch.object(collaborate, 'read_session', return_value=(later, '')):
            with self.assertRaisesRegex(collaborate.Unavailable, '^session_changed$'):
                viewer.execute(dict(action='connect'))
        viewer.browser.new_page.assert_not_called()

    def test_private_session_with_unavailable_entry_is_not_joined(self):
        with TemporaryDirectory() as directory, patch.object(collaborate, 'matches_owner', return_value=True):
            run = Path(directory)
            session = run/'session.json'
            session.write_text(json.dumps(dict(session_pid=123, session_status='running', remote_status='running',
                                               remote=dict(port=2345, collaboration=True))))
            session.chmod(0o600)
            with self.assertRaisesRegex(collaborate.Unavailable, '^recovering$'):
                collaborate.read_session(run)
            entry = run/'remote-url'
            entry.write_text('not yet available')
            entry.chmod(0o644)
            with self.assertRaisesRegex(collaborate.Unavailable, '^not_private$'):
                collaborate.read_session(run)
            entry.chmod(0o600)
            with self.assertRaisesRegex(collaborate.Unavailable, '^entry_unavailable$'):
                collaborate.read_session(run)

    def test_uncertain_delivery_is_not_repeated_and_browser_detail_is_private(self):
        viewer = Mock()
        viewer.execute.side_effect = RuntimeError('private browser error')
        payload = dict(action='type', target='previous', text='private contents')
        lines = StringIO('[]\ninvalid\n' + json.dumps(payload) + '\n')
        output = StringIO()
        with patch.object(sys, 'stdin', lines), patch.object(sys, 'stdout', output):
            collaborate.serve(viewer)
        viewer.execute.assert_called_once_with(payload)
        viewer.close.assert_called_once()
        self.assertEqual([json.loads(line) for line in output.getvalue().splitlines()],
                         [dict(input=False, error=code) for code in ('invalid_request', 'invalid_request',
                                                                   'check_result')])

    def test_controls_follow_the_presented_dock_and_omit_disabled_buttons(self):
        dock = dict(shell_panel='dock', geometry_offset=dict(x=10, y=20),
                    presentation=dict(x=100, y=300, scale=0.5))
        bounds = dict(x=20, y=30, width=20, height=40)
        model = dict(switcher_ui=dict(buttons=dict(launcher=bounds), dock_buttons=[
            dict(desktop_id='unavailable', geometry=dict(bounds, enabled=False)),
            dict(desktop_id='hidden', geometry=dict(bounds, visible=False))]))
        with patch.object(collaborate, 'read_model', return_value=model):
            self.assertEqual(collaborate.controls(ROOT, [dock], None), dict(launcher=[110, 315]))
