"""Independent Qt Quick process; Wayland owns all native surfaces and input."""
from time import monotonic_ns, process_time_ns, thread_time_ns

# Take the sample before the standard library and Qt startup imports.
_STARTUP_ENTRY_NS = monotonic_ns()
_STARTUP_ENTRY_CPU_NS = process_time_ns(), thread_time_ns()

from collections import Counter
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import stat
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from qt_runtime import preload_python_gui
from desktop_package import activate

preload_python_gui()
activate()

from luma.shell.startup import ShellHealth, parse_args, trace_startup

from appearance import Appearance
from panel_translations import PanelTranslator
from preference_watch import enable_preference_hints
from atspi_announcements import announcement_listeners
from font_profile import VERIFIED_FONTS_FD_ENV, read_verified_profile

from PySide6.QtCore import QAbstractListModel, QEvent, QModelIndex, QObject, QPointF, Slot, SIGNAL, QMetaObject, QUrl, Property, Signal, QTimer, Qt
from PySide6.QtGui import QCursor, QGuiApplication, QKeySequence, QWindow
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuick import QQuickItem
from PySide6.QtNetwork import QLocalSocket
import shiboken6
from output_observer import OutputObserver


# A direct Notes process uses the editor and shared Qt types. Keep the
# supervised Shell and ordinary imports complete for desktop clients.
_direct_args = parse_args() if __name__ == '__main__' else None
if _direct_args is None or not _direct_args.demo:
    from luma.shell.input_receipts import ReceiptApplication
    from actions import ActionError, DockActions, U64_MAX, identity_string, canonical_u64
    from catalog_search import ranked_entries, search_text
    from application_icons import ApplicationIcons, BUILTIN_ARTWORK, PROVIDER, icon_url
    from application_model import process_start
    from application_content import FOLDER_HANDLER
    from desktop_catalog import SESSION_BROWSER_ID
    from standard_folders import LOCATIONS, standard_folders

    if __name__ == 'luma_shell_main':
        import linecache
        linecache.clearcache()

    from dock_trash import DockTrash
    from popup_authority import PopupAuthority
    from switcher_actions import PreviewActions, SwitcherConfirmations, overview_operation
    from window_actions import (APPLICATION_WINDOW_OPERATIONS, ARRANGEMENTS, TILE_LABELS, TILE_SIZE_MESSAGES,
                                WindowActions, hidden_window_commands, menu_window_operations, tile_action_restrictions,
                                tile_size_summary, window_arrangement)
    from workspace_actions import WorkspaceActions
    from system_actions import SystemActions, UNDO
    from automation import Automation
    from automation_draft import read_draft
    from launch_actions import LaunchActions, hexadecimal
    from launch_owners import LaunchOwners, ITEM_ID as LAUNCH_ITEM_ID
    from clipboard_history import ClipboardHistory
    from content_open import ContentOpen
    from dock_pins import DockPins
    from control_frames import ControlFrames
    from file_search import FileSearch
    from search_calculation import calculate
    from settings_sections import take_shortcuts
    from gtk_menu import ApplicationMenu
    from menu_label import (application_label, browser_entry, external_browser_entry, launched_browser_icon,
                            launcher_entry, menu_label, workspace_summaries)

# PySide reads Python sources to choose its bindings. Only release those
# copies in dedicated processes, preserving callers' import caches.
if __name__ in ('luma_shell_main', '__main__'):
    import linecache
    linecache.clearcache()


class WindowModel(QAbstractListModel):
    """Keep delegate identity and creation order while live window data changes."""
    WindowRole = int(Qt.UserRole) + 1
    TargetRole = int(Qt.UserRole) + 2
    target_key = 'id'
    sort_by_identity = True

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows = []

    def roleNames(self):
        return {self.WindowRole: b"windowInfo", self.TargetRole: b"windowTarget"}

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def data(self, index, role=Qt.DisplayRole):
        if index.isValid() and 0 <= index.row() < len(self.rows):
            if role == self.WindowRole:
                return self.rows[index.row()]
            if role == self.TargetRole:
                return identity_string(self.rows[index.row()].get(self.target_key))
        return None

    def changed_roles(self, before, after):
        return [self.WindowRole, self.TargetRole]

    def update(self, windows):
        if self.sort_by_identity:
            windows = sorted(windows, key=lambda w: w['id'])
        ids = {w['id'] for w in windows}
        for row in range(len(self.rows)-1, -1, -1):
            if self.rows[row]['id'] not in ids:
                self.beginRemoveRows(QModelIndex(), row, row)
                self.rows.pop(row)
                self.endRemoveRows()
        for row, window in enumerate(windows):
            if row == len(self.rows) or self.rows[row]['id'] != window['id']:
                existing = None
                if not self.sort_by_identity:
                    existing = next((index for index in range(row+1, len(self.rows))
                                     if self.rows[index]['id'] == window['id']), None)
                if existing is None:
                    self.beginInsertRows(QModelIndex(), row, row)
                    self.rows.insert(row, window)
                    self.endInsertRows()
                else:
                    root = QModelIndex()
                    self.beginMoveRows(root, existing, existing, root, row)
                    self.rows.insert(row, self.rows.pop(existing))
                    self.endMoveRows()
            if self.rows[row] != window:
                roles = self.changed_roles(self.rows[row], window)
                self.rows[row] = window
                self.dataChanged.emit(self.index(row), self.index(row), roles)


class MinimizedDockModel(WindowModel):
    sort_by_identity = False


class WorkspaceModel(WindowModel):
    def roleNames(self):
        return {self.WindowRole: b"workspaceInfo", self.TargetRole: b"workspaceTarget"}


class ApplicationModel(WindowModel):
    pinsChanged = Signal()

    @Property(bool, notify=pinsChanged)
    def hasPins(self):
        # arrange_dock_pins always puts pinned rows before running apps.
        return bool(self.rows and self.rows[0]['pinned'])

    def update(self, windows):
        had_pins = self.hasPins
        super().update(windows)
        if had_pins != self.hasPins:
            self.pinsChanged.emit()

    DesktopActionsRole = int(Qt.UserRole) + 3
    target_key = 'application_id'
    sort_by_identity = False

    def roleNames(self):
        return {self.WindowRole: b"applicationInfo", self.TargetRole: b"applicationTarget",
                self.DesktopActionsRole: b"desktopActions"}

    def data(self, index, role=Qt.DisplayRole):
        if role == self.DesktopActionsRole and index.isValid() and 0 <= index.row() < len(self.rows):
            return self.rows[index.row()].get('desktop_actions', [])
        return super().data(index, role)

    def changed_roles(self, before, after):
        roles = super().changed_roles(before, after)
        # Window count and launch state can change without replacing the menu actions.
        if before.get('desktop_actions', []) != after.get('desktop_actions', []):
            roles.append(self.DesktopActionsRole)
        return roles


class CatalogModel(WindowModel):
    sort_by_identity = False
    sectionStartsChanged = Signal()

    @Property('QVariantList', notify=sectionStartsChanged)
    def sectionStarts(self):
        if len(self.rows) < 2:
            return []
        starts = [i for i, row in enumerate(self.rows)
                  if i and row.get('desktop_id') == 'submenu:order']
        if starts:
            return starts + [i for i, row in enumerate(self.rows) if row['desktop_id'] == 'org.luma.Settings.desktop']
        last = self.rows[-1]
        # Go ends with Trash, File with the destructive review action.
        if (last.get('desktop_action') == 'ReviewEmptyTrash'
                or (last.get('desktop_id') == 'org.luma.Files.desktop' and last.get('desktop_action') == 'OpenTrash')
                or (self.rows[0].get('system_action') and last['desktop_id'] == 'org.luma.Settings.desktop')):
            starts.append(len(self.rows) - 1)
        return starts

    @Property(int, notify=sectionStartsChanged)
    def orderStart(self):
        return next((i for i, row in enumerate(self.rows)
                     if row['desktop_id'].startswith('system:desktop_order.')), -1)

    def update(self, windows):
        previous = self.sectionStarts, self.orderStart
        super().update(windows)
        if previous != (self.sectionStarts, self.orderStart):
            self.sectionStartsChanged.emit()

    def roleNames(self):
        return {self.WindowRole: b"catalogInfo"}


class NotificationHistoryModel(WindowModel):
    sort_by_identity = False

    def roleNames(self):
        return {self.WindowRole: b"notificationInfo"}


class ClipboardHistoryModel(WindowModel):
    sort_by_identity = False

    def roleNames(self):
        return {self.WindowRole: b"entryInfo"}


class AudioDeviceModel(WindowModel):
    def roleNames(self):
        return {self.WindowRole: b"audioDevice"}


class BluetoothAdapterModel(WindowModel):
    def roleNames(self):
        return {self.WindowRole: b"bluetoothAdapter"}


class BluetoothDeviceModel(WindowModel):
    sort_by_identity = False

    def roleNames(self):
        return {self.WindowRole: b"bluetoothDevice"}


class ApplicationDirectory(QObject):
    changed = Signal()
    requestFinished = Signal(str, str, object, object)
    connectionLost = Signal()

    def __init__(self, token, parent=None):
        super().__init__(parent)
        self.token, self.epoch = token, None
        self.sequence, self.revision = 0, -1
        self.buffer = bytearray()
        self.entries, self.launches = [], []
        self._settings_actions = {}
        self.launcher_entries = []
        self.name_counts = Counter()
        self.recent_closed_apps = []
        self.query = self.error = ''
        self.system_menu = False
        self.desktop_menu = self.view_menu = False
        self.action_desktop_id = ''
        self.unavailable_places = set()
        self.files_menu = ''
        self.popup_visible = False
        self.dock_launcher_visible = False
        self.assistant_draft = None
        self.seen_assistant_draft = ''
        self.catalog_errors = []
        self._ready = False
        self._model = CatalogModel(self)
        self.identities = {}
        self.pending = {}
        self.socket = QLocalSocket(self)
        self.socket.connected.connect(self.hello)
        self.socket.readyRead.connect(self.receive)
        self.socket.disconnected.connect(self.disconnected)
        self.timer = QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self.connect)
        self.timer.start()
        self.connect()

    def connect(self):
        if self.socket.state() == QLocalSocket.UnconnectedState:
            self.socket.connectToServer(str(Path(os.environ['XDG_RUNTIME_DIR'])/'applications.sock'))

    def hello(self):
        self.timer.stop()
        try:
            self.command('hello', version=1, token=self.token)
        except ActionError:
            self.socket.abort()

    @Property(QObject, constant=True)
    def model(self):
        return self._model

    @Property(bool, notify=changed)
    def ready(self):
        return self._ready

    @Property(bool, notify=changed)
    def filesMenuAvailable(self):
        return self.ready and any(entry['desktop_id'] == FOLDER_HANDLER and entry.get('actions')
                                  for entry in self.entries)

    @Slot(bool, result=bool)
    def showFilesMenu(self, locations):
        if self.system_menu:
            self.system_menu = False
            self.desktop_menu = self.view_menu = False
            self.query = ''
        return self.showActions(FOLDER_HANDLER, 'go' if locations else 'file')

    @Property(str, notify=changed)
    def desktopFolderFingerprint(self):
        return self.desktop_folder_action()[0]

    def desktop_folder_action(self):
        if not self.ready:
            return '', ''
        entry = next((row for row in self.entries if row['desktop_id'] == FOLDER_HANDLER), {})
        if entry.get('launch_blocked'):
            return '', ''
        action = next((row for row in entry.get('actions', ()) if row['desktop_action'] == 'OpenDesktop'), {})
        fingerprint = action.get('entry_fingerprint')
        if action.get('launch_blocked') or not hexadecimal(fingerprint, 64):
            return '', ''
        # Use the same XDG location as Go and Files. Changes to its contents
        # are harmless, but moving the location or replacing it cancels a press.
        folder = standard_folders().get('Desktop')
        if not folder:
            return '', ''
        try:
            info = os.stat(folder)
        except OSError:
            return '', ''
        if not stat.S_ISDIR(info.st_mode):
            return '', ''
        return fingerprint, f'{info.st_dev}:{info.st_ino}:{folder}'

    @Property(str, notify=changed)
    def dockTrashFingerprint(self):
        return self.trash_action_fingerprint('OpenTrash')

    @Property(str, notify=changed)
    def dockEmptyTrashFingerprint(self):
        return self.trash_action_fingerprint('ReviewEmptyTrash')

    def trash_action_fingerprint(self, name):
        entry = next((row for row in self.entries if row['desktop_id'] == FOLDER_HANDLER), {})
        return next((action['entry_fingerprint'] for action in entry.get('actions', ())
                     if action['desktop_action'] == name and not action.get('launch_blocked')), '')

    @Property(str, notify=changed)
    def message(self):
        if not self._ready:
            return 'Application service is reconnecting…'
        if self.error:
            return self.error
        if self.catalog_errors:
            return 'Some application entries could not be loaded.'
        return ''

    @Property(int, notify=changed)
    def count(self):
        return len(self._model.rows)

    @Slot(str, int, result='QVariantMap')
    def applicationSearchRow(self, query, index):
        if (not self.ready or not self.popup_visible or not query or query != self.query
                or self.systemMode or self.fileMode or self.system_menu or self.action_desktop_id
                or not 0 <= index < len(self._model.rows)):
            return {}
        row = self._model.rows[index]
        return {key: row[key] for key in ('id', 'desktop_id', 'entry_fingerprint')}

    @Property(bool, notify=changed)
    def systemMode(self):
        return self.query.lstrip().startswith('>')

    @Property(bool, notify=changed)
    def automationMode(self):
        return self.query.lstrip().startswith('>>')

    @Property(bool, notify=changed)
    def assistantDraftAvailable(self):
        return bool(self.popup_visible and self.assistant_draft
                    and self.assistant_draft[0] != self.seen_assistant_draft)

    @Slot(result=str)
    def openAssistantDraft(self):
        if not self.assistantDraftAvailable or self.systemMode or self.fileMode or self.action_desktop_id:
            return ''
        self.seen_assistant_draft, instructions = self.assistant_draft
        self.changed.emit()
        return '>> ' + instructions

    @Property('QVariantMap', notify=changed)
    def automation(self):
        desktop = self.parent()
        return desktop._automation.view(desktop.workspaces, desktop._system_actions.quiet_revision,
                                        lock_available=desktop.sessionLockAvailable)

    @Slot()
    def reviewAutomation(self):
        desktop = self.parent()
        if self.automationMode and self.popup_visible and desktop.ready:
            desktop._automation.review(desktop.workspaces, desktop._system_actions.quiet_revision,
                                       lock_available=desktop.sessionLockAvailable)
            self.search_changed()

    @Slot()
    def cancelAutomation(self):
        if self.automationMode and self.popup_visible:
            self.parent()._automation.cancel()
            self.search_changed()

    @Slot(int)
    def browseAutomationHistory(self, offset):
        if self.automationMode and self.popup_visible:
            self.parent()._automation.browse(offset)
            self.changed.emit()

    @Property(str, notify=changed)
    def systemFeedback(self):
        return self.parent()._system_actions.feedback

    @Property(bool, notify=changed)
    def fileMode(self):
        return self.query.lstrip().startswith('?')

    @Property(bool, notify=changed)
    def contentSearch(self):
        return self.query.lstrip().startswith('??')

    @Property(str, notify=changed)
    def fileFeedback(self):
        return self.parent()._file_search.feedback(lambda text: QGuiApplication.translate('Shell', text))

    @Property(bool, notify=changed)
    def fileBusy(self):
        return self.parent()._file_search.busy

    @Property('QStringList', notify=changed)
    def searchLocations(self):
        return self.parent()._file_search.locations.enabledLocations

    @Property(bool, notify=changed)
    def searchLocationsError(self):
        return bool(self.parent()._file_search.locations.message)

    @Slot(str, result='QVariantMap')
    def calculation(self, query):
        return calculate(query)

    @Slot(QObject, QObject, str, str, result=bool)
    def copyCalculation(self, popup, item, query, receipt):
        # Recompute only the currently displayed numeric result. Never accept
        # a clipboard payload from the caller or override a text selection.
        if (not self.ready or not self.popup_visible or self.system_menu or self.action_desktop_id
                or self.fileMode or self.systemMode or self.count or query != self.query
                or not self.parent().menu_input_current(popup, item, receipt)
                or popup.property('calculationCopyItem') != item):
            return False
        value = calculate(query).get('value')
        if not value or value != item.property('calculationResult'):
            return False
        QGuiApplication.clipboard().setText(value)
        return True

    @Property('QVariantMap', notify=changed)
    def settingsActions(self):
        return self._settings_actions if self.ready else {}

    @Property(str, notify=changed)
    def actionDesktop(self):
        return self.action_desktop_id

    @Property(str, notify=changed)
    def actionAppName(self):
        return next((entry['name'] for entry in self.launcher_entries
                     if entry['desktop_id'] == self.action_desktop_id), '')

    @staticmethod
    def icon_fields(entry):
        icon = entry.get('icon', '')
        return dict(icon_url=icon_url(icon), artwork=BUILTIN_ARTWORK.get((entry['desktop_id'], icon), ''))

    @Property('QVariantMap', notify=changed)
    def actionAppIcon(self):
        return next((dict(name=entry['name'], icon=entry.get('icon', ''), **self.icon_fields(entry))
                     for entry in self.launcher_entries
                     if entry['desktop_id'] == self.action_desktop_id), {})

    def dock_pin(self, entry):
        desktop_id = entry['desktop_id']
        if desktop_id == SESSION_BROWSER_ID:
            return {}
        fingerprint = entry.get('entry_fingerprint', '')
        pinned = desktop_id in self.parent()._dock_pins.entries
        if pinned or (fingerprint and not entry.get('launch_blocked')):
            return dict(desktop_id=desktop_id, fingerprint=fingerprint, pinned=pinned)
        return {}

    @Property('QVariantMap', notify=changed)
    def actionPin(self):
        if not self.ready or not self.action_desktop_id:
            return {}
        entry = next((entry for entry in self.entries if entry['desktop_id'] == self.action_desktop_id), None)
        return self.dock_pin(entry) if entry else {}

    @Slot(str, result=bool)
    def showActions(self, desktop_id, files_menu=''):
        entry = next((entry for entry in self.entries if entry['desktop_id'] == desktop_id), None)
        if (not self.ready or not self.popup_visible or self.fileMode or self.systemMode
                or not entry or not (entry.get('actions') or self.dock_pin(entry))):
            return False
        # Snapshot once so a catalog update cannot move a row under a held click.
        self.unavailable_places = set()
        if desktop_id == FOLDER_HANDLER and files_menu != 'file':
            folders = standard_folders()
            self.unavailable_places = {'Open' + name for name in LOCATIONS
                                       if name not in folders or not os.path.isdir(folders[name])}
        self.files_menu = files_menu
        self.action_desktop_id = desktop_id
        self.filter()
        self.changed.emit()
        return True

    @Slot(result=int)
    def backToApplications(self):
        previous = self.action_desktop_id
        if not previous:
            return -1
        self.action_desktop_id = ''
        self.files_menu = ''
        self.filter()
        self.changed.emit()
        return next((index for index, row in enumerate(self._model.rows) if row['desktop_id'] == previous), 0)

    def command(self, command, action_id='', **values):
        if len(self.pending) >= 64:
            raise ActionError('application_request_capacity')
        self.sequence += 1
        request_id = self.sequence
        self.pending[request_id] = (command, action_id, self.epoch)
        encoded = (json.dumps(dict(command=command, id=request_id, epoch=self.epoch, **values))+'\n').encode()
        if self.socket.write(encoded) != len(encoded):
            self.socket.abort()
            raise ActionError('application_transport_failed')
        return request_id

    @Slot()
    def refresh(self):
        if self._ready:
            self.error = ''
            try:
                self.command('refresh')
            except ActionError:
                self.socket.abort()

    @Slot(str)
    @Slot(str, bool)
    @Slot(str, bool, bool)
    @Slot(str, bool, bool, bool)
    def search(self, query, system_menu=False, desktop_menu=False, view_menu=False):
        # Keep activation synchronous, but avoid invalidating the Dock and menus
        # when another character leaves the application results unchanged.
        if (not system_menu and not self.system_menu and not self.action_desktop_id
                and not self.fileMode and not self.systemMode and not query.lstrip().startswith(("?", ">"))):
            previous = list(self._model.rows)
            self.query = query
            self.filter()
            if previous != self._model.rows:
                self.changed.emit()
            else:
                self.parent().record_state()
            return
        if system_menu:
            self.action_desktop_id = ''
            self.files_menu = ''
        self.system_menu = system_menu
        self.desktop_menu = system_menu and (desktop_menu or view_menu)
        self.view_menu = system_menu and view_menu
        self.query = query
        if self.automationMode:
            self.parent()._automation.edit(query.lstrip()[2:].strip())
        self.sync_search()

    @Slot(bool, bool)
    def popup(self, visible, dock_launcher):
        self.popup_visible = visible
        self.dock_launcher_visible = visible and dock_launcher
        if not visible:
            self.parent().sync_dock_items()
        self.assistant_draft = read_draft() if visible else None
        self.sync_search()

    def sync_search(self):
        active = self.fileMode and self.popup_visible
        contents = active and self.contentSearch
        query = self.query.lstrip()[2 if contents else 1:] if active else None
        self.parent()._file_search.search(query, contents=contents)
        self.search_changed()

    def search_changed(self):
        self.filter()
        self.changed.emit()

    def filter(self):
        rows = []
        if self.fileMode:
            self._model.update(list(self.parent()._file_search.rows.values()))
            return
        if self.systemMode:
            desktop = self.parent()
            state = desktop.workspaces
            if self.automationMode:
                step = desktop.automation_choice()
                entries = [step.row((state['revision'], desktop._automation.generation))] if step and state else []
            else:
                query = search_text(self.query.lstrip()[1:])
                first = query.partition(' ')[0]
                explicit_undo = 'undo'.startswith(first) or '撤销'.startswith(first)
                entries = ranked_entries([choice.row(state['revision']) for choice in desktop.system_choices()
                                          if (choice.key != UNDO or explicit_undo)
                                          and not (self.system_menu and choice.quiet is not None
                                                   and choice.quiet == desktop.notifications.doNotDisturb)], query)
                if self.system_menu and not query:
                    orders = []
                    if self.desktop_menu:
                        entries = [] if self.view_menu else [row for row in entries if row['system_action'] in
                                   ('system:desktop.show', 'system:desktop.restore')]
                        if state.get('revision'):
                            entries.extend(choice.row(state['revision'])
                                           for choice in desktop._system_actions.visibility_choices())
                            if self.view_menu:
                                orders = [choice.row(state['revision'])
                                          for choice in desktop._system_actions.order_choices()]
                                if orders:
                                    entries.append(dict(desktop_id='submenu:order', name='Sort By'))
                    entries.extend(entry for entry in self.entries
                                   if entry['desktop_id'] == 'org.luma.Settings.desktop')
                    entries.extend(orders)
        elif self.action_desktop_id:
            entry = next((entry for entry in self.entries if entry['desktop_id'] == self.action_desktop_id), {})
            actions = [action for action in entry.get('actions', [])
                       if action['desktop_action'] not in self.unavailable_places]
            if self.files_menu:
                order = (('NewWindow', 'OpenDesktop', 'OpenDocuments', 'OpenDownloads', 'OpenFilesystem', 'OpenTrash') if self.files_menu == 'go'
                         else ('NewWindow', 'OpenTrash', 'ReviewEmptyTrash'))
                by_id = {action['desktop_action']: action for action in actions}
                actions = [by_id[key] for key in order if key in by_id]
            entries = [dict(action, desktop_id=self.action_desktop_id) for action in actions]
        else:
            pins = [pin for pin in self.parent()._dock_pins.entries if pin != SESSION_BROWSER_ID]
            entries = [dict(entry, can_pin=bool(self.dock_pin(entry)),
                            duplicate_name=self.name_counts[search_text(entry['name'])] > 1)
                       for entry in ranked_entries(self.launcher_entries, self.query, pins=pins)]
            if pins and not self.query.strip():
                # Only visible pins participate. Missing desktop files leave no gap.
                for index, entry in enumerate(entries):
                    if entry['desktop_id'] not in pins:
                        if index:
                            entry['after_pins'] = True
                        break
        for entry in entries:
            identity = (entry['desktop_id'], entry.get('desktop_action', ''))
            if identity not in self.identities:
                self.identities[identity] = len(self.identities)+1
            rows.append(dict(entry, id=self.identities[identity], **self.icon_fields(entry)))
        self._model.update(rows)

    @Slot()
    def retranslate(self):
        self.launcher_entries = [launcher_entry(row, QGuiApplication.translate) for row in self.entries]
        self.name_counts = Counter(search_text(row['name']) for row in self.launcher_entries)
        self.filter()
        self.changed.emit()

    def receive(self):
        self.buffer.extend(bytes(self.socket.readAll()))
        if len(self.buffer) > 1048576:
            self.socket.abort(); return
        while b'\n' in self.buffer:
            line, _, self.buffer = self.buffer.partition(b'\n')
            try:
                message = json.loads(line)
                if message.get('event') == 'reply':
                    pending = self.pending.pop(message.get('id'), None)
                    if pending is None:
                        continue
                    command, action_id, epoch = pending
                    if command == 'hello' and message.get('status') == 'accepted' and message.get('version') == 1:
                        self.epoch = message['epoch']
                    elif message.get('epoch') != epoch:
                        self.socket.abort(); return
                    # Correlated requests report failures through their owning UI.
                    # Publishing them here also leaves launch errors in unrelated rows.
                    if action_id:
                        self.requestFinished.emit(command, action_id, message['id'], message)
                    elif message.get('status') == 'rejected':
                        self.error = message.get('reason', 'Application request failed')
                        self.changed.emit()
                elif message.get('event') == 'snapshot' and message.get('epoch') == self.epoch:
                    if message['revision'] < self.revision:
                        continue
                    self.revision = message['revision']
                    state = message['state']
                    self.entries, self.launches = state['catalog'], state['launches']
                    self._settings_actions = take_shortcuts(self.entries)
                    self.recent_closed_apps = state.get('recent_closed_apps', [])
                    self.catalog_errors = state['catalog_errors']
                    self._ready = True
                    self.retranslate()
            except (ValueError, UnicodeError, KeyError, TypeError):
                self.socket.abort(); return

    def disconnected(self):
        self.timer.start()
        self._ready = False
        self.recent_closed_apps = []
        self.epoch, self.revision = None, -1
        self.buffer.clear()
        self.pending.clear()
        self.connectionLost.emit()
        self.changed.emit()

    def prepare_launch(self, intent):
        if not self._ready:
            raise ActionError('application_service_unavailable')
        self.error = ''
        return self.command('prepare_launch', action_id=intent.action_id,
            **intent.prepare_fields())

    def commit_launch(self, action, launch_id):
        if not self._ready or self.epoch != action.plan.service_epoch:
            raise ActionError('application_service_unavailable')
        return self.command('commit_launch', action_id=action.action_id,
            plan_id=action.plan.plan_id, worker_generation=action.plan.worker_generation,
            instance=action.plan.instance, launch_id=launch_id)



