"""Foreground-only Files projections and correlated operation receipts."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'scripts'), *sys.path]):
    from collaboration_files import context, endpoint


class FilesContextTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.run = Path(directory.name)/('long-session-' * 9)
        self.instance = self.run/'applications'/'files'
        self.instance.mkdir(mode=0o700, parents=True)
        self.launch = dict(desktop_id='org.luma.Files.desktop', instance='files', pid=os.getpid(),
                           instance_generation='7', window_ids=[12])
        self.record = self.run/'application-service-state.json'
        self.record.write_text(json.dumps(dict(launches=[self.launch])))
        self.active = dict(app_id='org.luma.Files', active=True, id=12, pid=os.getpid(),
                           launch_instance_generation='7', title='Documents — Files', width=940, height=620)
        self.payload = dict(title=self.active['title'], width=940, height=620, slot=2, tab=3,
                            path='/Documents', selection=['资料'], selection_count=1,
                            selection_revision='37', selected_row=4, selected_name='另一个文件',
                            focus='listing', modal=None, conflict_item=None, name_error=None,
                            preview=None, busy=False)

    def query(self, **extra):
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as server:
            with endpoint(self.instance) as address:
                server.bind(address)
            server.listen(1)
            server.settimeout(1)
            with ThreadPoolExecutor(1) as pool:
                result = pool.submit(context, self.run, self.active)
                peer, _ = server.accept()
                with peer:
                    peer.send(json.dumps(self.payload | extra).encode())
                return result.result()

    def test_selection_keyboard_cursor_and_receipt_are_projected_without_listing_contents(self):
        receipt = dict(id='task', operation='mkdir', status='error', code='already_exists')
        copy = dict(id='A', operation='copy', status='success', code='completed')
        app = self.query(result=dict(receipt, message='private'), rows=['private'],
                         preview_text='private', name_error='private', conflict_result=dict(copy, name='private'))
        self.assertEqual(app['result'], receipt)
        self.assertEqual(app['conflict_result'], copy)
        self.assertEqual(app['selection'], ['资料'])
        self.assertEqual(app['selection_revision'], '37')
        self.assertEqual(app['selected_row'], 4)
        self.assertEqual(app['selected_name'], '另一个文件')
        self.assertIsNone(app['name_error'])
        self.assertNotIn('private', str(app))
        self.assertNotIn('title', app)

    def test_conflict_item_is_preserved_without_the_private_conflict_description(self):
        app = self.query(modal='conflict', conflict_item='item-42', conflict_name='private')
        self.assertEqual(app['conflict_item'], 'item-42')
        self.assertNotIn('private', str(app))

    def test_name_error_preserves_only_the_code(self):
        app = self.query(modal='rename', name_error='unchanged', destination='private')
        self.assertEqual(app['name_error'], 'unchanged')
        self.assertNotIn('private', str(app))

    def test_mismatched_focused_window_is_not_reported(self):
        self.assertEqual(self.query(title='Downloads — Files'), {})

    def test_missing_inactive_or_stale_launch_has_no_projection(self):
        self.assertEqual(context(self.run, self.active), {})
        with patch('collaboration_files.socket.socket') as connect:
            for change in (dict(active=False), dict(id=13), dict(pid=10**10), dict(blocked_by=14),
                           dict(app_id='other'), dict(launch_instance_generation='8')):
                self.assertEqual(context(self.run, self.active | change), {})
            for rows in ([], [self.launch, self.launch], [dict(self.launch, instance='..')]):
                self.record.write_text(json.dumps(dict(launches=rows)))
                self.assertEqual(context(self.run, self.active), {})
            connect.assert_not_called()

    def test_public_directories_are_rejected(self):
        self.instance.chmod(0o755)
        with self.assertRaises(PermissionError), endpoint(self.instance):
            self.fail('unexpected endpoint')


class FilesReceiptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from PySide6.QtCore import QCoreApplication
        except ImportError:
            raise unittest.SkipTest('Requires the Files Qt runtime')
        with patch.object(sys, 'path', [str(ROOT), str(ROOT/'files'), *sys.path]):
            import files.main as files
            import task_worker
            import tasks
        cls.files = files
        cls.worker = task_worker
        cls.tasks = tasks
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def setUp(self):
        with patch.object(self.files, 'announcement_listeners'), patch.object(self.tasks.QTimer, 'singleShot'):
            self.browser = self.files.Browser('/Documents', tools=False)
            self.operations = self.tasks.FileTasks(self.browser, None)

    def test_selection_projection_distinguishes_tail_changes_and_keyboard_only_movement(self):
        browser, tab = self.browser, self.browser.current
        tab.replace_rows([dict(_name=str(i), _identity=dict(dev=1, ino=i)) for i in range(18)])
        tab.selected, tab.selected_row = '0', 0
        browser.set_selection({str(i) for i in range(17)})
        first = browser.collaboration_selection('listing')
        self.assertEqual(first['selection'], [str(i) for i in range(16)])
        self.assertEqual(first['selection_count'], 17)
        self.assertEqual(first, browser.collaboration_selection('listing'))
        browser.set_selection((tab.selection - {'16'}) | {'17'})
        changed = browser.collaboration_selection('listing')
        self.assertNotEqual(first['selection_revision'], changed['selection_revision'])
        self.assertEqual(first, dict(changed, selection_revision=first['selection_revision']))
        browser.stepModified(16, self.files.Qt.ControlModifier.value)
        moved = browser.collaboration_selection('listing')
        self.assertEqual(moved['selection'], changed['selection'])
        self.assertEqual((moved['selected_row'], moved['selected_name']), (16, '16'))
        self.assertNotIn(moved['selected_name'], tab.selection)
        self.assertIsNone(browser.collaboration_selection('destination')['selected_name'])
        rows = [dict(entry) for entry in tab.rows]
        previous = tab.selection.copy()
        browser.reconcile_scan_selection(tab, self.files.RowIndex(rows), same_directory=True)
        browser.apply_scan_rows(tab, rows, previous, same_directory=True)
        self.assertEqual(moved, browser.collaboration_selection('listing'))

    def test_late_completion_and_history_cannot_answer_new_request(self):
        tasks = self.operations
        tasks.begin_operation('copy', 'old')
        tasks.begin_operation('mkdir', 'new')
        tasks.finish_batch('old', 'completed', 0)
        tasks.handle_event(dict(event='history', tasks=[dict(id='new', state='completed')]))
        self.assertEqual(tasks.operation_state(), dict(operation=dict(id='new', operation='mkdir'), result=None))
        tasks.handle_event(dict(event='task', task=dict(message=self.tasks.FOLDER_EXISTS, state='failed')))
        tasks.finish_batch('new', 'failed', 0)
        self.assertEqual(tasks.operation_state()['result'],
                         dict(id='new', operation='mkdir', code='already_exists', status='error'))

    def test_conflict_belongs_to_prompting_worker_after_a_clipboard_command(self):
        tasks = self.operations
        tasks.begin_operation('copy', 'batch')
        tasks.finish_operation(tasks.begin_operation('clipboard_copy'), 'completed')
        tasks.process = Mock()
        tasks._request_operation, tasks._request_target = 'run_batch', 'batch'
        tasks.handle_event(dict(event='task', task=dict(id='item', operation='copy', state='waiting_conflict')))
        self.assertEqual(tasks.operation_state(), dict(operation=dict(id='batch', operation='copy'), result=None))
        with patch.object(tasks, 'send') as send:
            tasks.choose('keep_both', False)
            send.assert_called_once_with(dict(command='choice', choice='keep_both', item_id='item', apply_remaining=False))
        tasks.finish_batch('batch', 'completed', 0)
        self.assertEqual(tasks.operation_state()['result'],
                         dict(id='batch', operation='copy', status='success', code='completed'))

    def queued_conflict(self, *, navigate=False):
        tasks = self.operations

        def until(condition):
            deadline = time.monotonic() + 10
            while not condition():
                self.assertLess(time.monotonic(), deadline, (tasks._message, tasks._task, tasks._pending))
                self.app.processEvents()
                time.sleep(.005)

        with TemporaryDirectory() as root, patch.dict(os.environ, XDG_STATE_HOME=root), \
                patch.object(self.browser, 'refresh'):
            source = Path(root)/'item.txt'
            source.write_text('source')
            target = Path(root)/'out'
            (target/'existing').mkdir(parents=True)
            (target/source.name).write_text('original')
            directory = self.worker.secure_dir(Path(root)/'luma/file-tasks')
            try:
                # Hold dispatch until both real workers have admitted their batches.
                with (directory/'.lock').open('a') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    tasks.enqueue('copy', [dict(source=str(source), source_identity=self.worker.identity(source),
                                                destination=str(target/source.name))])
                    until(lambda: tasks.process is not None)
                    copy_id = tasks._request_target
                    tasks.enqueue('mkdir', [dict(folder=str(target), folder_identity=self.worker.identity(target),
                                                 name='existing')])
                    mkdir_id = tasks._pending[-1]
                    until(lambda: mkdir_id in tasks._accepted)
                until(lambda: tasks.conflict)
                self.assertEqual(tasks.operation_state()['operation'], dict(id=copy_id, operation='copy'))
                receipts = []
                tasks.settled.connect(lambda: receipts.append(tasks.operation_state()['result']))
                tasks.choose('keep_both', False)
                # Once the prompt is dismissed an unrelated input must still
                # recognize mkdir as a pre-existing job, even before copy ends.
                self.assertEqual(tasks.operation_state()['operation'], dict(id=mkdir_id, operation='mkdir'))
                if navigate:
                    self.browser.publish(path=True)
                until(lambda: not tasks.busy)
                self.assertEqual((target/source.name).read_text(), 'original')
                self.assertEqual((target/'item (2).txt').read_text(), 'source')
                self.assertEqual({row['id']: row['state'] for row in tasks.queue_rows()},
                                 {copy_id: 'completed', mkdir_id: 'failed'})
                return copy_id, mkdir_id, receipts
            finally:
                if tasks.busy:
                    tasks.shutdown()
                    until(lambda: not tasks.busy)

    def test_resolving_copy_conflict_preserves_queued_mkdir_failure(self):
        copy_id, mkdir_id, receipts = self.queued_conflict()
        copy = dict(id=copy_id, operation='copy', status='success', code='completed')
        mkdir = dict(id=mkdir_id, operation='mkdir', status='error', code='already_exists')
        self.assertEqual(receipts, [copy, mkdir])
        self.assertEqual(self.operations.operation_state(), dict(operation=None, result=mkdir, conflict_result=copy))

    def test_navigation_hides_both_queued_and_resolved_conflict_receipts(self):
        _, _, receipts = self.queued_conflict(navigate=True)
        self.assertEqual(receipts, [None, None])
        self.assertEqual(self.operations.operation_state(), dict(operation=None, result=None))

    def test_unfinished_worker_and_navigation_cannot_reuse_success(self):
        tasks = self.operations
        tasks.begin_operation('rename', 'one')
        tasks.finish_batch('one', 'completed', 0)
        self.assertEqual(tasks.operation_state()['result']['status'], 'success')
        tasks.begin_operation('copy', 'two')
        self.assertIsNone(tasks.operation_state()['result'])
        tasks.finish_batch('two', 'completed', 1)
        self.assertEqual(tasks.operation_state()['result']['code'], 'worker_error')
        self.browser.publish(path=True)
        self.assertEqual(tasks.operation_state(), dict(operation=None, result=None))

    def test_open_without_original_input_is_not_a_success(self):
        self.browser.tasks = self.operations
        opener = self.files.OpenContent(self.browser)
        opener.activateFolder(-1)
        self.assertEqual(self.operations.operation_state()['result']['code'], 'input_unavailable')
        self.assertIsNone(opener.socket)

    def test_queued_cancellation_gets_the_worker_result(self):
        tasks = self.operations
        tasks.begin_operation('copy', 'pending')
        tasks._accepted['pending'] = 1
        tasks._pending.append('pending')
        with patch.object(tasks, 'sidecar') as submit:
            tasks.cancelBatch('pending')
        self.assertIsNone(tasks.operation_state()['result'])
        submit.call_args.args[1]([dict(event='batch', batch=dict(id='pending', state='cancelled'))])
        self.assertEqual(tasks.operation_state()['result'],
                         dict(id='pending', operation='copy', status='error', code='cancelled'))
