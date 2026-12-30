"""Native preview state and bounded image delivery; original files stay in workers."""
import base64
import hashlib
import json
import math
import os
import struct

from PySide6.QtCore import QCoreApplication,QObject,Property,QProcess,QRegularExpression,Qt,QTimer,Signal,Slot
from PySide6.QtGui import QImage
from PySide6.QtQuick import QQuickImageProvider
from preview_worker import (CLIPBOARD_PNG_BYTES, MAX_ANIMATION_EDGE, MAX_ANIMATION_FRAMES,
                            MAX_ANIMATION_PNG_BYTES, MAX_FRAME_DELAY, MAX_MATCHES, MAX_MATCH_RECTS, MAX_RENDER,
                            MAX_OUTLINE_DEPTH, MAX_OUTLINE_ENTRIES, MAX_OUTLINE_TITLE, MAX_PAGE_LINKS, MIN_FRAME_DELAY, TEXT_CHARS,
                            start_preview_worker, valid_page_label, valid_pdf_password, valid_query)
from scan import display


class Images(QQuickImageProvider):
    def __init__(self):
        super().__init__(QQuickImageProvider.Image)
        self.image=QImage();self.key=''

    def requestImage(self,key,size,requested):
        image=self.image if key==self.key else QImage()
        if size is not None:size.setWidth(image.width());size.setHeight(image.height())
        return image


