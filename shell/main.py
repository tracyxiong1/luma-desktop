"""Independent Qt Quick process; Wayland owns all native surfaces and input."""
import argparse
import json
import os
from pathlib import Path
import secrets
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from qt_runtime import preload_python_gui

preload_python_gui()

from PySide6.QtCore import QAbstractListModel, QModelIndex, QObject, Slot, SIGNAL, QMetaObject, QUrl, Property, Signal, QTimer, Qt
from PySide6.QtGui import QGuiApplication, QWindow
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtNetwork import QLocalSocket
import shiboken6
from input_receipts import ReceiptApplication
from actions import ActionError, DockActions, U64_MAX, identity_string
from popup_authority import PopupAuthority
from window_actions import WindowActions


class WindowModel(QAbstractListModel):
    """Keep delegate identity and creation order while live window data changes."""
    WindowRole = int(Qt.UserRole) + 1
    TargetRole = int(Qt.UserRole) + 2
    target_key = 'id'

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

    def update(self, windows):
        windows = sorted(windows, key=lambda w: w['id'])
        ids = {w['id'] for w in windows}
        for row in range(len(self.rows)-1, -1, -1):
            if self.rows[row]['id'] not in ids:
                self.beginRemoveRows(QModelIndex(), row, row)
                self.rows.pop(row)
                self.endRemoveRows()
        for row, window in enumerate(windows):
            if row == len(self.rows) or self.rows[row]['id'] != window['id']:
                self.beginInsertRows(QModelIndex(), row, row)
                self.rows.insert(row, window)
                self.endInsertRows()
            elif self.rows[row] != window:
                self.rows[row] = window
                self.dataChanged.emit(self.index(row), self.index(row), [self.WindowRole, self.TargetRole])


class ApplicationModel(WindowModel):
    target_key = 'application_id'

    def roleNames(self):
        return {self.WindowRole: b"applicationInfo", self.TargetRole: b"applicationTarget"}


class CatalogModel(WindowModel):
    def roleNames(self):
        return {self.WindowRole: b"catalogInfo"}


class ApplicationDirectory(QObject):
    changed = Signal()
    launchMapped = Signal(str)

    def __init__(self, token, parent=None):
        super().__init__(parent)
        self.token, self.epoch = token, None
        self.sequence, self.revision = 0, -1
        self.buffer = bytearray()
        self.entries, self.launches = [], []
        self.query = self.error = ''
        self.popup_visible = False
        self.catalog_errors = []
        self._ready = False
        self._model = CatalogModel(self)
        self.identities = {}
        self.socket = QLocalSocket(self)
        self.socket.connected.connect(lambda: self.command('hello', version=1, token=self.token))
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

    @Property(QObject, constant=True)
    def model(self):
        return self._model

    @Property(bool, notify=changed)
    def ready(self):
        return self._ready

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

    def command(self, command, **values):
        self.sequence += 1
        self.socket.write((json.dumps(dict(command=command, id=self.sequence, epoch=self.epoch, **values))+'\n').encode())

    @Slot()
    def refresh(self):
        if self._ready:
            self.error = ''
            self.command('refresh')

    @Slot(str)
    def search(self, query):
        self.query = query
        self.filter()
        self.changed.emit()

    @Slot(bool)
    def popup(self, visible):
        self.popup_visible = visible
        self.changed.emit()

    def filter(self):
        query = self.query.casefold().strip()
        rows = []
        for entry in self.entries:
            if query and not any(query in entry.get(field, '').casefold() for field in ('name', 'desktop_id', 'comment')):
                continue
            identity = entry['desktop_id']
            if identity not in self.identities:
                self.identities[identity] = len(self.identities)+1
            rows.append(dict(entry, id=self.identities[identity]))
        self._model.update(rows)

    def receive(self):
        self.buffer.extend(bytes(self.socket.readAll()))
        if len(self.buffer) > 1048576:
            self.socket.abort(); return
        while b'\n' in self.buffer:
            line, _, self.buffer = self.buffer.partition(b'\n')
            try:
                message = json.loads(line)
                if message.get('event') == 'reply':
                    if message.get('status') == 'accepted' and 'version' in message:
                        self.epoch = message['epoch']
                    elif message.get('status') == 'rejected':
                        self.error = message.get('reason', 'Application request failed')
                        self.changed.emit()
                elif message.get('event') == 'snapshot' and message.get('epoch') == self.epoch:
                    if message['revision'] < self.revision:
                        continue
                    self.revision = message['revision']
                    state = message['state']
                    previous = {entry['desktop_id']: entry['state'] for entry in self.entries}
                    self.entries, self.launches = state['catalog'], state['launches']
                    self.catalog_errors = state['catalog_errors']
                    self._ready = True
                    self.filter()
                    self.changed.emit()
                    for entry in self.entries:
                        if entry['state'] == 'running' and entry['application_ids'] and previous.get(entry['desktop_id']) != 'running':
                            self.launchMapped.emit(entry['desktop_id'])
            except (ValueError, UnicodeError, KeyError, TypeError):
                self.socket.abort(); return

    def disconnected(self):
        self._ready = False
        self.epoch, self.revision = None, -1
        self.buffer.clear()
        self.changed.emit()

    def launch(self, identity):
        if self._ready:
            self.error = ''
            self.command('launch', desktop_id=identity)


