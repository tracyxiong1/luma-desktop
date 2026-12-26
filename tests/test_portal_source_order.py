"""Offline regressions for the consent trial evidence. No services, sockets or displays."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from validation_source_order import check_source, verify_batches


class SourceOrderTests(unittest.TestCase):
    def setUp(self):
        z = '040100000000007a040000000000007a'
        enter = '040100000000ff0d040000000000ff0d'
        click = '05000064005a05010064005a05000064005a'
        self.order, self.sent = {}, []
        self.trace = dict(truncated=False, seat=[])
        for index, (name, packet, events) in enumerate([
            ('cancel_only', z+enter, 4),
            ('cancel_first', z+enter+click, 7),
            ('approve_first', z+enter+click, 7),
            ('delayed_click', z+click, 5),
            ('click_only', click, 3),
        ], 1):
            at = index*100
            self.order[name] = dict(point=[100, 90], ready_us=at-1, reply_us=at+20)
            self.sent.append(dict(time_ns=at*1000, label=name, kind='rfb_sent', bytes=len(packet)//2, hex=packet))
            self.trace['seat'].append([at+1, at+2, events])

    def check(self):
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            (run/'remote-delivery.json').write_text(json.dumps(self.trace))
            (run/'rfb-input.jsonl').write_text(''.join(json.dumps(row)+'\n' for row in self.sent))
            verify_batches(run, self.order)

    def test_identical_opposite_focus_packets_and_independent_pointer_controls(self):
        self.trace['seat'].insert(0, [40, 50, 4])  # Key navigation precedes the trial.
        self.check()
        self.assertEqual([case['events'] for case in self.order.values()], [4, 7, 7, 5, 3])

    def test_no_split_merged_missing_extra_or_stale_seat_reply(self):
        for rows in ([], [[201, 202, 4], [203, 204, 3]], [[201, 202, 9]], [[201, 202, 7], [203, 204, 1]],
                     [[195, 198, 7]], [[201, 221, 7]], [[201, 200, 7]]):
            with self.subTest(rows=rows), self.assertRaises(AssertionError):
                self.trace['seat'] = [[101, 102, 4], *rows, [301, 302, 7], [401, 402, 5], [501, 502, 3]]
                self.check()

    def test_wrong_byte_same_length_is_not_equivalent(self):
        self.sent[2]['hex'] = self.sent[2]['hex'].replace('ff0d', 'ff1b')
        with self.assertRaises(AssertionError):
            self.check()

    def test_extra_sender_activity_in_trial(self):
        self.sent.insert(2, dict(self.sent[1], label='other'))
        with self.assertRaises(AssertionError):
            self.check()

    def test_truncated_trace(self):
        self.trace['truncated'] = True
        with self.assertRaises(AssertionError):
            self.check()

    def test_owner_lease_and_presented_layout_must_be_stable(self):
        state = dict(phase='active', delivery='control', allows_input=True, source_epoch='original',
                     browser_lease='fixture', owner_generation=1, lease_generation=3, terminal_count=2)
        desk = Mock(remote=SimpleNamespace(active=state, lease='fixture', buttons=0))
        canvas = dict(configuration_id=5, presented_configuration_id=5)
        desk.state.return_value = dict(output_canvas=canvas)
        desk.control.request.return_value = dict(remote_input=state)
        evidence = {}
        check_source(desk, evidence)
        self.assertEqual(evidence, dict(source=dict(configuration=5, owner=1, lease=3)))
        for field, replacement in dict(phase='fenced', delivery='host', allows_input=False, source_epoch='other',
                                       browser_lease='other', owner_generation=2, lease_generation=4, terminal_count=3).items():
            with self.subTest(field=field), self.assertRaises(AssertionError):
                desk.control.request.return_value = dict(remote_input={**state, field: replacement})
                check_source(desk, evidence)
        desk.control.request.return_value = dict(remote_input=state)
        canvas.update(configuration_id=6)
        with self.assertRaises(AssertionError):
            check_source(desk, evidence)
        canvas.update(presented_configuration_id=6)
        with self.assertRaises(AssertionError):
            check_source(desk, evidence)
