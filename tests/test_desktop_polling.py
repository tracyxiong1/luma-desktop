"""Exercise the Desktop reader with unavailable and recovered directory watches."""
import errno
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
UNAVAILABLE = ('no-directory', 'no-parent')
# Only replace the Luma watch helper for the named attempts. Keep main(), its
# parent check, the normal listing, the stdin barrier and select() unchanged.
CHILD = r"""
import errno, os, sys
import desktop_items_scan as reader

sequence = sys.argv.pop(1).split(',')
fd = int(sys.argv.pop(1))
if sys.argv.pop(1) == 'retire':
    reader.REUSE_CPU_SECONDS = 0
folder = sys.argv[2]
watch = reader.watch
def controlled(path):
    event = sequence.pop(0)
    assert path == (os.path.dirname(folder) if event.endswith('parent') else folder)
    if event == 'real':
        return watch(path)
    if event in ('directory', 'parent'):
        return fd, None
    assert event in ('no-directory', 'no-parent')
    return None, errno.EMFILE
reader.watch = controlled
result = reader.main()
assert not sequence, sequence
sys.exit(result)
"""


class DesktopPolling(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)/'Desktop'
        self.folder.mkdir()
        self.file = self.folder/'Note'
        self.file.touch()

    def start(self, *sequence, flag=True, retire=False):
        fd, self.event = os.pipe()
        self.addCleanup(os.close, fd)
        self.addCleanup(os.close, self.event)
        args = [sys.executable, '-B', '-c', CHILD, ','.join(sequence), str(fd), 'retire' if retire else 'keep',
                str(os.getpid()), self.folder, 'name']
        if flag:
            args.append('--poll')
        self.proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     cwd=ROOT/'scripts', pass_fds=(fd,))
        self.addCleanup(self.stop)
        return self.listing()

    def stop(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=3)
        self.proc.stdin.close()
        self.proc.stdout.close()

    def listing(self):
        self.assertTrue(select.select([self.proc.stdout], [], [], 3)[0])
        return json.loads(self.proc.stdout.readline())

    def again(self):
        self.proc.stdin.write(b'\n')
        self.proc.stdin.flush()
        return self.listing()

    def test_retry_observes_replacement_and_restores_watch(self):
        first = self.start(*UNAVAILABLE, *UNAVAILABLE, 'directory')
        self.assertEqual(first['watch_mode'], 'poll')
        self.folder.rename(self.folder.with_name('Old'))
        self.assertEqual(self.again(), dict(rows=[], message='', watch_mode='poll'))
        self.folder.mkdir()
        self.file.write_text('new')
        restored = self.again()
        self.assertNotIn('watch_mode', restored)
        old, new = first['rows'][0], restored['rows'][0]
        self.assertEqual(old['uri'], new['uri'])
        self.assertNotEqual(old['identity'], new['identity'])
        self.assertEqual(new['target_identity']['ino'], self.file.stat().st_ino)
        os.write(self.event, b'x')
        self.assertEqual(self.proc.wait(timeout=2), 0)

    def test_access_and_results_are_checked_again(self):
        self.assertTrue(self.start(*UNAVAILABLE, *UNAVAILABLE, *UNAVAILABLE)['rows'])
        mode = self.folder.stat().st_mode & 0o777
        self.folder.chmod(0)
        try:
            if os.access(self.folder, os.R_OK):
                self.skipTest('runner bypasses directory permissions')
            denied = self.again()
            self.assertEqual(denied['rows'], [])
            self.assertEqual(denied['message'], 'Could not read the desktop folder.')
        finally:
            self.folder.chmod(mode)
        self.assertEqual(self.again()['rows'][0]['name'], 'Note')
        self.proc.stdin.close()
        self.assertEqual(self.proc.wait(timeout=2), 2)

    def test_parent_only_is_still_an_event_reader(self):
        self.folder.rename(self.folder.with_name('Away'))
        self.assertEqual(self.start('no-directory', 'parent'), dict(rows=[], message=''))
        os.write(self.event, b'x')
        self.assertEqual(self.proc.wait(timeout=2), 0)

    def test_one_shot_preserves_exit_status(self):
        self.assertNotIn('watch_mode', self.start(*UNAVAILABLE, flag=False))
        self.assertEqual(self.proc.wait(timeout=2), 2)

    def test_budget_retires_after_a_complete_listing(self):
        self.assertEqual(self.start(*UNAVAILABLE, retire=True)['rows'][0]['name'], 'Note')
        self.assertEqual(self.proc.wait(timeout=2), 2)

    def test_eof_retires_reader(self):
        self.assertEqual(self.start(*UNAVAILABLE)['watch_mode'], 'poll')
        self.proc.stdin.close()
        self.assertEqual(self.proc.wait(timeout=2), 2)

    def test_real_watch_after_unavailable_pair(self):
        with subprocess.Popen([sys.executable, '-B', '-c',
                'from desktop_items_scan import watch; import sys; sys.exit(watch(sys.argv[1])[1] or 0)',
                self.folder], cwd=ROOT/'scripts') as probe:
            error = probe.wait(timeout=3)
        if error in (errno.EMFILE, errno.ENFILE, errno.ENOSPC):
            self.skipTest(f'real inotify unavailable (errno {error})')
        self.assertEqual(error, 0)
        self.assertEqual(self.start(*UNAVAILABLE, 'real')['watch_mode'], 'poll')
        self.assertNotIn('watch_mode', self.again())
        self.file.unlink()
        self.assertEqual(self.proc.wait(timeout=2), 0)
