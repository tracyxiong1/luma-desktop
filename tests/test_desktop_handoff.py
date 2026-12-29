"""An idle compositor alone cannot admit a new viewer."""
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    ready = runpy.run_path(str(SCRIPTS / 'verify-desktop-handoff.py'))['ready_after_disconnect']


class HandoffReadinessTest(unittest.TestCase):
    def test_fenced_seat_can_still_have_a_retiring_gateway_connection(self):
        page, control = Mock(), Mock()
        control.request.return_value = {'remote_input': {'phase': 'fenced'}}
        idle = dict(busy=False, input_ready=True, input_state='fenced')
        for pending in (dict(busy=True), dict(input_ready=False), dict(input_state='active')):
            with self.subTest(pending=pending):
                page.evaluate.return_value = idle | pending
                self.assertFalse(ready(page, control))
        page.evaluate.return_value = idle
        self.assertTrue(ready(page, control))

    def test_a_gateway_snapshot_cannot_replace_the_compositor_fence(self):
        page, control = Mock(), Mock()
        page.evaluate.return_value = dict(busy=False, input_ready=True, input_state='fenced')
        control.request.return_value = {'remote_input': {'phase': 'draining'}}
        self.assertFalse(ready(page, control))
