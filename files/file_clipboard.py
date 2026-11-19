"""Read and write standard lists of local file URIs."""
from pathlib import Path

from PySide6.QtCore import QMimeData, QObject, Property, Signal
from PySide6.QtGui import QGuiApplication

from desktop_catalog import normalize_uri


URI_LIST = 'text/uri-list'
GNOME_FILES = 'x-special/gnome-copied-files'
MAX_FILES = 4096
MAX_BYTES = 4 * 1024 * 1024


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

    def begin_drag(self, source, items):
        if self.drag_offer is not None:
            return ''
        payload = self.offer_payload(items)
        self.drag_offer = (source, payload, items)
        return payload.decode('ascii')

    def end_drag(self, source):
        if self.drag_offer is not None and self.drag_offer[0] is source:
            self.drag_offer = None

    def drop_items(self, payload):
        if self.drag_offer is not None and self.drag_offer[1] == payload:
            return self.drag_offer[2]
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
        if not payload:
            raise ValueError(f'The {source} did not provide a file list.')
        if len(payload) > MAX_BYTES:
            raise ValueError(f'The {source} file list is too large.')
        paths = {}
        for line in payload.splitlines():
            if not line or line.startswith(b'#'):
                continue
            try:
                _, path = normalize_uri(line.decode('utf-8'))
            except ValueError:
                path = None
            if not path or not Path(path).name or any(part in ('.', '..') for part in path.split('/')):
                raise ValueError(f'The {source} must contain only local file locations.')
            paths.setdefault(str(Path(path)), None)
            if len(paths) > MAX_FILES:
                raise ValueError(f'Paste at most {MAX_FILES} files at a time.')
        if not paths:
            raise ValueError(f'The {source} did not provide a file list.')
        return [dict(source=path) for path in paths]
