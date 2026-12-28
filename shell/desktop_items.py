"""Present an immutable listing and send a picked item to the content chooser."""
from collections import Counter
import json
import os
from pathlib import Path
import sys

from PySide6.QtCore import QCoreApplication, QMimeData, QObject, Property, QProcess, QRect, QStandardPaths, Qt, QTimer, SIGNAL, Signal, Slot
from PySide6.QtGui import QGuiApplication, QRegion, QWindow

from desktop_catalog import normalize_uri
from desktop_preferences import DesktopVisibilityPreference
from file_clipboard_formats import DESKTOP_COPY, URI_LIST, desktop_binding, set_desktop_items, uri_payload
from file_locations import location_text
from filename_jump import find_name_prefix


def desktop_message(source):
    return QCoreApplication.translate('DesktopItemsWindow', source) if source else ''


class DesktopItems(QObject):
    changed = Signal()

    def __init__(self, desktop, appearance):
        super().__init__(desktop)
        self.desktop = desktop
        self.appearance = appearance
        self.order = appearance.desktopItemOrder
        self.scan_retired = False
        self.preference = DesktopVisibilityPreference(self, 'items', editable=True)
        self.preference.changed.connect(self.preference_changed)
        self.path = QStandardPaths.writableLocation(QStandardPaths.DesktopLocation)
        self.items = {}
        self.generation = 0
        self.error = ''
        self.process = None
        self.complete = False
        self.rescan = QTimer(self, singleShot=True)
        self.rescan.timeout.connect(self.retry)
        self.deadline = QTimer(self, interval=5000, singleShot=True)
        self.deadline.timeout.connect(self.stop_scan)
        self.appearance.changed.connect(self.order_changed)
        QCoreApplication.instance().aboutToQuit.connect(self.close)
        self.preference_changed()

    @Property('QVariantList', notify=changed)
    def rows(self):
        rows = []
        for uri, item in self.items.items():
            identity = item['identity']
            # Keep inode-sized values exact when the model crosses into QML.
            key = f"{identity['dev']}:{identity['ino']}"
            rows.append(dict(uri=uri, name=item['name'], folder=item['folder'], identity=key))
        counts = Counter(row['identity'] for row in rows)
        for row in rows:
            row['unique_identity'] = counts[row['identity']] == 1
        return rows

    @Property(str, notify=changed)
    def message(self):
        return desktop_message(self.error)

    @Property(bool, notify=changed)
    def hasContent(self):
        return bool(self.items or self.error)

    @Property(str, notify=changed)
    def revision(self):
        return str(self.generation)

    @Slot(str, int, bool, result=int)
    def findNamePrefix(self, prefix, current, include_current):
        return find_name_prefix(tuple(self.items.values()), prefix, current, include_current)

    def preference_changed(self):
        if self.preference.shown and Path(self.path).is_absolute() and Path(self.path) != Path.home():
            self.refresh()
        else:
            self.rescan.stop()
            # Icons can be enabled again before the killed reader emits finished.
            self.scan_retired = True
            self.stop_scan()
            self.complete = True
            self.publish({}, '')
            if self.desktop.contentOpen.item_origin == 'desktop':
                self.desktop.contentOpen.cancel()

    def order_changed(self):
        order = self.appearance.desktopItemOrder
        if order == self.order:
            return
        self.order = order
        if not self.preference.shown:
            return
        self.rescan.stop()
        if self.process:
            self.scan_retired = True
            self.stop_scan()
        else:
            self.preference_changed()

    def stop_scan(self):
        if self.process:
            self.process.kill()

    def close(self):
        self.rescan.stop()
        self.deadline.stop()
        process, self.process = self.process, None
        if process:
            process.kill()
            process.waitForFinished(1000)

    def retry(self):
        if not self.process:
            self.refresh()
        elif self.complete and not self.scan_retired and self.preference.shown:
            # Only a polling reply arms rescan while a reader is still running.
            self.complete = False
            self.deadline.start()
            if self.process.write(b'\n') != 1:
                self.stop_scan()

    def refresh(self):
        if self.process:
            return
        self.rescan.stop()
        process = QProcess(self)
        process.readyReadStandardOutput.connect(lambda: self.receive(process))
        process.finished.connect(lambda code, status: self.finish(process, code == 0 and status == QProcess.NormalExit))
        process.errorOccurred.connect(lambda error: self.finish(process, False) if error == QProcess.FailedToStart else None)
        self.process = process
        self.complete = False
        self.scan_retired = False
        self.deadline.start()
        worker = Path(__file__).resolve().parents[1]/'scripts/desktop_items_scan.py'
        process.start(sys.executable, [str(worker), str(os.getpid()), self.path, self.order, '--poll'])

    def receive(self, process):
        if process is not self.process or self.complete or self.scan_retired or not self.preference.shown:
            return
        if process.bytesAvailable() > 1024 * 1024:
            process.kill()
            return
        if not process.canReadLine():
            return
        data = bytes(process.readLine())
        self.deadline.stop()
        self.complete = True
        try:
            result = json.loads(data)
            items = {row['uri']: row for row in result['rows']}
            message = result['message']
            if result.get('watch_mode') == 'poll':
                self.rescan.start(2500)
        except (KeyError, TypeError, ValueError):
            self.stop_scan()
            items = {}
            message = 'Could not read the desktop folder.'
        self.publish(items, message)

    def finish(self, process, changed):
        if process is not self.process:
            return
        self.receive(process)
        self.deadline.stop()
        self.process = None
        process.deleteLater()
        if self.preference.shown:
            if self.scan_retired:
                self.rescan.start(0)
                return
            if not self.complete:
                self.publish({}, 'Could not read the desktop folder.')
            if not self.rescan.isActive():
                self.rescan.start(200 if changed else 2500)

    def publish(self, items, message):
        changed = items != self.items or tuple(items) != tuple(self.items)
        if changed or message != self.error:
            if changed:
                self.generation += 1
            self.items, self.error = items, message
            self.changed.emit()

    @Slot(str, str)
    def open(self, uri, receipt):
        if receipt:
            self.choose(uri)

    @Slot(str, QObject)
    def openAccessible(self, uri, window):
        if self.desktop.panelRootFocused(window):
            self.choose(uri)

    @Slot(str, QObject, QObject, str, bool, result=bool)
    def openMenuItem(self, uri, popup, item, receipt, reveal):
        if (not self.preference.shown or uri not in self.items
                or not self.desktop.menu_input_current(popup, item, receipt)):
            return False
        generation = self.generation

        def open_selection():
            if self.desktop.ready and self.generation == generation:
                self.choose(uri, reveal=reveal)

        # Let the desktop popup finish closing before the confirmation maps.
        return bool(QObject.connect(popup, SIGNAL('closed()'), self,
                                     lambda: QTimer.singleShot(0, self, open_selection),
                                     Qt.SingleShotConnection))

    @Slot('QVariantList', QObject, str, str, result=str)
    def copyItems(self, uris, window, kind, receipt):
        if not receipt or receipt != self.desktop.captureInput() or not self.desktop.panelRootFocused(window):
            return ''
        return self.copy_value(uris, kind)

    @Slot('QVariantList', QObject, QObject, str, str, result=str)
    def copyMenuItems(self, uris, popup, item, kind, receipt):
        if not self.desktop.menu_input_current(popup, item, receipt):
            return ''
        return self.copy_value(uris, kind)

    def transfer_items(self, uris, *, include_target=False):
        if not self.preference.shown or not uris or len(set(uris)) != len(uris):
            return []
        result = []
        for uri in uris:
            entry = self.items.get(uri)
            if entry is None:
                return []
            _, path = normalize_uri(uri)
            if path is None:
                return []
            item = dict(source=path, source_identity=entry['identity'])
            if include_target:
                item['target_identity'] = entry['target_identity']
            result.append(item)
        return result

    def copy_value(self, uris, kind):
        if kind not in ('file', 'cut', 'path', 'url'):
            return ''
        try:
            items = self.transfer_items(uris)
            if not items:
                return ''
            clipboard = QGuiApplication.clipboard()
            if kind in ('file', 'cut'):
                offer = QMimeData()
                cut = kind == 'cut'
                set_desktop_items(offer, items, cut=cut)
                clipboard.setMimeData(offer)
                if len(items) == 1:
                    return desktop_message('Cut 1 item.' if cut else 'Copied 1 item.')
                message = 'Cut {count} items.' if cut else 'Copied {count} items.'
            else:
                urls = kind == 'url'
                clipboard.setText(location_text([item['source'] for item in items], urls))
                if len(items) == 1:
                    return desktop_message('Copied URL.' if urls else 'Copied path.')
                message = 'Copied {count} URLs.' if urls else 'Copied {count} paths.'
        except ValueError as error:
            return desktop_message(str(error))
        return desktop_message(message).format(count=len(items))

    @Slot('QVariantList', str, result='QVariantMap')
    def dragPayload(self, uris, revision):
        if revision != self.revision:
            return {}
        try:
            items = self.transfer_items(uris, include_target=True)
            if not items:
                return {}
            return {URI_LIST: uri_payload(items).decode('ascii'),
                    DESKTOP_COPY: desktop_binding(items).decode('ascii')}
        except ValueError:
            return {}

    def choose(self, uri, *, reveal=False):
        item = self.items.get(uri)
        if not self.preference.shown or not item:
            return False
        source = {key: item[key] for key in ('uri', 'identity', 'target_identity')}
        return self.desktop.contentOpen.open_local_item(source, origin='desktop', reveal=reveal)

    @Slot(QObject, int, int, int, int)
    def setInputRegion(self, window, x, y, width, height):
        if isinstance(window, QWindow):
            # A nonempty rectangle outside the surface yields an empty Wayland
            # input area. An empty Qt mask would yield the entire surface.
            area = QRect(x, y, width, height) if width > 0 and height > 0 else QRect(-1, -1, 1, 1)
            window.setMask(QRegion(area))
