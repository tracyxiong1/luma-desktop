from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
sys.path.insert(0, str(SCRIPTS))
stock_store_child = runpy.run_path(str(SCRIPTS/'verify-document-permission-persistence.py'))['stock_store_child']


class StoreChildTests(unittest.TestCase):
    @patch.object(Path, 'read_text', return_value='101 102')
    def test_retired_child_can_disappear_during_replacement(self, children):
        binary = Path('/private/worker')
        with patch.object(Path, 'resolve', side_effect=[FileNotFoundError(), binary]):
            self.assertEqual(stock_store_child(100, binary), 102)
        with patch.object(Path, 'resolve', side_effect=[ProcessLookupError(), Path('/other')]):
            self.assertIsNone(stock_store_child(100, binary))
        with patch.object(Path, 'resolve', return_value=binary), self.assertRaises(AssertionError):
            stock_store_child(100, binary)
        with patch.object(Path, 'resolve', side_effect=PermissionError()), self.assertRaises(PermissionError):
            stock_store_child(100, binary)

    def test_lost_bridge_is_not_a_retired_worker(self):
        with patch.object(Path, 'read_text', side_effect=FileNotFoundError()), self.assertRaises(FileNotFoundError):
            stock_store_child(100, Path('/private/worker'))