class PanelEntryReceiver(QObject):
    """One exact panel root; notices are consumed only at its real native enter."""
    def __init__(self, desktop, identity):
        super().__init__(desktop)
        self.desktop = desktop
        self.identity = identity
        self.observing = False
        self.pending = []
        self.last_generation = 0
        self.consumed = 0
        self.rejected = 0
        self.last = None

    def observe(self, root):
        if not self.observing:
            if not self.desktop._popups.bridge.observe_dock_entry(root, self):
                raise RuntimeError('Cannot observe the pinned native panel entry bridge')
            self.observing = True

    def stop(self):
        self.pending.clear()
        if self.observing:
            self.observing = False
            self.desktop._popups.bridge.unobserve_dock_entry(self)

    def reject(self, notice, reason):
        self.rejected += 1
        self.last = dict(event='rejected', notice=str(notice), reason=reason)
        self.desktop.record_state()

    @Slot('qulonglong')
    def nativeDockEntry(self, notice):
        desktop = self.desktop
        if (type(notice) is not int or not 0 < notice <= U64_MAX
                or not self.observing or desktop._retiring):
            self.reject(notice, 'entry_observer_unavailable')
            return
        if not desktop._registered:
            if notice not in self.pending:
                if len(self.pending) >= 8:
                    self.reject(notice, 'entry_pending_capacity')
                    return
                self.pending.append(notice)
            self.last = dict(event='pending_registration', notice=str(notice))
            desktop.record_state()
            return
        root = QGuiApplication.focusWindow()
        if (not desktop.is_panel_root(root)
                or root.property('_luma_panel_root_identity') != self.identity):
            self.reject(notice, 'entry_root_not_focused')
            return
        original = desktop._popups.bridge.consume_dock_entry(root, notice)
        if original is None:
            self.reject(notice, 'entry_notice_unavailable')
            return
        shell_generation, generation = original
        if shell_generation != desktop._dock_actions.generation or generation <= self.last_generation:
            self.reject(notice, 'entry_generation_mismatch')
            return
        self.last_generation = generation
        self.consumed += 1
        self.last = dict(event='consumed', notice=str(notice),
            shell_generation=shell_generation, entry_generation=str(generation))
        desktop.focus_window_changed(root)
        desktop.panelRootEntered.emit(root)
        desktop.record_state()

    def registered(self):
        self.last_generation = 0
        pending, self.pending = self.pending, []
        for notice in pending:
            self.nativeDockEntry(notice)

    def snapshot(self):
        return dict(observing=self.observing, pending=len(self.pending),
                    consumed=self.consumed, rejected=self.rejected, last=self.last)


