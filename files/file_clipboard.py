"""Read and write standard lists of local file URIs."""
from pathlib import Path

from PySide6.QtCore import QMimeData, QObject, Property, Signal
from PySide6.QtGui import QGuiApplication

from desktop_catalog import normalize_uri


URI_LIST = 'text/uri-list'
MAX_FILES = 4096
MAX_BYTES = 4 * 1024 * 1024


class FileOffer(QMimeData):
    def __init__(self, payload, items):
        super().__init__()
        self.setData(URI_LIST, payload)
        self.items = items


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
        return bool(offer and offer.hasFormat(URI_LIST))

    @staticmethod
    def offer_payload(items):
        payload = ''.join(Path(item['source']).as_uri() + '\r\n' for item in items).encode('ascii')
        if len(payload) > MAX_BYTES:
            raise ValueError('The list of copied file paths is too large.')
        return payload

    def copy(self, items):
        self.clipboard.setMimeData(FileOffer(self.offer_payload(items), items))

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

    def items(self):
        offer = self.clipboard.mimeData()
        if not offer or not offer.hasFormat(URI_LIST):
            raise ValueError('The clipboard does not contain files.')
        if self.clipboard.ownsClipboard() and isinstance(offer, FileOffer):
            return offer.items
        return self.parse_items(bytes(offer.data(URI_LIST)), 'clipboard')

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
