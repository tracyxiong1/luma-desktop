"""In-memory plain-text pagination shared by the Notes preview and PDF export."""
import secrets
import weakref

from PySide6.QtCore import QBuffer, QIODevice, QMarginsF, QObject, QPointF, QSizeF, Qt, Slot
from PySide6.QtGui import (QFont, QGuiApplication, QImage, QPageLayout, QPageSize, QPainter,
                           QPdfWriter, QTextDocument, QTextOption)
from PySide6.QtQuick import QQuickImageProvider
import shiboken6

from note_pdf_text import restore_cjk_text


PAPERS = {'A4': QPageSize.A4, 'Letter': QPageSize.Letter}
DPI = 144
MARGIN = 3 * DPI // 4  # Three quarters of an inch on each side.
MAX_BYTES = 256 * 1024
MAX_LINE = 8192
MAX_PAGES = 96
MAX_PDF_BYTES = 16 * 1024 * 1024
TOO_LARGE = 'The note is too large to print. Try a shorter note.'
LONG_LINE = 'A line is too long to print. Add line breaks and try again.'
PREVIEW_ERROR = 'Could not prepare the print preview. Try again.'
PDF_ERROR = 'Could not create the PDF. Try again.'
EXPIRED = 'Reopen the print preview and try again.'


class _Images(QQuickImageProvider):
    def __init__(self, owner):
        super().__init__(QQuickImageProvider.Image)
        self._owner = weakref.ref(owner)

    def requestImage(self, key, size, requested):
        owner = self._owner()
        image = QImage()
        if key and owner is not None and shiboken6.isValid(owner) and key == owner._key:
            image = QImage(owner._image)
            if requested is not None and 0 < requested.width() < image.width():
                image = image.scaledToWidth(requested.width(), Qt.SmoothTransformation)
        if size is not None:
            size.setWidth(image.width())
            size.setHeight(image.height())
        return image


