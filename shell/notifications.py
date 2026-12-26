"""Qt client for the session-owned notification service."""
from collections import Counter
import json
import os
import unicodedata
import zlib

from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot
from PySide6.QtNetwork import QLocalSocket

from filename_jump import fold_name

MAX_SNAPSHOT = 4 * 1024 * 1024


class Notifications(QObject):
    changed = Signal()
    centerChanged = Signal()
    quietChanged = Signal()
    quietResult = Signal(str, str, dict)
    trashUndo = Signal(str)
    hasNoticesChanged = Signal()
    historyChanging = Signal()
    historyChanged = Signal()
    filterChanged = Signal()

    def __init__(self, desktop, history, parent=None):
        super().__init__(parent)
        self.desktop = desktop
        self.history = history
        self.notice_rows = []
        self.collapsed_groups = set()
        self.expanded_bodies = set()
        self.query = ''
        self._search_text = {}
        self.current = {}
        self.quiet = self.has_closed = self.available = False
        self.quiet_until_ms = 0
        self.quiet_revision = ''
        self.preference_error = ''
        self.pending_quiet = ''
        self.quiet_timer = QTimer(self)
        self.quiet_timer.setSingleShot(True)
        self.quiet_timer.setInterval(4000)
        self.quiet_timer.timeout.connect(lambda: self.finish_quiet('unknown'))
        self.socket = QLocalSocket(self)
        self.socket.setReadBufferSize(MAX_SNAPSHOT)
        self.socket.readyRead.connect(self.read_view)
        self.socket.disconnected.connect(self.disconnect)

    def start(self, fd):
        if fd is not None and not self.socket.setSocketDescriptor(fd):
            os.close(fd)

    @Slot()
    def disconnect(self):
        self.set_view({})
        self.finish_quiet('unknown')

    @Slot()
    def read_view(self):
        snapshot = None
        reply = None
        while self.socket.canReadLine():
            try:
                message = json.loads(bytes(self.socket.readLine(MAX_SNAPSHOT)))
            except (ValueError, UnicodeError):
                self.socket.abort()
                return
            if not isinstance(message, dict):
                self.socket.abort()
                return
            if message.get('event') == 'quiet_result':
                if self.pending_quiet and message.get('id') == self.pending_quiet:
                    reply = message
            elif message.get('event') == 'dock_trash_undo' and isinstance(message.get('id'), str):
                self.trashUndo.emit(message['id'])
            elif 'event' not in message:
                snapshot = message
        if self.socket.bytesAvailable() >= MAX_SNAPSHOT:
            self.socket.abort()
            return
        if snapshot is not None:
            self.set_view(snapshot)
        if reply and reply.get('status') in ('applied', 'unchanged', 'stale', 'save_failed'):
            self.finish_quiet(reply['status'], reply)

    def set_view(self, snapshot):
        notice = snapshot.get('banner') or {}
        if notice != self.current:
            self.current = notice
            self.changed.emit()
        had_notices = bool(self.notice_rows)
        self._search_text.clear()
        self.notice_rows = snapshot.get('history', [])
        self.expanded_bodies.intersection_update(row['id'] for row in self.notice_rows)
        history_changed = self.update_history()
        state = (snapshot.get('quiet', False), snapshot.get('quiet_until_ms', 0), snapshot.get('has_history', False),
                 bool(snapshot), snapshot.get('preference_error', ''))
        revision = snapshot.get('quiet_revision', '')
        quiet_changed = revision != self.quiet_revision
        self.quiet_revision = revision
        if state != (self.quiet, self.quiet_until_ms, self.has_closed, self.available, self.preference_error):
            self.quiet, self.quiet_until_ms, self.has_closed, self.available, self.preference_error = state
            self.centerChanged.emit()
        if quiet_changed:
            self.quietChanged.emit()
        # The last notice can disappear while a search hides all rows.
        if had_notices != bool(self.notice_rows):
            self.hasNoticesChanged.emit()
        if history_changed:
            self.historyChanged.emit()

    @Slot(str, result='QVariantMap')
    def applicationBadge(self, application):
        # Sender names are labels, never trusted paths or application identities.
        name = unicodedata.normalize('NFC', application.strip())
        words = [word for word in name.split() if word[0].isalnum()]
        letters = words[:1] + (words[-1:] if len(words) > 1 else [])
        initials = ''.join(word[0].upper()[0] for word in letters)
        seed = zlib.crc32(name.encode())
        return dict(initials=initials, colorIndex=seed % 6, tileVariant=seed >> 28)

    def matches_query(self, row):
        # Fold each field on demand, only for the active search and snapshot.
        for field in ('application', 'title', 'body'):
            text = row[field]
            folded = self._search_text.get(text)
            if folded is None:
                folded = self._search_text[text] = fold_name(text)
            if self.query in folded:
                return True
        return False

    def update_history(self):
        counts = Counter(row['application'] for row in self.notice_rows)
        self.collapsed_groups.intersection_update(app for app, count in counts.items() if count > 1)
        rows = []
        if self.query:
            groups = set()
            for row in self.notice_rows:
                if not self.matches_query(row):
                    continue
                application = row['application']
                rows.append(dict(row, heading=application not in groups, history_ticket='', dismiss_ticket=''))
                groups.add(application)
        else:
            self._search_text.clear()
            for row in self.notice_rows:
                app = row['application']
                collapsed = app in self.collapsed_groups
                if row['heading'] and counts[app] > 1:
                    rows.append(dict(row, group_count=counts[app], collapsed=collapsed))
                elif not collapsed:
                    rows.append(row)
        rows = [dict(row, body_expanded=True) if row['id'] in self.expanded_bodies else row for row in rows]
        if self.history.rows == rows:
            return False
        self.historyChanging.emit()
        self.history.update(rows)
        return True

    @Property(bool, notify=hasNoticesChanged)
    def hasNotices(self):
        # Includes live notices, unlike hasHistory (clearable records only).
        return bool(self.notice_rows)

    @Property(bool, notify=filterChanged)
    def filtering(self):
        return bool(self.query)

    @Slot(str)
    def filterHistory(self, query):
        query = fold_name(query[:256].strip())
        if query != self.query:
            self.query = query
            self.filterChanged.emit()
            if self.update_history():
                self.historyChanged.emit()

    @Property('QVariantMap', notify=changed)
    def banner(self):
        return self.current

    @Property(QObject, constant=True)
    def historyModel(self):
        return self.history

    @Property(bool, notify=centerChanged)
    def doNotDisturb(self):
        return self.quiet

    @Property(float, notify=centerChanged)
    def quietUntilMs(self):
        return self.quiet_until_ms

    @Property(bool, notify=centerChanged)
    def hasHistory(self):
        return self.has_closed

    @Property(bool, notify=centerChanged)
    def centerAvailable(self):
        return self.available

    @Property(str, notify=centerChanged)
    def preferenceError(self):
        return self.preference_error

    def send(self, operation, **fields):
        if self.available:
            message = json.dumps(dict(operation=operation, **fields)).encode() + b'\n'
            if self.socket.write(message) != len(message):
                self.socket.abort()

    def set_quiet_from_launcher(self, identity, enabled, revision, until_ms):
        if not self.available or self.pending_quiet:
            return False
        self.pending_quiet = identity
        self.quiet_timer.start()
        self.send('set_quiet_if', id=identity, enabled=enabled, revision=revision, until_ms=until_ms)
        return True

    def finish_quiet(self, status, reply=None):
        identity, self.pending_quiet = self.pending_quiet, ''
        if identity:
            self.quiet_timer.stop()
            self.quietResult.emit(identity, status, reply or {})

    @Slot(str)
    def presented(self, ticket):
        self.send('presented', ticket=ticket)

    @Slot(str, str, bool, bool)
    def invoke(self, ticket, key, dismiss, accessible):
        if self.can_act(accessible):
            self.send('banner_action', ticket=ticket, key=None if dismiss else key)

    def can_act(self, accessible):
        if not self.available or not self.desktop.ready:
            return False
        if accessible:
            return self.desktop._dock_actions.native_accessibility
        return bool(self.desktop.captureInput())

    @Slot(QObject, str, str, str, bool)
    def centerAction(self, popup, operation, ticket, key, accessible):
        if not self.can_act(accessible) or not self.desktop.windowMenuFocused(popup):
            return
        if operation in ('quiet', 'resume'):
            self.send('set_quiet', enabled=operation == 'quiet')
        elif operation == 'quiet_hour':
            self.send('quiet_hour')
        elif operation == 'clear' and not self.query:
            self.send('clear_history')
        elif operation == 'clear_group' and not self.query:
            self.send('clear_group_history', ticket=ticket)
        elif operation == 'dismiss_group' and not self.query:
            self.send('dismiss_group', ticket=ticket)
        elif operation == 'toggle_group' and not self.query:
            if sum(row['application'] == key for row in self.notice_rows) < 2:
                return
            if key in self.collapsed_groups:
                self.collapsed_groups.remove(key)
            else:
                self.collapsed_groups.add(key)
            if self.update_history():
                self.historyChanged.emit()
        elif operation == 'toggle_body':
            identity = next((row['id'] for row in self.notice_rows if row['ticket'] == ticket and row['body']), None)
            if identity is not None:
                self.expanded_bodies.symmetric_difference_update((identity,))
                if self.update_history():
                    self.historyChanged.emit()
        elif operation in ('dismiss', 'invoke'):
            self.send('center_action', ticket=ticket, key=key if operation == 'invoke' else None)
