"""Bind one original input intent to one concrete popup opening and QWindow.

The native bridge owns immutable event descriptors and checks the complete
receipt. Python retains only opaque handles, never a recent input fallback.
QObject properties identify lifetimes across PySide wrapper replacement.
"""
from dataclasses import dataclass
import secrets
import time

from PySide6.QtCore import QObject, SIGNAL, Signal, QTimer, Qt, QPointF, QEvent, QRect, QSize
from PySide6.QtGui import QGuiApplication, QWindow
from PySide6.QtQuick import QQuickItem
import shiboken6

from actions import canonical_u64
from window_actions import MenuOwner


KEY_PRESS = 1
PRIMARY_PAIR = 2
SPACE_PAIR = 3
SECONDARY_PAIR = 4
PRIMARY_HOLD = 5
POINTER_MENU = 6
PAIR_TRIGGERS = (PRIMARY_PAIR, SPACE_PAIR, SECONDARY_PAIR)
LIMIT = 128
TTL = 30.0
POPUP_ID = '_luma_popup_authority_identity'
ITEM_ID = '_luma_popup_content_identity'
ACTION_ITEM_ID = '_luma_window_action_identity'
QT_POPUP_POSITION = '_q_waylandPopupPosition'


@dataclass
class Opening:
    popup: QObject
    identity: str = ''
    item: QQuickItem = None
    item_identity: str = ''
    generation: int = 0
    handle: int = 0
    started: float = 0.0
    bound: bool = False