class Desktop(QObject):
    changed = Signal()
    rootFocusChanged = Signal()
    nativeFocusChanged = Signal()
    dockRootEntered = Signal()
    dockFileOfferChanged = Signal(QPointF)
    dockDropTrackingChanged = Signal(bool)
    _awaiting_dock_motion = False
    panelRootEntered = Signal(QObject)
    panelPointerEntered = Signal(QObject)
    dockPointerPressed = Signal()
    popupPointerReleased = Signal(QObject, float, float, str)
    popupPointerMoved = Signal(QObject, float, float, bool)
    popupPointerHeaderPressed = Signal(QObject, int)
    pointerMenuArmFinished = Signal(QObject, bool, str)
    windowActionFinished = Signal(str, bool, str)
    workspaceActionFinished = Signal(str, bool, str)
    sessionLockFinished = Signal(str, bool)
    systemActionFinished = Signal(str, bool)
    launchActionFinished = Signal(str, bool, str)

    def __init__(self, appearance, health_channel=None):
        super().__init__()
        self._announcement_listeners = announcement_listeners(QGuiApplication.instance())
        self._appearance = appearance
        self._menu_bar_material = None
        self._menu_bar_auto_hide = None
        self._hot_corners = None
        self._wallpaper_click = None
        self._title_bar_double_click = None
        self._tile_margins = None
        self._drag_layout = None
        self._dock_preview_only = False
        self._popup_radii = {}
        self._popup_grid = False
        self._dock_material = None
        self._dock_layout = None
        self._initial_dock_request = None
        self._launcher_anchor_held = False
        self._dock_menu_anchor = None
        self._dock_items = None
        self._popup_material = None
        self._application_blur = None
        self._control_services = None
        from panel_network import PanelNetwork
        self._panel_network = PanelNetwork(self)
        from power_status import PowerStatus
        self._panel_power = PowerStatus(self)
        self._panel_power.watchPanel(False)
        appearance.changed.connect(self.sync_preferences)
        self._health = ShellHealth(health_channel, self) if health_channel is not None else None
        self._startup_pending = self._health is not None
        state_log = os.environ.get('LUMA_SHELL_STATE_LOG')
        self._state_log = Path(state_log) if state_log else None
        self._state_log_timer = QTimer(self)
        self._state_log_timer.setSingleShot(True)
        self._state_log_timer.timeout.connect(self.write_state_log)
        self._applications = ApplicationModel(self)
        self._minimized_dock_windows = MinimizedDockModel(self)
        self._separate_minimized = appearance.dockSeparateMinimized
        self._show_recent_apps = appearance.dockRecentApps
        self._dock_pins = DockPins(os.environ['XDG_CONFIG_HOME'])
        self._dock_pin_drag = None
        self._window_models = {}
        self._next_dock_id = 0
        self.last_snapshot = None
        self._connected = False
        self._registered = False
        self.epoch = None
        # The private Wayland receipt is a u64 within one core lifetime. Never
        # relabel queued native input with a new core's potentially reused ID.
        self._pinned_epoch = None
        self._retiring = False
        self._dock_actions = DockActions()
        self._window_actions = WindowActions(self._dock_actions)
        self._switcher_confirmations = SwitcherConfirmations(self._dock_actions)
        self._preview_actions = PreviewActions(self._dock_actions)
        self._workspace_actions = WorkspaceActions(self._dock_actions)
        from notifications import Notifications
        self.notifications = Notifications(self, NotificationHistoryModel(self), self)
        self.notifications.quietChanged.connect(self.refresh_system_results)
        self.notifications.quietResult.connect(self.notification_action_reply)
        self._system_actions = SystemActions(self._dock_actions, self.notifications)
        state_home = os.environ.get('XDG_STATE_HOME')
        self._automation = Automation(Path(state_home) / 'automation-history.json' if state_home else None)
        self._workspaces_model = WorkspaceModel(self)
        self._launch_actions = LaunchActions(self._dock_actions)
        self.revision = -1
        self.sequence = 0
        self.pending = {}
        self.control_frames = ControlFrames()
        self._clipboard_history = ClipboardHistory(self, ClipboardHistoryModel(self))
        self._switcher_ui = {}
        self._dock_keyboard_focus = dict(key='', entry_generation='0', navigation=0)
        self._thumbnail_request = None
        self._minimized_preview_request = dict(tiles=[])
        self._minimized_preview_sequence = None
        self._dock_popup_layout_context = ''
        self._dock_popup_layout_request = None
        self._menu_window = None
        self._top_panel_ui = {}
        self._desktop_items_ui = {}
        self._wallpaper_ui = {}
        self._desktop_calendar_ui = {}
        self._panel_root_identities = set()
        self._panel_entry_receivers = {}
        self._pointer_arms = {}
        self._pointer_arm_last = None
        self._root_window = None
        self._root_identity = None
        self._root_focused = False
        self._focus_in_shell_family = False
        self._dock_entry_observing = False
        self._pending_dock_entry_notices = []
        self._last_dock_entry_generation = 0
        self._dock_entry_consumed = 0
        self._dock_entry_rejected = 0
        self._dock_entry_last = None
        self._popups = PopupAuthority(QGuiApplication.instance(), self)
        self._popups.pointerReleased.connect(self.popupPointerReleased, Qt.DirectConnection)
        self._popups.pointerMoved.connect(self.popupPointerMoved, Qt.DirectConnection)
        self._popups.headerPressed.connect(self.popupPointerHeaderPressed, Qt.DirectConnection)
        self._popups.invalidated.connect(self._window_actions.cancel_opening)
        self._popups.invalidated.connect(self.release_dock_menu_anchor)
        self._popups.invalidated.connect(self.launch_opening_invalidated)
        self._launch_owners = LaunchOwners(self)
        self._launch_owners.invalidated.connect(self.launch_item_invalidated)
        QGuiApplication.instance().focusWindowChanged.connect(self.focus_window_changed)
        QGuiApplication.instance().aboutToQuit.connect(self.stop_dock_entry_observation)
        self.token = os.environ.pop("LUMA_CONTROL_TOKEN")
        self._file_search = FileSearch(self)
        # Registrar discovery can read menuInfo synchronously during construction.
        self._directory = ApplicationDirectory(self.token, self)
        self._gtk_menu = ApplicationMenu(self)
        QGuiApplication.instance().aboutToQuit.connect(self._gtk_menu.shutdown)
        self._content_open = ContentOpen(self)
        self._dock_trash = DockTrash(self)
        self._file_search.changed.connect(self._directory.search_changed)
        self._file_search.scopeReduced.connect(self.file_search_scope_reduced)
        QGuiApplication.instance().aboutToQuit.connect(self._file_search.close)
        self._directory.changed.connect(self.directory_changed)
        appearance.languageChanged.connect(self._directory.retranslate)
        appearance.languageChanged.connect(self.changed)
        self._directory.requestFinished.connect(self.launch_service_reply)
        self._directory.connectionLost.connect(self.launch_service_lost)
        self._directory.connectionLost.connect(self._content_open.cancel)
        QGuiApplication.instance().aboutToQuit.connect(self._content_open.cancel)
        self._launch_timer = QTimer(self)
        self._launch_timer.setInterval(500)
        self._launch_timer.timeout.connect(self.expire_launches)
        self.start_control()
        QGuiApplication.instance().aboutToQuit.connect(self.write_state_log)

    def start_control(self):
        # A missing or refused local socket can fail before connected, without
        # emitting disconnected. Retry only until a connection succeeds.
        self.socket = QLocalSocket(self)
        self._control_retry = QTimer(self)
        self._control_retry.setInterval(500)
        self._control_retry.timeout.connect(self.connect_control)
        self.socket.connected.connect(self._control_retry.stop)
        self.socket.connected.connect(self.hello)
        self.socket.readyRead.connect(self.receive)
        self.socket.disconnected.connect(self.disconnected)
        self._control_retry.start()
        self.connect_control()

    def connect_control(self):
        if not self._retiring and self.socket.state() == QLocalSocket.UnconnectedState:
            self.socket.connectToServer(str(Path(os.environ["XDG_RUNTIME_DIR"]) / "control.sock"))

    @Property(QObject, constant=True)
    def contentOpen(self):return self._content_open

    @Property(QObject, constant=True)
    def dockTrash(self):
        return self._dock_trash

    @Property(QObject, constant=True)
    def gtkMenu(self):
        return self._gtk_menu

    @Property(QObject, constant=True)
    def applications(self):
        return self._applications

    @Property(QObject, constant=True)
    def minimizedDockWindows(self):
        return self._minimized_dock_windows

    @Property(QObject, constant=True)
    def directory(self):
        return self._directory

    @Property(str, notify=changed)
    def dockTrashTarget(self):
        state = self.last_snapshot['state'] if self.last_snapshot else {}
        active_workspace = state.get('workspaces', {}).get('active')
        target = max((window for window in state.get('windows', ()) if window.get('can_open_files_trash')),
                     key=lambda window: (bool(window.get('showing_trash')), bool(window.get('active')),
                                         window.get('workspace') == active_workspace), default=None)
        return identity_string(target['id']) if target else ''

    @Property(bool, notify=rootFocusChanged)
    def rootFocused(self):
        return self._root_focused

    @Property(bool, notify=changed)
    def pointerOverDock(self):
        return bool(self.last_snapshot and self.last_snapshot['state'].get('pointer_over_dock', True))

    @Property('QVariantMap', notify=changed)
    def dockKeyboard(self):
        # Core state is diagnostic only. Its asynchronous delivery must never
        # acquire Qt focus or reset a choice made by a newer native input.
        if self.last_snapshot:
            return self.last_snapshot['state'].get('dock_keyboard', {})
        return {}

    def bind_root_window(self, window):
        self.stop_dock_entry_observation()
        identity = secrets.token_hex(16)
        self._root_identity = identity
        self._root_window = window
        # PySide can invalidate a retained wrapper when a native popup closes,
        # while this C++ window remains alive. Keep identity on the QObject,
        # not on a wrapper or a native address that could later be reused.
        window.setProperty('_luma_dock_root_identity', identity)
        window.installEventFilter(self)
        QObject.connect(window, SIGNAL('destroyed(QObject*)'), self,
                        lambda _destroyed: self.root_window_destroyed(identity))
        self.observe_dock_entry()
        self.observe_panel_entries()
        self.focus_window_changed(QGuiApplication.focusWindow())

    @Slot(QObject)
    @Slot(QObject, bool)
    def bindPanelRoot(self, window, keyboard_entry=True):
        if not isinstance(window, QWindow) or not shiboken6.isValid(window):
            return
        identity = window.property('_luma_panel_root_identity')
        if identity in self._panel_root_identities:
            return
        identity = secrets.token_hex(16)
        window.setProperty('_luma_panel_root_identity', identity)
        self._panel_root_identities.add(identity)
        window.installEventFilter(self)
        window.installEventFilter(self._popups)
        # A wallpaper can parent a menu, but must never borrow keyboard
        # focus as a navigable panel like the menu bar or desktop icons.
        if keyboard_entry:
            receiver = PanelEntryReceiver(self, identity)
            self._panel_entry_receivers[identity] = receiver
            receiver.observe(window)
        QObject.connect(window, SIGNAL('destroyed(QObject*)'), self,
                        lambda _destroyed, key=identity: self.panel_root_destroyed(key))

    def panel_root_destroyed(self, identity):
        self._panel_root_identities.discard(identity)
        receiver = self._panel_entry_receivers.pop(identity, None)
        if receiver is not None:
            receiver.stop()
            receiver.deleteLater()

    def observe_panel_entries(self):
        for window in QGuiApplication.allWindows():
            if self.is_panel_root(window):
                receiver = self._panel_entry_receivers.get(window.property('_luma_panel_root_identity'))
                if receiver is not None:
                    receiver.observe(window)

    def is_panel_root(self, window):
        return (isinstance(window, QWindow) and shiboken6.isValid(window)
                and window.property('_luma_panel_root_identity') in self._panel_root_identities)

    @Slot(QObject, result=bool)
    def panelRootFocused(self, window):
        return self.is_panel_root(window) and QGuiApplication.focusWindow() == window

    @Property(QObject, constant=True)
    def panelNetwork(self):
        return self._panel_network

    @Property(QObject, constant=True)
    def panelPower(self):
        return self._panel_power

    @Property('QVariantMap', constant=True)
    def controlServices(self):
        if self._control_services is None:
            from audio_output import AudioOutput
            from bluetooth_status import BluetoothStatus
            from network_status import NetworkStatus
            from power_profiles import PowerProfiles

            self._control_services = dict(
                audio=AudioOutput(self, AudioDeviceModel(self)),
                bluetooth=BluetoothStatus(self, BluetoothAdapterModel(self), BluetoothDeviceModel(self),
                                          BluetoothDeviceModel(self)),
                network=NetworkStatus(self), profiles=PowerProfiles(self),
            )
        return self._control_services

    @Property('QVariantMap', notify=changed)
    def dockGeometry(self):
        windows = self.last_snapshot['state']['windows'] if self.last_snapshot else []
        return next(({key: w[key] for key in ('x', 'y', 'width', 'height', 'visible')} for w in windows
                     if w.get('shell_panel') == 'dock' and w['mapped']),
                    dict(x=0, y=0, width=0, height=0, visible=False))

    @Property(str, notify=changed)
    def dockPosition(self):
        return self.last_snapshot['state'].get('dock_position', 'bottom') if self.last_snapshot else 'bottom'

    @Slot(QObject, QPointF)
    def positionPanelToolTip(self, window, position):
        if isinstance(window, QWindow) and shiboken6.isValid(window) and window.type() == Qt.ToolTip:
            # Use the same parent-relative positioner hint as the menus.
            point = position.toPoint()
            if window.property('_q_waylandPopupPosition') != point:
                window.setProperty('_q_waylandPopupPosition', point)
                parent = window.transientParent()
                if window.isVisible() and parent:
                    window.setPosition(parent.position() + point)

    def root_window_destroyed(self, identity):
        if identity != self._root_identity:
            return
        self.stop_dock_entry_observation()
        self._root_identity = None
        self._root_window = None
        self.focus_window_changed(QGuiApplication.focusWindow())

    def observe_dock_entry(self):
        if self._dock_entry_observing:
            return
        # Qt can replace a Python wrapper while the same root QObject lives.
        # Recover only that QObject's bound identity, without changing focus.
        root = next((window for window in QGuiApplication.allWindows()
                     if self.is_root_window(window)), None)
        if root is None:
            return
        self._root_window = root
        if not self._popups.bridge.observe_dock_entry(self._root_window, self):
            raise RuntimeError('Cannot observe the pinned native Dock entry bridge')
        self._dock_entry_observing = True

    def stop_dock_entry_observation(self):
        for receiver in self._panel_entry_receivers.values():
            receiver.stop()
        self._pending_dock_entry_notices.clear()
        if self._dock_entry_observing:
            self._dock_entry_observing = False
            self._popups.bridge.unobserve_dock_entry(self)
        # Native QPointer/destruction hooks remove a destroyed Desktop too;
        # Python must not dereference its wrapper after QObject destruction.

    def reject_dock_entry(self, notice, reason):
        self._dock_entry_rejected += 1
        self._dock_entry_last = dict(event='rejected', notice=str(notice), reason=reason)
        self.record_state()

    @Slot('qulonglong')
    def nativeDockEntry(self, notice):
        if (type(notice) is not int or not 0 < notice <= U64_MAX
                or not self._dock_entry_observing or self._retiring):
            self.reject_dock_entry(notice, 'entry_observer_unavailable')
            return
        if not self._registered:
            # The original native event can precede the control registration
            # reply. Keep only bounded original handles; leave, revoke or later
            # native input invalidates them in Qt before this delayed consume.
            if notice not in self._pending_dock_entry_notices:
                if len(self._pending_dock_entry_notices) >= 8:
                    self.reject_dock_entry(notice, 'entry_pending_capacity')
                    return
                self._pending_dock_entry_notices.append(notice)
            self._dock_entry_last = dict(event='pending_registration', notice=str(notice))
            self.record_state()
            return
        root = QGuiApplication.focusWindow()
        if not self.is_root_window(root):
            self.reject_dock_entry(notice, 'entry_root_not_focused')
            return
        original = self._popups.bridge.consume_dock_entry(root, notice)
        if original is None:
            self.reject_dock_entry(notice, 'entry_notice_unavailable')
            return
        shell_generation, entry_generation = original
        if (shell_generation != self._dock_actions.generation
                or entry_generation <= self._last_dock_entry_generation):
            self.reject_dock_entry(notice, 'entry_generation_mismatch')
            return
        self._last_dock_entry_generation = entry_generation
        self._dock_entry_consumed += 1
        self._dock_entry_last = dict(event='consumed', notice=str(notice),
            shell_generation=shell_generation, entry_generation=str(entry_generation))
        # Qt has flushed the matching real keyboard-enter focus. Refresh the
        # local root state from that actual QWindow, never a control snapshot.
        self.focus_window_changed(root)
        self.dockRootEntered.emit()
        self.record_state()

    def is_root_window(self, window):
        return (self._root_identity is not None and isinstance(window, QWindow)
                and shiboken6.isValid(window)
                and window.property('_luma_dock_root_identity') == self._root_identity)

    def focus_window_changed(self, window):
        root_focused = self.is_root_window(window)
        in_family = False
        current = window
        while self._root_identity is not None and current is not None and shiboken6.isValid(current):
            if self.is_root_window(current) or self.is_panel_root(current):
                if self.is_root_window(current):
                    self._root_window = current
                in_family = True
                break
            parent = current.parent()
            current = parent if isinstance(parent, QWindow) else current.transientParent()
        self._focus_in_shell_family = in_family
        if not in_family:
            self.cancel_launches(lambda owner: True, 'shell_focus_lost')
            self._popups.cancel_all()
        elif not root_focused:
            self.cancel_launches(lambda owner: not owner.popup, 'root_focus_lost')
        if self._root_focused != root_focused:
            self._root_focused = root_focused
            self.rootFocusChanged.emit()
        self.nativeFocusChanged.emit()
        self.record_state()
        if (os.environ.get('LUMA_SHELL_STATE_LOG') and self._root_window is not None
                and shiboken6.isValid(self._root_window)):
            # Window.active may remain true across a transient focus change.
            # Refresh optional UI diagnostics at the actual focus-window edge.
            QMetaObject.invokeMethod(self._root_window, 'recordSwitcherUi', Qt.QueuedConnection)
            for panel in QGuiApplication.allWindows():
                if self.is_panel_root(panel):
                    QMetaObject.invokeMethod(panel, 'record', Qt.QueuedConnection)

    @Property('QVariantMap', notify=changed)
    def switcher(self):
        if self.last_snapshot:
            state = self.last_snapshot['state'].get('switcher')
            if state is not None:
                return state
        return dict(active=False, generation=0, mode='applications', keyboard=False,
                    selected=None, entries=[], truncated=False)

    @Property('QVariantMap', notify=changed)
    def switcherOutput(self):
        state = self.last_snapshot['state'] if self.last_snapshot else {}
        outputs = state.get('outputs', [])
        return next((output for output in outputs if output['name'] == state.get('switcher_output')),
                    outputs[0] if outputs else {})

    @Property('QVariantList', notify=changed)
    def switcherIcons(self):
        preview = self.switcher
        if not preview['active']:
            return []
        # Window titles need not be unique. Resolve artwork by application ID.
        icons = {row['application_id']: {key: row[key] for key in ('name', 'artwork', 'has_icon', 'icon_url')}
                 for row in self._applications.rows if row.get('application_id')}
        return [icons.get(entry['application'], dict(name=entry['name'])) for entry in preview['entries']]

    @Property(str, notify=changed)
    def switcherWorkspace(self):
        preview = self.switcher
        if not preview['active']:
            return ''
        state = self.last_snapshot['state']
        workspaces = state.get('workspaces', {})
        names = {row['id']: row['name'] for row in workspaces.get('entries', [])}
        if len(names) < 2:
            return ''
        entries = preview['entries']
        selected = next((entry['window'] for entry in entries if entry['id'] == preview['selected']), None)
        targets = {entry['window'] for entry in entries}
        destinations = {window['id']: window.get('workspace') for window in state['windows']
                        if window['id'] in targets}
        current = workspaces.get('active')
        if any(destination in names and destination != current for destination in destinations.values()):
            return names.get(destinations.get(selected), '')
        return ''

    @Property('QVariantMap', notify=changed)
    def overview(self):
        return self.last_snapshot['state'].get('overview', {}) if self.last_snapshot else {}

    @Property('QVariantMap', notify=changed)
    def workspaceSummaries(self):
        return workspace_summaries(self.last_snapshot['state'], QGuiApplication.translate) if self.last_snapshot else {}

    @Property('QVariantMap', notify=changed)
    def workRailStatus(self):
        state = self.last_snapshot['state'] if self.last_snapshot else {}
        return state.get('grouped_work', {}).get('keyboard_status') or {}

    @Property(int, notify=changed)
    def outputWidth(self):
        outputs = self.last_snapshot['state']['outputs'] if self.last_snapshot else []
        return outputs[0]['width'] if outputs else 1280

    @Property('QVariantMap', notify=changed)
    def menuInfo(self):
        state = self.last_snapshot['state'] if self.last_snapshot else {}
        windows = {w['id']: w for w in state.get('windows', []) if w['role']=='application' and w['mapped']}
        active = next((w for w in windows.values() if w['active']), None)
        if active:
            self._menu_window = active['id']
        window = windows.get(self._menu_window)
        if not window or not window['visible'] or window['minimized']:
            window = None
        application = next((a for a in state.get('applications', []) if window and a['id']==window['application']), None)
        owner = window.get('x11_owner') if window else None
        name = menu_label(window, application, self._directory.launches, QGuiApplication.translate)
        if application and application.get('identity_source') == 'window':
            name = next((row['name'] for row in self._applications.rows
                         if row['application_id'] == application['id'] and row.get('external_browser')), name)
        return dict(name=name,
                    app_id=window.get("app_id") if window else "",
                    window=str(window['id']) if window else '',
                    fullscreen=bool(window and window.get('fullscreen') and not window.get('layout_pending')),
                    pid=window.get('pid') if window else None,
                    x11_owner=owner,
                    x11_id=window.get('x11_id') if owner and not window.get('blocked_by') else None,
                    gtk_menu=window.get('gtk_menu') if window and not window.get('blocked_by') else None,
                    dbus_menu=window.get('dbus_menu') if window and not window.get('blocked_by') else None,
                    desktop=state.get('workspaces', {}).get('active', '1'))

    @Property('QVariantMap', notify=changed)
    def startupFeedback(self):
        state = self.last_snapshot['state'] if self.last_snapshot else {}
        return state.get('x11_startup_feedback', {'count': 0, 'name': ''})

    @Slot(str, result='QVariantMap')
    def menuWindowInfo(self, target):
        # Read-only presentation state; the item's original target and native
        # input still determine its action. Never choose a replacement window.
        state = self.last_snapshot['state'] if self.last_snapshot else {}
        windows = state.get('windows', [])
        workspaces = state.get('workspaces', {})
        workspace = workspaces.get('active')
        for window in windows:
            if str(window['id']) == target and window['role'] == 'application':
                restrictions = tile_action_restrictions(window)
                summary = tile_size_summary(restrictions) if window.get('can_tile') else ''
                companion, arrangements = window_arrangement(window, windows)
                operations = menu_window_operations(window, restrictions)
                if window.get('can_open_files_window'):
                    operations.append('new_files_window')
                if window.get('can_open_files_trash'):
                    operations.append('open_files_trash')
                if window['mapped'] and workspace and window.get('workspace') not in (None, workspace):
                    operations.append('move_window_here')
                destinations = [w['id'] for w in workspaces.get('entries', ())
                                if w['id'] not in (workspace, window.get('workspace'))]
                if window['mapped'] and destinations:
                    operations.append('move_window_to_workspace')
                operations.extend(operation for operation, reason in arrangements.items() if not reason)
                app = next((app for app in state.get('applications', []) if app['id'] == window['application']), None)
                roots = set(app['root_window_ids']) if app else set()
                mapped_roots = [w for w in windows if w['id'] in roots and w['mapped']]
                if window['mapped'] and len(mapped_roots) > 1:
                    operations.append('application_overview')
                    candidates = [w for w in mapped_roots if not w['minimized'] or w.get('restoring')]
                    if candidates and all(w.get('can_minimize', True) for w in candidates):
                        operations.append('minimize_application')
                    if any(w['minimized'] and not w.get('restoring') for w in mapped_roots):
                        operations.append('restore_application')
                    if workspace and any(w.get('workspace') not in (None, workspace) for w in mapped_roots):
                        operations.append('move_application_here')
                return dict(window=window, available=window['mapped'],
                            enabled_operations=operations, companion=companion,
                            hidden_commands=hidden_window_commands(window, operations),
                            workspace=workspace, workspace_destinations=destinations,
                            arrangement_restrictions=arrangements, tile_restrictions=restrictions,
                            tile_size_summary=summary)
        return dict(available=False)

    @Property('QVariantList', constant=True)
    def tileMenuActions(self):
        return ([dict(operation=operation, label=label) for operation, label in TILE_LABELS.items()]
                + [dict(operation=operation, label=label) for operation, (label, _, _) in ARRANGEMENTS.items()])

    def _window_operation_targets(self, window, operation, item):
        if operation in ARRANGEMENTS:
            info = self.menuWindowInfo(window)
            if operation not in info.get('enabled_operations', ()):
                raise ActionError('window_arrangement_unavailable')
            return (str(info['companion']['id']), '', '')
        if operation == 'move_window_to_workspace':
            destination = identity_string(item.property('destinationWorkspace') if item is not None else None)
            info = self.menuWindowInfo(window)
            if not info.get('available') or destination not in info['workspace_destinations']:
                raise ActionError('workspace_changed')
            return ('', '', destination)
        single_window_move = operation == 'move_window_here'
        if single_window_move or operation in APPLICATION_WINDOW_OPERATIONS:
            info = self.menuWindowInfo(window)
            if operation not in info.get('enabled_operations', ()):
                raise ActionError('move_window_unavailable' if single_window_move else 'application_windows_unavailable')
            workspace = identity_string(info['workspace']) if operation in ('move_window_here', 'move_application_here') else ''
            application = '' if single_window_move else identity_string(info['window']['application'])
            return ('', application, workspace)
        return ('', '', '')

    @Slot('QVariantMap')
    def recordTopPanel(self, value):
        if value != self._top_panel_ui:
            self._top_panel_ui = value
            self.record_state()

    @Property(str, notify=changed)
    def tileMessage(self):
        preview = (self.last_snapshot['state'].get('tile_preview') or {}) if self.last_snapshot else {}
        return TILE_SIZE_MESSAGES.get(preview.get('refusal'), '')

    @Property(int, notify=changed)
    def outputHeight(self):
        outputs = self.last_snapshot['state']['outputs'] if self.last_snapshot else []
        return outputs[0]['height'] if outputs else 800

    @Property('QVariantList', notify=changed)
    def panelDisplays(self):
        outputs = self.last_snapshot['state']['outputs'] if self.last_snapshot else []
        return [{key: output[key] for key in ('name', 'width', 'height', 'scale')} for output in outputs]

    @Property(bool, notify=changed)
    def ready(self):
        return self._connected and self._registered

    @Property(bool, notify=changed)
    def dockReady(self):
        return self.ready and self._initial_dock_request is None

    @Property(bool, notify=changed)
    def connected(self):
        return self._connected

    def command(self, name, **values):
        self.sequence += 1
        request = dict(command=name, id=self.sequence, epoch=self.epoch, **values)
        self.pending[self.sequence] = name
        self.socket.write((json.dumps(request) + "\n").encode())
        return self.sequence

    @Property(QObject, constant=True)
    def clipboardHistory(self):
        return self._clipboard_history

    @Slot(int, int, int)
    @Slot(int, int, int, int)
    def setPopupColumns(self, width, height, top, child_height=0):
        if self.ready:
            self.command("set_popup_columns", width=width, left_height=height, right_top=top, right_height=child_height)

    @Slot(bool)
    def setDockPreviewOnly(self, enabled):
        self._dock_preview_only = enabled
        self.sync_preferences()

    @Property(bool, constant=True)
    def headlessPreview(self):
        return os.environ.get('LUMA_HEADLESS_PREVIEW') == '1'

    @Property(bool, constant=True)
    def remoteSession(self):
        # Presentation only. Core still decides whether history is available
        # when its page opens. Do not prefetch clipboard contents for the tile.
        return os.environ.get('LUMA_REMOTE_INPUT_SUPERVISED') == '1'

    @Slot(str, int)
    @Slot(str, int, bool)
    def setPopupRadius(self, owner, radius, grid=False):
        # An outgoing popup can close after its replacement has appeared.
        self._popup_radii.pop(owner, None)
        if radius > 0:
            self._popup_radii[owner] = (radius, grid)
        self.sync_preferences()
        self.record_state()

    def sync_preferences(self):
        if not self.ready:
            return
        if self._separate_minimized != self._appearance.dockSeparateMinimized:
            self._separate_minimized = self._appearance.dockSeparateMinimized
            self.update_minimized_dock_windows()
            self.record_state()
        if self._show_recent_apps != self._appearance.dockRecentApps:
            self._show_recent_apps = self._appearance.dockRecentApps
            self.update_applications(self.last_snapshot['state'])
            self.record_state()
        dock_layout = self._appearance.dockAutoHide, self._appearance.dockSize, self._appearance.dockPosition
        if dock_layout != self._dock_layout:
            initial = self._dock_layout is None
            self._dock_layout = dock_layout
            request = self.command("set_dock_layout", auto_hide=dock_layout[0], size=dock_layout[1], position=dock_layout[2])
            # The control socket and Wayland are independent. On first show,
            # the layout reply also orders the earlier set_dock_items request.
            # A restart with matching geometry needs no extra wait.
            if initial:
                state = self.last_snapshot['state']
                if (not self.dockItemsSynced or state.get('dock_size') != dock_layout[1]
                        or state.get('dock_position') != dock_layout[2]):
                    self._initial_dock_request = request
        mode = self._appearance.menuBarAutoHide
        if mode != self._menu_bar_auto_hide:
            self._menu_bar_auto_hide = mode
            self.command("set_menu_bar_auto_hide", mode=mode)
        bindings = self._appearance.hotCorners
        if bindings != self._hot_corners:
            self._hot_corners = bindings
            self.command("set_hot_corners", bindings=bindings)
        wallpaper_click = (self._appearance.wallpaperClick, not self._appearance.reduceMotion)
        if wallpaper_click != self._wallpaper_click:
            self._wallpaper_click = wallpaper_click
            self.command("set_wallpaper_click", mode=wallpaper_click[0], motion=wallpaper_click[1])
        title_bar_double_click = self._appearance.titleBarDoubleClick
        if title_bar_double_click != self._title_bar_double_click:
            self._title_bar_double_click = title_bar_double_click
            self.command("set_title_bar_double_click", action=title_bar_double_click)
        tile_margins = self._appearance.tileMargins
        if tile_margins != self._tile_margins:
            self._tile_margins = tile_margins
            self.command("set_tile_margins", enabled=tile_margins)
        drag_layout = self._appearance.tileByDragging, self._appearance.fillByDragging, self._appearance.tileWithAlt
        if drag_layout != self._drag_layout:
            self._drag_layout = drag_layout
            self.command("set_drag_layout_preferences", tile=drag_layout[0], fill=drag_layout[1], alt=drag_layout[2])
        enabled = self._appearance.translucentMenuBar and not self._appearance.highContrast
        if enabled != self._menu_bar_material:
            self._menu_bar_material = enabled
            self.command("set_menu_bar_material", enabled=enabled)
        radius = self._appearance.token_values['radius']['dock'] if (
            self._appearance.translucentDock and not self._dock_preview_only and not self._appearance.highContrast) else None
        if radius != self._dock_material:
            self._dock_material = radius
            self.command("set_dock_material", radius=radius)
        radius, grid = next(reversed(self._popup_radii.values()),
                            (self._appearance.token_values['radius']['panel'], False))
        if not self._appearance.translucentPopups or self._appearance.highContrast:
            radius, grid = None, False
        if radius != self._popup_material or grid != self._popup_grid:
            self._popup_material, self._popup_grid = radius, grid
            self.command("set_popup_material", radius=radius, grid=grid)
            if grid:
                # Submit the grid mask before Qt presents the first popup
                # buffer on its separate Wayland connection. Never wait for a reply.
                self.socket.flush()
        enabled = self._appearance.applicationBlur and not self._appearance.highContrast
        if enabled != self._application_blur:
            self._application_blur = enabled
            self.command("set_application_material", enabled=enabled)

    def hello(self):
        self.command("hello", version=1, snapshot_streams=True, token=self.token)

    def receive(self):
        while True:
            try:
                message = self.control_frames.read(self.socket.read)
            except (ValueError, RecursionError):
                self.socket.abort()
                return
            if message is None:
                return
            if message.get("event") == "reply":
                command = self.pending.pop(message.get("id"), None)
                if (command == 'minimized_dock_previews' and message.get('id') == self._minimized_preview_sequence
                        and message.get('status') != 'accepted'):
                    self._minimized_preview_request = None
                if command == "hello" and message.get("status") == "accepted":
                    if self._pinned_epoch is not None and message["epoch"] != self._pinned_epoch:
                        self._retiring = True
                        self._directory.timer.stop()
                        self.socket.abort()
                        print("Core epoch changed; restarting the Shell", file=sys.stderr, flush=True)
                        QGuiApplication.exit(1)
                        return
                    self._pinned_epoch = message["epoch"]
                    self.epoch = message["epoch"]
                    self.command("subscribe")
                    # EOF detaches the previous observer. Reattach before the
                    # new registration can cause an early native notification.
                    self.observe_dock_entry()
                    self.observe_panel_entries()
                    self.command("register_shell")
                elif command == "register_shell" and message.get("status") == "accepted":
                    try:
                        self._dock_actions.register(self._pinned_epoch,
                            message.get('shell_generation'), message.get('native_accessibility'))
                    except ActionError as error:
                        self._dock_actions.reject(error)
                        self.socket.abort()
                        return
                    self._registered = True
                    self._menu_bar_material = None
                    self._menu_bar_auto_hide = None
                    self._hot_corners = None
                    self._wallpaper_click = None
                    self._title_bar_double_click = None
                    self._tile_margins = None
                    self._drag_layout = None
                    self._dock_material = None
                    self._dock_layout = None
                    self._dock_items = None
                    self.sync_dock_items()
                    self._popup_material = None
                    self._application_blur = None
                    self.sync_preferences()
                    self._last_dock_entry_generation = 0
                    pending, self._pending_dock_entry_notices = self._pending_dock_entry_notices, []
                    for notice in pending:
                        self.nativeDockEntry(notice)
                    for receiver in self._panel_entry_receivers.values():
                        receiver.registered()
                    self.changed.emit()
                elif command == 'set_dock_layout' and self._initial_dock_request == message.get('id'):
                    # Even a rejected preference leaves a usable Core layout.
                    self._initial_dock_request = None
                    self.changed.emit()
                elif command in ('dock_window_menu', 'dock_launcher', 'dock_workspace_menu', 'panel_search'):
                    pending = self._dock_popup_layout_request
                    if pending and pending[0] == message.get('id'):
                        self._dock_popup_layout_request = None
                        if message.get('status') == 'accepted':
                            self._dock_popup_layout_context = pending[1]
                        self.record_state()
                elif command == 'pointer_menu_arm':
                    original = self._pointer_arms.pop(message.get('id'), None)
                    self._pointer_arm_last = message
                    if original is not None:
                        popup, opening, action_id = original
                        if (shiboken6.isValid(popup) and self._popups.menu_key(popup) == opening
                                and message.get('action_id') == action_id):
                            accepted = (message.get('status') == 'accepted' and message.get('consumed') is True
                                        and message.get('action_state') == 'applied')
                            self.pointerMenuArmFinished.emit(popup, accepted, message.get('reason') or '')
                    self.record_state()
                elif command == 'window_action':
                    try:
                        action = self._window_actions.reply(message.get('id'), message)
                    except ActionError as error:
                        self.reject_window_action(error)
                        self.socket.abort()
                        return
                    if action is not None:
                        states = ('applied', 'deferred') if action.operation == 'activate' else ('applied', 'submitted')
                        if action.operation == 'close':
                            states += ('deferred',)
                        accepted = (message.get('status') == 'accepted'
                                    and message.get('consumed') is True
                                    and message.get('action_state') in states)
                        self._window_actions.last['owner_current'] = self._popups.owner_popup(action.owner) is not None
                        self.windowActionFinished.emit(action.action_id, accepted,
                                                       message.get('reason') or '')
                        # Signal handlers can destroy/reopen the popup. Resolve
                        # its exact original owner again after that dispatch.
                        popup = self._popups.completed_owner_popup(action.owner) if accepted else None
                        if popup is not None:
                            QMetaObject.invokeMethod(popup, 'close', Qt.DirectConnection)
                    self.record_state()
                elif command == 'launch_action':
                    self.launch_core_reply(message)
                elif command == 'clipboard_history':
                    self._clipboard_history.reply(message)
                elif command in ('dock_folder_reserve', 'dock_folder_deliver'):
                    self._content_open.folder_core_reply(command, message)
                elif command == 'dock_trash_accept':
                    self._dock_trash.reply(message)
                elif command in ('preview_action','workspace_action','system_action'):
                    try:
                        if command == 'system_action':
                            result = self._system_actions.reply(message.get('id'), message)
                            if result:
                                self._automation.reply(*result)
                            self.refresh_system_results()
                            if result:
                                self.systemActionFinished.emit(*result)
                        elif command == 'workspace_action':
                            action = self._workspace_actions.reply(message.get('id'), message)
                            if action:
                                self.workspaceActionFinished.emit(action.action_id,
                                    message.get('status')=='accepted' and message.get('consumed')is True and message.get('action_state')=='applied',message.get('reason')or'')
                        else:self._preview_actions.reply(message.get('id'), message)
                    except ActionError as error:
                        self._preview_actions.reject(error)
                        self.socket.abort()
                        return
                    self.record_state()
                elif command == 'shell_action':
                    try:
                        self._dock_actions.reply(message.get('id'), message)
                    except ActionError as error:
                        self._dock_actions.reject(error)
                        self.socket.abort()
                        return
                    self.record_state()
                elif isinstance(command, tuple) and command[0] == 'lock_session':
                    action_id = command[1]
                    applied = (message.get('status') == 'accepted'
                        and message.get('action_id') == action_id and message.get('consumed') is True
                        and message.get('action_state') == 'applied')
                    if not applied:
                        print('Lock Screen rejected:', message.get('reason'), file=sys.stderr, flush=True)
                    self.sessionLockFinished.emit(action_id, applied)
                elif message.get("status") == "rejected":
                    print("Control request rejected:", command, message.get("reason"), flush=True)
                    if command == "register_shell" and message.get("reason") == "shell_in_use":
                        # The previous socket can still have unread bytes before
                        # its EOF. Reconnect through the existing bounded retry
                        # interval; a new socket must never replace its owner.
                        self.socket.abort()
                        return
            elif message.get("event") == "toggle_dock_auto_hide":
                if (self.ready and message.get("epoch") == self.epoch
                        and identity_string(message.get("shell_generation")) == self._dock_actions.generation):
                    self._appearance.chooseDockAutoHide(not self._appearance.dockAutoHide)
            elif message.get("event") == "snapshot" and message.get("epoch") == self.epoch:
                if message["revision"] < self.revision:
                    continue
                old_workspaces = self.workspaces
                lock_available = self.sessionLockAvailable
                self.revision = message["revision"]
                self.last_snapshot = message
                if (self._dock_pin_drag
                        and self._dock_pin_drag['layout'] != self.dock_drag_layout()):
                    self.abort_dock_pin_drag()
                self._connected = True
                if old_workspaces != self.workspaces or lock_available != self.sessionLockAvailable:
                    self.refresh_system_results()
                self.update_applications(message["state"])
                self._content_open.observe()
                self.changed.emit()
                self.record_state()

    def refresh_system_results(self):
        self._automation.observe(self.workspaces, self._system_actions.quiet_revision,
                                 lock_available=self.sessionLockAvailable)
        if self._directory.systemMode:
            self._directory.filter()
            self._directory.changed.emit()

    def system_choices(self):
        return self._system_actions.choices(self.workspaces, lock_available=self.sessionLockAvailable)

    def automation_choice(self):
        return self._automation.next_step(self._system_actions.quiet_revision)

    @Slot(str, str, dict)
    def notification_action_reply(self, action_id, status, reply):
        result = self._system_actions.notification_reply(action_id, status, reply)
        if result:
            self._automation.reply(*result, error=self._system_actions.feedback)
            self.refresh_system_results()
            self.systemActionFinished.emit(*result)
            self.record_state()

    def directory_changed(self):
        self._content_open.observe()
        if self.last_snapshot:
            self.update_applications(self.last_snapshot['state'])
            self.cancel_launches(lambda owner: self._launch_owners.resolve(owner) is None,
                                 'launch_model_changed')
            self.record_state()

    def record_state(self):
        if self._startup_pending and self.ready and self._directory.ready:
            # The synchronized Core model identifies both original panels, even
            # when fullscreen intentionally keeps them outside presentation.
            panels = {window.get('shell_panel') for window in self.last_snapshot['state']['windows']
                      if window['pid'] == os.getpid() and window['mapped'] and window['buffer']}
            if {'dock', 'menu_bar'} <= panels:
                self._startup_pending = False
                trace_startup('ready')
                self._health.send(b'R')
        # One Core update can synchronously trigger several QML observers.
        # Publish their latest snapshot once the event loop can process it.
        if self.last_snapshot and self._state_log and not self._state_log_timer.isActive():
            self._state_log_timer.start(0)

    def write_state_log(self):
        if self.last_snapshot and self._state_log:
            destination = self._state_log
            temporary = destination.with_suffix('.tmp')
            diagnostic = dict(self.last_snapshot, popup_material_radius=self._popup_material, dock_applications=[
                {key: value for key, value in row.items() if key != 'windowsModel'}
                for row in self._applications.rows], application_catalog=self._directory.entries,
                launches=self._directory.launches, application_service_ready=self._directory.ready,
                recent_closed_apps=self._directory.recent_closed_apps, dock_recent_apps=self._show_recent_apps,
                catalog_query='??' if self._directory.contentSearch else '>>' if self._directory.automationMode else self._directory.query,
                filtered_catalog=self._directory._model.rows,
                catalog_popup_visible=self._directory.popup_visible, switcher_ui=self._switcher_ui,
                dock_keyboard_focus=self._dock_keyboard_focus,
                shell_root_focused=self._root_focused,
                pointer_menu_arm=self._pointer_arm_last,
                panel_entries={identity: receiver.snapshot() for identity, receiver in self._panel_entry_receivers.items()},
                dock_entry=dict(observing=self._dock_entry_observing,
                    pending=len(self._pending_dock_entry_notices),
                    consumed=self._dock_entry_consumed, rejected=self._dock_entry_rejected,
                    last=self._dock_entry_last),
                dock_actions=self._dock_actions.snapshot(),
                minimized_dock_preview_request=self._minimized_preview_request,
                preview_actions=self._preview_actions.snapshot(),
                workspace_actions=self._workspace_actions.snapshot(),
                dock_popup_layout_context=self._dock_popup_layout_context,
                system_actions=dict(self._system_actions.snapshot(), feedback=self._system_actions.feedback),
                automation=self._directory.automation,
                file_search=dict(busy=self._file_search.busy, limited=self._file_search.limited,
                                 contents=self._file_search.contents, request=self._file_search.request,
                                 locations=self._file_search.locations.enabledLocations,
                                 keep_index=self._file_search.locations.keepIndex,
                                 cache_hits=self._file_search.cache_hits, cache_saved=self._file_search.cache_saved,
                                 message=self._file_search.message,
                                 worker_pid=self._file_search.process.processId() if self._file_search.process else 0),
                window_actions=self._window_actions.snapshot(),
                launch_actions=self._launch_actions.snapshot(),
                popup_authority=self._popups.snapshot(), top_panel=self._top_panel_ui,
                control_services_initialized=self._control_services is not None,
                content_open=self._content_open.snapshot(), dock_trash=self._dock_trash.snapshot(),
                desktop_items_ui=self._desktop_items_ui,
                wallpaper_ui=self._wallpaper_ui,
                desktop_calendar_ui=self._desktop_calendar_ui)
            temporary.write_text(json.dumps(diagnostic))
            temporary.replace(destination)

    @Slot('QVariantMap')
    def recordDesktopItemsUi(self, value):
        if value != self._desktop_items_ui:
            self._desktop_items_ui = value
            self.record_state()

    @Slot('QVariantMap')
    def recordWallpaperUi(self, value):
        if value != self._wallpaper_ui:
            self._wallpaper_ui = value
            self.record_state()

    @Slot('QVariantMap')
    def recordDesktopCalendarUi(self, value):
        if value != self._desktop_calendar_ui:
            self._desktop_calendar_ui = value
            self.record_state()

    def disconnected(self):
        self.clear_control_state()
        if not self._retiring:
            self._control_retry.start()

    def clear_control_state(self):
        self._dock_menu_anchor = None
        self.stop_dock_entry_observation()
        self._popups.cancel_all()
        self._pointer_arms.clear()
        self._dock_actions.disconnect()
        self.abort_dock_pin_drag()
        self._preview_actions.disconnect()
        self._workspace_actions.disconnect()
        self._system_actions.disconnect()
        self._automation.disconnected()
        self._workspaces_model.update([])
        self._window_actions.disconnect()
        self._launch_actions.disconnect()
        self._connected = False
        self._registered = False
        self._initial_dock_request = None
        self.last_snapshot = None
        self._applications.update([])
        self._minimized_dock_windows.update([])
        for model in self._window_models.values():
            model.deleteLater()
        self._window_models.clear()
        self.epoch = None
        self.revision = -1
        self.pending.clear()
        self.control_frames.clear()
        self._switcher_ui.clear()
        self._thumbnail_request = None
        self._minimized_preview_request = dict(tiles=[])
        self._minimized_preview_sequence = None
        self._dock_popup_layout_context = ''
        self._dock_popup_layout_request = None
        if self._content_open.folder_stage:
            self._content_open.cancel()
        self.refresh_system_results()
        self.changed.emit()

    @Slot(result=str)
    def captureInput(self):
        # Called synchronously from the actual QML input callback. No last
        # receipt cache: timers, synthetic input and unrelated callbacks get ''.
        return QGuiApplication.instance().input_receipt() if self.ready else ''

    @Slot(result=QPointF)
    def popupCursorPosition(self):
        # Used only to distinguish a popup appearing under the cursor from
        # actual navigation. Actions still require their own input receipt.
        return QPointF(QCursor.pos())

    @Slot(QObject)
    def registerPopup(self, popup):
        self._popups.watch(popup)

    @Slot(QObject)
    @Slot(QObject, int, int)
    def repositionPopup(self, popup, width=0, height=0):
        self._popups.reposition(popup, width, height)

    @Slot(result=str)
    def capturePopupInput(self):
        return self._popups.capture() if self.ready else ''

    @Slot(str)
    def releasePopupCapture(self, capture):
        self._popups.release(capture)

    @Slot(str, result=int)
    def popupCaptureTrigger(self, capture):
        if not canonical_u64(capture): return 0
        return self._popups.native.luma_popup_capture_trigger_v1(int(capture))

    @Slot(QObject)
    def releaseMenuButtonGrab(self, item):
        from PySide6.QtQuick import QQuickItem
        if isinstance(item, QQuickItem) and shiboken6.isValid(item):
            item.ungrabMouse()

    @Slot(QObject, QObject, result=bool)
    def armPointerMenu(self, popup, item):
        from PySide6.QtQuick import QQuickItem
        receipt = self.captureInput()
        entry = self._popups.menu_opening(popup)
        if (not receipt or entry is None or not isinstance(item, QQuickItem)
                or not shiboken6.isValid(item) or not self.is_panel_root(item.window())):
            return False
        context = self._popups.native.luma_popup_context_v1(shiboken6.getCppPointer(popup)[0], entry.handle)
        if not context: return False
        self.sequence += 1
        action_id = secrets.token_hex(16)
        request = dict(command='shell_action', id=self.sequence, epoch=self.epoch,
            shell_generation=self._dock_actions.generation, action_id=action_id,
            actor='pointer_menu_press', popup_context=str(context), trigger=dict(press=receipt),
            action=dict(type='arm_pointer_menu'))
        self.pending[self.sequence] = 'pointer_menu_arm'
        self._pointer_arms[self.sequence] = (popup, self._popups.menu_key(popup), action_id)
        encoded = (json.dumps(request)+'\n').encode()
        if self.socket.write(encoded) != len(encoded):
            self.socket.abort(); return False
        item.ungrabMouse()
        return True

    @Slot(QObject, int, str, str, result=bool)
    def beginPopupInput(self, popup, trigger, press, release):
        if not self.ready:
            self._popups.release(press)
            self._popups.release(release)
            return self._popups.reject('shell_unavailable')
        return self._popups.begin_input(popup, trigger, press, release)

    @Slot(QObject, result=bool)
    def beginPopupAccessible(self, popup):
        # This slot is called only by explicit Accessible.onPressAction paths.
        # A failed/missing input capture never calls it as a fallback.
        if not self.ready or not self._dock_actions.native_accessibility:
            return self._popups.reject('native_accessibility_unavailable')
        if self._dock_actions.invocation == U64_MAX:
            return self._popups.reject('invocation_exhausted')
        generation = self._dock_actions.generation
        self._dock_actions.invocation += 1
        return self._popups.begin_accessible(popup, generation, str(self._dock_actions.invocation))

    def reject_dock_action(self, error):
        self._dock_actions.reject(error)
        print('Dock action rejected:', error, file=sys.stderr, flush=True)
        self.record_state()

    @Slot(str, str, result=str)
    def beginDockActivation(self, application, receipt):
        try:
            if not self.ready:
                raise ActionError('shell_unavailable')
            handle = self._dock_actions.begin(application, receipt)
            self.record_state()
            return handle
        except ActionError as error:
            self.reject_dock_action(error)
            return ''

    @Slot(str, str, result=str)
    def beginDockWindowRestore(self, window, receipt):
        try:
            self.check_minimized_dock_window(window)
            handle = self._dock_actions.begin('', receipt, window=window)
            self.record_state()
            return handle
        except ActionError as error:
            self.reject_dock_action(error)
            return ''

    @Slot(str, str, result=str)
    def beginDockTrash(self, window, receipt):
        try:
            if window != self.dockTrashTarget or not window:
                raise ActionError('target_unavailable')
            handle = self._dock_actions.begin('', receipt, window=window, open_trash=True)
            self.record_state()
            return handle
        except ActionError as error:
            self.reject_dock_action(error)
            return ''

    def check_minimized_dock_window(self, window):
        if not self.ready:
            raise ActionError('shell_unavailable')
        if not self._separate_minimized or not any(
                identity_string(row['id']) == window for row in self._minimized_dock_windows.rows):
            raise ActionError('target_unavailable')

    @Slot(str)
    def cancelDockActivation(self, handle):
        self._dock_actions.cancel(handle)
        self.record_state()

    def send_dock_action(self, action):
        if not self.ready or self.socket.state() != QLocalSocket.ConnectedState:
            raise ActionError('shell_unavailable')
        self.sequence += 1
        request = dict(action.message(), id=self.sequence)
        self._dock_actions.submitted(self.sequence, action)
        self.pending[self.sequence] = 'shell_action'
        encoded = (json.dumps(request) + '\n').encode()
        if self.socket.write(encoded) != len(encoded):
            self.socket.abort()
            raise ActionError('action_transport_failed')
        self.record_state()
        return True

    @Slot(str, str, result=bool)
    def completeDockActivation(self, handle, receipt):
        try:
            action = self._dock_actions.finish(handle, receipt)
            if action.open_trash:
                if action.window != self.dockTrashTarget:
                    raise ActionError('target_unavailable')
            elif action.window:
                self.check_minimized_dock_window(action.window)
            return self.send_dock_action(action)
        except ActionError as error:
            self.reject_dock_action(error)
            return False

    @Slot(str, result=bool)
    def activateDockAccessible(self, application):
        # Only the explicit Accessible.onPressAction adapter calls this path.
        # A clicked signal with no physical receipt never selects this actor.
        try:
            return self.send_dock_action(self._dock_actions.accessible(application))
        except ActionError as error:
            self.reject_dock_action(error)
            return False

    @Slot(str, result=bool)
    def restoreDockWindowAccessible(self, window):
        try:
            self.check_minimized_dock_window(window)
            return self.send_dock_action(self._dock_actions.accessible('', window=window))
        except ActionError as error:
            self.reject_dock_action(error)
            return False

    @Slot(str, result=bool)
    def openDockTrashAccessible(self, window):
        try:
            if window != self.dockTrashTarget or not window:
                raise ActionError('target_unavailable')
            return self.send_dock_action(self._dock_actions.accessible('', window=window, open_trash=True))
        except ActionError as error:
            self.reject_dock_action(error)
            return False

    def reject_window_action(self, error):
        self._window_actions.reject(error)
        print('Window action rejected:', error, file=sys.stderr, flush=True)
        self.record_state()

    @Slot(QObject, result=str)
    def windowMenuOpening(self, popup):
        return self._popups.menu_key(popup) if self.ready else ''

    @Slot(QObject, result=bool)
    def windowMenuFocused(self, popup):
        return self.ready and self._popups.menu_focused(popup)

    def dock_pin_menu_row(self, popup, item, opening, row_id, desktop_id):
        if (not opening or opening != self.windowMenuOpening(popup)
                or not self._popups.menu_item_context(popup, item)
                or popup.property('dockActionRow') != row_id or popup.property('dockPinId') != desktop_id):
            return None, 'The Dock menu is no longer active.'
        row = next((row for row in self._applications.rows if str(row['id']) == row_id), None)
        if not row or not row['can_pin'] or row.get('pin_candidate_id', row['pin_id']) != desktop_id:
            return None, 'This Dock entry has changed.'
        if not row['pinned']:
            fingerprint = row.get('pin_candidate_fingerprint', row['entry_fingerprint'])
            if (not self._directory.ready or not fingerprint or popup.property('dockPinFingerprint') != fingerprint
                    or not any(entry['desktop_id'] == desktop_id and not entry.get('launch_blocked')
                               and entry.get('entry_fingerprint') == fingerprint for entry in self._directory.entries)):
                return None, 'The application entry changed. Reopen the Dock menu.'
        return row, ''

    @Slot(QObject, QObject, str, str, str, bool, result=str)
    def setDockPin(self, popup, item, opening, row_id, desktop_id, pinned):
        row, error = self.dock_pin_menu_row(popup, item, opening, row_id, desktop_id)
        if error:
            return error
        if row['pinned'] == pinned:
            return 'This Dock entry has changed.'
        error = self._dock_pins.set(desktop_id, pinned)
        if not error:
            # Finish closing the original popup before the model can move or
            # remove its delegate.
            QTimer.singleShot(0, lambda: self.refresh_dock_pins(desktop_id, row['id']))
        return error

    @Slot(QObject, QObject, str, str, str, str, int, result=str)
    @Slot(QObject, QObject, str, str, str, str, int, bool, result=str)
    def moveDockPin(self, popup, item, opening, row_id, desktop_id, anchor, direction, to_edge=False):
        row, error = self.dock_pin_menu_row(popup, item, opening, row_id, desktop_id)
        if error:
            return error
        if not row['pinned']:
            return 'This Dock entry is no longer pinned.'
        move = self._dock_pins.move_to_edge if to_edge else self._dock_pins.move
        error = move(desktop_id, anchor, direction)
        if not error:
            QTimer.singleShot(0, lambda: self.refresh_dock_pins(desktop_id, row['id']))
        return error

    @Property(int, constant=True)
    def dockDragDistance(self):
        return QGuiApplication.styleHints().startDragDistance()

    def dock_drag_layout(self):
        # Release and visibility travel over separate connections. A normal
        # auto-hide transition must let the paired Wayland release settle.
        dock = self.dockGeometry
        auto_hide = self.last_snapshot['state'].get('dock_auto_hide', False)
        return (self.dockPosition, auto_hide, dock['x'], dock['y'], dock['width'], dock['height'])

    def dock_drag_subject(self, item, row_id, desktop_id):
        if (not isinstance(item, QQuickItem) or not shiboken6.isValid(item)
                or not item.isVisible() or not item.isEnabled() or not self.is_root_window(item.window())):
            return None
        row = next((row for row in self._applications.rows if str(row['id']) == row_id
                    and row['pin_id'] == desktop_id and row['can_pin']), None)
        if row is None or row.get('pin_candidate_id'):
            return None
        if row['pinned']:
            return ('pinned',)
        if row['entry_fingerprint'] and row['launch_state'] in ('running', 'running_no_window'):
            return ('running', row['entry_fingerprint'], row['application_id'], row['instance'])
        return None

    def eventFilter(self, window, event):
        kind = event.type()
        if kind == QEvent.Enter and event.spontaneous() and self.is_panel_root(window):
            self.panelPointerEntered.emit(window)
        # Qt can replay an Enter at the last drop point when another
        # surface closes. Resume the hover wave only on native motion.
        if self._awaiting_dock_motion and kind == QEvent.MouseMove and event.spontaneous() and self.is_root_window(window):
            self._awaiting_dock_motion = False
            self.dockDropTrackingChanged.emit(True)
        if (kind == QEvent.MouseButtonPress and self.is_root_window(window)
                and event.button() == Qt.LeftButton and self.captureInput()):
            # Wayland top-levels can share a Qt origin. Dismiss the panel menu
            # before Qt routes the release through a stale popup at that point.
            self.dockPointerPressed.emit()
        if kind in (QEvent.DragEnter, QEvent.DragMove, QEvent.DragLeave, QEvent.Drop) and self.is_root_window(window):
            # Observe the offered type and position. Qt still decides which
            # item accepts the drag, and the hint never requests the payload.
            point = QPointF(-1, -1)
            if kind in (QEvent.DragEnter, QEvent.DragMove):
                offer = event.mimeData()
                if offer and event.possibleActions() & Qt.CopyAction and 'text/uri-list' in offer.formats():
                    point = event.position()
            if kind == QEvent.Drop:
                self._awaiting_dock_motion = True
                self.dockDropTrackingChanged.emit(False)
            self.dockFileOfferChanged.emit(point)
        elif (self._dock_pin_drag and kind == QEvent.Leave and event.spontaneous()
              and self.is_root_window(window)):
            # Lease retirement removes pointer focus and releases the seat
            # without a matching button-up event for the old Qt grab.
            self.abort_dock_pin_drag()
        return False

    def abort_dock_pin_drag(self):
        drag, self._dock_pin_drag = self._dock_pin_drag, None
        if drag and shiboken6.isValid(drag['item']):
            drag['item'].ungrabMouse()

    @Slot(QObject, str, str, result=str)
    def beginDockPinDrag(self, item, row_id, desktop_id):
        press = self.captureInput()
        dock = self.dockGeometry
        subject = self.dock_drag_subject(item, row_id, desktop_id)
        if not canonical_u64(press) or not dock['visible'] or subject is None:
            return ''
        handle = secrets.token_hex(16)
        self._dock_pin_drag = dict(handle=handle, item=item, row_id=row_id, desktop_id=desktop_id,
                                   order=tuple(self._dock_pins.entries), epoch=self.epoch, press=press,
                                   layout=self.dock_drag_layout(), subject=subject)
        return handle

    @Slot(str)
    def cancelDockPinDrag(self, handle):
        if self._dock_pin_drag and self._dock_pin_drag['handle'] == handle:
            self._dock_pin_drag = None

    @Slot(QObject, str, str, bool, bool, result=str)
    def completeDockPinDrag(self, item, handle, anchor, after, remove):
        drag = self._dock_pin_drag
        if not drag or drag['handle'] != handle or drag['item'] != item:
            return ''
        self._dock_pin_drag = None
        release = self.captureInput()
        if (drag['epoch'] != self.epoch or not canonical_u64(release) or drag['press'] == release
                or self.dock_drag_subject(item, drag['row_id'], drag['desktop_id']) != drag['subject']):
            return ''
        if drag['subject'][0] == 'running':
            if remove:
                return ''
            error = self._dock_pins.insert_dragged(drag['desktop_id'], anchor, after, drag['order'])
        elif remove:
            error = self._dock_pins.remove_dragged(drag['desktop_id'], drag['order'])
        else:
            error = self._dock_pins.place(drag['desktop_id'], anchor, after, drag['order'])
        if not error and tuple(self._dock_pins.entries) != drag['order']:
            QTimer.singleShot(0, lambda: self.refresh_dock_pins(drag['desktop_id'], int(drag['row_id'])))
        return error

    def refresh_dock_pins(self, desktop_id, preferred_id):
        if self.last_snapshot:
            self.update_applications(self.last_snapshot['state'], preferred_pin=(desktop_id, preferred_id))
            self.record_state()

    @Slot(QObject, QObject, str, str, str, bool, result=str)
    def setLauncherDockPin(self, popup, item, opening, desktop_id, fingerprint, pinned):
        if (not self.ready or not self._directory.popup_visible
                or self._directory.fileMode or self._directory.systemMode
                or not opening or opening != self.launchMenuOpening(popup)
                or not self._popups.menu_item_context(popup, item)):
            return 'The Launcher actions are no longer active.'
        target = self._directory.actionPin
        if (not target or target['desktop_id'] != desktop_id
                or target['fingerprint'] != fingerprint or target['pinned'] == pinned):
            return 'The application entry changed. Choose the updated action.'
        error = self._dock_pins.set(desktop_id, pinned)
        if not error:
            self._directory.search_changed()
        return error

    def menu_input_current(self, popup, item, receipt):
        return (self.ready and bool(receipt) and receipt == self.captureInput()
                and bool(self._popups.menu_item_context(popup, item)))

    @Property(bool, notify=changed)
    def sessionLockAvailable(self):
        return (self.ready and self.last_snapshot is not None
                and self.last_snapshot['state'].get('session_lock_available') is True)

    @Property(str, notify=changed)
    def screenSharingGeneration(self):
        if self.ready and self.last_snapshot:
            return self.last_snapshot['state'].get('screencast_generation') or ''
        return ''

    @Property(bool, notify=changed)
    def screenSharingWindow(self):
        return (self.ready and self.last_snapshot is not None
                and self.last_snapshot['state'].get('screencast_window') is True)

    @Property('QVariantMap', notify=changed)
    def shortcutLabels(self):
        bindings = (self.last_snapshot['state'].get('shortcuts', {}).get('bindings', {})
                    if self.last_snapshot else {})
        return {action: 'Super+' + bindings.get(action, default).upper()
                for action, default in (('show_desktop', 'd'), ('lock_session', 'l'), ('stop_sharing', 'F7'),
                                        ('workspace_overview', 'F9'), ('application_overview', 'F10'))}

    @Slot(str)
    def stopScreenSharing(self, generation):
        if generation and generation == self.screenSharingGeneration:
            self.command('stop_screencast', generation=generation)

    @Slot(QObject, QObject, str, bool, result=str)
    def requestSessionLock(self, popup, item, press, accessible):
        if not self.sessionLockAvailable or self.socket.state() != QLocalSocket.ConnectedState:
            return ''
        context = self._popups.menu_item_context(popup, item)
        if not context:
            return ''
        if accessible:
            if not self._dock_actions.native_accessibility or self._dock_actions.invocation == U64_MAX:
                return ''
            self._dock_actions.invocation += 1
            actor = dict(actor='native_accessibility', invocation=str(self._dock_actions.invocation))
        else:
            release = self.captureInput()
            if not canonical_u64(press) or not canonical_u64(release) or press == release:
                return ''
            actor = dict(actor='input', trigger=dict(press=press, release=release))
        action_id = secrets.token_hex(16)
        self.sequence += 1
        request = dict(command='shell_action', id=self.sequence, epoch=self.epoch,
                       shell_generation=self._dock_actions.generation, action_id=action_id,
                       popup_context=context, action=dict(type='lock_session'), **actor)
        self.pending[self.sequence] = ('lock_session', action_id)
        encoded = (json.dumps(request) + '\n').encode()
        if self.socket.write(encoded) != len(encoded):
            self.socket.abort()
            return ''
        return action_id

    @Property(str, notify=changed)
    def dockThumbnailWindow(self):
        state = self.last_snapshot['state'] if self.last_snapshot else {}
        return str((state.get('dock_thumbnail') or {}).get('window', ''))

    @Property(bool, notify=changed)
    def dockItemsSynced(self):
        return bool(self.last_snapshot and self.last_snapshot['state'].get('dock_items') == self._dock_items)

    @Property('QVariantList', notify=changed)
    def minimizedDockPreviewWindows(self):
        state = self.last_snapshot['state'] if self.last_snapshot else {}
        return [preview['window'] for preview in state.get('minimized_dock_previews', [])]

    @Slot(int, int, 'QVariantList', 'QVariantList')
    def syncMinimizedDockPreviews(self, width, height, strip, tiles):
        if not self.ready or not self.last_snapshot:
            return
        if not self._separate_minimized:
            tiles = []
        tiles = [dict(window=tile['window'], viewport=[round(value) for value in tile['viewport']])
                 for tile in tiles]
        request = dict(tiles=tiles)
        if tiles:
            # set_dock_items can resize the surface before its next state arrives.
            if not self.dockItemsSynced:
                return
            dock = next((w for w in self.last_snapshot['state']['windows']
                         if w.get('shell_panel') == 'dock' and w['pid'] == os.getpid()
                         and w['mapped'] and w['visible']), None)
            if not dock or (dock['width'], dock['height']) != (width, height):
                return
            request.update(dock=identity_string(dock['id']), strip=[round(value) for value in strip],
                           bounds=[dock[key] for key in ('x', 'y', 'width', 'height')])
        if request != self._minimized_preview_request:
            self._minimized_preview_request = request
            self._minimized_preview_sequence = self.command('minimized_dock_previews', **request)

    @Slot(QObject)
    def identifyDockWindowMenu(self, popup):
        self.identify_dock_popup(popup, 'dock_window_menu')

    @Slot(QObject)
    def identifyDockLauncher(self, popup):
        self.identify_dock_popup(popup, 'dock_launcher')

    @Slot(QObject)
    def identifyPanelSearch(self, popup):
        self.identify_dock_popup(popup, 'panel_search')

    @Slot(QObject)
    def identifyDockWorkspaceMenu(self, popup):
        self.identify_dock_popup(popup, 'dock_workspace_menu')

    def identify_dock_popup(self, popup, command):
        if not self.ready:
            return
        context = self._popups.menu_item_context(popup, popup.property('contentItem'))
        pending = self._dock_popup_layout_request
        if context and context != self._dock_popup_layout_context and (not pending or context != pending[1]):
            options = {}
            if command == 'dock_window_menu' and popup.property('page') in ('main', 'options', 'window'):
                options['paged'] = True
            self._dock_popup_layout_request = self.command(command, popup_context=context, **options), context

    @Slot(QObject, QObject, str, str)
    def showDockThumbnail(self, popup, item, application, window):
        context = self._popups.menu_item_context(popup, item) if self.ready else ''
        if not context or not canonical_u64(application) or not canonical_u64(window):
            self.clearDockThumbnail(popup)
            return
        position = item.mapToScene(QPointF())
        viewport = [round(value) for value in (position.x(), position.y(), item.width(), item.height())]
        request = (popup, context, application, window, viewport)
        if self._thumbnail_request != request:
            self._thumbnail_request = request
            self.command('dock_thumbnail', popup_context=context, application=application,
                         window=window, viewport=viewport)

    @Slot(QObject)
    def clearDockThumbnail(self, popup):
        request = self._thumbnail_request
        if request is not None and request[0] == popup:
            self._thumbnail_request = None
            if self.ready:
                self.command('dock_thumbnail', popup_context=request[1], window=None)

    @Slot(QObject)
    def cancelWindowMenu(self, popup):
        self._popups.cancel_menu(popup)
        self.record_state()

    @Slot(QObject, QObject, str, str, result=str)
    def beginWindowActivation(self, popup, item, window, receipt):
        try:
            if not self.ready:
                raise ActionError('shell_unavailable')
            owner = self._popups.menu_owner(popup, item, window)
            handle = self._window_actions.begin(owner, receipt)
            self.record_state()
            return handle
        except ActionError as error:
            self.reject_window_action(error)
            return ''

    @Slot(str)
    def cancelWindowActivation(self, handle):
        self._window_actions.cancel(handle)
        self.record_state()

    def send_window_action(self, action):
        if (not self.ready or self.socket.state() != QLocalSocket.ConnectedState
                or self._popups.owner_popup(action.owner) is None):
            raise ActionError('menu_owner_unavailable')
        self.sequence += 1
        request = dict(action.message(), id=self.sequence)
        self._window_actions.submitted(self.sequence, action)
        self.pending[self.sequence] = 'window_action'
        encoded = (json.dumps(request) + '\n').encode()
        if self.socket.write(encoded) != len(encoded):
            self.socket.abort()
            raise ActionError('action_transport_failed')
        self.record_state()
        return action.action_id

    @Slot(QObject, QObject, str, str, str, result=str)
    def completeWindowActivation(self, popup, item, window, handle, receipt):
        try:
            owner = self._popups.menu_owner(popup, item, window)
            return self.send_window_action(self._window_actions.finish(handle, owner, receipt))
        except ActionError as error:
            self.reject_window_action(error)
            return ''

    @Slot(QObject, QObject, str, result=str)
    def activateWindowAccessible(self, popup, item, window):
        # Only an explicit accessibility adapter selects this actor. Context is
        # read for the original live popup opening before this intention leaves
        # the callback; no receipt/lease/current-role fallback is permitted.
        try:
            if not self.ready:
                raise ActionError('shell_unavailable')
            owner = self._popups.menu_owner(popup, item, window)
            if owner is None:
                raise ActionError('menu_owner_unavailable')
            context = self._popups.menu_context(owner)
            return self.send_window_action(self._window_actions.accessible(owner, context))
        except ActionError as error:
            self.reject_window_action(error)
            return ''

    @Slot(QObject, QObject, str, str, str, result=str)
    def releasePointerWindow(self, popup, item, window, operation, receipt):
        try:
            if not receipt or self.captureInput() != receipt:
                raise ActionError('original_release_scope_unavailable')
            owner = self._popups.menu_owner(popup, item, window)
            context = self._popups.menu_item_context(popup, item)
            targets = self._window_operation_targets(window, operation, item)
            return self.send_window_action(self._window_actions.pointer_release(owner, context, receipt,
                                                                                operation, *targets))
        except ActionError as error:
            self.reject_window_action(error)
            return ''

    @Slot(QObject, QObject, str, str, str, result=str)
    def beginWindowState(self, popup, item, window, operation, receipt):
        try:
            if not self.ready:
                raise ActionError('shell_unavailable')
            owner = self._popups.menu_owner(popup, item, window)
            handle = self._window_actions.begin(owner, receipt, operation,
                                                *self._window_operation_targets(window, operation, item))
            self.record_state()
            return handle
        except ActionError as error:
            self.reject_window_action(error)
            return ''

    @Slot(QObject, QObject, str, str, str, str, result=str)
    def completeWindowState(self, popup, item, window, operation, handle, receipt):
        try:
            owner = self._popups.menu_owner(popup, item, window)
            return self.send_window_action(self._window_actions.finish(handle, owner, receipt, operation))
        except ActionError as error:
            self.reject_window_action(error)
            return ''

    @Slot(QObject, QObject, str, str, result=str)
    def stateWindowAccessible(self, popup, item, window, operation):
        try:
            if not self.ready:
                raise ActionError('shell_unavailable')
            owner = self._popups.menu_owner(popup, item, window)
            if owner is None:
                raise ActionError('menu_owner_unavailable')
            context = self._popups.menu_context(owner)
            targets = self._window_operation_targets(window, operation, item)
            return self.send_window_action(self._window_actions.accessible(owner, context, operation,
                                                                            *targets))
        except ActionError as error:
            self.reject_window_action(error)
            return ''

    def reject_launch(self, error, action_id=''):
        self._launch_actions.reject(error, action_id)
        if action_id:
            self.launchActionFinished.emit(action_id, False, str(error))
        self.record_state()

    def cancel_launches(self, predicate, reason):
        for action_id in self._launch_actions.cancel_where(predicate, reason):
            self.launchActionFinished.emit(action_id, False, reason)
        for action, launch_id in list(self._launch_actions.committing.values()):
            if action.plan.transport == 'dbus' and predicate(action.owner):
                self.cancel_bus_foreground(action, launch_id, reason)

    def cancel_bus_foreground(self, action, launch_id, reason):
        if action.action_id not in self._launch_actions.cancelled:
            self._launch_actions.cancelled[action.action_id] = reason
            self.cancel_launch_foreground(action, launch_id)
            self.launchActionFinished.emit(action.action_id, False, reason)

    def launch_opening_invalidated(self, popup, generation):
        self.cancel_launches(lambda owner: (owner.popup, str(owner.generation)) ==
                             (popup, generation), 'launch_opening_closed')

    def launch_item_invalidated(self, identity, reason='launch_item_removed'):
        self.cancel_launches(lambda owner: owner.item == identity, reason)

    def launch_service_lost(self):
        self.cancel_launches(lambda owner: True, 'application_service_unavailable')
        committed, self._launch_actions.committing = self._launch_actions.committing, {}
        for action, _launch_id in committed.values():
            if not self._launch_actions.cancelled.pop(action.action_id, ''):
                self.launchActionFinished.emit(action.action_id, False, 'launch_execution_status_unknown')

    def watch_launch_expiry(self):
        # A later request must not postpone an earlier request's timeout.
        if not self._launch_timer.isActive():
            self._launch_timer.start()

    def expire_launches(self):
        expired = self._launch_actions.expire()
        if not self._launch_actions.presses and not self._launch_actions.preparing:
            self._launch_timer.stop()
        for action_id in expired:
            self.launchActionFinished.emit(action_id, False, 'launch_intent_expired')
        if expired:
            self.record_state()

    @Slot(QObject)
    @Slot(QObject, bool)
    def invalidateLaunchItem(self, item, catalog_changed=False):
        if isinstance(item, QObject) and shiboken6.isValid(item):
            identity = item.property(LAUNCH_ITEM_ID)
            if identity:
                reason = 'launch_model_changed' if catalog_changed else 'launch_item_removed'
                self.launch_item_invalidated(identity, reason)

    @Slot(str)
    def cancelLaunchAction(self, action_id):
        captured = self._file_search.press
        if captured and captured[0] == action_id:
            self._file_search.press = None
        self._system_actions.cancel(action_id)
        self._launch_actions.cancel(action_id)
        for action, launch_id in list(self._launch_actions.committing.values()):
            if action.plan.transport == 'dbus' and action.action_id == action_id:
                self.cancel_bus_foreground(action, launch_id, 'launch_cancelled')
                break
        self.record_state()

    @Slot(QObject, result=str)
    def launchMenuOpening(self, popup):
        return self._popups.menu_key(popup)

    def selected_system_action(self, popup, item, target):
        if (not self.ready or not self._directory.systemMode or not self._directory.popup_visible
                or not isinstance(item, QObject) or not shiboken6.isValid(item)
                or item.property('systemAction') != target):
            raise ActionError('desktop_action_unavailable')
        owner = self._launch_owners.capture(popup, item, target)
        if owner is None:
            raise ActionError('desktop_action_unavailable')
        context = self._launch_owners.context(owner)
        if not context:
            raise ActionError('popup_context_required')
        if self._directory.automationMode:
            choice = self.automation_choice()
        else:
            choices = self.system_choices()
            if self._directory.desktop_menu:
                choices.extend(self._system_actions.visibility_choices())
                if self._directory.view_menu:
                    choices.extend(self._system_actions.order_choices())
            choice = next((entry for entry in choices if entry.key == target), None)
        if choice is None or choice.key != target:
            raise ActionError('desktop_action_unavailable')
        return owner, context, choice

    def reject_system_action(self, error):
        self._system_actions.reject(error)
        self.record_state()
        return ''

    @Slot(QObject, QObject, str, str, result=str)
    def beginCatalogActivation(self, popup, item, target, receipt):
        self.identifyDockLauncher(popup)
        if target.startswith('file:'):
            owner = self._launch_owners.capture(popup, item, target)
            context = self._launch_owners.context(owner)
            if not (context and canonical_u64(receipt) and receipt == self.captureInput()):
                return ''
            handle = secrets.token_hex(16)
            self._file_search.press = handle, owner, context, receipt
            return handle
        if not target.startswith('system:'):
            return self.beginLaunchActivation(popup, item, target, receipt)
        try:
            owner, context, choice = self.selected_system_action(popup, item, target)
            actions = self._system_actions
            handle = actions.begin_choice(self.workspaces, choice, receipt)
            actions.owners[handle] = owner, context, choice
            self.record_state()
            return handle
        except ActionError as error:
            return self.reject_system_action(error)

    def submit_system_action(self, action, context, choice):
        actions = self._system_actions
        if actions.notification_pending:
            raise ActionError('notification_action_in_progress')
        plan = choice, actions.inverse(choice, self.workspaces)
        automation = choice.key.startswith('system:automation.')
        if automation and self.automation_choice() != choice:
            raise ActionError('automation_step_changed')
        action_id = self.send_workspace_action(replace(action, popup_context=context), system=True)
        actions.plans[action_id] = plan
        if choice.quiet is not None:
            actions.notification_pending = action_id, choice
        if automation:
            self._automation.submitted(action_id)
            self.refresh_system_results()
        return action_id

    @Slot(str, str, str, result=str)
    def completeCatalogActivation(self, handle, receipt, mode):
        if mode == 'file':
            captured = self._file_search.press
            if not captured or captured[0] != handle:
                return ''
            self._file_search.press = None
            _, owner, context, press = captured
            if not (canonical_u64(receipt) and receipt == self.captureInput() and receipt != press
                    and self._launch_owners.context(owner) == context):
                return ''
            return self.open_search_result(owner)
        # The system menu also contains a regular catalog launcher. Route
        # its original press through the same owner and receipt checks as Search.
        if mode != 'system' or handle in self._launch_actions.presses:
            return self.completeLaunchActivation(handle, receipt)
        try:
            actions = self._system_actions
            captured = actions.owners.pop(handle, None)
            if captured is None:
                raise ActionError('press_unavailable')
            owner, context, choice = captured
            if self._launch_owners.context(owner) != context:
                actions.cancel(handle)
                raise ActionError('desktop_action_unavailable')
            action = actions.finish_choice(handle, self.workspaces, choice, receipt)
            return self.submit_system_action(action, context, choice)
        except ActionError as error:
            return self.reject_system_action(error)

    @Slot(QObject, QObject, str, result=str)
    def catalogAccessible(self, popup, item, target):
        if target.startswith('file:'):
            owner = self._launch_owners.capture(popup, item, target)
            if self._dock_actions.native_accessibility and self._launch_owners.context(owner):
                return self.open_search_result(owner)
            return ''
        if not target.startswith('system:'):
            return self.launchAccessible(popup, item, target)
        try:
            _owner, context, choice = self.selected_system_action(popup, item, target)
            action = self._system_actions.accessible_choice(self.workspaces, choice)
            return self.submit_system_action(action, context, choice)
        except ActionError as error:
            return self.reject_system_action(error)

    def open_search_result(self, owner):
        if not self.ready or not self._directory.ready:
            return ''
        source = self._file_search.sources.get(owner.desktop_id)
        if source and self._content_open.open_local_item(source, origin='launcher'):
            return self._content_open.identity
        return ''

    def file_search_scope_reduced(self):
        if self._content_open.item_origin == 'launcher' and not self._content_open.accepted_instance:
            self._content_open.cancel()

    @Slot(QObject)
    def cancelLaunchMenu(self, popup):
        self._popups.cancel_menu(popup)
        self.record_state()

    @Slot(QObject, QObject, str, str, result=str)
    def beginLaunchActivation(self, popup, item, desktop_id, receipt):
        try:
            if not self.ready or not self._directory.ready:
                raise ActionError('shell_unavailable')
            owner = self._launch_owners.capture(popup, item, desktop_id)
            context = self._launch_owners.context(owner)
            handle = self._launch_actions.begin(owner, receipt, context)
            self.watch_launch_expiry()
            self.record_state()
            return handle
        except ActionError as error:
            self.reject_launch(error)
            return ''

    def prepare_launch(self, intent):
        if (not self.ready or not self._directory.ready
                or self._launch_owners.context(intent.owner) != intent.popup_context):
            raise ActionError('launch_owner_unavailable')
        self._launch_actions.prepare(intent)
        self.watch_launch_expiry()
        try:
            self._directory.prepare_launch(intent)
        except ActionError:
            self._launch_actions.cancel(intent.action_id)
            raise
        self.record_state()
        return intent.action_id

    @Slot(str, str, result=str)
    def completeLaunchActivation(self, handle, receipt):
        try:
            press = self._launch_actions.presses.get(handle)
            if press is None:
                raise ActionError('press_unavailable')
            owner = press.owner if self._launch_owners.resolve(press.owner) is not None else None
            context = self._launch_owners.context(press.owner)
            return self.prepare_launch(self._launch_actions.finish(handle, owner, receipt, context))
        except ActionError as error:
            self.reject_launch(error, handle)
            return ''

    @Slot(QObject, QObject, str, result=str)
    def launchAccessible(self, popup, item, desktop_id):
        # Explicit AT adapter only; never the fallback for a missing pair.
        try:
            if not self.ready or not self._directory.ready:
                raise ActionError('shell_unavailable')
            owner = self._launch_owners.capture(popup, item, desktop_id)
            context = self._launch_owners.context(owner)
            return self.prepare_launch(self._launch_actions.accessible(owner, context))
        except ActionError as error:
            self.reject_launch(error)
            return ''

    def launch_service_reply(self, command, action_id, request_id, message):
        if command=='describe_content':
            self._content_open.described(action_id,message)
            return
        try:
            if command == 'prepare_launch':
                intent = self._launch_actions.preparing.get(action_id)
                if intent is None:
                    return
                if (not self.ready or self._launch_owners.context(intent.owner) != intent.popup_context):
                    self._launch_actions.cancel(action_id)
                    raise ActionError('launch_owner_unavailable')
                action = self._launch_actions.prepared(action_id, message)
                if action is None:
                    return
                if self.socket.state() != QLocalSocket.ConnectedState:
                    raise ActionError('shell_unavailable')
                self.sequence += 1
                request = dict(action.message(), id=self.sequence)
                self._launch_actions.submitted(self.sequence, action)
                self.pending[self.sequence] = 'launch_action'
                encoded = (json.dumps(request) + '\n').encode()
                if self.socket.write(encoded) != len(encoded):
                    self.socket.abort()
                    raise ActionError('action_transport_failed')
            elif command == 'commit_launch':
                action = self._launch_actions.committed(request_id, message)
                if action is not None:
                    cancelled = self._launch_actions.cancelled.pop(action.action_id, '')
                    if cancelled:
                        self.record_state()
                        return
                    if message.get('status') != 'accepted':
                        if action.plan.transport == 'dbus':
                            self.cancel_launch_foreground(action, message['launch_id'])
                        self._content_open.committed(action, message)
                        self.reject_launch(message.get('reason') or 'launch_commit_rejected', action.action_id)
                    elif action.owner.content:
                        self._content_open.committed(action, message)
                    elif action.plan.transport == 'dbus':
                        self.finish_launch_ui(action)
            self.record_state()
        except ActionError as error:
            self.reject_launch(error, action_id)

    def cancel_launch_foreground(self, action, launch_id):
        values = dict(shell_generation=action.intent.generation, action_id=action.action_id,
                      launch_id=launch_id)
        if action.intent.popup_context:
            values['popup_context'] = action.intent.popup_context
        self.command('cancel_launch_foreground', **values)

    def launch_core_reply(self, message):
        try:
            result = self._launch_actions.reply(message.get('id'), message)
        except ActionError as error:
            self.reject_launch(error)
            self.socket.abort()
            return
        if result is None:
            return
        action, accepted, cancelled = result
        if not accepted:
            self.launchActionFinished.emit(action.action_id, False, message.get('reason') or '')
            self.record_state()
            return
        launch_id = message['launch_id']
        current = self._launch_owners.resolve(action.owner)
        if cancelled or current is None:
            self.cancel_launch_foreground(action, launch_id)
        # Even a locally cancelled owner cannot turn an accepted execution
        # into a different plan or skip to a newer lease. Commit its exact plan;
        # worker_claim_launch independently verifies the core acceptance.
        try:
            request_id = self._directory.commit_launch(action, launch_id)
            self._launch_actions.committing_plan(request_id, action, launch_id)
        except ActionError as error:
            self.cancel_launch_foreground(action, launch_id)
            self.reject_launch(error, action.action_id)
            return
        if action.plan.transport == 'exec':
            self.finish_launch_ui(action, cancelled)
        elif cancelled or current is None:
            self._launch_actions.cancelled[action.action_id] = 'launch_cancelled'
        self.record_state()

    def finish_launch_ui(self, action, cancelled=False):
        self.launchActionFinished.emit(action.action_id, True, '')
        # A signal may remove/reopen the menu. Close only its original owner;
        # the inflight record is already removed, so our accepted close does
        # not masquerade as cancellation of its newly accepted foreground.
        current = self._launch_owners.resolve(action.owner)
        if not cancelled and current is not None and current[0] is not None:
            QMetaObject.invokeMethod(current[0], 'close', Qt.DirectConnection)

    def closed_dock_entry(self, desktop_id, entry):
        available = bool(entry.get('entry_fingerprint')) and not entry.get('launch_blocked')
        return dict(id=None, desktop_id=desktop_id, pin_id=desktop_id, application_id=0, instance='',
                    name=entry.get('name') or desktop_id.removesuffix('.desktop'),
                    window_ids=[], mapped_window_ids=[], window_count=0, members=[],
                    active=False, minimized=False, launch_instance_generation=None,
                    launch_state='stopped' if available else 'unavailable',
                    detail='' if available else (entry.get('detail') or 'Application is unavailable'),
                    entry_fingerprint=entry['entry_fingerprint'] if available else '',
                    file_drop_capability=entry.get('file_drop_capability', '') if available else '',
                    desktop_actions=entry.get('actions', []), has_icon=bool(entry.get('icon')),
                    icon_url=icon_url(entry.get('icon', '')))

    def arrange_dock_pins(self, rows, catalog, preferred):
        pins = self._dock_pins.entries
        previous = {row['pin_id']: row['id'] for row in self._applications.rows
                    if row['pinned'] or row['recent']}
        pending = {row['id']: row for row in rows}
        by_pin = {}
        for row in rows:
            if row['pin_id'] != SESSION_BROWSER_ID:
                by_pin.setdefault(row['pin_id'], []).append(row)
        pinned_rows = []
        pinned_ids = set()
        for index, pin in enumerate(pins):
            old_id = previous.get(pin)
            candidates = by_pin.get(pin, [])
            wanted = preferred[1] if preferred and preferred[0] == pin else old_id
            row = next((candidate for candidate in candidates if candidate['id'] == wanted), None)
            if not row and candidates:
                row = candidates[0]
            if row:
                pending.pop(row['id'])
                if not row['desktop_id']:
                    # The verified launch can place a remapped window in its
                    # pinned slot before Core publishes the application owner.
                    row['desktop_actions'] = catalog.get(pin, {}).get('actions', [])
            elif pin == SESSION_BROWSER_ID:
                # Old preferences cannot say which browser was present when
                # this alias was pinned. Never rebind it to the current one.
                row = self.closed_dock_entry(pin, dict(
                    name=QGuiApplication.translate('Dock', 'Browser launcher unavailable'),
                    detail=QGuiApplication.translate('Dock',
                        'Remove this temporary pin and keep an installed browser instead.')))
                row['desktop_id'] = None
            else:
                row = self.closed_dock_entry(pin, catalog.get(pin, {}))
            # Keep the pin's delegate across exit, retry and the first mapping.
            # If its former row was reassigned by Core, keep that row's identity.
            if old_id is not None and old_id not in pending and old_id not in pinned_ids:
                row['id'] = old_id
            if row['id'] is None:
                self._next_dock_id += 1
                row['id'] = self._next_dock_id
            row.update(pinned=True, recent=False, can_pin=True, pin_left=pins[index-1] if index else '',
                       pin_right=pins[index+1] if index+1 < len(pins) else '',
                       pin_start=pins[0] if index > 1 else '',
                       pin_end=pins[-1] if index < len(pins)-2 else '')
            pinned_rows.append(row)
            pinned_ids.add(row['id'])
        for row in pending.values():
            entry = catalog.get(row['pin_id'], {})
            stable = (row['pin_id'] != SESSION_BROWSER_ID and row['pin_id'] not in pins
                      and bool(entry.get('entry_fingerprint')) and not entry.get('launch_blocked'))
            if stable and not row['entry_fingerprint']:
                # First-run windows may be verified by their launch generation
                # while their desktop ID and actions are still absent.
                row['pin_candidate_fingerprint'] = entry['entry_fingerprint']
            row.update(pinned=False, recent=False, can_pin=stable or bool(row.get('pin_candidate_id')))
        return pinned_rows + sorted(pending.values(), key=lambda row: row['id'])

    def append_recent_dock_apps(self, rows, catalog):
        if not self._show_recent_apps:
            return
        occupied = {row['pin_id'] for row in rows}
        used = {row['id'] for row in rows}
        previous = {row['pin_id']: row['id'] for row in self._applications.rows if row['pin_id']}
        has_preceding_apps = bool(rows)
        count = 0
        for desktop_id in self._directory.recent_closed_apps:
            entry = catalog.get(desktop_id, {})
            if (desktop_id == SESSION_BROWSER_ID or desktop_id in occupied
                    or not entry.get('entry_fingerprint') or entry.get('launch_blocked')):
                continue
            row = self.closed_dock_entry(desktop_id, entry)
            row['id'] = previous.get(desktop_id)
            if row['id'] is None or row['id'] in used:
                self._next_dock_id += 1
                row['id'] = self._next_dock_id
            row.update(pinned=False, recent=True, recent_section_start=has_preceding_apps and count == 0,
                       can_pin=True, pin_left='', pin_right='', pin_start='', pin_end='')
            rows.append(row)
            used.add(row['id'])
            occupied.add(desktop_id)
            count += 1
            if count == 3:
                break

    def update_applications(self, state, preferred_pin=None):
        workspaces = state.get('workspaces', {})
        entries = workspaces.get('entries', [])
        self._workspaces_model.update([dict(row, id=int(row['id'])) for row in entries])
        workspace_names = {row['id']: row['name'] for row in entries}
        current_workspace = workspaces.get('active')
        windows = {w['id']: w for w in state['windows'] if w['role'] == 'application' and w['mapped']}
        rows, used = [], set()
        # Preserve the button when a previously unregistered window acquires a
        # launch identity. Merging groups keeps the oldest overlapping button.
        candidates = list(state['applications'])
        known_instances = {(a['desktop_id'], a['instance']) for a in candidates if a['mapped_window_ids']}
        launches = self._directory.launches
        live_launches = [launch for launch in launches if launch['state'] in ('starting', 'running', 'running_no_window')]
        generations = {(launch['desktop_id'], launch['instance']): launch.get('instance_generation')
                       for launch in live_launches}
        launches_by_generation = {launch['instance_generation']: launch for launch in live_launches
                                  if launch.get('instance_generation') is not None}
        catalog_by_id = {entry['desktop_id']: entry for entry in self._directory.entries}
        mapped_generations = {}
        for window in windows.values():
            if (generation := window.get('launch_instance_generation')) is not None:
                mapped_generations[generation] = mapped_generations.get(generation, 0) + 1
        latest_instances = {launch['desktop_id']: launch['instance'] for launch in launches}
        for launch in launches:
            identity = (launch['desktop_id'], launch['instance'])
            if launch['state'] == 'failed' and latest_instances[launch['desktop_id']] != launch['instance']:
                continue
            if (launch['state'] in ('starting', 'running', 'running_no_window', 'failed')
                    and identity not in known_instances and generations.get(identity) not in mapped_generations):
                candidates.append(dict(id=0, desktop_id=launch['desktop_id'], instance=launch['instance'],
                    name=launch['name'], window_ids=[], mapped_window_ids=[], minimized=False, active=False,
                    launch_state='running_no_window' if launch['state']=='running' else launch['state'],
                    detail='Running with no associated windows' if launch['state']=='running' else launch['detail']))
        for application in sorted(candidates, key=lambda a: min(a['window_ids']) if a['window_ids'] else float('inf')):
            members = [windows[identity] for identity in application['mapped_window_ids'] if identity in windows]
            if not members and not application.get('launch_state'):
                continue
            generation = generations.get((application['desktop_id'], application['instance']))
            pin_id = application['desktop_id']
            display_launch = None
            if generation is None and not application['desktop_id'] and len(members) == 1:
                member = members[0]
                candidate = member.get('launch_instance_generation')
                if candidate is not None and mapped_generations[candidate] == 1:
                    generation = candidate
                    launch = launches_by_generation.get(generation)
                    if launch:
                        # The mapped window can arrive before its desktop ID.
                        # Keep the pinned slot with its verified launch.
                        pin_id = launch['desktop_id']
                    # Some first-run dialogs have no Wayland app ID. The
                    # compositor's launch generation can label their Dock item.
                    if member['backend'] == 'wayland' and member['app_id'] == '':
                        display_launch = launch
            old = None
            if application['desktop_id']:
                old = next((r for r in self._applications.rows if r['id'] not in used
                            and (r['desktop_id'], r['instance']) == (application['desktop_id'], application['instance'])), None)
            if old is None:
                old = next((r for r in self._applications.rows if r['id'] not in used
                            and application['id'] and r['application_id'] == application['id']), None)
            if old is None:
                old = next((r for r in self._applications.rows if r['id'] not in used
                            and set(r['window_ids']).intersection(application['window_ids'])), None)
            # A remapped toplevel can precede the worker's per-window claim.
            # Reuse only its presentation identity; action metadata below
            # still comes from the compositor's application group.
            if old is None and generation is not None:
                old = next((r for r in self._applications.rows if r['id'] not in used
                            and r.get('launch_instance_generation') == generation), None)
            if old is None and pin_id:
                old = next((r for r in self._applications.rows if r['id'] not in used
                            and r['recent'] and r['pin_id'] == pin_id), None)
            if old:
                dock_id = old['id']
            else:
                self._next_dock_id += 1
                dock_id = self._next_dock_id
            used.add(dock_id)
            rows.append(dict(application, id=dock_id, application_id=application['id'],
                             window_count=len(members), members=members, pin_id=pin_id,
                             launch_instance_generation=generation,
                             launch_state=application.get('launch_state', 'running'), detail=application.get('detail', 'Running')))
            catalog = catalog_by_id.get(application['desktop_id'])
            rows[-1]['entry_fingerprint'] = catalog.get('entry_fingerprint', '') if catalog else ''
            rows[-1]['file_drop_capability'] = (catalog.get('file_drop_capability', '')
                if catalog and rows[-1]['entry_fingerprint'] and not catalog.get('launch_blocked') else '')
            rows[-1]['desktop_actions'] = catalog.get('actions', []) if catalog else []
            candidate_entry = None
            if display_launch:
                rows[-1]['name'] = display_launch['name']
                catalog = catalog_by_id.get(display_launch['desktop_id'])
            elif members and not catalog:
                # The display lookup must not rewrite desktop_id, pin_id,
                # launch metadata, file-drop capability or window grouping.
                catalog = external_browser_entry(members[0], application, catalog_by_id, process_start=process_start)
                if catalog:
                    rows[-1].update(name=catalog['name'], external_browser=True)
                    candidate_entry = catalog
            if members and pin_id == SESSION_BROWSER_ID:
                candidate_entry = browser_entry(members[0], catalog_by_id, process_start=process_start)
            if (candidate_entry and candidate_entry.get('system_browser_launcher')
                    and candidate_entry['desktop_id'] not in self._dock_pins.entries
                    and candidate_entry.get('entry_fingerprint') and not candidate_entry.get('launch_blocked')):
                # The menu can add the normal launcher only. Its button is
                # independent until Core confirms a real launch association.
                rows[-1].update(pin_candidate_id=candidate_entry['desktop_id'],
                                pin_candidate_name=candidate_entry['name'],
                                pin_candidate_fingerprint=candidate_entry['entry_fingerprint'])
            icon = catalog.get('icon', '') if catalog else ''
            if not catalog and len(members) == 1 and generation is not None:
                icon = launched_browser_icon(members[0], application, launches_by_generation.get(generation),
                                             catalog_by_id)
            rows[-1].update(has_icon=bool(icon), icon_url=icon_url(icon))
        rows = self.arrange_dock_pins(rows, catalog_by_id, preferred_pin)
        self.append_recent_dock_apps(rows, catalog_by_id)
        used = {row['id'] for row in rows}
        for row in rows:
            dock_id = row['id']
            identity = row['pin_id']
            row['name'] = application_label(identity, row['name'], QGuiApplication.translate)
            row['artwork'] = BUILTIN_ARTWORK.get((identity, catalog_by_id.get(identity, {}).get('icon')), '')
            if dock_id not in self._window_models:
                self._window_models[dock_id] = WindowModel(self)
            model = self._window_models[dock_id]
            members = row.pop('members')
            if any(w.get('workspace') in workspace_names and w['workspace'] != current_workspace for w in members):
                members = [dict(w, workspace_label=workspace_names.get(w.get('workspace'), '')) for w in members]
            model.update(members)
            row['windowsModel'] = model
        self._applications.update(rows)
        self.update_minimized_dock_windows()
        drag = self._dock_pin_drag
        if drag and self.dock_drag_subject(drag['item'], drag['row_id'], drag['desktop_id']) != drag['subject']:
            self.abort_dock_pin_drag()
        for identity in list(self._window_models):
            if identity not in used:
                self._window_models.pop(identity).deleteLater()

    def update_minimized_dock_windows(self):
        rows = []
        if self._separate_minimized:
            for app in self._applications.rows:
                rows.extend(dict(id=w['id'], title=w.get('title') or app['name'], application=app['name'],
                                 width=w.get('width', 0), height=w.get('height', 0),
                                 dock_id=identity_string(app['id']), artwork=app['artwork'],
                                 has_icon=app['has_icon'], icon_url=app['icon_url'],
                                 workspace=w.get('workspace_label', ''))
                            for w in app['windowsModel'].rows if w['minimized'])
            state = (self.last_snapshot or {}).get('state', {})
            order = {identity: index for index, identity in enumerate(state.get('minimized_window_order', []))}
            rows.sort(key=lambda row: (order.get(row['id'], len(order)), row['id']))
        self._minimized_dock_windows.update(rows)
        self.sync_dock_items()

    @Slot(bool)
    def setLauncherAnchorHeld(self, held):
        self._launcher_anchor_held = held
        if not held:
            self.sync_dock_items()

    @Slot(QObject)
    def holdDockMenuAnchor(self, popup):
        entry = self._popups.menu_opening(popup)
        if entry is not None:
            self._dock_menu_anchor = (entry.identity, str(entry.generation))

    def release_dock_menu_anchor(self, popup, generation):
        if self._dock_menu_anchor == (popup, generation):
            self._dock_menu_anchor = None
            self.sync_dock_items()

    def sync_dock_items(self):
        count = len(self._applications.rows) + len(self._minimized_dock_windows.rows)
        # A process can exit or a window can join its application between
        # key edges. Retire rows immediately, but don't recenter the Dock
        # under an open keyboard menu. Growth and output changes stay live.
        anchored = (self._launcher_anchor_held or self._directory.dock_launcher_visible
                    or self._dock_menu_anchor is not None)
        if anchored and self._dock_items is not None and count < self._dock_items:
            return
        if self.ready and count != self._dock_items:
            self._dock_items = count
            self.command("set_dock_items", count=count)

    @Property(QObject, constant=True)
    def workspaceEntries(self):return self._workspaces_model

    @Property('QVariantMap', notify=changed)
    def workspaces(self):
        return (self.last_snapshot or {}).get('state',{}).get('workspaces',{})

    @Property('QVariantMap', notify=changed)
    def screenKeyboard(self):
        return (self.last_snapshot or {}).get('state', {}).get('screen_keyboard', {})

    @Slot(str,str,str,str,result=str)
    @Slot(str,str,str,str,str,result=str)
    def beginWorkspaceAction(self, operation, destination, window, receipt, name=''):
        try:return self._workspace_actions.begin(self.workspaces,operation,destination,window,receipt,name)
        except ActionError as error:self._workspace_actions.reject(error);self.record_state();return ''

    @Slot(str)
    def cancelWorkspaceAction(self, handle):self._workspace_actions.cancel(handle)

    def send_workspace_action(self, action, *, system=False):
        if not self._registered:raise ActionError('shell_unavailable')
        self.sequence+=1
        request=dict(action.message(),id=self.sequence)
        actions = self._system_actions if system else self._workspace_actions
        actions.submitted(self.sequence, action)
        self.pending[self.sequence] = 'system_action' if system else 'workspace_action'
        encoded=(json.dumps(request)+'\n').encode()
        if self.socket.write(encoded)!=len(encoded):self.socket.abort();raise ActionError('action_transport_failed')
        self.record_state();return action.action_id

    @Slot(str,str,result=str)
    def completeWorkspaceAction(self, handle, receipt):
        try:return self.send_workspace_action(self._workspace_actions.finish(handle,self.workspaces,receipt))
        except ActionError as error:self._workspace_actions.reject(error);self.record_state();return ''

    @Slot(QObject, QObject, str, str, str, str, result=str)
    @Slot(QObject, QObject, str, str, str, str, str, result=str)
    def releasePointerWorkspace(self, popup, item, operation, destination, window, receipt, name=''):
        try:
            if not receipt or self.captureInput() != receipt:
                raise ActionError('original_release_scope_unavailable')
            context = self._popups.menu_item_context(popup, item)
            return self.send_workspace_action(self._workspace_actions.pointer_release(
                self.workspaces, operation, destination, window, context, receipt, name))
        except ActionError as error:
            self._workspace_actions.reject(error); self.record_state(); return ''

    @Slot(str,str,str,result=str)
    @Slot(str,str,str,str,result=str)
    def workspaceAccessible(self, operation, destination, window, name=''):
        try:return self.send_workspace_action(self._workspace_actions.accessible(self.workspaces,operation,destination,window,name))
        except ActionError as error:self._workspace_actions.reject(error);self.record_state();return ''

    @Slot(str, str, bool, str, result=str)
    def beginSwitcherPreview(self, operation, mode, reverse, receipt):
        try:
            if not self.ready:
                raise ActionError('shell_unavailable')
            return self._preview_actions.begin(self.switcher, operation, mode, reverse, receipt)
        except ActionError as error:
            self._preview_actions.reject(error)
            self.record_state()
            return ''

    @Slot(str)
    def cancelSwitcherPreview(self, handle):
        self._preview_actions.cancel(handle)

    def send_preview_action(self, action):
        if not self.ready or self.socket.state() != QLocalSocket.ConnectedState:
            raise ActionError('shell_unavailable')
        self.sequence += 1
        request = dict(action.message(), id=self.sequence)
        self._preview_actions.submitted(self.sequence, action)
        self.pending[self.sequence] = 'preview_action'
        encoded = (json.dumps(request) + '\n').encode()
        if self.socket.write(encoded) != len(encoded):
            self.socket.abort()
            raise ActionError('action_transport_failed')
        self.record_state()
        return True

    @Slot(str, str, result=bool)
    def completeSwitcherPreview(self, handle, receipt):
        try:
            return self.send_preview_action(self._preview_actions.finish(handle, self.switcher, receipt))
        except ActionError as error:
            self._preview_actions.reject(error)
            self.record_state()
            return False

    @Slot(str, str, bool, result=bool)
    def switcherPreviewAccessible(self, operation, mode, reverse):
        try:
            return self.send_preview_action(self._preview_actions.accessible(self.switcher, operation, mode, reverse))
        except ActionError as error:
            self._preview_actions.reject(error)
            self.record_state()
            return False

    @Slot(str, str, str, str, result=str)
    def beginOverviewAction(self, operation, revision, target, receipt):
        try:
            spec = overview_operation(self.overview, operation, revision, target)
            handle = self._preview_actions.begin_operation(spec, receipt)
        except ActionError as error:
            self._preview_actions.reject(error)
            handle = ''
        self.record_state()
        return handle

    @Slot(result=bool)
    def hasAnnouncementListener(self):
        return self._announcement_listeners.available

    @Slot(str, result=bool)
    def canUseOverviewControlsAccessible(self, revision):
        return (self.ready and self._dock_actions.native_accessibility
                and bool(revision) and self.overview.get('revision') == revision)

    @Slot(str, str, result=bool)
    def completeOverviewAction(self, handle, receipt):
        try:
            return self.send_preview_action(self._preview_actions.finish_overview(handle, self.overview, receipt))
        except ActionError as error:
            self._preview_actions.reject(error)
            self.record_state()
            return False

    @Slot(str, str, str, result=bool)
    def overviewAccessible(self, operation, revision, target):
        try:
            spec = overview_operation(self.overview, operation, revision, target)
            return self.send_preview_action(self._preview_actions.accessible_operation(spec))
        except ActionError as error:
            self._preview_actions.reject(error)
            self.record_state()
            return False

    @Slot(str, result=str)
    def beginSwitcherConfirmation(self, receipt):
        try:
            if not self.ready:
                raise ActionError('shell_unavailable')
            return self._switcher_confirmations.begin(self.switcher, receipt)
        except ActionError as error:
            self.reject_dock_action(error)
            return ''

    @Slot(str)
    def cancelSwitcherConfirmation(self, handle):
        self._switcher_confirmations.cancel(handle)

    @Slot(str, str, result=bool)
    def completeSwitcherConfirmation(self, handle, receipt):
        try:
            return self.send_dock_action(self._switcher_confirmations.finish(handle, self.switcher, receipt))
        except ActionError as error:
            self.reject_dock_action(error)
            return False

    @Slot(result=bool)
    def confirmSwitcherAccessible(self):
        try:
            return self.send_dock_action(self._switcher_confirmations.accessible(self.switcher))
        except ActionError as error:
            self.reject_dock_action(error)
            return False

    @Slot('QVariantMap')
    def recordSwitcherUi(self, layout):
        # Optional diagnostics contain actual QML geometry, never input commands.
        if os.environ.get('LUMA_SHELL_STATE_LOG') and layout != self._switcher_ui:
            self._switcher_ui = layout
            self.record_state()

    @Slot(str, bool)
    def recordDockKeyboardFocus(self, key, navigated):
        if os.environ.get('LUMA_SHELL_STATE_LOG'):
            # Layout snapshots can settle independently of the Qt key handler.
            # Advance navigation only when that handler has applied it.
            focus = dict(key=key, entry_generation=str(self._last_dock_entry_generation),
                         navigation=self._dock_keyboard_focus['navigation'] + int(navigated))
            if focus != self._dock_keyboard_focus:
                self._dock_keyboard_focus = focus
                QTimer.singleShot(0, self.record_state)


