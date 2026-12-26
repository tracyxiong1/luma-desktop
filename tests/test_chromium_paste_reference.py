import json
from pathlib import Path
import runpy
import sys
import unittest


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
reference = runpy.run_path(str(SCRIPTS / 'verify-chromium-paste-reference.py'))
ORIGINAL = reference['ORIGINAL']
OFFER = 'wl_data_offer#55'
POPUP = 'xdg_popup#31'
RECEIVE = f'{OFFER}.receive("text/plain;charset=utf-8", fd 24)'


def probe(event):
    return 'LUMA_PROBE_INPUT ' + json.dumps(dict(type=event, target='entry',
                                                inputType=None if event == 'paste' else 'insertFromPaste'))


def evaluate(lines, *, text=ORIGINAL, selected=True):
    return reference['pending_read_result']('\n'.join(lines), OFFER, POPUP, text, selected, True)


class PendingReadTest(unittest.TestCase):
    def setUp(self):
        self.events = [POPUP + '.destroy()', RECEIVE, probe('paste'), RECEIVE, probe('beforeinput')]

    def test_preservation_requires_the_selection_and_expected_events(self):
        result = evaluate(self.events)
        self.assertTrue(result['passed'])
        self.assertTrue(result['menu_closed_before_request'])
        self.assertEqual(result['browser_requests'], 2)
        self.assertFalse(evaluate(self.events, selected=False)['passed'])
        self.assertFalse(evaluate(self.events[:-1])['passed'])

    def test_an_observed_empty_edit_is_a_failure(self):
        self.events.insert(4, 'wl_data_device#20.selection(nil)')
        self.events.append(probe('input'))
        result = evaluate(self.events, text='', selected=False)
        self.assertEqual(result['selection_updates'], ['nil'])
        self.assertEqual(result['outcome'], 'selection_changed')
        self.assertFalse(result['passed'])
        self.assertFalse(evaluate(self.events)['passed'])

    def test_unrelated_read_and_unclosed_menu_are_not_controls(self):
        with self.assertRaises(AssertionError):
            evaluate([line.replace(OFFER, 'wl_data_offer#66') for line in self.events])
        with self.assertRaises(AssertionError):
            evaluate(self.events[1:])
