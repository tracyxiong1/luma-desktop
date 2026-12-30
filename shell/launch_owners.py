"""Resolve only the original live QObject/opening of a launch intention."""
import secrets

from PySide6.QtCore import QObject, SIGNAL, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtQuick import QQuickItem
import shiboken6

from launch_actions import LaunchOwner, hexadecimal
from application_content import FOLDER_HANDLER
from settings_sections import SETTINGS_ID, SHORTCUTS as SETTINGS_SHORTCUTS


ITEM_ID = '_luma_launch_item_identity'
DESKTOP_FOLDER_KEY = 'desktop-folder:OpenDesktop'


class LaunchOwners(QObject):
    invalidated = Signal(str)

    def __init__(self, desktop):
        super().__init__(desktop)
        self.desktop = desktop

    def action_app_matches(self, popup, desktop_id):
        dock_row = popup.property('dockActionRow')
        if dock_row is None:
            return self.desktop._directory.actionDesktop == desktop_id
        return (bool(dock_row) and popup.property('showingDesktopActions')
                and popup.property('dockActionDesktop') == desktop_id
                and any(str(row['id']) == dock_row and row['desktop_id'] == desktop_id
                        and row['instance'] == popup.property('dockActionInstance')
                        for row in self.desktop._applications.rows))

    def dock_trash_action(self, popup, item, desktop_id, action):
        if desktop_id != FOLDER_HANDLER:
            return False
        menu = popup is not None and popup.property('dockTrashMenu') is True
        if action == 'OpenTrash':
            return not self.desktop.dockTrashTarget and (menu or (
                popup is None and item.property('launchDockTrash') is True))
        trash = self.desktop._dock_trash
        return action == 'ReviewEmptyTrash' and menu and trash.contents == 'full' and not trash.busy

    def settings_shortcut(self, popup, item, desktop_id, action):
        # Only the popup's exact visible shortcut may launch its fixed page.
        # Context, ancestry and live action fingerprint are checked below.
        if (desktop_id != SETTINGS_ID or action not in SETTINGS_SHORTCUTS or popup is None
                or popup.property('settingsActionItem') != item
                or item.property('launchOwnerKey') != 'settings:' + action):
            return False
        if action == 'OpenSearch':
            return self.desktop._directory.popup_visible and self.desktop._directory.fileMode
        return action == 'OpenDisplays' and popup.property('bridge') == self.desktop

    def capture(self, popup, item, desktop_id):
        desktop = self.desktop
        if (not isinstance(item, QQuickItem) or not shiboken6.isValid(item)
                or not item.isVisible() or not item.isEnabled()
                or item.property('launchTarget') != desktop_id):
            return None
        content_payload = desktop._content_open.owner_content(item,desktop_id) if item.property('launchContentRequest') else None
        entry = next((value for value in desktop._directory.entries
                      if value['desktop_id'] == desktop_id), None)
        system_action = item.property('systemAction')
        if system_action and popup is not None and desktop._directory.systemMode:
            entry = next((value for value in desktop._directory._model.rows
                          if value.get('system_action') == system_action == desktop_id), None)
        if item.property('fileResult') == desktop_id and popup is not None and desktop._directory.fileMode:
            entry = desktop._file_search.rows.get(desktop_id)
        if content_payload is not None:entry=desktop._content_open.target
        elif item.property('launchContentRequest'):return None
        desktop_action = item.property('launchDesktopAction') or ''
        target_key = item.property('launchOwnerKey')
        folder_menu = popup is not None and popup.property('desktopFolderMenu') is True
        if folder_menu or target_key == DESKTOP_FOLDER_KEY:
            # Never fall through to Go or Dock, even if Files is selected there.
            if (not folder_menu or popup.property('bridge') != desktop
                    or popup.property('opened') is not True or popup.property('desktopFolderActionItem') != item
                    or target_key != DESKTOP_FOLDER_KEY or desktop_id != FOLDER_HANDLER
                    or desktop_action != 'OpenDesktop' or content_payload is not None or system_action):
                return None
            fingerprint, location = desktop._directory.desktop_folder_action()
            if not location:
                return None
            # Only the local owner includes the location. The launcher still
            # receives the catalog's unmodified OpenDesktop fingerprint.
            target_key += ':' + location
            entry = dict(entry_fingerprint=fingerprint)
        elif desktop_action:
            dock_trash = self.dock_trash_action(popup, item, desktop_id, desktop_action)
            shortcut = self.settings_shortcut(popup, item, desktop_id, desktop_action)
            if (content_payload is not None or entry is None or
                    not (dock_trash or shortcut or (popup is not None and self.action_app_matches(popup, desktop_id)))):
                return None
            if shortcut:
                entry = dict(entry_fingerprint=desktop._directory.settingsActions.get(desktop_action))
            else:
                entry = next((action for action in entry.get('actions', [])
                              if action['desktop_action'] == desktop_action), None)
        if entry is None or not hexadecimal(entry.get('entry_fingerprint'), 64):
            return None
        fingerprint = entry['entry_fingerprint']
        if item.property('launchFingerprint') != fingerprint:
            return None
        if not isinstance(target_key, str) or not target_key:
            return None
        opening = desktop._popups.menu_opening(popup) if popup is not None else None
        if popup is not None:
            if opening is None:
                return None
            content = popup.property('contentItem')
            if (not isinstance(content, QQuickItem) or not shiboken6.isValid(content)
                    or item.window() != content.window()):
                return None
            ancestor = item
            while ancestor is not None and ancestor != content:
                ancestor = ancestor.parentItem()
            if ancestor is None:
                return None
        elif not (desktop.is_root_window(item.window()) or(content_payload is not None and item.window()==desktop._content_open.window)):
            return None
        identity = item.property(ITEM_ID)
        if not identity:
            identity = secrets.token_hex(16)
            item.setProperty(ITEM_ID, identity)
            QObject.connect(item, SIGNAL('destroyed(QObject*)'), self,
                lambda _object, key=identity: self.invalidated.emit(key))
        return LaunchOwner(desktop._root_identity,
            opening.identity if opening else '', opening.generation if opening else 0,
            opening.handle if opening else 0, identity, target_key, desktop_id, fingerprint, content_payload or '',
            desktop_action=desktop_action)

    def resolve(self, owner):
        if not isinstance(owner, LaunchOwner) or owner.root != self.desktop._root_identity:
            return None
        if owner.content_source:
            return (None,None)if self.desktop._content_open.source_owner()==owner else None
        popup = None
        if owner.popup:
            entry = self.desktop._popups.popups.get(owner.popup)
            if (entry is None or self.desktop._popups.menu_opening(entry.popup) is not entry
                    or (entry.generation, entry.handle) != (owner.generation, owner.opening)):
                return None
            popup = entry.popup
            content = popup.property('contentItem')
        else:
            root = self.desktop._content_open.window if owner.content else next((window for window in QGuiApplication.allWindows()
                         if self.desktop.is_root_window(window)), None)
            content = root.contentItem() if root is not None else None
        if not isinstance(content, QQuickItem) or not shiboken6.isValid(content):
            return None
        todo = [content]
        while todo:
            item = todo.pop()
            if (item.property(ITEM_ID) == owner.item
                    and self.capture(popup, item, owner.desktop_id) == owner):
                return popup, item
            todo.extend(item.childItems())
        return None

    def context(self, owner):
        if self.resolve(owner) is None:
            return None
        if not owner.popup:
            return ''
        popup = self.desktop._popups.popups[owner.popup].popup
        token = self.desktop._popups.native.luma_popup_context_v1(
            shiboken6.getCppPointer(popup)[0], owner.opening)
        return str(token) if token else None