def _layout(text, paper):
    if not isinstance(QGuiApplication.instance(), QGuiApplication):
        raise ValueError(PREVIEW_ERROR)
    if not isinstance(text, str) or '\0' in text:
        raise ValueError('Use plain text without null characters.')
    if len(text) > MAX_BYTES or len(text.encode('utf-8')) > MAX_BYTES:
        raise ValueError(TOO_LARGE)
    # Bound work before Qt creates a block for every paragraph. Even at
    # one line per font em neither paper can fit 64 rows per page.
    paragraphs = text.replace('\r\n', '\n').replace('\r', '\n').replace('\u2029', '\n')
    if paragraphs.count('\n') >= 64 * MAX_PAGES:
        raise ValueError(TOO_LARGE)
    if any(len(line) > MAX_LINE for line in paragraphs.split('\n')):
        raise ValueError(LONG_LINE)

    size = paper.sizePixels(DPI)
    width, height = size.width() - 2 * MARGIN, size.height() - 2 * MARGIN
    document = QTextDocument()
    document.setUndoRedoEnabled(False)
    document.setDocumentMargin(0)
    document.setUseDesignMetrics(True)
    font = QGuiApplication.font()
    # Qt maps Inter's contextual colon between digits to U+E092 in PDFs.
    # Disable the alternate only on the print layout's own font copy.
    font.setFeature(QFont.Tag.fromString('calt'), 0)
    font.setPixelSize(12 * DPI // 72)
    document.setDefaultFont(font)
    option = document.defaultTextOption()
    option.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
    document.setDefaultTextOption(option)
    document.setPageSize(QSizeF(width, height))
    document.setPlainText(text)
    # A final line break also creates an empty editor block. Don't let
    # that cursor position add a blank sheet to a full last page.
    if document.pageCount() > MAX_PAGES + 1:
        raise ValueError(TOO_LARGE)

    # A clipped drawContents can still emit the next page's first line in
    # PDF text extraction. Paint each laid-out line exactly once instead.
    pages = [[]]
    block = document.begin()
    while block.isValid():
        if block == document.lastBlock() and not block.text():
            break
        layout = block.layout()
        origin = layout.position()
        for index in range(layout.lineCount()):
            line = layout.lineAt(index)
            page = int((origin.y() + line.y()) // height)
            if page >= MAX_PAGES:
                raise ValueError(TOO_LARGE)
            if line.naturalTextWidth() > width + 1:
                raise ValueError(LONG_LINE)
            while len(pages) <= page:
                pages.append([])
            # Keep Qt's document offset for the text map of a single-page export.
            pages[page].append((line, origin + QPointF(MARGIN, MARGIN - page * height),
                                block.position() + line.textStart()))
        block = block.next()
    return document, pages


class NotePrint(QObject):
    def __init__(self, parent):
        super().__init__(parent)
        self.clear()

    def provider(self):
        return _Images(self)

    def _forget_image(self):
        self._key = ''
        self._image = None

    @Slot()
    def clear(self):
        self._forget_image()
        self._pages = []
        self._document = self._paper = self._text = None
        self._preview_id = self._generation = ''
        self._output = None

    @property
    def generation(self):
        return self._generation

    def matches(self, text):
        return bool(self._generation) and text == self._text

    @Slot(str, str, result='QVariantMap')
    def prepare(self, text, paper):
        self.clear()
        if not isinstance(paper, str) or paper not in PAPERS:
            return dict(error='Choose A4 or Letter paper.')
        try:
            sheet = QPageSize(PAPERS[paper])
            # QTextLine objects are valid only while their document is alive.
            self._document, self._pages = _layout(text, sheet)
        except (MemoryError, RuntimeError, UnicodeError):
            return dict(error=PREVIEW_ERROR)
        except ValueError as error:
            return dict(error=str(error))
        self._text, self._paper = text, sheet
        self._preview_id = self._generation = secrets.token_hex(16)
        self._output = -1
        return dict(pages=len(self._pages))

    @Slot(int, result=bool)
    def selectOutput(self, index):
        # Changing the export invalidates any prior replace confirmation,
        # but leaves the displayed page and its image URL untouched.
        if not self._pages or type(index) is not int or not -1 <= index < len(self._pages):
            self._generation = ''
            self._output = None
            return False
        if index != self._output:
            self._generation = secrets.token_hex(16)
            self._output = index
        return True

    def _paint(self, painter, index):
        painter.setPen(Qt.black)
        for line, position, _ in self._pages[index]:
            line.draw(painter, position)

    @Slot(int, result=str)
    def pageImage(self, index):
        if type(index) is not int or not 0 <= index < len(self._pages):
            self._forget_image()
            return ''
        key = f'{self._preview_id}/{index}'
        if self._key != key:
            self._forget_image()
            try:
                image = QImage(self._paper.sizePixels(DPI), QImage.Format_RGB32)
                if image.isNull():
                    return ''
                image.fill(Qt.white)
                painter = QPainter(image)
                if not painter.isActive():
                    return ''
                try:
                    self._paint(painter, index)
                finally:
                    finished = painter.end()
            except (MemoryError, RuntimeError):
                return ''
            if not finished:
                return ''
            self._key, self._image = key, image
        return 'image://note-print/' + key

    def pdf_bytes(self):
        if not self._generation:
            raise ValueError(EXPIRED)
        try:
            buffer = QBuffer()
            if not buffer.open(QIODevice.WriteOnly):
                raise ValueError(PDF_ERROR)
            writer = QPdfWriter(buffer)
            writer.setCreator('Luma Notes')
            writer.setResolution(DPI)
            if not writer.setPageLayout(QPageLayout(self._paper, QPageLayout.Portrait, QMarginsF())):
                raise ValueError(PDF_ERROR)
            painter = QPainter(writer)
            if not painter.isActive():
                raise ValueError(PDF_ERROR)
            try:
                pages = range(len(self._pages)) if self._output == -1 else (self._output,)
                for offset, index in enumerate(pages):
                    if offset and not writer.newPage():
                        raise ValueError(PDF_ERROR)
                    self._paint(painter, index)
                    if buffer.size() > MAX_PDF_BYTES:
                        raise ValueError(TOO_LARGE)
            finally:
                finished = painter.end()
            if not finished:
                raise ValueError(PDF_ERROR)
            if buffer.size() > MAX_PDF_BYTES:
                raise ValueError(TOO_LARGE)
            data = bytes(buffer.data())
            if not data.startswith(b'%PDF-') or not data.rstrip().endswith(b'%%EOF'):
                raise ValueError(PDF_ERROR)
            return restore_cjk_text(data, self._document, [self._pages[i] for i in pages])
        except (MemoryError, RuntimeError):
            raise ValueError(PDF_ERROR) from None
