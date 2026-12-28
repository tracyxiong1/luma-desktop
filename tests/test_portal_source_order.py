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
        escape = '040100000000ff1b040000000000ff1b'
        click = '05000064005a05010064005a05000064005a'
        cancel = '05000026005a05010026005a05000026005a'
        self.order, self.sent = {}, []
        self.trace = dict(truncated=False, seat=[])
        for index, (name, packet, events, focus, status) in enumerate([
            ('cancel_only', z+enter, 4, 'Cancel', 1),
            ('cancel_first', z+enter+click, 7, 'Cancel', 1),
            ('approve_first', z+enter+click, 7, 'Share Display', 0),
            ('delayed_click', z+click, 5, 'Cancel', 0),
            ('click_only', click, 3, 'Cancel', 0),
            ('cancel_click', z+cancel, 5, 'Share Display', 1),
            ('approve_then_cancel', z+enter+cancel, 7, 'Share Display', 0),
            ('share_click', z+click, 5, 'Share Display', 0),
            ('escape_then_share', z+escape+click, 7, 'Share Display', 1),
        ], 1):
            at = index*100
            point = [38, 90] if packet.endswith(cancel) else [100, 90]
            self.order[name] = dict(point=point, ready_us=at-1, reply_us=at+20, focus=focus, status=status)
            if name != 'click_only':
                self.order[name]['consumed'] = [0, 1]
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
        self.assertEqual([case['events'] for case in self.order.values()], [4, 7, 7, 5, 3, 5, 7, 5, 7])

    def test_share_click_cannot_substitute_for_cancel(self):
        cancel_click = next(row for row in self.sent if row['label'] == 'approve_then_cancel')
        cancel_click['hex'] = self.sent[2]['hex']
        with self.assertRaises(AssertionError):
            self.check()

    def test_seven_trials_do_not_cover_the_escape_pair(self):
        del self.sent[-2:]
        del self.trace['seat'][-2:]
        with self.assertRaises(AssertionError):
            self.check()

    def test_escape_pair_requires_the_same_focus_target_and_exact_key(self):
        for name, edit in [('share_click', dict(status=1)), ('escape_then_share', dict(status=0)),
                           ('share_click', dict(focus='Cancel')), ('escape_then_share', dict(point=[38, 90])),
                           ('escape_then_share', dict(consumed=[0]))]:
            with self.subTest(name=name, edit=edit), patch.dict(self.order[name], edit), self.assertRaises(AssertionError):
                self.check()
        # Return on this focused button would approve. Equal length and count do not prove cancellation.
        self.sent[-1]['hex'] = self.sent[2]['hex']
        with self.assertRaises(AssertionError):
            self.check()

    def test_opposing_click_requires_distinct_target_and_correct_focus_and_response(self):
        for name, edit in [('cancel_click', dict(point=[100, 90])), ('approve_then_cancel', dict(focus='Cancel')),
                           ('approve_then_cancel', dict(status=1)), ('cancel_click', dict(status=0)),
                           ('cancel_click', dict(consumed=[0])), ('click_only', dict(consumed=[0, 1]))]:
            with self.subTest(name=name, edit=edit), patch.dict(self.order[name], edit), self.assertRaises(AssertionError):
                self.check()

    def test_no_split_merged_missing_extra_or_stale_seat_reply(self):
        complete = self.trace['seat']
        for rows in ([], [[201, 202, 4], [203, 204, 3]], [[201, 202, 9]], [[201, 202, 7], [203, 204, 1]],
                     [[195, 198, 7]], [[201, 221, 7]], [[201, 200, 7]]):
            with self.subTest(rows=rows), self.assertRaises(AssertionError):
                self.trace['seat'] = [complete[0], *rows, *complete[2:]]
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
