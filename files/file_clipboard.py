"""Share local files and their locations through the clipboard."""
from dataclasses import dataclass

from PySide6.QtCore import QMimeData, QObject, Property, Signal
from PySide6.QtGui import QGuiApplication

from desktop_catalog import parse_local_uri_list
from file_clipboard_formats import (DESKTOP_COPY, DESKTOP_CUT, GNOME_FILES, KDE_CUT_SELECTION,
                                    MAX_BYTES, MAX_FILES, URI_LIST, bind_desktop_item, desktop_binding,
                                    set_file_formats, uri_payload)
from file_locations import location_text


@dataclass(frozen=True)
class FileDrag:
    owner: QObject
    origin: QObject
    directory_identity: dict
    payload: bytes
    items: list
    operation: str


class FileOffer(QMimeData):
    def __init__(self, payload, items, operation):
        super().__init__()
        set_file_formats(self, payload, operation)
        self.items = items
        self.operation = operation
        self.move_pending = False
        self.move_consumed = False


class FileClipboard(QObject):
    changed = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self.clipboard = QGuiApplication.clipboard()
        self.clipboard.dataChanged.connect(self.changed)
        self.drag_offer = None

    @Property(bool, notify=changed)
    def available(self):
        offer = self.clipboard.mimeData()
        if isinstance(offer, FileOffer) and (offer.move_pending or offer.move_consumed):
            return False
        return bool(offer and (offer.hasFormat(URI_LIST) or offer.hasFormat(GNOME_FILES)))

    def publish_files(self, items, operation):
        self.clipboard.setMimeData(FileOffer(uri_payload(items), items, operation))

    def publish_locations(self, paths, urls):
        if len(paths) > MAX_FILES:
            raise ValueError(f'Select at most {MAX_FILES} items per batch.')
        text = location_text(paths, urls)
        if len(text.encode('utf-8')) > MAX_BYTES:
            raise ValueError('The list of copied locations is too large.')
        self.clipboard.setText(text)

    def reserve_move(self, offer, items, operation):
        if self.clipboard.mimeData() is not offer:
            raise ValueError('The clipboard changed. Try pasting again.')
        if not (self.clipboard.ownsClipboard() and isinstance(offer, FileOffer)):
            # Claim the offer before focus changes. Move Here may be rejected
            # (e.g. same folder), so never silently turn a copy into a cut.
            binding = DESKTOP_COPY if operation == 'copy' else DESKTOP_CUT
            desktop_item = offer.hasFormat(binding)
            offer = FileOffer(uri_payload(items), items, operation)
            if desktop_item:
                offer.setData(binding, desktop_binding(items))
            offer.move_pending = True
            self.clipboard.setMimeData(offer)
        else:
            offer.move_pending = True
        self.changed.emit()
        return offer

    def finish_move_admission(self, offer, accepted):
        if self.clipboard.mimeData() is not offer or not self.clipboard.ownsClipboard():
            return
        offer.move_pending = False
        if accepted:
            offer.move_consumed = True
            self.clipboard.clear()
        self.changed.emit()

    def begin_drag(self, owner, origin, directory_identity, items, operation):
        if self.drag_offer is not None:
            return ''
        payload = uri_payload(items)
        self.drag_offer = FileDrag(owner, origin, directory_identity, payload, items, operation)
        return payload.decode('ascii')

    def end_drag(self, owner):
        if self.drag_offer is not None and self.drag_offer.owner is owner:
            self.drag_offer = None

    def drop_items(self, payload):
        if self.drag_offer is not None and self.drag_offer.payload == payload:
            return self.drag_offer.items
        return self.parse_items(payload, 'drop')

    def copy_image(self, png):
        offer = QMimeData()
        offer.setData('image/png', png)
        self.clipboard.setMimeData(offer)

    def read(self):
        offer = self.clipboard.mimeData()
        if not offer:
            raise ValueError('The clipboard does not contain files.')
        if self.clipboard.ownsClipboard() and isinstance(offer, FileOffer):
            if offer.move_pending:
                raise ValueError('The cut files are already being queued.')
            if offer.move_consumed:
                raise ValueError('The cut files have already been queued.')
            return offer.operation, offer.items, offer
        has_gnome_action = offer.hasFormat(GNOME_FILES)
        if has_gnome_action:
            payload = bytes(offer.data(GNOME_FILES))
            if len(payload) > MAX_BYTES:
                raise ValueError('The clipboard file list is too large.')
            action, _, uris = payload.partition(b'\n')
            if action not in (b'cut', b'copy'):
                raise ValueError('The clipboard file action is invalid.')
            operation, items = ('move' if action == b'cut' else 'copy'), self.parse_items(uris, 'clipboard')
        elif offer.hasFormat(URI_LIST):
            operation, items = 'copy', self.parse_items(bytes(offer.data(URI_LIST)), 'clipboard')
        else:
            raise ValueError('The clipboard does not contain files.')
        if offer.hasFormat(KDE_CUT_SELECTION):
            marker = bytes(offer.data(KDE_CUT_SELECTION))
            if marker not in (b'0', b'1'):
                raise ValueError('The clipboard file action is invalid.')
            kde_action = 'move' if marker == b'1' else 'copy'
            if has_gnome_action and operation != kde_action:
                raise ValueError('The clipboard file actions do not match.')
            operation = kde_action
        if offer.hasFormat(DESKTOP_CUT):
            items = bind_desktop_item(bytes(offer.data(DESKTOP_CUT)), operation, items, cut=True)
        elif offer.hasFormat(DESKTOP_COPY):
            items = bind_desktop_item(bytes(offer.data(DESKTOP_COPY)), operation, items)
        return operation, items, offer

    @staticmethod
    def parse_items(payload, source):
        paths = parse_local_uri_list(payload, source, max_bytes=MAX_BYTES, max_items=MAX_FILES)
        return [dict(source=path) for path in paths]
