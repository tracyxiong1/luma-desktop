"""The wallpaper menu can only submit its own live Files → Desktop action."""
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PySide6.QtCore import QObject
from PySide6.QtQuick import QQuickItem


ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'shell'), str(ROOT/'scripts'), *sys.path]):
    from actions import ActionError
    from application_content import FOLDER_HANDLER
    from launch_actions import LaunchActions
    from launch_owners import LaunchOwners
    from popup_authority import Opening, POPUP_ID, PopupAuthority
    from shell.main import ApplicationDirectory
    from standard_folders import standard_folders


class Directory(SimpleNamespace):
    desktopFolderFingerprint = property(ApplicationDirectory.desktopFolderFingerprint.fget)
    desktop_folder_action = ApplicationDirectory.desktop_folder_action


class PopupRegistry(SimpleNamespace):
    menu_opening = PopupAuthority.menu_opening

    def prune(self):
        pass


class DesktopFolderTests(unittest.TestCase):
    def setUp(self):
        self.folders = self.enterContext(patch('shell.main.standard_folders', return_value={'Desktop': ROOT}))
        self.action = dict(desktop_action='OpenDesktop', entry_fingerprint='a'*64)
        self.files = dict(desktop_id=FOLDER_HANDLER, actions=[self.action])
        self.desktop = QObject()
        self.desktop._root_identity = 'root'
        # A simultaneous Files selection must not enable a fallback via Go.
        self.desktop._directory = Directory(ready=True, entries=[self.files], actionDesktop=FOLDER_HANDLER)
        self.content = QQuickItem()
        self.item = QQuickItem(self.content)
        self.popup = QObject()
        self.popup.setProperty(POPUP_ID, 'menu')
        self.opening = Opening(self.popup, 'menu', generation=2, handle=7, bound=True)
        self.desktop._popups = PopupRegistry(popups={'menu': self.opening}, bridge=SimpleNamespace(failed=False))
        for name, value in dict(contentItem=self.content, visible=True, opened=True, bridge=self.desktop,
                                desktopFolderMenu=True, desktopFolderActionItem=self.item).items():
            self.popup.setProperty(name, value)
        for name, value in dict(launchTarget=FOLDER_HANDLER, launchOwnerKey='desktop-folder:OpenDesktop',
                                launchDesktopAction='OpenDesktop', launchFingerprint='a'*64).items():
            self.item.setProperty(name, value)
        self.owners = LaunchOwners(self.desktop)

    def capture(self):
        return self.owners.capture(self.popup, self.item, FOLDER_HANDLER)

    def test_existing_action_requires_the_original_press_release_and_popup_context(self):
        owner = self.capture()
        self.assertEqual(self.owners.resolve(owner), (self.popup, self.item))
        actions = LaunchActions(SimpleNamespace(epoch='1', generation='2', native_accessibility=False))
        for receipt, context in [('', '3'), ('2', '')]:
            with self.assertRaises(ActionError):
                actions.begin(owner, receipt, context)
        with self.assertRaises(ActionError):
            actions.accessible(owner, '3')
        for release, context in [('2', '3'), ('4', '5')]:
            with self.assertRaises(ActionError):
                actions.finish(actions.begin(owner, '2', '3'), owner, release, context)
        handle = actions.begin(owner, '2', '3')
        request = actions.finish(handle, owner, '4', '3').prepare_fields()
        self.assertEqual(request['desktop_id'], FOLDER_HANDLER)
        self.assertEqual(request['desktop_action'], 'OpenDesktop')
        self.assertEqual(request['expected_entry_fingerprint'], 'a'*64)
        with self.assertRaises(ActionError):
            actions.finish(handle, owner, '4', '3')

    def test_exact_visible_control_and_opening_only(self):
        owner = self.capture()
        other = QQuickItem(self.content)
        for obj, key, value in [(self.popup, 'visible', False), (self.popup, 'opened', False),
                                (self.popup, 'desktopFolderMenu', False), (self.popup, 'bridge', other),
                                (self.popup, 'desktopFolderActionItem', other), (self.item, 'enabled', False),
                                (self.item, 'visible', False), (self.item, 'launchOwnerKey', 'go'),
                                (self.item, 'launchDesktopAction', 'OpenTrash'), (self.item, 'launchDesktopAction', ''),
                                (self.item, 'launchTarget', 'other.desktop'), (self.item, 'launchFingerprint', 'b'*64)]:
            with self.subTest(property=key):
                previous = obj.property(key)
                obj.setProperty(key, value)
                self.assertIsNone(self.capture())
                obj.setProperty(key, previous)
        self.item.setParentItem(None)
        self.assertIsNone(self.capture())
        self.item.setParentItem(self.content)
        self.opening.bound = False
        self.assertIsNone(self.capture())
        self.opening.bound = True
        self.opening.generation += 1
        self.assertIsNone(self.owners.resolve(owner))
        self.assertIsNotNone(self.capture())

    def test_release_rechecks_the_catalog_and_desktop_location(self):
        owner = self.capture()
        for target, change in [(self.files, dict(launch_blocked=True)), (self.files, dict(actions=[])),
                               (self.action, dict(launch_blocked=True)), (self.action, dict(desktop_action='OpenTrash')),
                               (self.action, dict(entry_fingerprint='broken')), (self.action, dict(entry_fingerprint='b'*64))]:
            with self.subTest(change=change), patch.dict(target, change):
                self.assertIsNone(self.owners.resolve(owner))
        with patch.object(self.desktop._directory, 'ready', False):
            self.assertIsNone(self.capture())
        for unavailable in [{}, {'Desktop': Path(__file__)}]:
            self.folders.return_value = unavailable
            self.assertEqual(self.desktop._directory.desktopFolderFingerprint, '')
            self.assertIsNone(self.owners.resolve(owner))

    def test_replaced_or_redirected_desktop_invalidates_a_held_press(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home, XDG_CONFIG_HOME=home):
            folder = Path(home)/'Desktop'
            folder.mkdir()
            locations = Path(home)/'user-dirs.dirs'
            locations.write_text('XDG_DESKTOP_DIR="$HOME/Desktop"\n')
            self.folders.side_effect = standard_folders
            owner = self.capture()
            (folder/'Note').touch()
            self.assertIsNotNone(self.owners.resolve(owner))
            folder.rename(Path(home)/'Old')
            folder.mkdir()
            self.assertIsNone(self.owners.resolve(owner))
            replacement = self.capture()
            self.assertEqual(replacement.fingerprint, owner.fingerprint)
            # A different XDG path matters even if its target inode matches.
            (Path(home)/'Alias').symlink_to(folder)
            locations.write_text('XDG_DESKTOP_DIR="$HOME/Alias"\n')
            self.assertIsNone(self.owners.resolve(replacement))
            self.assertEqual(self.capture().fingerprint, owner.fingerprint)
