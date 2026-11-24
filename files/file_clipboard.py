"""Share local files and their locations through the clipboard."""
from dataclasses import dataclass
import os
from pathlib import Path

from PySide6.QtCore import QMimeData, QObject, Property, Signal
from PySide6.QtGui import QGuiApplication

from desktop_catalog import parse_local_uri_list


URI_LIST = 'text/uri-list'
GNOME_FILES = 'x-special/gnome-copied-files'
MAX_FILES = 4096
MAX_BYTES = 4 * 1024 * 1024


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
        action = b'cut' if operation == 'move' else b'copy'
        gnome_payload = b'\n'.join([action, *payload.splitlines()])
        if len(gnome_payload) > MAX_BYTES:
            raise ValueError('The list of file paths is too large.')
        self.setData(URI_LIST, payload)
        self.setData(GNOME_FILES, gnome_payload)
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

    @staticmethod
    def offer_payload(items):
        payload = ''.join(Path(item['source']).as_uri() + '\r\n' for item in items).encode('ascii')
        if len(payload) > MAX_BYTES:
            raise ValueError('The list of copied file paths is too large.')
        return payload

    def publish_files(self, items, operation):
        self.clipboard.setMimeData(FileOffer(self.offer_payload(items), items, operation))

    def publish_locations(self, paths, urls):
        if len(paths) > MAX_FILES:
            raise ValueError(f'Select at most {MAX_FILES} items per batch.')
        if urls:
            lines = [Path(path).as_uri() for path in paths]
        else:
            error = 'Copy the URL for paths with line breaks or non-UTF-8 bytes.'
            try:
                lines = [os.fsencode(path).decode('utf-8') for path in paths]
            except UnicodeDecodeError as cause:
                raise ValueError(error) from cause
            if any('\n' in line or '\r' in line for line in lines):
                raise ValueError(error)
        text = '\n'.join(lines)
        if len(text.encode('utf-8')) > MAX_BYTES:
            raise ValueError('The list of copied locations is too large.')
        self.clipboard.setText(text)

    def reserve_move(self, offer, items):
        if self.clipboard.mimeData() is not offer:
            raise ValueError('The clipboard changed. Try pasting again.')
        if not (self.clipboard.ownsClipboard() and isinstance(offer, FileOffer)):
            # Claim the external cut while the invoking window still has focus.
            # The queue can consume it without clearing a later owner's offer.
            offer = FileOffer(self.offer_payload(items), items, 'move')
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
        payload = self.offer_payload(items)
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
        if offer.hasFormat(GNOME_FILES):
            payload = bytes(offer.data(GNOME_FILES))
            if len(payload) > MAX_BYTES:
                raise ValueError('The clipboard file list is too large.')
            action, _, uris = payload.partition(b'\n')
            if action not in (b'cut', b'copy'):
                raise ValueError('The clipboard file action is invalid.')
            return ('move' if action == b'cut' else 'copy'), self.parse_items(uris, 'clipboard'), offer
        if offer.hasFormat(URI_LIST):
            return 'copy', self.parse_items(bytes(offer.data(URI_LIST)), 'clipboard'), offer
        raise ValueError('The clipboard does not contain files.')

    @staticmethod
    def parse_items(payload, source):
        paths = parse_local_uri_list(payload, source, max_bytes=MAX_BYTES, max_items=MAX_FILES)
        return [dict(source=path) for path in paths]