class Desktop(QObject):
    changed = Signal()
    rootFocusChanged = Signal()
    dockRootEntered = Signal()
    windowActionFinished = Signal(str, bool, str)

    def __init__(self):
        super().__init__()
        self._applications = ApplicationModel(self)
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
        self.revision = -1
        self.sequence = 0
        self.pending = {}
        self.buffer = bytearray()
        self._switcher_ui = {}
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
        self._popups.invalidated.connect(self._window_actions.cancel_opening)
        QGuiApplication.instance().focusWindowChanged.connect(self.focus_window_changed)
        QGuiApplication.instance().aboutToQuit.connect(self.stop_dock_entry_observation)
        self.token = os.environ.pop("LUMA_CONTROL_TOKEN")
        self._directory = ApplicationDirectory(self.token, self)
        self._directory.changed.connect(self.directory_changed)
        self.socket = QLocalSocket(self)
        self.socket.connected.connect(self.hello)
        self.socket.readyRead.connect(self.receive)
        self.socket.disconnected.connect(self.disconnected)
        self.socket.connectToServer(str(Path(os.environ["XDG_RUNTIME_DIR"]) / "control.sock"))

    @Property(QObject, constant=True)
    def applications(self):
        return self._applications

    @Property(QObject, constant=True)
    def directory(self):
        return self._directory

    @Property(bool, notify=rootFocusChanged)
    def rootFocused(self):
        return self._root_focused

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
        QObject.connect(window, SIGNAL('destroyed(QObject*)'), self,
                        lambda _destroyed: self.root_window_destroyed(identity))
        self.observe_dock_entry()
        self.focus_window_changed(QGuiApplication.focusWindow())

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
            if self.is_root_window(current):
                self._root_window = current
                in_family = True
                break
            parent = current.parent()
            current = parent if isinstance(parent, QWindow) else current.transientParent()
        self._focus_in_shell_family = in_family
        if not in_family:
            self._popups.cancel_all()
        if self._root_focused != root_focused:
            self._root_focused = root_focused
            self.rootFocusChanged.emit()
        self.record_state()

    @Property('QVariantMap', notify=changed)
    def switcher(self):
        if self.last_snapshot:
            state = self.last_snapshot['state'].get('switcher')
            if state is not None:
                return state
        return dict(active=False, generation=0, mode='applications', keyboard=False,
                    selected=None, entries=[], truncated=False)

    @Property(int, notify=changed)
    def outputHeight(self):
        outputs = self.last_snapshot['state']['outputs'] if self.last_snapshot else []
        return outputs[0]['height'] if outputs else 800

    @Property(bool, notify=changed)
    def ready(self):
        return self._connected and self._registered

    @Property(bool, notify=changed)
    def connected(self):
        return self._connected

    def command(self, name, **values):
        self.sequence += 1
        request = dict(command=name, id=self.sequence, epoch=self.epoch, **values)
        self.pending[self.sequence] = name
        self.socket.write((json.dumps(request) + "\n").encode())

    def hello(self):
        self.command("hello", version=1, token=self.token)

    def receive(self):
        self.buffer.extend(bytes(self.socket.readAll()))
        if len(self.buffer) > 65536:
            self.socket.abort()
            return
        while b"\n" in self.buffer:
            line, _, self.buffer = self.buffer.partition(b"\n")
            try:
                message = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                self.socket.abort()
                return
            if message.get("event") == "reply":
                command = self.pending.pop(message.get("id"), None)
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
                    self._last_dock_entry_generation = 0
                    pending, self._pending_dock_entry_notices = self._pending_dock_entry_notices, []
                    for notice in pending:
                        self.nativeDockEntry(notice)
                    self.changed.emit()
                elif command == 'window_action':
                    try:
                        action = self._window_actions.reply(message.get('id'), message)
                    except ActionError as error:
                        self.reject_window_action(error)
                        self.socket.abort()
                        return
                    if action is not None:
                        accepted = (message.get('status') == 'accepted'
                                    and message.get('consumed') is True
                                    and message.get('action_state') in ('applied', 'deferred'))
                        self._window_actions.last['owner_current'] = self._popups.owner_popup(action.owner) is not None
                        self.windowActionFinished.emit(action.action_id, accepted,
                                                       message.get('reason') or '')
                        # Signal handlers can destroy/reopen the popup. Resolve
                        # its exact original owner again after that dispatch.
                        popup = self._popups.owner_popup(action.owner)
                        if accepted and popup is not None:
                            QMetaObject.invokeMethod(popup, 'close', Qt.DirectConnection)
                    self.record_state()
                elif command == 'shell_action':
                    try:
                        self._dock_actions.reply(message.get('id'), message)
                    except ActionError as error:
                        self._dock_actions.reject(error)
                        self.socket.abort()
                        return
                    self.record_state()
                elif message.get("status") == "rejected":
                    print("Control request rejected:", command, message.get("reason"), flush=True)
                    if command == "register_shell" and message.get("reason") == "shell_in_use":
                        # The previous socket can still have unread bytes before
                        # its EOF. Reconnect through the existing bounded retry
                        # interval; a new socket must never replace its owner.
                        self.socket.abort()
                        return
            elif message.get("event") == "snapshot" and message.get("epoch") == self.epoch:
                if message["revision"] < self.revision:
                    continue
                self.revision = message["revision"]
                self.last_snapshot = message
                self.update_applications(message["state"])
                self._connected = True
                self.changed.emit()
                self.record_state()

    def directory_changed(self):
        if self.last_snapshot:
            self.update_applications(self.last_snapshot['state'])
            self.record_state()

    def record_state(self):
        if self.last_snapshot and os.environ.get('LUMA_SHELL_STATE_LOG'):
            destination = Path(os.environ['LUMA_SHELL_STATE_LOG'])
            temporary = destination.with_suffix('.tmp')
            diagnostic = dict(self.last_snapshot, dock_applications=[
                {key: value for key, value in row.items() if key != 'windowsModel'}
                for row in self._applications.rows], application_catalog=self._directory.entries,
                launches=self._directory.launches, application_service_ready=self._directory.ready,
                catalog_query=self._directory.query, filtered_catalog=self._directory._model.rows,
                catalog_popup_visible=self._directory.popup_visible, switcher_ui=self._switcher_ui,
                shell_root_focused=self._root_focused,
                dock_entry=dict(observing=self._dock_entry_observing,
                    pending=len(self._pending_dock_entry_notices),
                    consumed=self._dock_entry_consumed, rejected=self._dock_entry_rejected,
                    last=self._dock_entry_last),
                dock_actions=self._dock_actions.snapshot(),
                window_actions=self._window_actions.snapshot(),
                popup_authority=self._popups.snapshot())
            temporary.write_text(json.dumps(diagnostic))
            temporary.replace(destination)

    def disconnected(self):
        self.stop_dock_entry_observation()
        self._popups.cancel_all()
        self._dock_actions.disconnect()
        self._window_actions.disconnect()
        self._connected = False
        self._registered = False
        self.last_snapshot = None
        self._applications.update([])
        for model in self._window_models.values():
            model.deleteLater()
        self._window_models.clear()
        self.epoch = None
        self.revision = -1
        self.pending.clear()
        self.buffer.clear()
        self._switcher_ui.clear()
        self.changed.emit()
        if not self._retiring:
            QTimer.singleShot(500, lambda: self.socket.connectToServer(str(Path(os.environ["XDG_RUNTIME_DIR"]) / "control.sock")))

    @Slot(result=str)
    def captureInput(self):
        # Called synchronously from the actual QML input callback. No last
        # receipt cache: timers, synthetic input and unrelated callbacks get ''.
        return QGuiApplication.instance().input_receipt() if self.ready else ''

    @Slot(QObject)
    def registerPopup(self, popup):
        self._popups.watch(popup)

    @Slot(result=str)
    def capturePopupInput(self):
        return self._popups.capture() if self.ready else ''

    @Slot(str)
    def releasePopupCapture(self, capture):
        self._popups.release(capture)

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
            return self.send_dock_action(self._dock_actions.finish(handle, receipt))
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

    def reject_window_action(self, error):
        self._window_actions.reject(error)
        print('Window action rejected:', error, file=sys.stderr, flush=True)
        self.record_state()

    @Slot(QObject, result=str)
    def windowMenuOpening(self, popup):
        return self._popups.menu_key(popup) if self.ready else ''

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

    def update_applications(self, state):
        windows = {w['id']: w for w in state['windows'] if w['role'] == 'application' and w['mapped']}
        rows, used = [], set()
        # Preserve the button when a previously unregistered window acquires a
        # launch identity. Merging groups keeps the oldest overlapping button.
        candidates = list(state['applications'])
        known_instances = {(a['desktop_id'], a['instance']) for a in candidates if a['mapped_window_ids']}
        for launch in self._directory.launches:
            if launch['state'] in ('starting', 'running', 'running_no_window', 'failed') and (launch['desktop_id'], launch['instance']) not in known_instances:
                candidates.append(dict(id=0, desktop_id=launch['desktop_id'], instance=launch['instance'],
                    name=launch['name'], window_ids=[], mapped_window_ids=[], minimized=False, active=False,
                    launch_state='running_no_window' if launch['state']=='running' else launch['state'],
                    detail='Running with no associated windows' if launch['state']=='running' else launch['detail']))
        for application in sorted(candidates, key=lambda a: min(a['window_ids']) if a['window_ids'] else float('inf')):
            members = [windows[identity] for identity in application['mapped_window_ids'] if identity in windows]
            if not members and not application.get('launch_state'):
                continue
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
            if old:
                dock_id = old['id']
            else:
                self._next_dock_id += 1
                dock_id = self._next_dock_id
            used.add(dock_id)
            if dock_id not in self._window_models:
                self._window_models[dock_id] = WindowModel(self)
            self._window_models[dock_id].update(members)
            name = application['name'] if application['desktop_id'] else (members[0]['title'] or application['name'])
            rows.append(dict(application, id=dock_id, application_id=application['id'], name=name,
                             window_count=len(members), windowsModel=self._window_models[dock_id],
                             launch_state=application.get('launch_state', 'running'), detail=application.get('detail', 'Running')))
        self._applications.update(rows)
        for identity in list(self._window_models):
            if identity not in used:
                self._window_models.pop(identity).deleteLater()

    @Slot(str)
    def launchApplication(self, desktop_id):
        entry = next((entry for entry in self._directory.entries if entry['desktop_id'] == desktop_id), None)
        if entry and entry['application_ids'] and self._connected:
            self.command('activate_application', application=entry['application_ids'][0])
        else:
            self._directory.launch(desktop_id)

    @Slot(int)
    def activateApplication(self, application_id):
        if self._connected:
            self.command("activate_application", application=application_id)

    @Slot(int)
    def activate(self, window_id):
        if self._connected:
            self.command("activate", window=window_id)

    @Slot(str)
    def startSwitcher(self, mode):
        if self.ready and mode in ('applications', 'windows'):
            self.command('switcher_start', mode=mode, reverse=False)

    @Slot('qulonglong', bool)
    def cycleSwitcher(self, generation, reverse):
        if self.ready:
            self.command('switcher_cycle', generation=generation, reverse=reverse)

    @Slot('qulonglong')
    def confirmSwitcher(self, generation):
        if self.ready:
            self.command('switcher_confirm', generation=generation)

    @Slot('qulonglong')
    def cancelSwitcher(self, generation):
        if self.ready:
            self.command('switcher_cancel', generation=generation)

    @Slot('QVariantMap')
    def recordSwitcherUi(self, layout):
        # Optional diagnostics contain actual QML geometry, never input commands.
        if os.environ.get('LUMA_SHELL_STATE_LOG') and layout != self._switcher_ui:
            self._switcher_ui = layout
            self.record_state()