class Preview(QObject):
    image_provider = 'preview'
    changed=Signal()
    imageChanged=Signal()
    settled=Signal()
    findChanged = Signal()
    outlineChanged = Signal()
    pageLabelLookupChanged = Signal()
    pageLabelLookupFinished = Signal(bool, str)
    pdfPageTextChanged = Signal()
    fileNavigationChanged = Signal()

    def __init__(self,browser,clipboard):
        super().__init__(browser);self.browser=browser;self.clipboard=clipboard;self.provider=Images()
        self._opened=False;self._process=None;self._workers=set();self._generation=0;self._watchdogs={}
        self._result={};self._name='';self._source=None;self._signature=None
        self._copying=False;self._copy_message=''
        self._kind_hint='';self._pages_hint=0
        self._view_key = None
        self._view_revision = 0
        self._find_worker = None
        self._find_query = ''
        self._target_identity = None
        self._pdf_password = None
        self._password_needed = False
        self._find_matches = []
        self._find_index = -1
        self._find_limited = False
        self._find_error = ''
        self._find_scope = 0
        self._find_revision = 0
        self._outline_worker = None
        self._outline = {}
        self._page_label_worker = None
        self._pdf_text_worker = None
        self._pdf_page_text = {}
        self._page=0;self._width=1024;self._height=768;self._image_url='';self.closing=False
        self._fit_pdf_width = False
        self._resize=QTimer(self);self._resize.setSingleShot(True);self._resize.setInterval(100);self._resize.timeout.connect(self.refresh)
        self._animation_timer = QTimer(self)
        self._animation_timer.setSingleShot(True)
        self._animation_timer.setTimerType(Qt.PreciseTimer)
        self._animation_timer.timeout.connect(self.advanceAnimation)
        self._animation_worker = None
        self._animation_frames = []
        self._animation_index = 0
        self._animation_repeats = 0
        self._animation_passes = 0
        self._animation_finished = False
        self._animation_message = ''
        self._frame_revision = 0
        browser.changed.connect(self.selection_changed)
        browser.changed.connect(self.fileNavigationChanged)
        if clipboard is not None:clipboard.changed.connect(self.cancelCopy)

    @Property(bool,notify=changed)
    def opened(self):return self._opened
    @Property(bool,notify=changed)
    def busy(self):return (self._process is not None and not self._copying) or self._resize.isActive()
    @Property(str,notify=changed)
    def name(self):return self._name
    @Property(str,notify=changed)
    def kind(self):return self._result.get('kind',self._kind_hint)
    @Property(str,notify=changed)
    def status(self):return 'loading'if self.busy else self._result.get('status','')
    @Property(bool, notify=changed)
    def passwordRequired(self):return self._password_needed
    @Property(bool, notify=changed)
    def canZoom(self):
        # An additional zoom request can replace an in-flight render of the bound target.
        return (self._opened and self._target_identity is not None
                and self._result.get('status', 'ready') == 'ready')

    @Property(bool, notify=changed)
    def canTurnPage(self):
        # The established page count and target survive a resize or zoom render.
        return (self._opened and self._target_identity is not None and not self.passwordRequired
                and not self._result.get('target_changed')
                and (self.pages > 1 or self.kind == 'pdf' and self.pages == 1))

    @Property(bool, notify=changed)
    def canOpenWith(self):
        return bool(self._opened and not self.busy and self._result.get('source_identity')
                    and self._result.get('target_identity') and not self._result.get('target_changed'))
    @Property(str,notify=changed)
    def message(self):return display(self._animation_message or self._copy_message or self._result.get('message',''))
    @Property(str, notify=changed)
    def copyNotice(self):
        return '' if self._copying else display(self._copy_message)

    @Property(bool,notify=changed)
    def canCopyImage(self):
        return (self.clipboard is not None and self._opened and not self._copying
                and self.kind == 'image' and self.status == 'ready' and bool(self._result.get('target_identity')))
    @Property(str,notify=changed)
    def text(self):return self._result.get('text','')
    @Property(str,notify=imageChanged)
    def imageUrl(self):return self._image_url
    @Property(bool, notify=changed)
    def canPlayAnimation(self):return self.status == 'ready' and self._result.get('animated') is True
    @Property(bool, notify=changed)
    def animationPlaying(self):return self._animation_timer.isActive()
    @Property(bool, notify=changed)
    def animationLoading(self):return self._animation_worker is not None
    @Property(int, notify=changed)
    def viewRevision(self):return self._view_revision
    @Property(int,notify=changed)
    def page(self):return self._page+1
    @Property(int,notify=changed)
    def pages(self):return self._result.get('pages',self._pages_hint)
    @Property(str, notify=changed)
    def pageLabel(self):
        label = self._result.get('page_label', '')
        return label if valid_page_label(label) else ''

    @Property(bool, notify=changed)
    def hasPageLabels(self):
        return self._result.get('has_page_labels') is True

    @Property(bool, notify=pageLabelLookupChanged)
    def pageLabelLookupBusy(self):
        return self._page_label_worker is not None

    @Property('QVariantMap', notify=pdfPageTextChanged)
    def pdfPageTextView(self):
        busy = self._pdf_text_worker is not None
        can_recognize = self._pdf_page_text.get('can_recognize', False)
        return dict(busy=busy, text=self._pdf_page_text.get('text', ''),
                    message=self._pdf_page_text.get('message', ''), limited=self._pdf_page_text.get('limited', False),
                    canRecognize=can_recognize, recognizing=busy and can_recognize,
                    recognized=self._pdf_page_text.get('recognized', False))

    @Property(str,notify=changed)
    def details(self):
        value=self._result
        if value.get('kind') == 'pdf':
            return QCoreApplication.translate('FilePreviewPanel', 'Page {page} of {pages}').format(
                page=self.page, pages=self.pages)
        if value.get('kind')=='image':return f"{value.get('width',0)} × {value.get('height',0)} · {value.get('format','').upper()}"
        if value.get('kind') == 'text':
            suffix = ' · ' + QCoreApplication.translate('FilePreviewPanel', 'Limited preview') if value.get('truncated') else ''
            return value.get('encoding', '') + suffix
        return ''

    @Property(int, notify=findChanged)
    def findScope(self):
        return self._find_scope

    @Property('QVariantMap', notify=findChanged)
    def findView(self):
        return dict(busy=self._find_worker is not None, count=len(self._find_matches), index=self._find_index + 1,
                    match=self._find_matches[self._find_index] if self._find_index >= 0 else {},
                    limited=self._find_limited, searched=bool(self._find_query), error=self._find_error,
                    revision=self._find_revision)

    @Property('QVariantMap', notify=outlineChanged)
    def outlineView(self):
        return dict(busy=self._outline_worker is not None, entries=self._outline.get('entries', []),
                    limited=self._outline.get('limited', False), error=self._outline.get('error', ''))

    @Property('QVariantList', notify=changed)
    def pageLinks(self):
        return self._result.get('page_links', [])

    @Slot('QVariantMap', result='QVariantMap')
    def destinationPosition(self, location):
        frame = self._result.get('page_frame')
        if not isinstance(frame, list) or len(frame) != 5:
            return {}
        left, bottom, right, top, rotation = frame
        if not all(math.isfinite(value) for value in frame) or right <= left or top <= bottom:
            return {}
        def normalize(x, y):
            fx = None if x is None else max(0, min(1, (x - left) / (right - left)))
            fy = None if y is None else max(0, min(1, (top - y) / (top - bottom)))
            if rotation == 90:
                return (None if fy is None else 1 - fy), fx
            if rotation == 180:
                return (None if fx is None else 1 - fx), (None if fy is None else 1 - fy)
            if rotation == 270:
                return fy, (None if fx is None else 1 - fx)
            return fx, fy

        x, y = normalize(location.get('x'), location.get('y'))
        point = {axis: value for axis, value in (('x', x), ('y', y)) if value is not None}
        if 'right' in location:
            opposite_x, opposite_y = normalize(location['right'], location['bottom'])
            point.update(oppositeX=opposite_x, oppositeY=opposite_y)
        return point

    @property
    def quiet(self):return not self._workers

    @staticmethod
    def can_preview_row(row):
        return not row['directory'] and bool(row.get('_identity'))

    def selected_index(self):
        tab = self.browser.current
        if not tab.selection:
            return -1
        focus = tab.selected_row
        if 0 <= focus < len(tab.rows):
            row = tab.rows[focus]
            if row['_name'] in tab.selection and self.can_preview_row(row):
                return focus
        return next((i for i, row in enumerate(tab.rows)
                     if row['_name'] in tab.selection and self.can_preview_row(row)), -1)

    def selected(self):
        index = self.selected_index()
        return self.browser.current.rows[index] if index >= 0 else None

    def preview_selection(self):
        tab = self.browser.current
        if len(tab.selection) < 2:
            return []
        return [i for i, row in enumerate(tab.rows)
                if row['_name'] in tab.selection and self.can_preview_row(row)]

    @Property(bool, notify=fileNavigationChanged)
    def multipleFiles(self):
        return len(self.preview_selection()) > 1

    @Property(str, notify=fileNavigationChanged)
    def selectionPosition(self):
        selected = self.preview_selection()
        if len(selected) < 2:
            return ''
        return f'{selected.index(self.selected_index()) + 1} / {len(selected)}'

    def adjacent_file(self, direction):
        if self.browser.busy:
            return -1
        current = self.selected_index()
        if current < 0:
            return -1
        # A folder mixed with one file still uses ordinary folder navigation.
        selected = self.preview_selection()
        if len(selected) > 1:
            target = selected.index(current) + direction
            return selected[target] if 0 <= target < len(selected) else -1
        rows = self.browser.current.rows
        stop = len(rows) if direction > 0 else -1
        return next((i for i in range(current + direction, stop, direction) if self.can_preview_row(rows[i])), -1)

    @Property(bool, notify=fileNavigationChanged)
    def canPreviewPrevious(self):
        return self.adjacent_file(-1) >= 0

    @Property(bool, notify=fileNavigationChanged)
    def canPreviewNext(self):
        return self.adjacent_file(1) >= 0

    @staticmethod
    def signature(row):
        link = (row.get('_target_identity'), row['readable']) if row.get('link') else None
        return row['_path'], row.get('_identity'), link

    def same_entry(self, signature):
        return self._signature is not None and signature[:2] == self._signature[:2]

    @Slot()
    def showSelected(self):
        if self.closing:return
        row=self.selected()
        if row is None:return
        self._opened=True;self._page=0;self.refresh()

    @Slot()
    def openWith(self):
        if self.closing or self.browser.busy or not self.canOpenWith:
            return
        row = self.selected()
        if row is None or self.signature(row) != self._signature or row['_identity'] != self._result['source_identity']:
            return
        if self.browser.opener.showPreviewed(row, self._result['target_identity']):
            self.close()

    def selection_changed(self):
        if not self._opened:return
        row=self.selected()
        if row is None:self.close();return
        signature = self.signature(row)
        if self.browser.busy or signature == self._signature:
            return
        if self._target_identity is not None and self.same_entry(signature):
            if not self._result.get('target_changed'):
                self.invalidate_target()
            return
        self._page=0;self.refresh()

    def clear_image(self):
        self._image_url = ''
        self.provider.image = QImage()
        self.provider.key = ''
        self.imageChanged.emit()

    def invalidate_target(self):
        message = ('The PDF changed. Choose Retry to preview the current target.' if self.kind == 'pdf'
                   else 'The image changed. Choose Retry to preview the current target.')
        self.cancel()
        self._generation += 1
        self._page = self._pages_hint = 0
        self._pdf_password = None
        self._password_needed = False
        self._copy_message = ''
        self._view_revision += 1
        self._result = dict(status='error', message=message, target_changed=True)
        self.resetAnimation()
        self.clear_image()
        self.reset_find_scope()
        self.changed.emit()

    def _render_size(self, viewport):
        width, height, fit_pdf_width = viewport
        kind = self.kind
        if kind == 'pdf':
            return width, MAX_RENDER if fit_pdf_width else height
        if kind == 'image':
            return width, height
        # Before detection, a pending PDF may still need the fit mode.
        return viewport

    @Slot(int, int, bool, bool)
    def viewport(self, width, height, fit_pdf_width, sideways_pdf):
        if sideways_pdf:
            # The renderer receives unrotated dimensions. On a short screen the
            # rendered page height becomes the displayed width after rotation.
            width, height, fit_pdf_width = MAX_RENDER if fit_pdf_width else height, width, False
        previous = (self._width, self._height, self._fit_pdf_width)
        current = (max(64, min(MAX_RENDER, width)), max(64, min(MAX_RENDER, height)), fit_pdf_width)
        self._width, self._height, self._fit_pdf_width = current
        if (self._render_size(current) != self._render_size(previous)
                and self._opened and not self._copying and self.kind != 'text' and not self.passwordRequired
                and not self._result.get('target_changed')):
            self.pauseAnimation()
            self._resize.start()
            self.changed.emit()

    def cancel(self):
        self._resize.stop()
        if self._process:
            process,self._process=self._process,None;process.kill()
        self._copying=False

    @Slot()
    def cancelCopy(self):
        if not self._copying:return
        self.cancel()
        self._copy_message='Image copy cancelled.'
        self.changed.emit()

    @Slot()
    def close(self):
        self.cancel();self._opened=False;self._generation+=1;self._result={};self._kind_hint='';self._pages_hint=0
        self.resetAnimation()
        self._target_identity = None
        self.reset_find_scope()
        self._pdf_password = None
        self._password_needed = False
        self._view_key = None
        self._copy_message=''
        self.clear_image();self.changed.emit()

    def shutdown(self):self.closing=True;self.close()

    @Slot(int)
    def stepFile(self,distance):
        if self._opened and distance in (-1, 1):
            target = self.adjacent_file(distance)
            if target >= 0:
                tab = self.browser.current
                if tab.rows[target]['_name'] in tab.selection:
                    self.browser.stepModified(target - tab.selected_row, Qt.ControlModifier.value)
                else:
                    self.browser.select(target)

    @Slot(int)
    def stepPage(self,distance):
        self.goToPage(self.page + distance)

    @Slot(int, result=bool)
    def goToPage(self, page):
        if not self.canTurnPage or self.browser.busy or not 1 <= page <= self.pages:
            return False
        row = self.selected()
        if row is None or self.signature(row) != self._signature:
            return False
        self.open_page(row, page)
        return True

    def open_page(self, row, page):
        if page != self.page:
            self.cancel_page_label_lookup()
            self._page = page - 1
            self.start(row, copy_image=False)

    def current_pdf(self):
        if not self._opened or self.closing or self.browser.busy or self.kind != 'pdf' or not self.pages:
            return None
        row = self.selected()
        if row is not None and self.signature(row) == self._signature:
            return row

    @Slot(str, result=bool)
    def unlockPdf(self, password):
        if (not self._opened or self.busy or self.browser.busy or not self.passwordRequired
                or self._target_identity is None or not valid_pdf_password(password)):
            return False
        row = self.selected()
        if row is None or self.signature(row) != self._signature:
            return False
        self._pdf_password = password
        self.start(row, copy_image=False)
        return True

    def reset_find_scope(self):
        self._find_scope += 1
        self.clearFind()
        self.cancel_page_label_lookup()
        self.clearPdfPageText()
        previous, self._outline = self._outline, {}
        if self._outline_worker is not None:
            self.cancelOutline()
        elif previous:
            self.outlineChanged.emit()

    @Slot()
    def cancelOutline(self):
        worker, self._outline_worker = self._outline_worker, None
        if worker is not None:
            worker.kill()
            self.outlineChanged.emit()

    def cancel_page_label_lookup(self):
        worker, self._page_label_worker = self._page_label_worker, None
        if worker is not None:
            worker.kill()
            self.pageLabelLookupChanged.emit()

    @Slot()
    def clearPdfPageText(self):
        worker, self._pdf_text_worker = self._pdf_text_worker, None
        result, self._pdf_page_text = self._pdf_page_text, {}
        if worker is not None:
            worker.kill()
        if worker is not None or result:
            self.pdfPageTextChanged.emit()

    @Slot()
    def loadPdfPageText(self):
        if not self._pdf_page_text:
            self.request_pdf_page_text()

    @Slot(int)
    def recognizePdfPageText(self, rotation):
        if self._pdf_page_text.get('can_recognize'):
            self.request_pdf_page_text(ocr_rotation=rotation)

    def request_pdf_page_text(self, *, ocr_rotation=None):
        row = self.current_pdf()
        target = self._target_identity
        if (row is None or target is None or self.status != 'ready'
                or self._pdf_text_worker is not None):
            return
        worker = QProcess(self)
        self._pdf_text_worker = worker
        revision = self.viewRevision
        recognizing = ocr_rotation is not None

        def complete(value, error):
            if self._pdf_text_worker is not worker:
                return
            self._pdf_text_worker = None
            if self.viewRevision == revision and self.current_pdf() is not None and self._target_identity == target:
                if error or value.get('status') != 'ready' or value.get('target_identity') != target:
                    self._pdf_page_text = dict(message=error or value.get('message', 'Could not read this PDF page.'),
                                               can_recognize=recognizing)
                else:
                    text = value.get('text')
                    limited = value.get('limited')
                    if (not isinstance(text, str) or len(text) > TEXT_CHARS or '\0' in text
                            or not isinstance(limited, bool) or value.get('page') != self.page):
                        self._pdf_page_text = dict(message='The PDF page text response is invalid.')
                    else:
                        if text:
                            message = 'Page text is truncated.' if limited else ''
                        else:
                            message = 'No text was recognized on this page.' if recognizing else 'This page has no selectable text.'
                        self._pdf_page_text = dict(text=text, limited=limited, message=message,
                                                   can_recognize=not text,
                                                   recognized=bool(text) and recognizing)
            self.pdfPageTextChanged.emit()

        operation = dict(pdf_page_text=True, page=self._page, target_identity=target)
        if recognizing:
            operation['pdf_ocr_rotation'] = ocr_rotation
        if self._pdf_password is not None:
            operation['password'] = self._pdf_password
        self.launch_worker(worker, row, operation, complete)
        self.pdfPageTextChanged.emit()

    @Slot(str, result=bool)
    def lookupPageLabel(self, label):
        row = self.current_pdf()
        target = self._target_identity
        if (row is None or not self.hasPageLabels or self.busy or target is None
                or self._page_label_worker is not None or not valid_page_label(label)):
            return False
        worker = QProcess(self)
        self._page_label_worker = worker
        revision = self.viewRevision

        def complete(value, error):
            if self._page_label_worker is not worker:
                return
            self._page_label_worker = None
            self.pageLabelLookupChanged.emit()
            selected = self.current_pdf()
            if selected is None or self.viewRevision != revision or self._target_identity != target:
                return
            if error or value.get('status') != 'ready' or value.get('target_identity') != target:
                self.pageLabelLookupFinished.emit(False, error or value.get('message', 'The page label could not be read.'))
                return
            page = value.get('page')
            if type(page) is int and 1 <= page <= self.pages:
                self.open_page(selected, page)
                self.pageLabelLookupFinished.emit(True, '')
            elif value.get('limited') is True:
                self.pageLabelLookupFinished.emit(False, 'Page label not found in the 4,096 pages checked.')
            else:
                self.pageLabelLookupFinished.emit(False, 'Page label not found.')

        operation = dict(page_label_query=label, page=self._page, target_identity=target)
        if self._pdf_password is not None:
            operation['password'] = self._pdf_password
        self.launch_worker(worker, row, operation, complete)
        self.pageLabelLookupChanged.emit()
        return True

    @staticmethod
    def valid_destination(position):
        if not isinstance(position, dict):
            return False
        if set(position) - {'x', 'y', 'right', 'bottom'}:
            return False
        if ('right' in position or 'bottom' in position) and len(position) != 4:
            return False
        return all(type(coordinate) in (float, int) and math.isfinite(coordinate) for coordinate in position.values())

    @classmethod
    def valid_page_link(cls, link, pages):
        return (isinstance(link, dict) and type(link.get('page')) is int and 1 <= link['page'] <= pages
                and cls.valid_destination(link.get('position'))
                and all(type(link.get(key)) in (int, float) and 0 <= link[key] <= 1
                        for key in ('x', 'y', 'width', 'height'))
                and link['width'] > 0 and link['height'] > 0
                and link['x'] + link['width'] <= 1 and link['y'] + link['height'] <= 1)

    @Slot()
    def loadOutline(self):
        row = self.current_pdf()
        target = self._target_identity
        if row is None or target is None or self.passwordRequired or self._outline_worker is not None:
            return
        if 'entries' in self._outline:
            return
        self._outline = {}
        worker = QProcess(self)
        self._outline_worker = worker
        scope = self._find_scope

        def complete(value, error):
            if self._outline_worker is not worker:
                return
            self._outline_worker = None
            entries = value.get('entries')
            limited = value.get('limited')
            if scope != self._find_scope or self.current_pdf() is None or self._target_identity != target:
                self._outline = dict(error='The PDF changed. Reopen its contents.')
            elif error or value.get('status') != 'ready':
                self._outline = dict(error=error or value.get('message', 'Could not load PDF contents.'))
            elif (value.get('target_identity') != target or not isinstance(entries, list)
                  or len(entries) > MAX_OUTLINE_ENTRIES or not isinstance(limited, bool)
                  or not all(isinstance(entry, dict) and isinstance(entry.get('title'), str)
                             and 0 < len(entry['title']) <= MAX_OUTLINE_TITLE
                             and type(entry.get('page')) is int and 1 <= entry['page'] <= self.pages
                             and type(entry.get('level')) is int and 0 <= entry['level'] < MAX_OUTLINE_DEPTH
                             and self.valid_destination(entry.get('position', {})) for entry in entries)):
                self._outline = dict(error='The PDF contents response is invalid.')
            else:
                self._outline = dict(entries=entries, limited=limited)
            self.outlineChanged.emit()

        operation = dict(outline=True, target_identity=target)
        if self._pdf_password is not None:
            operation['password'] = self._pdf_password
        self.launch_worker(worker, row, operation, complete)
        self.outlineChanged.emit()

    @Slot()
    def clearFind(self):
        worker, self._find_worker = self._find_worker, None
        if worker is not None:
            worker.kill()
        self._find_query = ''
        self._find_matches = []
        self._find_index = -1
        self._find_limited = False
        self._find_error = ''
        self.findChanged.emit()

    def can_find_plain_text(self):
        return (self.opened and not self.closing and not self.browser.busy
                and self.kind == 'text' and self.status == 'ready')

    @Slot(str, str)
    def findPlainText(self, query, content):
        query = query.strip()
        if not self.can_find_plain_text() or len(content) > TEXT_CHARS or not valid_query(query):
            return
        if query == self._find_query:
            self.stepMatch(1)
            return
        self.clearFind()
        self._find_query = query
        self._find_limited = self._result.get('truncated', False)
        expression = QRegularExpression(QRegularExpression.escape(query), QRegularExpression.CaseInsensitiveOption)
        matches = expression.globalMatch(content)
        while matches.hasNext():
            if len(self._find_matches) == MAX_MATCHES:
                self._find_limited = True
                break
            # Qt match offsets and TextEdit positions both use UTF-16.
            match = matches.next()
            self._find_matches.append(dict(start=match.capturedStart(), end=match.capturedEnd()))
        if self._find_matches:
            self.select_match(0)
        else:
            self.findChanged.emit()

    @Slot(str)
    def findText(self, query):
        row = self.current_pdf()
        query = query.strip()
        target = self._target_identity
        if row is None or target is None or not valid_query(query):
            return
        if query == self._find_query and not self._find_error:
            self.stepMatch(1)
            return
        self.clearFind()
        self._find_query = query
        worker = QProcess(self)
        self._find_worker = worker
        scope = self._find_scope

        def complete(value, error):
            if self._find_worker is not worker:
                return
            self._find_worker = None
            current = self.current_pdf()
            if current is None or scope != self._find_scope:
                self.clearFind()
                return
            if not error and value.get('status') == 'ready':
                hits, limited = value.get('hits'), value.get('limited')
                if (not isinstance(hits, list) or len(hits) > MAX_MATCHES or not isinstance(limited, bool)
                        or not all(isinstance(hit, dict) and isinstance(hit.get('page'), int)
                                   and 1 <= hit['page'] <= self.pages and isinstance(hit.get('boxes'), list)
                                   and 1 <= len(hit['boxes']) <= MAX_MATCH_RECTS for hit in hits)
                        or value.get('target_identity') != target):
                    self._find_error = 'The PDF search returned an invalid response.'
                    self.findChanged.emit()
                    return
                self._find_matches = hits
                self._find_limited = limited
                if self._find_matches:
                    index = next((i for i, match in enumerate(self._find_matches)
                                  if match['page'] >= self.page), 0)
                    self.select_match(index, pdf_row=current)
                    return
            else:
                self._find_error = error or value.get('message', 'Could not search this PDF.')
            self.findChanged.emit()

        operation = dict(query=query, target_identity=target)
        if self._pdf_password is not None:
            operation['password'] = self._pdf_password
        self.launch_worker(worker, row, operation, complete, finding=True)
        self.findChanged.emit()

    def select_match(self, index, *, pdf_row=None):
        self._find_index = index
        self._find_revision += 1
        if pdf_row is not None:
            self.open_page(pdf_row, self._find_matches[index]['page'])
        self.findChanged.emit()

    @Slot(int)
    def stepMatch(self, direction):
        if not self._find_matches or direction not in (-1, 1):
            return
        row = self.current_pdf()
        if row is None and not self.can_find_plain_text():
            return
        self.select_match((self._find_index + direction) % len(self._find_matches), pdf_row=row)

    @Slot()
    def retry(self):
        self._pdf_password = None
        self._signature=None;self._copy_message='';self.browser.refresh()

    @Slot()
    def refresh(self):
        if not self._opened or self.closing:return
        row=self.selected()
        if not row or not row.get('_identity'):self.close();return
        if self._result.get('target_changed') and self.same_entry(self.signature(row)):
            return
        self.start(row,copy_image=False)

    @Slot()
    def copyImage(self):
        if not self.canCopyImage or self.browser.busy:return
        row=self.selected()
        if row is None or self.signature(row)!=self._signature:return
        self._animation_message = ''
        self.start(row,copy_image=True)

    def showPng(self, encoded, key, *, max_side=2048):
        if (not 24 <= len(encoded) <= 20 * 1024 * 1024
                or encoded[:8] != b'\x89PNG\r\n\x1a\n' or encoded[12:16] != b'IHDR'):
            raise ValueError('The preview renderer returned an invalid image.')
        width, height = struct.unpack('>II', encoded[16:24])
        if not 0 < width <= max_side or not 0 < height <= max_side:
            raise ValueError('The preview renderer exceeded its pixel limit.')
        image = QImage.fromData(encoded, 'PNG')
        if image.isNull() or (image.width(), image.height()) != (width, height):
            raise ValueError('The preview image could not be displayed.')
        self.provider.image = image
        self.provider.key = key
        self._image_url = f'image://{self.image_provider}/' + key
        self.imageChanged.emit()

    @Slot()
    def pauseAnimation(self):
        active = self.animationPlaying or self.animationLoading
        self._animation_timer.stop()
        if self._animation_worker is not None:
            worker, self._animation_worker = self._animation_worker, None
            worker.kill()
            self._animation_message = ''
        if active:
            self.changed.emit()

    def resetAnimation(self):
        self.pauseAnimation()
        self._animation_frames = []
        self._animation_index = self._animation_passes = 0
        self._animation_finished = False
        self._animation_message = ''

    @Slot()
    def toggleAnimation(self):
        if self.animationPlaying or self.animationLoading:
            self.pauseAnimation()
            return
        if not self._opened or not self.canPlayAnimation or self.browser.busy:
            return
        row = self.selected()
        target = self._result.get('target_identity')
        if row is None or self.signature(row) != self._signature or target is None:
            return
        self._animation_message = self._copy_message = ''
        if self._animation_frames:
            if self._animation_finished:
                self._animation_index = self._animation_passes = 0
                self._animation_finished = False
                self.showAnimationFrame()
            else:
                self._animation_timer.start(self._animation_frames[self._animation_index][0])
            self.changed.emit()
            return

        worker = QProcess(self)
        self._animation_worker = worker
        self._animation_message = 'Preparing animation…'
        signature = self._signature

        def complete(value, error):
            if self._animation_worker is not worker:
                return
            self._animation_worker = None
            self._animation_message = ''
            row = self.selected()
            if not self._opened or row is None or self.signature(row) != signature:
                return
            try:
                if error or value.get('status') != 'ready':
                    raise ValueError(error or value.get('message', 'The animation could not be played.'))
                if value.get('target_identity') != target:
                    raise ValueError('The image changed. Reopen its preview and try again.')
                frames, repeats = value.get('frames'), value.get('repeats')
                if (not isinstance(frames, list) or not 2 <= len(frames) <= MAX_ANIMATION_FRAMES
                        or type(repeats) is not int or not -1 <= repeats <= 65535):
                    raise ValueError('The animation response is invalid.')
                decoded = []
                total = 0
                for frame in frames:
                    delay = frame['delay']
                    if type(delay) is not int or not MIN_FRAME_DELAY <= delay <= MAX_FRAME_DELAY:
                        raise ValueError('The animation has invalid timing.')
                    png = base64.b64decode(frame['png'], validate=True)
                    total += len(png)
                    if total > MAX_ANIMATION_PNG_BYTES:
                        raise ValueError('The animation exceeded its playback limit.')
                    decoded.append((delay, png))
                self._animation_frames = decoded
                self._animation_repeats = repeats
                self._animation_index = self._animation_passes = 0
                self._animation_finished = False
                self.showAnimationFrame()
            except (ValueError, KeyError, TypeError) as exc:
                self._animation_message = str(exc)

        operation = dict(animation=True, width=self._width, height=self._height, target_identity=target)
        self.launch_worker(worker, row, operation, complete)
        self.changed.emit()

    def showAnimationFrame(self):
        delay, png = self._animation_frames[self._animation_index]
        self._frame_revision += 1
        try:
            self.showPng(png, f'frame-{self._frame_revision}', max_side=MAX_ANIMATION_EDGE)
        except ValueError as exc:
            self.resetAnimation()
            self._animation_message = str(exc)
            self.changed.emit()
            return
        self._animation_timer.start(delay)

    def advanceAnimation(self):
        if self._animation_index + 1 < len(self._animation_frames):
            self._animation_index += 1
        elif self._animation_repeats < 0 or self._animation_passes < self._animation_repeats:
            self._animation_index = 0
            self._animation_passes += 1
        else:
            self._animation_finished = True
            self.changed.emit()
            return
        self.showAnimationFrame()

    def start(self,row,*,copy_image):
        self.cancel();self._generation+=1;generation=self._generation
        signature=self.signature(row)
        preview_target = self._target_identity if signature == self._signature else None
        copy_target = self._result['target_identity'] if copy_image else None
        view_key = (signature, self._page)
        if view_key != self._view_key:
            self._view_key = view_key
            self._view_revision += 1
            self._copy_message = ''
            self.clearPdfPageText()
        if signature != self._signature:
            self._kind_hint = ''
            self._pages_hint = 0
            self._pdf_password = None
            self._password_needed = False
            self._target_identity = None
            self.reset_find_scope()
        self._signature=signature;self._name=row['name'];self._source=row['_path']
        if copy_image:
            self._copying=True;self._copy_message='Copying image…'
        else:
            self.resetAnimation()
            self._result={}
            self.clear_image()
        viewport = (self._width, self._height, self._fit_pdf_width)
        attempting_password = self._password_needed
        process=QProcess(self);self._process=process

        def complete(value, error):
            if self._process is not process or self._generation != generation or not self._opened:
                return
            self._process=None;self._copying=False
            try:
                if error:
                    raise ValueError(error)
                if copy_image:
                    if value.get('status')!='ready':raise ValueError(value.get('message','Image copy failed.'))
                    if value.get('target_identity') != copy_target:
                        raise ValueError('The image changed. Reopen its preview and try again.')
                    selected=self.selected()
                    if self.browser.busy or selected is None or self.signature(selected)!=signature:
                        raise ValueError('The selected image changed. Try again.')
                    encoded=base64.b64decode(value['image'],validate=True)
                    if len(encoded)>CLIPBOARD_PNG_BYTES or not encoded.startswith(b'\x89PNG\r\n\x1a\n'):
                        raise ValueError('The worker returned an invalid clipboard image.')
                    self.clipboard.copy_image(encoded)
                    self._copy_message='Image copied.'
                elif 'image'in value:
                    encoded=base64.b64decode(value.pop('image'),validate=True)
                    self.showPng(encoded, str(generation))
                if not copy_image:
                    if value.get('kind') == 'pdf' and value.get('status') == 'ready':
                        links = value.get('page_links', [])
                        if not isinstance(links, list) or len(links) > MAX_PAGE_LINKS:
                            links = []
                        value['page_links'] = [link for link in links if self.valid_page_link(link, value['pages'])]
                    self._result=value
                    self._password_needed = value.get('status') == 'password_required'
                    if value.get('status') != 'ready' or value.get('kind') != 'pdf':
                        self._pdf_password = None
                    binds_target = value.get('kind') in ('image', 'pdf')
                    identity = value.get('target_identity') if binds_target else None
                    if self._target_identity is not None and identity != self._target_identity:
                        self.reset_find_scope()
                    # A failed render must keep the binding for later page and resize requests.
                    self._target_identity = identity or preview_target
                    self._kind_hint=value.get('kind',self._kind_hint);self._pages_hint=value.get('pages',self._pages_hint)
                    if value.get("kind")=="text":self._resize.stop()
            except (ValueError,KeyError,TypeError,struct.error)as exc:
                if copy_image:self._copy_message=str(exc)or 'Image copy failed.'
                else:
                    self._result=dict(status='error',message=str(exc)or 'This preview could not be displayed.')
                    self._pdf_password = None
                    self._password_needed = False
                    if self._target_identity is not None:
                        self.reset_find_scope()
            if not copy_image and self._result.get('status') != 'ready':
                self._copy_message = ''
            if ((copy_image or attempting_password and not self.passwordRequired)
                    and self._render_size(viewport)
                    != self._render_size((self._width, self._height, self._fit_pdf_width))):
                self._resize.start()

        operation = dict(width=self._width, height=self._height, page=self._page, clipboard=copy_image,
                         fit_pdf_width=self._fit_pdf_width)
        if target := copy_target or preview_target:
            operation['target_identity'] = target
        if preview_target is not None and self._kind_hint == 'pdf':
            operation['expected_kind'] = 'pdf'
        if self._pdf_password is not None:
            operation.update(password=self._pdf_password, target_identity=self._target_identity)
        self.launch_worker(process, row, operation, complete)
        self.changed.emit()

    def launch_worker(self, process, row, operation, complete, *, finding=False):
        self._workers.add(process)
        buffer = bytearray()
        error = ''
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.setInterval(15000)
        self._watchdogs[process] = timer
        outlining = operation.get('outline') is True
        labeling = 'page_label_query' in operation
        reading_page_text = operation.get('pdf_page_text') is True
        pdf_metadata = finding or outlining or labeling or reading_page_text
        limit = 4 * 1024 * 1024 if pdf_metadata else 32 * 1024 * 1024

        def receive():
            nonlocal error
            data = process.readAllStandardOutput()
            if error:
                return
            if len(buffer) + data.size() > limit:
                error = 'The preview exceeded its reply limit.'
                buffer.clear()
                process.kill()
            else:
                buffer.extend(bytes(data))

        def timeout():
            nonlocal error
            if finding:
                error = 'PDF search took too long. Try a more specific query.'
            elif outlining:
                error = 'Loading PDF contents took too long. Try again.'
            elif labeling:
                error = 'Looking up the PDF page label took too long. Try a page number.'
            elif reading_page_text:
                error = ('Recognizing this PDF page text took too long.' if 'pdf_ocr_rotation' in operation
                         else 'Reading this PDF page text took too long.')
            else:
                error = 'Preview took too long. Try another file or retry.'
            process.kill()

        def retire(code, status=None):
            if process not in self._workers:
                return
            request.pop('password', None)
            receive()
            timer.stop()
            timer.deleteLater()
            self._watchdogs.pop(process)
            self._workers.remove(process)
            process.deleteLater()
            value = {}
            problem = error
            if not problem:
                try:
                    if code:
                        raise ValueError('The PDF search worker stopped. Try again.' if finding
                                         else 'The preview worker stopped. Retry or choose another file.')
                    value = json.loads(buffer)
                    if not isinstance(value, dict):
                        raise ValueError('The preview response is invalid.')
                except ValueError as exc:
                    problem = str(exc)
            complete(value, problem)
            if not pdf_metadata:
                self.changed.emit()
                self.settled.emit()

        request = dict(path=row['_path'], identity=row['_identity'], parent_pid=os.getpid(), **operation)
        if '_target_identity' in row:
            request['listed_target_identity'] = row['_target_identity']

        def send():
            process.write(json.dumps(request, ensure_ascii=True).encode() + b'\n')
            request.pop('password', None)
            process.closeWriteChannel()

        timer.timeout.connect(timeout)
        process.readyReadStandardOutput.connect(receive)
        process.readyReadStandardError.connect(process.readAllStandardError)
        process.finished.connect(retire)
        process.errorOccurred.connect(lambda error: retire(1) if error == QProcess.FailedToStart else None)
        process.started.connect(send)
        timer.start()
        start_preview_worker(process)

    def snapshot(self):
        value={k:v for k,v in self._result.items()if k!='text'}
        text=self._result.get('text','')
        find = self.findView
        if self.kind == 'text':
            value['text_find'] = find
            find = dict(find, count=0, index=0, match={}, limited=False, searched=False)
        return dict(value,status=self.status,kind=self.kind,opened=self.opened,busy=self.busy,generation=self._generation,name=self.name,
            page=self.page,pages=self.pages,image_url=self.imageUrl,text_length=len(text),text_sha256=hashlib.sha256(text.encode()).hexdigest(),text_prefix=text[:512],
            pdf_find=find, pdf_find_worker=self._find_worker.processId() if self._find_worker else None,
            pdf_outline=self.outlineView, pdf_outline_worker=self._outline_worker.processId() if self._outline_worker else None,
            pdf_page_label_worker=self._page_label_worker.processId() if self._page_label_worker else None,
            pdf_page_text_worker=self._pdf_text_worker.processId() if self._pdf_text_worker else None,
            copying=self._copying,copy_message=self._copy_message,
            animation_playing=self.animationPlaying, animation_loading=self.animationLoading, animation_message=self._animation_message,
            worker_pid=self._process.processId()if self._process else None,workers=[p.processId()for p in self._workers],request_width=self._width,request_height=self._height,
            watchdogs=[dict(pid=p.processId(),active=t.isActive(),remaining_ms=t.remainingTime())for p,t in self._watchdogs.items()])