class PopupAuthority(QObject):
    invalidated = Signal(str, str)
    pointerReleased = Signal(QObject, float, float, str)
    pointerMoved = Signal(QObject, float, float, bool)
    headerPressed = Signal(QObject, int)

    def __init__(self, application, parent):
        super().__init__(parent)
        self.bridge = application.popup_input_bridge()
        if self.bridge is None:
            raise RuntimeError('Popup authority needs the installed native input bridge')
        self.native = self.bridge.library
        self.popups = {}
        self.captures = {}
        self.last = None
        self.pointer_press_last = None
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.prune)
        self.timer.start()
        application.aboutToQuit.connect(self.cancel_all)

    def reject(self, reason):
        self.last = dict(event='local_rejection', reason=reason)
        return False

    def capture(self):
        self.prune()
        if self.bridge.failed or len(self.captures) >= LIMIT:
            self.reject('capture_unavailable')
            return ''
        handle = self.native.luma_popup_capture_input_v1()
        if not handle:
            self.reject('input_unavailable')
            return ''
        self.captures[handle] = time.monotonic()
        return str(handle)

    def release(self, value):
        if canonical_u64(value):
            handle = int(value)
            if self.captures.pop(handle, None) is not None:
                self.native.luma_popup_release_capture_v1(handle)

    def _cancel(self, entry):
        handle, entry.handle = entry.handle, 0
        entry.bound = False
        if handle:
            self.invalidated.emit(entry.identity, str(entry.generation))
        if handle:
            self.native.luma_popup_cancel_v1(handle)

    def cancel_all(self):
        for entry in self.popups.values():
            self._cancel(entry)
        for handle in list(self.captures):
            self.release(str(handle))

    def prune(self):
        now = time.monotonic()
        for handle, started in list(self.captures.items()):
            if now >= started + TTL:
                self.release(str(handle))
        for entry in self.popups.values():
            if entry.handle and not entry.bound and now >= entry.started + TTL:
                self._cancel(entry)

    def watch(self, popup):
        if not isinstance(popup, QObject) or not shiboken6.isValid(popup):
            self.reject('popup_unavailable')
            return None
        identity = popup.property(POPUP_ID)
        if identity in self.popups:
            entry = self.popups[identity]
            entry.popup = popup
            return entry
        if len(self.popups) >= LIMIT:
            self.reject('popup_capacity')
            return None
        identity = secrets.token_hex(16)
        popup.setProperty(POPUP_ID, identity)
        entry = Opening(popup, identity=identity)
        self.popups[identity] = entry
        # Receiver contexts disconnect every callback when this bridge dies;
        # closures retain identities, never dereference a destroyed QObject.
        QObject.connect(popup, SIGNAL('destroyed(QObject*)'), self,
                        lambda _object, key=identity: self._destroyed(key))
        QObject.connect(popup, SIGNAL('contentItemChanged()'), self,
                        lambda key=identity: self._content_changed(key))
        QObject.connect(popup, SIGNAL('aboutToHide()'), self,
                        lambda key=identity: self._closed(key))
        QObject.connect(popup, SIGNAL('closed()'), self,
                        lambda key=identity: self._closed(key))
        self._watch_item(identity)
        return entry

    def _destroyed(self, identity):
        entry = self.popups.pop(identity, None)
        if entry is not None:
            self._cancel(entry)

    def _closed(self, identity):
        entry = self.popups.get(identity)
        if entry is not None:
            self._cancel(entry)

    def _content_changed(self, identity):
        entry = self.popups.get(identity)
        if entry is not None:
            self._cancel(entry)
            self._watch_item(identity)

    def _watch_item(self, identity):
        entry = self.popups[identity]
        item = entry.popup.property('contentItem')
        if not isinstance(item, QQuickItem) or not shiboken6.isValid(item):
            return
        item_identity = item.property(ITEM_ID)
        if item_identity and entry.item_identity == item_identity:
            entry.item = item
            return
        item_identity = secrets.token_hex(16)
        item.setProperty(ITEM_ID, item_identity)
        entry.item, entry.item_identity = item, item_identity
        QObject.connect(item, SIGNAL('windowChanged(QQuickWindow*)'), self,
                        lambda window, key=identity, item_key=item_identity:
                        self._window_changed(key, item_key, window))
        QObject.connect(item, SIGNAL('destroyed(QObject*)'), self,
                        lambda _object, key=identity, item_key=item_identity:
                        self._item_destroyed(key, item_key))

    def _item_destroyed(self, identity, item_identity):
        entry = self.popups.get(identity)
        if entry is not None and entry.item_identity == item_identity:
            self._cancel(entry)
            entry.item, entry.item_identity = None, ''

    def _window_changed(self, identity, item_identity, window):
        entry = self.popups.get(identity)
        if entry is None or entry.item_identity != item_identity or not entry.handle:
            return
        if (entry.item is None or not shiboken6.isValid(entry.item)
                or entry.item.property(ITEM_ID) != item_identity
                or not shiboken6.isValid(entry.popup)):
            self._cancel(entry)
            return
        current_item = entry.popup.property('contentItem')
        if (not isinstance(current_item, QQuickItem) or not shiboken6.isValid(current_item)
                or current_item.property(ITEM_ID) != item_identity):
            self._cancel(entry)
            return
        if window is None:
            if entry.bound:
                self._cancel(entry)
            return
        if (not isinstance(window, QWindow) or not shiboken6.isValid(window)
                or window.type() != Qt.Popup):
            # A content item can temporarily join the root scene. It never
            # obtains this opening; only its concrete Popup QWindow may bind.
            if entry.bound:
                self._cancel(entry)
            return
        # Placement is independent of opening/input authority. Configure only
        # this concrete, still hidden popup window, including on role reuse.
        position = entry.popup.property('parentPosition')
        explicit = entry.popup.property('explicitPosition') is True
        window.setProperty(QT_POPUP_POSITION,
                           position.toPoint() if explicit and isinstance(position, QPointF) else None)
        accepted = self.native.luma_popup_bind_window_v1(
            shiboken6.getCppPointer(entry.popup)[0], entry.handle,
            shiboken6.getCppPointer(window)[0])
        if not accepted:
            self._cancel(entry)
            self.reject('window_binding_rejected')
            return
        entry.bound = True
        window.installEventFilter(self)
        self.last = dict(event='window_bound', opening=str(entry.handle),
                         generation=str(entry.generation))

    def _prepare(self, popup):
        self.prune()
        entry = self.watch(popup)
        if entry is None or self.bridge.failed:
            return None
        if popup.property('visible'):
            self.reject('popup_already_visible')
            return None
        self._cancel(entry)
        self._watch_item(popup.property(POPUP_ID))
        if entry.item is None or not shiboken6.isValid(entry.item):
            self.reject('popup_content_unavailable')
            return None
        return entry

    def _started(self, entry, handle, actor):
        if not handle:
            return self.reject('opening_rejected')
        entry.generation += 1
        entry.handle, entry.started, entry.bound = handle, time.monotonic(), False
        self.last = dict(event='opening_begun', actor=actor, opening=str(handle),
                         generation=str(entry.generation))
        # Do not read a current/recent window here. The preconnected exact
        # contentItem.windowChanged callback binds the next real association.
        return True

    def begin_input(self, popup, trigger, press, release):
        entry = self._prepare(popup)
        handles = [int(value) if canonical_u64(value) else 0 for value in (press, release)]
        first, second = handles
        valid = (entry is not None and first in self.captures
                 and (release == '' or canonical_u64(release))
                 and (not second or second in self.captures))
        if valid and trigger == 0:
            trigger = self.native.luma_popup_capture_trigger_v1(first)
        valid = valid and (trigger in PAIR_TRIGGERS and second != 0
                          or trigger in (KEY_PRESS, PRIMARY_HOLD, POINTER_MENU) and second == 0)
        if not valid:
            self.release(press); self.release(release)
            return self.reject('trigger_unavailable')
        for handle in set(handles) - {0}:
            self.captures.pop(handle, None)
        # Native begin consumes both nonzero handles on success AND failure.
        handle = self.native.luma_popup_begin_input_v1(
            shiboken6.getCppPointer(popup)[0], trigger, first, second)
        return self._started(entry, handle, 'input')

    def begin_accessible(self, popup, generation, invocation):
        entry = self._prepare(popup)
        if entry is None or not canonical_u64(generation) or not canonical_u64(invocation):
            return self.reject('accessible_opening_unavailable')
        handle = self.native.luma_popup_begin_accessible_v1(
            shiboken6.getCppPointer(popup)[0], int(generation), int(invocation))
        return self._started(entry, handle, 'native_accessibility')

    def menu_opening(self, popup):
        self.prune()
        if not isinstance(popup, QObject) or not shiboken6.isValid(popup):
            return None
        entry = self.popups.get(popup.property(POPUP_ID))
        if (entry is None or not entry.handle or not entry.bound
                or not popup.property('visible') or self.bridge.failed):
            return None
        entry.popup = popup
        return entry

    def menu_key(self, popup):
        entry = self.menu_opening(popup)
        return f'{entry.identity}:{entry.generation}:{entry.handle}' if entry else ''

    def reposition(self, popup, width=0, height=0):
        entry = self.menu_opening(popup)
        if entry is None or popup.property('explicitPosition') is not True:
            return
        item = entry.item
        if item is None or not shiboken6.isValid(item):
            return
        position = popup.property('parentPosition')
        window = item.window()
        if (not isinstance(position, QPointF) or window is None or not shiboken6.isValid(window)
                or window.type() != Qt.Popup):
            return
        parent = window.transientParent()
        if parent is None:
            return
        point = position.toPoint()
        anchor_changed = window.property(QT_POPUP_POSITION) != point
        if anchor_changed:
            window.setProperty(QT_POPUP_POSITION, point)
        target = parent.position() + point
        # Qt sends xdg_popup.reposition for position changes as well as for resizes.
        if width > 0 and height > 0:
            geometry = QRect(target, QSize(width, height))
            if anchor_changed or window.geometry() != geometry:
                window.setGeometry(geometry)
        elif anchor_changed:
            window.setPosition(target)

    def menu_focused(self, popup):
        if self.menu_opening(popup) is None:
            return False
        content = popup.property('contentItem')
        if not isinstance(content, QQuickItem) or not shiboken6.isValid(content):
            return False
        window = content.window()
        # QWindow.active also includes active transient ancestors. Only this
        # exact QWindow proves that keyboard enter reached the original popup.
        return (window is not None and shiboken6.isValid(window)
                and QGuiApplication.focusWindow() == window)

    def menu_item_context(self, popup, item):
        entry = self.menu_opening(popup)
        if (entry is None or not isinstance(item, QQuickItem) or not shiboken6.isValid(item)
                or not item.isVisible() or not item.isEnabled()):
            return ''
        content = popup.property('contentItem')
        if not isinstance(content, QQuickItem) or not shiboken6.isValid(content):
            return ''
        window = content.window()
        if (window is None or item.window() != window or window.type() != Qt.Popup
                or QGuiApplication.focusWindow() != window):
            return ''
        ancestor = item
        while ancestor is not None and ancestor != content:
            ancestor = ancestor.parentItem()
        if ancestor is None:
            return ''
        context = self.native.luma_popup_context_v1(shiboken6.getCppPointer(popup)[0], entry.handle)
        return str(context) if context else ''

    def eventFilter(self, window, event):
        if (event.type() not in (QEvent.Enter, QEvent.MouseMove, QEvent.MouseButtonPress, QEvent.MouseButtonRelease)
                or not event.spontaneous()
                or not isinstance(window, QWindow)
                or (event.type() in (QEvent.MouseButtonPress, QEvent.MouseButtonRelease) and event.button() != Qt.LeftButton)):
            return False
        for entry in list(self.popups.values()):
            popup = entry.popup
            if not shiboken6.isValid(popup) or not popup.property('visible'):
                continue
            # Crossing into a Wayland popup can deliver Enter alone. Only
            # opt-in menus use it for selection, never for button receipts.
            if event.type() == QEvent.Enter:
                # A direct crossing back to the menu bar may have no MouseMove.
                # Forward only hover to the bar that owns this open popup.
                if popup.property('navigationEnabled') and popup.property('opened'):
                    owner = popup.property('parent')
                    if isinstance(owner, QQuickItem) and shiboken6.isValid(owner) and owner.window() == window:
                        position = event.globalPosition()
                        self.pointerMoved.emit(popup, position.x(), position.y(),
                                               bool(QGuiApplication.mouseButtons() & Qt.LeftButton))
                        continue
                if not popup.property('trackNativeEnter') or window != popup.property('nativeMenuWindow'):
                    continue
                # Qt also sends Enter at the initial, unpositioned geometry
                # beneath the opener. Preserve keyboard focus until anchored.
                parent = window.transientParent()
                anchor = popup.property('parentPosition')
                if (parent is None or not isinstance(anchor, QPointF)
                        or window.position() != parent.position() + anchor.toPoint()):
                    continue
                position = event.globalPosition()
                # An Enter queued at (0, 0) can arrive after anchoring. Ignore
                # that initial origin only when Qt now maps the popup elsewhere.
                if position == event.position() and not window.mapToGlobal(QPointF()).isNull():
                    continue
                self.pointerMoved.emit(popup, position.x(), position.y(),
                                       bool(QGuiApplication.mouseButtons() & Qt.LeftButton))
                continue
            # A new press belongs to a command, never to the hold that opened the menu.
            if (event.type() in (QEvent.MouseButtonPress, QEvent.MouseButtonRelease)
                    and popup.property('openingHold') and window == popup.property('nativeMenuWindow')):
                popup.setProperty('openingHold', False)
            navigation = popup.property('navigationEnabled')
            native_motion = event.type() == QEvent.MouseMove and popup.property('trackNativePointer')
            if not navigation and not native_motion:
                continue
            content = popup.property('contentItem')
            native = content.window() if isinstance(content, QQuickItem) and shiboken6.isValid(content) else None
            # Window menus opt into motion from their bound popup window.
            root = None
            if navigation:
                item = popup.property('parent')
                if isinstance(item, QQuickItem) and shiboken6.isValid(item):
                    root = item.window()
            if window != root and window != native:
                continue
            # The signal is synchronous inside the original ReceiptApplication
            # notify scope. The public action slots recapture and compare it.
            position = event.globalPosition()
            if event.type() == QEvent.MouseButtonPress:
                receipt = self.bridge.capture()
                self.pointer_press_last = dict(receipt=receipt, root=window == root, native=window == native,
                    x=position.x(), y=position.y(), opening=str(entry.handle))
                if not receipt:
                    continue
                headers = popup.property('pointerHeaders')
                if hasattr(headers, 'toVariant'): headers = headers.toVariant()
                self.pointer_press_last['headers'] = [type(header).__name__ for header in (headers or [])]
                for index, header in enumerate(headers or []):
                    if not isinstance(header, QQuickItem) or not shiboken6.isValid(header): continue
                    at = header.mapFromGlobal(position)
                    if (header.isVisible() and header.isEnabled() and header.window() == root
                            and 0 <= at.x() < header.width() and 0 <= at.y() < header.height()):
                        if popup.property('pendingAction'): return True
                        self.headerPressed.emit(popup, index)
                        # This is navigation/arming at the exact real header
                        # press, not a synthetic clicked/action callback.
                        return bool(popup.property('pointerGestureActive'))
            elif event.type() == QEvent.MouseMove:
                self.pointerMoved.emit(popup, position.x(), position.y(), bool(event.buttons() & Qt.LeftButton))
            elif popup.property('pointerGestureActive'):
                self.pointerReleased.emit(popup, position.x(), position.y(), self.bridge.capture())
        return False

    def menu_owner(self, popup, item, target):
        entry = self.menu_opening(popup)
        if (entry is None or not canonical_u64(target) or not isinstance(item, QQuickItem)
                or not shiboken6.isValid(item) or not item.isVisible() or not item.isEnabled()
                or item.property('windowTarget') != target):
            return None
        content = popup.property('contentItem')
        if not isinstance(content, QQuickItem) or not shiboken6.isValid(content):
            return None
        window = content.window()
        if (window is None or not shiboken6.isValid(window) or window.type() != Qt.Popup
                or item.window() != window):
            return None
        ancestor = item
        while ancestor is not None and ancestor != content:
            ancestor = ancestor.parentItem()
        if ancestor is None:
            return None
        identity = item.property(ACTION_ITEM_ID)
        if not identity:
            identity = secrets.token_hex(16)
            item.setProperty(ACTION_ITEM_ID, identity)
        return MenuOwner(entry.identity, entry.generation, entry.handle, identity, target)

    def owner_popup(self, owner):
        entry = self.popups.get(owner.popup)
        if (entry is None or self.menu_opening(entry.popup) is not entry
                or (entry.generation, entry.handle) != (owner.generation, owner.opening)):
            return None
        content = entry.popup.property('contentItem')
        if not isinstance(content, QQuickItem) or not shiboken6.isValid(content):
            return None
        # Follow current C++ item ownership; never a saved PySide wrapper or
        # a native address which may have been reused after delegate removal.
        todo = [content]
        while todo:
            item = todo.pop()
            if (item.property(ACTION_ITEM_ID) == owner.item
                    and self.menu_owner(entry.popup, item, owner.window) == owner):
                return entry.popup
            todo.extend(item.childItems())
        return None

    def completed_owner_popup(self, owner):
        # A completed action can disable its own button (Fill -> already filled).
        # Match the exact opening and original C++ item/target, without asking
        # whether that item would still permit a new action. This grants no input.
        entry = self.popups.get(owner.popup)
        if (entry is None or self.menu_opening(entry.popup) is not entry
                or (entry.generation, entry.handle) != (owner.generation, owner.opening)):
            return None
        content = entry.popup.property('contentItem')
        if not isinstance(content, QQuickItem) or not shiboken6.isValid(content):
            return None
        native = content.window()
        if native is None or not shiboken6.isValid(native) or native.type() != Qt.Popup:
            return None
        todo = [content]
        while todo:
            item = todo.pop()
            if (item.property(ACTION_ITEM_ID) == owner.item
                    and item.property('windowTarget') == owner.window
                    and item.window() == native):
                return entry.popup
            todo.extend(item.childItems())
        return None

    def menu_context(self, owner):
        popup = self.owner_popup(owner)
        if popup is None:
            return ''
        token = self.native.luma_popup_context_v1(
            shiboken6.getCppPointer(popup)[0], owner.opening)
        return str(token) if token else ''

    def cancel_menu(self, popup):
        if isinstance(popup, QObject) and shiboken6.isValid(popup):
            entry = self.popups.get(popup.property(POPUP_ID))
            if entry is not None:
                self._cancel(entry)

    def snapshot(self):
        return dict(watched=len(self.popups), captures=len(self.captures),
                    openings=sum(bool(entry.handle) for entry in self.popups.values()),
                    bound_windows=sum(entry.bound for entry in self.popups.values()), last=self.last, pointer_press_last=self.pointer_press_last)
