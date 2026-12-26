"""The direct exchange verifier must reject stale connections and local echoes."""
import json
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    DRIVER = runpy.run_path(str(SCRIPTS/'verify-direct-transfer.py'))


class DirectTransferTest(unittest.TestCase):
    def setUp(self):
        self.desk = Mock(session=dict(remote_input_source='source-private', remote=dict(pid=1234)),
                         leases=['lease-private'])
        self.desk.page.url = 'http://localhost/?lite=1&hd=1'
        self.desk.owner.return_value = dict(phase='active', delivery='control', source_epoch='source-private',
                                            owner_pid=1234, browser_lease='lease-private', owner_generation=1,
                                            lease_generation=1)
        self.output = dict(width=1024, height=720, physical_width=2048, physical_height=1440, scale=2,
                           configuration_id=2, presented_configuration_id=2)
        self.desk.control.state.return_value = dict(state=dict(outputs=[self.output]))
        self.desk.page.evaluate.return_value = dict(connected=True, interactive=True, hd=True,
                                                    bandwidth_mode='automatic', dpr=2, width=2048, height=1440)
        self.viewer = DRIVER['ViewerMeasurement'](self.desk.page)
        self.viewer.handshakes.append(dict(interactive=True, receipt=True, images=3))

    def connection(self):
        return DRIVER['connection'](self.desk, self.viewer)

    def test_single_authenticated_viewer_without_identifiers_in_report(self):
        connection = self.connection()
        self.assertEqual(connection['viewer']['mode'], 'hd')
        self.assertNotIn('private', json.dumps(connection))
        owner = self.desk.owner.return_value
        for change in (dict(phase='fenced'), dict(delivery='host'), dict(source_epoch='other'),
                       dict(owner_pid=2345), dict(browser_lease='changed')):
            with self.subTest(change=change), patch.dict(owner, change), self.assertRaises(AssertionError):
                self.connection()
        self.desk.leases.insert(0, 'retired')
        with self.assertRaises(AssertionError):
            self.connection()

    def test_link_alone_cannot_establish_the_hd_path(self):
        for change in (dict(scale=1), dict(physical_width=1024), dict(physical_height=720),
                       dict(presented_configuration_id=1)):
            with self.subTest(change=change), patch.dict(self.output, change), self.assertRaises(AssertionError):
                self.connection()
        self.desk.page.url += '#token=private'
        with self.assertRaises(AssertionError):
            self.connection()
        self.desk.page.url = 'http://localhost/?lite=1&hd=1'
        self.viewer.handshakes[0]['receipt'] = False
        with self.assertRaises(ValueError):
            self.connection()

    def test_new_offer_and_old_owner_retirement_required_before_reading(self):
        fixture, destination = Mock(), Mock()
        destination.stat.return_value.st_size = 12
        state = dict(offer_generation=3, source=dict(offered=False), mimes=['image/png'],
                     receive=dict(eof=True, bytes=12, error=''))
        fixture.state.return_value = state
        fixture.wait.side_effect = lambda predicate, _: self.assertTrue(predicate(state))
        for change in (dict(offer_generation=2), dict(source=dict(offered=True)), dict(mimes=['text/plain'])):
            with self.subTest(change=change), patch.dict(state, change), self.assertRaises(AssertionError):
                DRIVER['receive'](fixture, 'image/png', destination, 2)
        fixture.command.assert_not_called()
        DRIVER['receive'](fixture, 'image/png', destination, 2)
        fixture.command.assert_called_once_with('receive', 'image/png', destination, '0')
        for change in (dict(eof=False), dict(error='read'), dict(bytes=11)):
            with self.subTest(change=change), patch.dict(state['receive'], change), self.assertRaises(AssertionError):
                DRIVER['receive'](fixture, 'image/png', destination, 2)
