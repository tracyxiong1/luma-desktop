"""A search must never keep text or permissions from a replaced notification."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'shell'), str(ROOT/'scripts'), *sys.path]):
    import notifications


class History:
    def __init__(self):
        self.rows = []

    def update(self, rows):
        self.rows = rows


def notice(identity, text, *, heading=True):
    return dict(id=identity, application='Inbox', title='New', body=text, heading=heading,
                ticket=str(identity), history_ticket='archive', dismiss_ticket='dismiss')


class NotificationFilterTests(unittest.TestCase):
    def setUp(self):
        self.history = History()
        self.service = notifications.Notifications(None, self.history)

    def test_fold_on_demand_then_release_on_clear(self):
        body = 'Straße · E\u0301cole'
        self.service.set_view(dict(history=[notice(1, body)]))
        with patch.object(notifications, 'fold_name', wraps=notifications.fold_name) as fold:
            self.service.filterHistory('Inbox')
            self.assertNotIn(body, self.service._search_text)
            for query in ('STRASSE', 'ÉC', 'école', 'ÉCOLES', 'straße'):
                self.service.filterHistory(query)
                self.assertEqual(len(self.history.rows), int(query != 'ÉCOLES'))
            self.assertEqual(sum(call.args == (body,) for call in fold.call_args_list), 1)
        self.service.filterHistory('')
        self.assertFalse(self.service._search_text)
        self.assertEqual(self.history.rows[0]['history_ticket'], 'archive')

    def test_same_identity_new_title_and_ticket_during_search(self):
        self.service.set_view(dict(history=[notice(1, 'Private'), notice(2, '中文', heading=False)]))
        self.service.filterHistory('中文')
        self.assertEqual([r['id'] for r in self.history.rows], [2])
        self.assertTrue(self.history.rows[0]['heading'])
        self.assertFalse(self.history.rows[0]['history_ticket'] or self.history.rows[0]['dismiss_ticket'])
        replacement = dict(notice(1, 'Different'), title='中文', ticket='new')
        self.service.set_view(dict(history=[replacement, notice(2, 'Removed', heading=False)]))
        self.assertNotIn('Private', self.service._search_text)
        self.assertEqual([r['ticket'] for r in self.history.rows], ['new'])
        self.service.disconnect()
        self.assertEqual(self.history.rows, [])
        self.assertFalse(self.service._search_text)

    def test_no_matches_across_fields_and_no_snapshot_in_cached_text(self):
        row = notice(1, 'Work')
        self.service.set_view(dict(history=[row]))
        self.service.filterHistory('newwork')
        self.assertFalse(self.history.rows)
        self.service.filterHistory('work')
        self.service.set_view(dict(history=[dict(row, body='Other')]))
        self.assertFalse(self.history.rows)