class Probe(QObject):
    def __init__(self, notes=None, window_slot=1):
        super().__init__()
        self.notes = notes
        self.window_slot = window_slot
        self.ime_destination = None
        if destination := os.environ.get('LUMA_IME_STATE_LOG'):
            path = Path(destination)
            self.ime_destination = path if window_slot == 1 else path.with_stem(f'{path.stem}-{window_slot}')
        self.text = self.preedit_text = ''
        self.focused = False
        self.selection_start = self.selection_end = 0
        self.chrome = {}
        self.note_target = ''
        if notes is not None:
            notes.changed.connect(self.record_ime)

    @Property(bool, constant=True)
    def diagnostics(self):
        return self.ime_destination is not None

    @Slot(int, result=str)
    def shortcutHint(self, standard_key):
        keys = QKeySequence.keyBindings(QKeySequence.StandardKey(standard_key))
        return keys[0].toString(QKeySequence.NativeText) if keys else ''

    def record_ime(self):
        if destination := self.ime_destination:
            temporary = destination.with_suffix('.tmp')
            snapshot = dict(focused=self.focused, selection=[self.selection_start, self.selection_end], chrome=self.chrome)
            if self.notes is None:
                snapshot.update(text=self.text, preedit=self.preedit_text)
            else:
                target, _, field = self.note_target.partition('_')
                snapshot['note'] = dict(slot=self.window_slot, name=self.notes.name, dirty=self.notes.dirty,
                                        reopened=self.notes.reopened, pending=self.notes.pendingDraft,
                                        message=self.notes.message, target=target,
                                        result=self.notes.save_result)
                if target == 'save' and field:
                    snapshot['note']['dialog_focus'] = field
                if os.environ.get('LUMA_VERIFY_NOTE_DIGEST') == '1':
                    snapshot['note']['text_sha256'] = hashlib.sha256(self.text.encode('utf-8')).hexdigest()
            temporary.write_text(json.dumps(snapshot, ensure_ascii=False))
            temporary.replace(destination)

    @Slot(str)
    def noteTarget(self, target):
        # File dialogs have their own surface. The parent need not present another frame.
        self.note_target = target
        self.record_ime()

    @Slot('QVariantMap')
    def recordChrome(self, value):
        if value != self.chrome:
            self.chrome = value
            self.record_ime()

    @Slot(str)
    def preedit(self, text):
        self.preedit_text = text
        self.record_ime()

    @Slot(int, int)
    def selection(self, start, end):
        self.selection_start, self.selection_end = start, end
        self.record_ime()

    @Slot(bool)
    def focus(self, focused):
        self.focused = focused
        self.record_ime()

    @Slot(str)
    def record(self, text):
        self.text = text
        if self.notes is not None:
            self.notes.edit(text)
        elif os.environ.get('LUMA_TEST_INPUT_LOG'):
            Path(os.environ['LUMA_TEST_INPUT_LOG']).write_text(text)
        self.record_ime()


