"""Advance each real batch navigation key only after its result is visible."""
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    seek = runpy.run_path(str(SCRIPTS/'verify-files-queue-pages.py'))['seek_batch_anchor']


def snapshot(offset, *, page=1, focused=True):
    # The long-path fixture has 687 px rows separated by an 8 px gap.
    index, inset = divmod(offset, 695)
    return dict(ui=dict(batchDetailsScroll=dict(y=offset), batchDetailsNavigation=dict(page=page),
                        batchDetailsReadingPosition=dict(position=64*page+index, inset=inset, height=687),
                        focusItem='batch-item-results' if focused else 'next'))


def poll(check, description):
    for _ in range(10):
        if value := check():
            return value
    raise AssertionError(description)


class BatchReadingAnchorTest(unittest.TestCase):
    def test_wait_for_each_page_before_switching_to_arrows(self):
        pending = [snapshot(0)]
        keys = []
        y = 0

        def send(command, key):
            nonlocal y
            self.assertEqual(command, 'key')
            self.assertFalse(pending, 'previous update has not arrived')
            keys.append(key)
            pending.extend([snapshot(y), snapshot(y+1, focused=False), snapshot(y+1, page=2)])
            y += 289 if key == 'Page_Down' else 32
            pending.append(snapshot(y))

        steps = []
        with patch.dict(seek.__globals__, STATE=lambda _: pending.pop(0), wait=poll):
            point = seek(SimpleNamespace(run=None, send=send), steps)
        self.assertFalse(pending)
        self.assertEqual(keys, ['Page_Down']*8 + ['Down']*2)
        self.assertEqual(point, dict(position=67, inset=291, height=687))
        self.assertEqual([s['observed']['y'] for s in steps[-3:]], [2312, 2344, 2376])

    def test_stalled_list_fails_without_replaying_input(self):
        keys = []
        desk = SimpleNamespace(run=None, send=lambda _, key: keys.append(key))
        with patch.dict(seek.__globals__, STATE=lambda _: snapshot(0), wait=poll):
            with self.assertRaisesRegex(AssertionError, 'Page_Down'):
                seek(desk, [])
        self.assertEqual(keys, ['Page_Down'])


if __name__ == '__main__':
    unittest.main()