class Probe(QObject):
    def __init__(self):
        super().__init__()
        self.text = self.preedit_text = ''
        self.focused = False
        self.selection_start = self.selection_end = 0

    def record_ime(self):
        if os.environ.get('LUMA_IME_STATE_LOG'):
            destination = Path(os.environ['LUMA_IME_STATE_LOG'])
            temporary = destination.with_suffix('.tmp')
            temporary.write_text(json.dumps({'text':self.text, 'preedit':self.preedit_text,
                                             'focused': self.focused,
                                             'selection': [self.selection_start, self.selection_end]}, ensure_ascii=False))
            temporary.replace(destination)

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
        # This is the dedicated input fixture, never ordinary application content.
        if os.environ.get("LUMA_TEST_INPUT_LOG"):
            Path(os.environ["LUMA_TEST_INPUT_LOG"]).write_text(text)
        self.text = text
        self.record_ime()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--demo", action="store_true")
    args = parser.parse_args()
    if args.demo:
        os.environ.pop('LUMA_SHELL_INPUT_RECEIPTS', None)
        app = QGuiApplication(sys.argv)
    else:
        os.environ['LUMA_SHELL_INPUT_RECEIPTS'] = '1'
        app = ReceiptApplication(sys.argv)
        app.install_input_receipts()
    app.setDesktopFileName("org.luma.Probe" if args.demo else "org.luma.Shell")
    app.setApplicationName("Luma Notes" if args.demo else "Luma")
    engine = QQmlApplicationEngine()
    probe = Probe()
    engine.rootContext().setContextProperty("probe", probe)
    desktop = None if args.demo else Desktop()
    if desktop:
        engine.rootContext().setContextProperty("desktop", desktop)
    engine.load(QUrl.fromLocalFile(str(Path(__file__).with_name("Probe.qml" if args.demo else "Shell.qml"))))
    if not engine.rootObjects() or (not args.demo and app.input_receipts_failed()):
        return 1
    if desktop:
        desktop.bind_root_window(engine.rootObjects()[0])
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