def main(entry_ns=_STARTUP_ENTRY_NS, entry_cpu_ns=_STARTUP_ENTRY_CPU_NS):
    os.environ["QT_WAYLAND_DISABLE_WINDOWDECORATION"] = "1"
    args = _direct_args or parse_args()
    if not args.demo:
        trace_startup('entry', entry_ns, entry_cpu_ns)
        trace_startup('imports')
    health_value = os.environ.pop('LUMA_SHELL_HEALTH_FD', None)
    notification_value = os.environ.pop('LUMA_NOTIFICATION_FD', None)
    font_profile_value = os.environ.pop(VERIFIED_FONTS_FD_ENV, None)
    notification_fd = None
    if notification_value is not None and not args.demo:
        notification_fd = int(notification_value)
        os.set_inheritable(notification_fd, False)
    health_channel = None
    if health_value is not None and not args.demo:
        health_fd = int(health_value)
        os.set_inheritable(health_fd, False)
        health_channel = socket.socket(fileno=health_fd)
        health_channel.setblocking(False)
    if args.demo:
        os.environ.pop('LUMA_SHELL_INPUT_RECEIPTS', None)
        app = QGuiApplication(sys.argv)
    else:
        os.environ['LUMA_SHELL_INPUT_RECEIPTS'] = '1'
        app = ReceiptApplication(sys.argv)
        app.install_input_receipts(shell_root=True)
        trace_startup('gui')
    app.setDesktopFileName("org.luma.Probe" if args.demo else "org.luma.Shell")
    app.setApplicationName("Luma Notes" if args.demo else "Luma")
    note_mode = os.environ.get('LUMA_MANAGED_NOTES')
    # The catalog always opens an editor. Only the explicit --with-demo
    # input probe runs without an application instance or a document.
    notes_app = args.demo and bool(os.environ.get('LUMA_APPLICATION_INSTANCE'))
    verified_fonts = None
    if health_channel is not None and font_profile_value is not None:
        try:
            font_profile_fd = int(font_profile_value)
        except ValueError:
            pass
        else:
            if font_profile_fd > 2 and font_profile_fd not in (health_fd, notification_fd):
                verified_fonts = read_verified_profile(font_profile_fd)
    # Notes supplies complete, translated titles for documents and dialogs.
    # An explicit Qt display name would append a second application suffix.
    appearance = Appearance(app, verified_fonts=verified_fonts,
                            translator=PanelTranslator if not args.demo or notes_app else None)
    if not args.demo:
        trace_startup('appearance')
    note_outputs = OutputObserver(app, fallback_size=(360, 240)) if args.demo else None
    if notes_app:
        from notes_windows import NotesWindows
        state_home = Path(os.environ['XDG_STATE_HOME']) if note_mode in ('save', 'restore') else None
        windows = NotesWindows(state_home, appearance, note_outputs,
                               Path(__file__).with_name('Probe.qml'), Probe)
        try:
            return app.exec() if windows.start(note_mode == 'restore', document=args.document) else 1
        finally:
            windows.dispose()
    engine = QQmlApplicationEngine()
    if not args.demo:
        appearance.bind_token_engine(engine)
    appearance.bind_engine(engine)
    probe = Probe()
    engine.rootContext().setContextProperty('noteDocument', None)
    engine.rootContext().setContextProperty('notesWindows', None)
    engine.rootContext().setContextProperty('noteOutputs', note_outputs)
    engine.rootContext().setContextProperty("probe", probe)
    desktop = None if args.demo else Desktop(appearance, health_channel)
    if desktop:
        enable_preference_hints(announcement_listeners(app).session_bus)
        trace_startup('desktop')
        engine.addImageProvider(PROVIDER, ApplicationIcons())
        from wallpaper import Wallpapers
        from desktop_items import DesktopItems
        from desktop_calendar import DesktopCalendar
        from desktop_widgets import DesktopWidgets
        wallpapers = Wallpapers(desktop)
        desktop.changed.connect(lambda: wallpapers.update(
            desktop.last_snapshot['state']['outputs'] if desktop.last_snapshot else []))
        desktop_items = DesktopItems(desktop, appearance)
        desktop_calendar = DesktopCalendar(desktop)
        desktop._system_actions.appearance = appearance
        desktop._system_actions.desktop_preferences = dict(desktop_items=desktop_items.preference,
                                                            desktop_calendar=desktop_calendar.preference)
        for preference in desktop._system_actions.desktop_preferences.values():
            preference.changed.connect(desktop.refresh_system_results)
        notifications = desktop.notifications
        engine.rootContext().setContextProperty('desktopItems', desktop_items)
        engine.rootContext().setContextProperty('desktopCalendar', desktop_calendar)
        engine.rootContext().setContextProperty('desktopWidgets', DesktopWidgets(
            os.environ.get('LUMA_WIDGET_SNAPSHOT'), desktop))
        engine.rootContext().setContextProperty('wallpapers', wallpapers)
        engine.rootContext().setContextProperty("desktop", desktop)
        engine.rootContext().setContextProperty("notifications", notifications)
    if desktop:
        trace_startup('qml_begin')
    engine.load(QUrl.fromLocalFile(str(Path(__file__).with_name("Probe.qml" if args.demo else "Shell.qml"))))
    if desktop:
        trace_startup('qml_loaded')
    if not engine.rootObjects() or (not args.demo and app.input_receipts_failed()):
        return 1
    if note_outputs:
        note_outputs.show_fitted_window(engine.rootObjects()[0])
    if desktop:
        desktop.bind_root_window(engine.rootObjects()[0])
        notifications.start(notification_fd)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
