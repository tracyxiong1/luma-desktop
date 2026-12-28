"""Persistent pins represent installed entries, never a per-session alias."""
from dataclasses import replace
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from desktop_catalog import DesktopEntry, SESSION_BROWSER_ID
    from profile_record import write_private_json
    from shell.dock_pins import DockPins


class BrowserDockIdentity(unittest.TestCase):
    def test_only_the_installed_standard_browser_entry_is_suggested(self):
        for ident, command in [('google-chrome.desktop', '/usr/bin/google-chrome-stable %U'),
                               ('chromium.desktop', '/usr/bin/chromium %U')]:
            item = DesktopEntry(ident, Path('/usr/share/applications') / ident, 'Browser',
                                '', '', command, '', (), '')
            self.assertTrue(item.public()['system_browser_launcher'])
            for override in (dict(path=Path('/home/test/.local/share/applications') / ident),
                             dict(command=command+' --incognito'),
                             dict(directory='/tmp'), dict(terminal=True), dict(dbus_name='org.browser')):
                self.assertNotIn('system_browser_launcher', replace(item, **override).public())

    def test_neither_a_drag_nor_a_menu_can_store_the_temporary_alias(self):
        with TemporaryDirectory() as root:
            pins = DockPins(root)
            self.assertTrue(pins.set(SESSION_BROWSER_ID, True))
            self.assertTrue(pins.insert_dragged(SESSION_BROWSER_ID, '', False, ()))
            self.assertFalse(pins.path.exists())
            self.assertEqual(pins.entries, [])

    def test_legacy_alias_is_not_silently_rewritten_and_remains_removable(self):
        with TemporaryDirectory() as root:
            path = Path(root)/'luma/dock-pins.json'
            path.parent.mkdir()
            original = ['google-chrome.desktop', SESSION_BROWSER_ID, 'chromium.desktop']
            write_private_json(path, dict(version=1, entries=original))
            before = path.read_bytes()
            pins = DockPins(root)
            self.assertEqual(pins.entries, original)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(pins.set(SESSION_BROWSER_ID, False), '')
            self.assertEqual(json.loads(path.read_bytes()), dict(version=1, entries=[original[0], original[2]]))
