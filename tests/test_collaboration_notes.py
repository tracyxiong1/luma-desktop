"""Notes metadata must belong to the actual foreground window and focus."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'scripts'), *sys.path]):
    from collaboration_notes import context


class NotesContextTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.run = Path(folder.name)
        self.instance = self.run/'applications'/'notes'
        self.instance.mkdir(parents=True)
        launch = dict(desktop_id='org.luma.Notes.desktop', pid=102, instance='notes',
                      instance_generation='9', window_ids=[11, 12, 13])
        (self.run/'application-service-state.json').write_text(json.dumps(dict(launches=[launch])))
        self.active = dict(app_id='org.luma.Probe', pid=102, launch_instance_generation='9', active=True,
                           id=11, title='Luma Notes', width=600, height=400)
        self.rect = dict(x=30, y=50, width=45, height=25)
        self.chrome = dict(chrome=dict(active=True, caption='Luma Notes', close=self.rect),
                           noteSize=dict(width=600, height=400), noteEditor=self.rect)

    def record(self, target, slot=1, **fields):
        note = dict(slot=slot, target=target, dirty=True, name='Untitled', message='private', **fields)
        path = self.instance/('ime.json' if slot == 1 else f'ime-{slot}.json')
        path.write_text(json.dumps(dict(note=note, chrome=self.chrome, text='private')))

    def test_real_find_focus_and_valid_boxes_only(self):
        self.chrome.update(find=dict(field=self.rect, next=dict(self.rect, enabled=False),
                                     previous=dict(self.rect, visible=False), dismiss=dict(self.rect, x=580)),
                           saveAsNote=dict(self.rect, x=float('nan')))
        self.record('find', result=dict(id=5, status='error', code='save_failed', message='private'))
        app, controls = context(self.run, self.active)
        self.assertEqual(app, dict(kind='notes', slot=1, document='Untitled', dirty=True,
                                   modal=None, focus='find', result=dict(id=5, status='error', code='save_failed')))
        self.assertEqual(set(controls), {'notes:noteEditor', 'notes:findQuery', 'notes:close'})
        self.record('editor')
        self.assertEqual(context(self.run, self.active)[0]['focus'], 'editor')

    def test_same_pid_same_title_only_live_root_can_contribute(self):
        self.record('editor', slot=1)
        self.record('find', slot=2)
        self.assertEqual(context(self.run, self.active), ({}, {}))
        # The closed window can still have the last presented frame's chrome.active.
        self.record('', slot=1)
        app, _ = context(self.run, dict(self.active, id=12))
        self.assertEqual((app['slot'], app['focus']), (2, 'find'))
        for change in (dict(id=18), dict(active=False), dict(launch_instance_generation='10'), dict(width=555),
                       dict(title='different'), dict(parent=12), dict(blocked_by=13)):
            self.assertEqual(context(self.run, self.active | change), ({}, {}))

    def test_incomplete_or_malformed_state_has_no_controls(self):
        for content in ('{', '{}', '{"note":{"target":"editor"},"chrome":[]}', 'null'):
            (self.instance/'ime.json').write_text(content)
            self.assertEqual(context(self.run, self.active), ({}, {}))

    def test_file_dialog_does_not_inherit_editor_even_if_parent_chrome_is_active(self):
        child = dict(self.active, id=13, parent=11, title='Save Note', modal_hint=True)
        self.record('editor')
        self.assertEqual(context(self.run, child), ({}, {}))
        for target in ('open', 'save'):
            self.record(target)
            self.assertEqual(context(self.run, self.active), ({}, {}))
            app, controls = context(self.run, child)
            self.assertEqual((app['modal'], app['focus'], app['slot']), (target, 'other', 1))
            self.assertFalse(controls)

    def test_save_dialog_projects_only_known_roles(self):
        child = dict(self.active, id=13, parent=11, title='Save Note', modal_hint=True)
        for field, expected in [('name', 'name'), ('replace', 'replace'), ('private', 'other')]:
            self.record('save', dialog_focus=field)
            app, controls = context(self.run, child)
            self.assertEqual((app['modal'], app['focus']), ('save', expected))
            self.assertFalse(controls)
            self.assertNotIn('private', str(app))

    def test_discard_menu_and_draft_are_not_editable(self):
        self.chrome.update(cancelDiscard=self.rect, discardNote=self.rect)
        self.record('discard')
        self.assertEqual(set(context(self.run, self.active)[1]), {'notes:cancelDiscard', 'notes:discardNote'})
        for target in ('menu', 'compare'):
            self.record(target)
            self.assertEqual(context(self.run, self.active)[1], {})
        self.record('other', pending=True)
        self.assertNotIn('notes:noteEditor', context(self.run, self.active)[1])
