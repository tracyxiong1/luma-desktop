"""Batch Replace must account for its own hard-link moves and nothing else."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

FILES = str(Path(__file__).resolve().parents[1]/'files')

with patch.object(sys, 'path', [FILES, *sys.path]):
    import file_queue as queue
    import recovery
    import task_worker as worker


class LinkedReplacementTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, 'path', [FILES, *sys.path]))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, HOME=str(self.root), XDG_DATA_HOME=str(self.root/'data')))
        self.source, self.target, self.journal = (self.root/name for name in ('source', 'target', 'journal'))
        for folder in (self.source, self.target, self.journal):
            folder.mkdir(mode=0o700)
        self.batch = str(uuid.uuid4())
        self.channel = worker.Channel()
        self.channel.emit = lambda **event: None
        self.channel.poll = lambda: None
        self.channel.choice = lambda item: dict(item_id=item, choice='replace', apply_remaining=True)

    def replace(self, operation='copy', names='ab'):
        self.names = names
        original = self.target/names[0]
        original.write_text('original')
        self.original = original.stat().st_ino
        items = []
        for name in names:
            source, target = self.source/name, self.target/name
            source.write_text('new-'+name)
            if target != original:
                target.hardlink_to(original)
            items.append(dict(source=str(source), source_identity=worker.identity(source), destination=str(target)))
        queue.enqueue(dict(id=self.batch, file_operation=operation, items=items), self.channel, self.journal)
        queue.run(dict(target_id=self.batch), self.channel, self.journal)
        with queue.connect(self.journal) as db:
            self.ids = [row['id'] for row in db.execute('SELECT id FROM items WHERE batch=? ORDER BY position',
                                                        (self.batch,))]
        self.outputs = [(self.target/n).stat().st_ino for n in names]
        self.assert_replaced()

    def receipt(self, index):
        return queue.item_receipt(self.journal, self.ids[index])

    def undo(self, toolbar=True):
        request = dict(target_id=self.batch)
        if toolbar:
            request.update(latest_id=worker.latest_undo(worker.history(self.journal)), count=len(self.ids))
        queue.undo_batch(request, self.channel, self.journal)

    def redo(self):
        item = worker.latest_redo(worker.history(self.journal))
        self.assertIsNotNone(item)
        worker.redo_latest(dict(target_id=item['id'], redo_token=item['redo_token']), self.channel, self.journal)

    def assert_originals(self):
        for i, name in enumerate(self.names):
            self.assertEqual(self.receipt(i)['state'], 'undone')
            restored = self.target/name
            self.assertEqual(restored.read_text(), 'original')
            self.assertEqual(restored.stat().st_ino, self.original)
            self.assertEqual(restored.stat().st_nlink, len(self.names))
            self.assertFalse(Path(self.receipt(i)['replaced']['info']).exists())

    def assert_replaced(self):
        for i, name in enumerate(self.names):
            receipt = self.receipt(i)
            self.assertEqual(receipt['state'], 'completed')
            self.assertEqual((self.target/name).read_text(), 'new-'+name)
            self.assertEqual((self.target/name).stat().st_ino, self.outputs[i])
            backup = Path(receipt['replaced']['path'])
            self.assertEqual(backup.read_text(), 'original')
            self.assertEqual(backup.stat().st_ino, self.original)
            self.assertTrue(worker.trash_info_matches(receipt['replaced']))

    def touch_ctime(self, path):
        before = worker.identity(path)
        time.sleep(.005)
        path.chmod(path.stat().st_mode)
        after = worker.identity(path)
        self.assertNotEqual(before['ctime'], after['ctime'])
        self.assertEqual(dict(before, ctime=after['ctime']), after)

    def test_copy_undo_redo_undo_preserves_both_inodes(self):
        self.replace()
        self.undo()
        self.assert_originals()
        self.redo()
        self.assert_replaced()
        self.undo()
        self.assert_originals()

    def test_queue_move_three_links(self):
        self.replace('move', 'abc')
        self.undo(toolbar=False)
        self.assert_originals()
        for i, name in enumerate(self.names):
            self.assertEqual((self.source/name).stat().st_ino, self.outputs[i])
        self.redo()
        self.assert_replaced()
        self.assertFalse(list(self.source.iterdir()))

    def test_unrecorded_change_between_two_moves_invalidates_first_backup(self):
        def interrupt(**event):
            task = event.get('task', {})
            if task.get('state') == 'completed' and task['destination'] == str(self.target/'a'):
                self.touch_ctime(self.target/'b')
        self.channel.emit = interrupt
        self.replace()
        self.assertNotEqual(self.receipt(0)['replaced']['identity'], self.receipt(1)['mutations'][0]['identity'])
        with self.assertRaisesRegex(ValueError, 'required item in Trash changed'):
            self.undo()
        self.assert_replaced()

    def test_external_ctime_change_after_undo_blocks_redo(self):
        self.replace()
        self.undo()
        self.touch_ctime(self.target/'b')
        with self.assertRaisesRegex(ValueError, 'original changed'):
            self.redo()
        self.assert_originals()

    def test_edited_backup_blocks_toolbar_before_any_output_moves(self):
        self.replace()
        backup = Path(self.receipt(0)['replaced']['path'])
        backup.write_text('tampered')
        with self.assertRaisesRegex(ValueError, 'required item in Trash changed'):
            self.undo()
        self.assertEqual([p.read_text() for p in sorted(self.target.iterdir())], ['new-a', 'new-b'])
        self.assertEqual(Path(self.receipt(1)['replaced']['path']).read_text(), 'tampered')

    def test_conflict_and_partial_recovery(self):
        self.replace('move')
        conflict = self.source/'a'
        conflict.write_text('external')
        with self.assertRaisesRegex(FileExistsError, 'occupied'):
            self.undo()
        self.assert_replaced()
        self.undo(toolbar=False)
        self.assertEqual(self.receipt(0)['state'], 'completed')
        self.assertEqual(self.receipt(1)['state'], 'undone')
        self.assertEqual(conflict.read_text(), 'external')
        self.assertEqual((self.target/'b').stat().st_ino, self.original)
        conflict.rename(self.root/'kept')
        self.undo(toolbar=False)
        self.assert_originals()

    def test_partial_redo_can_resume(self):
        self.replace()
        self.undo()

        def cancel_after_first():
            if (self.target/'a').stat().st_ino == self.outputs[0]:
                raise worker.Cancelled()
        with patch.object(self.channel, 'poll', cancel_after_first):
            self.redo()
        self.assertEqual(self.receipt(0)['state'], 'completed')
        self.assertEqual(self.receipt(1)['state'], 'undone')
        self.redo()
        self.assert_replaced()

    def test_changed_trash_info_blocks_both_items(self):
        self.replace()
        info = Path(self.receipt(0)['replaced']['info'])
        info.write_text('[Trash Info]\nPath=/unrelated\n')
        with self.assertRaisesRegex(ValueError, 'required item in Trash changed'):
            self.undo()
        self.assertEqual(info.read_text(), '[Trash Info]\nPath=/unrelated\n')
        self.assertEqual([(self.target/n).stat().st_ino for n in self.names], self.outputs)

    def test_changed_after_preflight_is_rechecked(self):
        self.replace()
        undo = worker.undo

        def interrupt(*args, **kwargs):
            if not kwargs.get('check_only'):
                self.touch_ctime(Path(self.receipt(0)['replaced']['path']))
            return undo(*args, **kwargs)
        with patch.object(worker, 'undo', interrupt):
            self.undo()
        with queue.connect(self.journal) as db:
            message = queue.summary(db, self.batch)['message']
        self.assertIn('Undid 0 items.', message)
        self.assertIn('required item in Trash changed', message)
        self.assert_replaced()

    def test_same_content_different_inode_blocks_redo(self):
        self.replace()
        self.undo()
        replacement = self.root/'external'
        target = self.target/'a'
        replacement.write_bytes(target.read_bytes())
        stamp = target.stat().st_mtime_ns
        os.utime(replacement, ns=(stamp, stamp))
        other = replacement.stat().st_ino
        self.assertNotEqual(other, self.original)
        replacement.replace(target)
        with self.assertRaisesRegex(ValueError, 'original changed'):
            self.redo()
        self.assertEqual(target.stat().st_ino, other)
        self.assertEqual((self.target/'b').stat().st_ino, self.original)
        self.assertEqual([self.receipt(i)['state'] for i in (0, 1)], ['undone', 'undone'])

    def test_single_undo_after_partial_batch_then_redo_both(self):
        self.replace('move')
        conflict = self.source/'a'
        conflict.write_text('external')
        self.undo(toolbar=False)
        conflict.rename(self.root/'kept')
        stack = worker.history(self.journal)[0]['redo_stack']
        worker.undo(dict(target_id=self.ids[0]), self.channel, self.journal, redo_stack=stack)
        self.assert_originals()
        self.redo()
        self.redo()
        self.assert_replaced()
        self.undo()
        self.assert_originals()

    def test_partial_redo_keeps_previous_link_verifiable(self):
        self.replace('move', 'abc')
        conflict = self.source/'a'
        conflict.write_text('external')
        for _ in range(3):
            self.undo(toolbar=False)
            self.assertEqual([self.receipt(i)['state'] for i in range(3)], ['completed', 'undone', 'undone'])
            self.redo()
            self.assert_replaced()
        conflict.rename(self.root/'kept')
        self.undo()
        self.assert_originals()

    def recover_interrupted_undo(self, operation):
        self.replace(operation)
        restore = worker.Task.restore

        def interrupt(*args, **kwargs):
            restore(*args, **kwargs)
            raise worker.Cancelled()

        with patch.object(worker.Task, 'restore', interrupt):
            self.undo()
        self.assertEqual(self.receipt(1)['state'], 'needs_attention')
        request = dict(target_id=self.ids[1])
        plan = recovery.inspect(request, self.channel, self.journal)
        self.assertTrue(plan['can_apply'])
        self.assertEqual(plan['actions'][0]['kind'], 'retrash')
        recovery.apply(dict(request, receipt=plan['receipt']), self.channel, self.journal)
        self.assert_replaced()
        self.assertTrue(self.receipt(1)['undo_available'])

    def test_recovered_copy_can_be_undone_again(self):
        self.recover_interrupted_undo('copy')
        self.undo()
        self.assert_originals()
        self.redo()
        self.assert_replaced()

    def test_recovered_move_can_be_undone_again(self):
        self.recover_interrupted_undo('move')
        self.undo()
        self.assert_originals()
        self.redo()
        self.assert_replaced()

    def test_recovery_must_reverse_the_recorded_restore(self):
        self.recover_interrupted_undo('copy')
        receipt = self.journal/(self.ids[1]+'.json')
        original = receipt.read_text()
        for field, value in [('source', str(self.target/'a')), ('destination', self.receipt(0)['replaced']['path']),
                             ('state', 'prepared'), ('action_id', 'inverse-0')]:
            with self.subTest(changed=field):
                record = json.loads(original)
                record['recovery_mutations'][0][field] = value
                receipt.write_text(json.dumps(record))
                with self.assertRaisesRegex(ValueError, 'required item in Trash changed'):
                    self.undo()
                self.assert_replaced()

    def recover_interrupted_redo(self, operation):
        self.replace(operation)
        self.undo()
        mutate = worker.Task.mutate

        def interrupt(task, source, target, *args, **kwargs):
            if Path(target) == self.target/'b':
                raise worker.Cancelled()
            return mutate(task, source, target, *args, **kwargs)

        with patch.object(worker.Task, 'mutate', interrupt):
            self.redo()
        self.assertEqual(self.receipt(0)['state'], 'completed')
        self.assertEqual(self.receipt(1)['state'], 'needs_attention')
        request = dict(target_id=self.ids[1])
        plan = recovery.inspect(request, self.channel, self.journal)
        self.assertTrue(plan['can_apply'])
        self.assertEqual(plan['actions'][0]['kind'], 'restore_trash')
        recovery.apply(dict(request, receipt=plan['receipt']), self.channel, self.journal)
        self.assertEqual(self.receipt(1)['state'], 'recovered')
        self.assertEqual((self.target/'b').stat().st_ino, self.original)
        self.assertEqual((self.target/'a').stat().st_ino, self.outputs[0])

    def undo_after_recovered_redo(self, operation):
        self.recover_interrupted_redo(operation)
        self.undo(toolbar=False)
        self.assertEqual([self.receipt(i)['state'] for i in range(2)], ['undone', 'recovered'])
        for name in self.names:
            self.assertEqual((self.target/name).stat().st_ino, self.original)
            self.assertEqual((self.target/name).read_text(), 'original')

    def test_recovered_redo_allows_undo_of_completed_copy(self):
        self.undo_after_recovered_redo('copy')

    def test_recovered_redo_allows_undo_of_completed_move(self):
        self.undo_after_recovered_redo('move')

    def test_recovered_redo_cannot_explain_later_change(self):
        self.recover_interrupted_redo('copy')
        self.touch_ctime(self.target/'b')
        self.undo(toolbar=False)
        self.assertEqual(self.receipt(0)['state'], 'completed')
        self.assertEqual((self.target/'a').stat().st_ino, self.outputs[0])
        self.assertEqual((self.target/'b').stat().st_ino, self.original)
