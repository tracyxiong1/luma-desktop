from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from portal_documents import main, unmount


class DocumentUnmountTests(unittest.TestCase):
    def setUp(self):
        self.runtime = Path(self.enterContext(TemporaryDirectory())).resolve()

    def test_flatpak_reexec_keeps_the_bundle_interpreter(self):
        (self.runtime/'bundle.json').write_text('{}')
        python = str(self.runtime/'.local/venv/bin/python')
        entry = str(self.runtime/'scripts/portal_documents.py')
        session = str(self.runtime/'scripts/run-session.py')
        args = ['--with-flatpak-document-portal', '--output-dir', 'session directory']
        again = [python, entry, '--enter-flatpak-session', *args]
        with (patch('portal_documents.__file__', entry),
              patch('portal_documents.namespace'),
              patch('portal_documents.FLATPAK_RUNTIME_ROOT', self.runtime),
              patch('portal_documents.subprocess.run'),
              patch('portal_documents.os.execv', side_effect=SystemExit) as execute,
              patch.dict('os.environ'),
              patch.dict(sys.modules, display_lease=SimpleNamespace(user_key=lambda: '5'))):
            with patch.object(sys, 'argv', [entry, '--launch-session', *args]), self.assertRaises(SystemExit):
                main()
            command = ['/usr/bin/unshare', '--mount', '--propagation', 'private', *again]
            execute.assert_called_once_with(command[0], command)
            execute.reset_mock()
            with patch.object(sys, 'argv', again[1:]), self.assertRaises(SystemExit):
                main()
            execute.assert_called_once_with(python, [python, session, *args])

    def test_cleanup_uses_the_mount_state_after_the_helper(self):
        original = {'mount': {'id': 100, 'filesystem': 'fuse.portal'}}
        replacement = {'id': 101, 'filesystem': 'fuse.portal'}
        for exit_code, remaining in ((0, None), (1, None), (1, original['mount']), (0, replacement)):
            with self.subTest(exit_code=exit_code, remaining=remaining):
                command = ['/runtime/bin/fusermount3', '-u', str(self.runtime/'doc')]
                result = subprocess.CompletedProcess(command, exit_code, stderr='Invalid argument' if exit_code else '')
                with (patch('portal_documents.namespace'),
                      patch('portal_documents.mount_at', side_effect=[original['mount'], remaining]),
                      patch('portal_documents.subprocess.run', return_value=result) as helper):
                    if remaining is None:
                        cleanup = unmount(self.runtime, '/runtime', original)
                        self.assertTrue(cleanup['unmounted'])
                        self.assertEqual(cleanup['helper_exit'], exit_code)
                    else:
                        with self.assertRaisesRegex(RuntimeError, 'could not be removed'):
                            unmount(self.runtime, '/runtime', original)
                    helper.assert_called_once_with(command, capture_output=True, text=True, timeout=5)

    def test_does_not_call_the_helper_for_an_unowned_mount(self):
        original = {'mount': {'id': 100, 'filesystem': 'fuse.portal'}}
        with (patch('portal_documents.namespace'),
              patch('portal_documents.mount_at', return_value={'id': 101, 'filesystem': 'fuse.portal'}),
              patch('portal_documents.subprocess.run') as helper):
            with self.assertRaisesRegex(RuntimeError, 'changed document mount'):
                unmount(self.runtime, '/runtime', original)
            helper.assert_not_called()
