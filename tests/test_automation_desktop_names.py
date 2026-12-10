import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'shell'), str(ROOT/'scripts')]
from automation import Automation, parse_steps


def state(**desktops):
    return {'revision': '1', 'limit': 16,
            'entries': [{'id': identity, 'name': name} for identity, name in desktops.items()]}


class AutomationDesktopNames(unittest.TestCase):
    def test_quoted_name_keeps_separators_quotes_and_followup_step(self):
        label = 'Research "Phase 1"; then review'
        quoted = json.dumps(label)
        steps, error = parse_steps(f'Switch to desktop {quoted} AND  THEN switch to desktop 1.', state(**{'4': label}))
        self.assertEqual(error, '')
        self.assertEqual([step.destination for step in steps], ['4', '1'])
        self.assertEqual(steps[0].workspace_name, label)
        self.assertEqual(steps[0].name, f'Switch to {label} (Desktop 4)')

    def test_chinese_punctuation_and_fullwidth_number_outside_quotes(self):
        text = '切换到工作区 "研发；接着交付"，然后切换到桌面 １。'
        steps, error = parse_steps(text, state(**{'4': '研发；接着交付'}))
        self.assertEqual(error, '')
        self.assertEqual([step.destination for step in steps], ['4', '1'])

    def test_duplicate_names_reject_entire_draft_and_quoted_number_is_a_name(self):
        current = state(**{'4': 'Shared', '7': 'shared', '8': '4'})
        steps, error = parse_steps('show desktop then switch to workspace "Shared"', current)
        self.assertEqual(steps, ())
        self.assertIn('multiple desktops', error)
        literal, error = parse_steps('switch to desktop "4"', current)
        self.assertEqual(error, '')
        self.assertEqual(literal[0].destination, '8')
        numbered, error = parse_steps('switch to desktop 4', current)
        self.assertEqual(error, '')
        self.assertEqual(numbered[0].destination, '4')

    def test_reviewed_identity_does_not_follow_a_reused_name(self):
        automation = Automation()
        current = state(**{'4': 'Review', '7': 'Spare'})
        automation.edit('switch to desktop "Review"')
        automation.review(current)
        self.assertEqual(automation.next_step().destination, '4')
        changed = state(**{'4': 'Projects', '7': 'Review'})
        automation.observe(changed)
        self.assertIsNone(automation.next_step())
        self.assertEqual(automation.view(changed)['status'], 'failed')
        self.assertIn('renamed', automation.view(changed)['summary'])
        automation.edit('switch to workspace "Review"')
        automation.review(changed)
        self.assertEqual(automation.next_step().destination, '7')

    def test_draft_resolution_follows_current_desktop_list_until_review(self):
        automation = Automation()
        automation.edit('switch to desktop "RE\u0301VISION"')
        self.assertFalse(automation.view(state(**{'4': 'Other'}))['canReview'])
        current = state(**{'4': 'Révision'})
        self.assertTrue(automation.view(current)['canReview'])
        automation.review(current)
        self.assertEqual(automation.next_step().workspace_name, 'Révision')


if __name__ == '__main__':
    unittest.main()
