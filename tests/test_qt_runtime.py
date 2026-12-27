"""Check library identity against fresh process maps on each Qt load."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    import qt_runtime


class QtMappingsTests(unittest.TestCase):
    def test_only_matching_basenames_report_their_path_device_and_inode(self):
        maps = r"""001-002 r--p 0000 08:0a 10 /lib/libOther.so
002-003 r--p 0000 08:0a 11 /lib/libQt6Gui.so.6/plugins/other
003-004 r--p 0000 08:0a 12 /lib/prefixlibQt6Gui.so.6 (deleted)
004-005 r--p 0000 08:0a 13 /lib/with spaces/libQt6Gui.so.6
005-006 r-xp 1000 08:0a 13 /lib/with spaces/libQt6Gui.so.6
006-007 r--p 0000 0f:10 14 /lib/other/libQt6\107ui.so.6
"""
        with patch.object(Path, 'read_text', return_value=maps):
            self.assertEqual(qt_runtime.mapped_gui_libraries(), {
                (str(Path('/lib/with spaces/libQt6Gui.so.6').resolve()), (8, 10), 13),
                (str(Path('/lib/other/libQt6Gui.so.6').resolve()), (15, 16), 14),
            })

    def test_rereads_maps_and_rejects_deleted_objects_including_escaped_names(self):
        for name in ('libxdg-shell.so', r'libxdg\055shell.so'):
            maps = f'001-002 r--p 0000 08:0a 13 /plugins/{name} (deleted)\n'
            with self.subTest(name=name), patch.object(Path, 'read_text', side_effect=['', maps]):
                self.assertEqual(qt_runtime.mapped_qt_libraries('libxdg-shell.so'), set())
                with self.assertRaisesRegex(RuntimeError, 'deleted Qt object'):
                    qt_runtime.mapped_qt_libraries('libxdg-shell.so')
