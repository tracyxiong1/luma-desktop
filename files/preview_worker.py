"""Read-only text, image and PDF preview in a disposable bounded process."""
import base64
import codecs
import ctypes
from contextlib import closing
import io
import json
import math
import os
from pathlib import Path
import resource
import stat
import sys
from preview_svg import MAX_SVG_BYTES, SVG_FORMATS

ROOT=Path(__file__).resolve().parents[1]
MAX_FILE=64*1024*1024
TEXT_BYTES=256*1024
CONFLICT_TEXT_BYTES = 4096
TEXT_CHARS=100000
MAX_RENDER=2048
MAX_QUERY = 256
MAX_SEARCH_PAGES = 512
MAX_MATCHES = 1000
MAX_MATCH_RECTS = 32
MAX_OUTLINE_ENTRIES = 256
MAX_OUTLINE_TITLE = 160
MAX_OUTLINE_DEPTH = 12
MAX_PAGE_LINKS = 256
MAX_PAGE_LABEL_CHARS = 96
MAX_PAGE_LABEL_SCAN = 4096
PDF_OCR_BYTES = 16 * 1024
# PDF permission bit 5 allows extraction for ordinary copying.
PDF_COPY_PERMISSION = 1 << 4
MAX_PASSWORD_CHARS = 256
SEARCH_GRID = 10000
# The same PNG can cross the session's capped XWayland selection bridge.
CLIPBOARD_PNG_BYTES=4*1024*1024
FORMATS={'png','jpeg','jpg','webp','gif','bmp','tiff','tif','ico','pbm','pgm','ppm','xbm','xpm'}
THUMBNAIL_EDGE = 192
THUMBNAIL_MAX_FILE = 16 * 1024 * 1024
ANIMATION_FORMATS = {'gif', 'webp'}
MAX_ANIMATION_EDGE = 1024
MAX_ANIMATION_FRAMES = 120
MAX_ANIMATION_PNG_BYTES = 12 * 1024 * 1024
MIN_FRAME_DELAY = 50
MAX_FRAME_DELAY = 60_000


def identity(s):return dict(dev=s.st_dev,ino=s.st_ino,mode=s.st_mode,size=s.st_size,mtime=s.st_mtime_ns,ctime=s.st_ctime_ns)


def start_preview_worker(process, *, thumbnail=False):
    # Files needs the selected Wayland/input build. A decoder does not.
    # Select before exec so the dynamic loader never sees the parent's Qt path.
    from PySide6.QtCore import QLibraryInfo, QProcessEnvironment
    from qt_runtime import (GUI_LIBRARY_ENV, GUI_NOTIFY_SHA256_ENV, GUI_SHA256_ENV,
                            PLUGIN_ENV, PLUGIN_SHA256_ENV, PREFIX_ENV)

    env = QProcessEnvironment.systemEnvironment()
    libraries = QLibraryInfo.path(QLibraryInfo.LibrariesPath)
    project = str(Path(env.value(GUI_LIBRARY_ENV)).parent) if env.contains(GUI_LIBRARY_ENV) else None
    inherited = [path for path in env.value('LD_LIBRARY_PATH').split(os.pathsep)
                 if path and path not in (project, libraries)]
    env.insert('LD_LIBRARY_PATH', os.pathsep.join([libraries, *inherited]))
    for key in (GUI_LIBRARY_ENV, GUI_SHA256_ENV, GUI_NOTIFY_SHA256_ENV, PLUGIN_ENV, PLUGIN_SHA256_ENV,
                PREFIX_ENV, 'LUMA_SHELL_INPUT_RECEIPTS', 'QT_QPA_PLATFORM_PLUGIN_PATH',
                'DISPLAY', 'WAYLAND_DISPLAY', 'WAYLAND_SOCKET', 'XAUTHORITY'):
        env.remove(key)
    env.insert('QT_QPA_PLATFORM', 'offscreen')
    env.insert('QT_PLUGIN_PATH', QLibraryInfo.path(QLibraryInfo.PluginsPath))
    process.setProcessEnvironment(env)
    options = ['-B'] if thumbnail else []
    process.start(sys.executable, [*options, str(Path(__file__).resolve())])


def image_reader():
    sys.path.insert(0,str(ROOT/'scripts'))
    from qt_runtime import VERSION, mapped_qt_libraries
    import PySide6
    from PySide6.QtCore import QCoreApplication, qVersion
    from PySide6.QtGui import QImageReader

    qt = Path(PySide6.__file__).resolve().parent/'Qt'
    prefix = Path(sys.prefix).resolve()
    if PySide6.__version__ != VERSION or qVersion() != VERSION or not qt.is_relative_to(prefix):
        raise RuntimeError('Preview requires the bundled PySide6 runtime.')
    if (ROOT/'bundle.json').is_file():
        from desktop_package import site_packages
        if qt != site_packages()/'PySide6/Qt':
            raise RuntimeError('Preview requires the bundled PySide6 runtime.')
    for module in ('Core', 'Gui'):
        basename = f'libQt6{module}.so'
        library = qt/'lib'/f'{basename}.6'
        info = library.stat()
        expected = (str(library), (os.major(info.st_dev), os.minor(info.st_dev)), info.st_ino)
        if mapped_qt_libraries(basename) != {expected}:
            raise RuntimeError(f'Preview requires the bundled Qt {module} library.')
    QCoreApplication.setLibraryPaths([str(qt/'plugins')])
    return QImageReader


def png_result(image,*,clipboard=False,**metadata):
    from PySide6.QtCore import QBuffer,QByteArray,QIODevice
    encoded=QByteArray();out=QBuffer(encoded);out.open(QIODevice.WriteOnly)
    if not image.save(out,'PNG'):raise ValueError('The preview image could not be encoded.')
    data=bytes(encoded)
    if clipboard and len(data)>CLIPBOARD_PNG_BYTES:
        raise ValueError('The full-size PNG exceeds the 4 MiB clipboard limit.')
    if len(data)>20*1024*1024:raise ValueError('The preview image exceeds its output limit.')
    return dict(status='ready',image=base64.b64encode(data).decode(),render_width=image.width(),render_height=image.height(),**metadata)


def raster(data,width,height,format_name,*,page=0,clipboard=False):
    from raster_image import decode_raster, decode_tiff_page
    metadata = {}
    if format_name == 'tiff':
        image, size, pages = decode_tiff_page(data, width, height, page, original_size=clipboard)
        metadata = dict(page=page, pages=pages)
        animated = False
    else:
        image,size,animated=decode_raster(data,width,height,format_name,original_size=clipboard)
    return png_result(image,clipboard=clipboard,kind='image',width=size.width(),height=size.height(),format=format_name,
                      animated=animated and format_name in ANIMATION_FORMATS,**metadata)


def animation(data, width, height, format_name):
    from PIL import Image
    from raster_image import exif_orientation

    orientation = exif_orientation(data, format_name)
    transpose = (None, Image.Transpose.FLIP_LEFT_RIGHT, Image.Transpose.ROTATE_180,
                 Image.Transpose.FLIP_TOP_BOTTOM, Image.Transpose.TRANSPOSE, Image.Transpose.ROTATE_270,
                 Image.Transpose.TRANSVERSE, Image.Transpose.ROTATE_90)[orientation - 1]
    size = (min(width, MAX_ANIMATION_EDGE), min(height, MAX_ANIMATION_EDGE))
    if orientation >= 5:
        size = size[::-1]
    frames = []
    total = 0
    with Image.open(io.BytesIO(data), formats=[format_name.upper()]) as source:
        if min(source.size) <= 0 or source.width * source.height > 64 * 1024 * 1024:
            raise ValueError('This animation exceeds the 64 megapixel limit.')
        loops = source.info.get('loop')
        for index in range(MAX_ANIMATION_FRAMES + 1):
            try:
                source.seek(index)
            except EOFError:
                break
            if index == MAX_ANIMATION_FRAMES:
                raise ValueError('This animation exceeds the 120 frame preview limit.')
            # Decode the full canvas with frame disposal before applying viewport scaling.
            image = source.convert('RGBA')
            delay = max(MIN_FRAME_DELAY, min(MAX_FRAME_DELAY, source.info.get('duration', 100)))
            image.thumbnail(size, Image.Resampling.BILINEAR)
            if transpose is not None:
                image = image.transpose(transpose)
            encoded = io.BytesIO()
            image.save(encoded, format='PNG')
            total += encoded.tell()
            if total > MAX_ANIMATION_PNG_BYTES:
                raise ValueError('This animation exceeds the 12 MiB playback limit.')
            frames.append(dict(delay=delay, png=base64.b64encode(encoded.getvalue()).decode()))
    if len(frames) < 2:
        raise ValueError('This image does not contain a supported animation.')
    repeats = 0
    if loops == 0:
        repeats = -1
    elif loops is not None:
        # GIF counts repeats after the initial play, WebP counts all plays.
        repeats = loops - int(format_name == 'webp')
    return dict(status='ready', frames=frames, repeats=repeats)


class PdfPasswordRequired(Exception):
    pass


def valid_pdf_password(value):
    if not isinstance(value, str) or not 0 < len(value) <= MAX_PASSWORD_CHARS or '\0' in value:
        return False
    try:
        value.encode('utf-8')
    except UnicodeError:
        return False
    return True


def open_pdf(pdfium, data, password):
    try:
        return pdfium.PdfDocument(data, password=password)
    except pdfium.PdfiumError as error:
        if error.err_code == pdfium.raw.FPDF_ERR_PASSWORD:
            raise PdfPasswordRequired from None
        raise


def pdf(data,width,height,page_index,password=None):
    sys.path.insert(0,str(ROOT/'scripts'))
    from pdf_search_extract import load_pdfium
    from PySide6.QtGui import QImage
    pdfium = load_pdfium()
    document=None;page=None;bitmap=None
    try:
        document=open_pdf(pdfium, data, password)
        count=len(document)
        if not 0<=page_index<count:raise ValueError('This PDF page is outside the document.')
        page=document[page_index];pw,ph=page.get_size()
        if not math.isfinite(pw*ph)or min(pw,ph)<=0:raise ValueError('This PDF page has invalid dimensions.')
        scale=min(width/pw,height/ph)
        bitmap=page.render(scale=scale,force_bitmap_format=pdfium.raw.FPDFBitmap_BGRA,fill_color=(255,255,255,255),may_draw_forms=False)
        if bitmap.width>MAX_RENDER or bitmap.height>MAX_RENDER:raise ValueError('This PDF page exceeds the render limit.')
        image=QImage(bitmap.buffer,bitmap.width,bitmap.height,bitmap.stride,QImage.Format_ARGB32).copy()
        try:
            frame = [*page.get_bbox(), page.get_rotation()]
        except pdfium.PdfiumError:
            frame = None
        page_label, has_labels = pdf_page_label(pdfium.raw, document, page_index)
        return png_result(image, kind='pdf', page=page_index, pages=count, width=pw, height=ph, message='',
                          renderer=str(pdfium.PDFIUM_INFO), page_frame=frame, page_links=pdf_page_links(pdfium, document, page),
                          page_label=page_label, has_page_labels=has_labels)
    finally:
        if bitmap is not None:bitmap.close()
        if page is not None:page.close()
        if document is not None:document.close()


def valid_query(query):
    return isinstance(query, str) and 0 < len(query) <= MAX_QUERY and query.isprintable() and bool(query.strip())


def valid_page_label(label):
    return (isinstance(label, str) and 0 < len(label) <= MAX_PAGE_LABEL_CHARS
            and label.isprintable() and label == label.strip())


def pdf_page_label(raw, document, index):
    size = raw.FPDF_GetPageLabel(document, index, None, 0)
    if not 2 < size <= MAX_PAGE_LABEL_CHARS * 4 + 2 or size % 2:
        return '', size != 0
    buffer = ctypes.create_string_buffer(size)
    if raw.FPDF_GetPageLabel(document, index, buffer, size) != size:
        return '', True
    label = buffer.raw[:-2].decode('utf-16-le', errors='replace').strip()
    return (label if valid_page_label(label) else ''), True


def find_pdf_label(data, label, start, password):
    if not valid_page_label(label):
        raise ValueError('Enter a PDF page label of up to 96 characters.')
    sys.path.insert(0, str(ROOT/'scripts'))
    from pdf_search_extract import load_pdfium
    pdfium = load_pdfium()
    with open_pdf(pdfium, data, password) as document:
        count = len(document)
        if type(start) is not int or not 0 <= start < count:
            raise ValueError('The starting page is outside the PDF.')
        for offset in range(min(count, MAX_PAGE_LABEL_SCAN)):
            index = (start + offset) % count
            if pdf_page_label(pdfium.raw, document, index)[0] == label:
                return dict(status='ready', page=index + 1, limited=False)
    return dict(status='ready', page=None, limited=count > MAX_PAGE_LABEL_SCAN)


def recognize_pdf_page(pdfium, page, rotation):
    from ocr_runtime import verify
    from pdf_search_ocr import page_recognizer

    try:
        directory, _ = verify()
    except (OSError, ValueError) as error:
        raise ValueError('The offline OCR runtime is unavailable. Set it up and try again.') from error
    os.environ.setdefault('OMP_THREAD_LIMIT', '1')
    with page_recognizer(directory) as recognize:
        data = recognize(pdfium, page, False, rotation=rotation)
    text = data[:PDF_OCR_BYTES].decode('utf-8', errors='ignore')
    return ''.join(char for char in text if char.isprintable() or char in '\n\t').strip(), len(data) > PDF_OCR_BYTES


def read_pdf_page_text(data, index, password, ocr_rotation=None):
    sys.path.insert(0, str(ROOT/'scripts'))
    from pdf_search_extract import load_pdfium
    pdfium = load_pdfium()
    raw = pdfium.raw
    with open_pdf(pdfium, data, password) as document:
        if not raw.FPDF_GetDocPermissions(document) & PDF_COPY_PERMISSION:
            raise ValueError('This PDF restricts copying its text.')
        if type(index) is not int or not 0 <= index < len(document):
            raise ValueError('This PDF page is outside the document.')
        with closing(document[index]) as page:
            if ocr_rotation is not None:
                if type(ocr_rotation) is not int or ocr_rotation not in (0, 90, 180, 270):
                    raise ValueError('The PDF page rotation is invalid.')
                value, limited = recognize_pdf_page(pdfium, page, ocr_rotation)
                return dict(status='ready', page=index + 1, text=value, limited=limited)
            with closing(page.get_textpage()) as text_page:
                value, count = read_pdf_text_layer(raw, page, text_page)
    value = value.replace('\r\n', '\n').replace('\r', '\n').replace('\0', '\ufffd').strip()
    return dict(status='ready', page=index + 1, text=value, limited=count > TEXT_CHARS)


def read_pdf_text_layer(raw, page, text_page):
    left, bottom, right, top = page.get_bbox()
    count = raw.FPDFText_GetBoundedText(text_page, left, top, right, bottom, None, 0)
    if count < 0:
        raise ValueError('This PDF page text could not be read.')
    length = min(count, TEXT_CHARS)
    buffer = (ctypes.c_ushort * (length + 1))()
    copied = raw.FPDFText_GetBoundedText(text_page, left, top, right, bottom, buffer, len(buffer))
    if not 0 <= copied <= len(buffer):
        raise ValueError('This PDF page text could not be read.')
    value = ctypes.string_at(buffer, min(copied, TEXT_CHARS) * 2).decode('utf-16-le', errors='replace').rstrip('\0')
    return value, count


def match_rect(raw, page, bounds):
    left, bottom, right, top = bounds
    if not all(map(math.isfinite, bounds)):
        return None
    points = []
    for x, y in ((left, bottom), (right, top)):
        px, py = ctypes.c_int(), ctypes.c_int()
        if not raw.FPDF_PageToDevice(page, 0, 0, SEARCH_GRID, SEARCH_GRID, 0, x, y, px, py):
            return None
        points.append(tuple(max(0, min(SEARCH_GRID, value.value)) / SEARCH_GRID for value in (px, py)))
    (x1, y1), (x2, y2) = points
    if x1 != x2 and y1 != y2:
        return dict(x=min(x1, x2), y=min(y1, y2), width=abs(x2 - x1), height=abs(y2 - y1))


def notes_pdf_aliases(raw, document, query):
    # A Creator tag is a format hint only. Preserve literal radical queries,
    # and never extract a text layer where Page Text would refuse copying.
    if (query.isascii() or not any('\u4e00' <= c <= '\u9fff' for c in query)
            or any('\u2f00' <= c <= '\u2fd5' for c in query)
            or not raw.FPDF_GetDocPermissions(document) & PDF_COPY_PERMISSION):
        return {}
    expected = 'Luma Notes\0'.encode('utf-16-le')
    creator = ctypes.create_string_buffer(len(expected))
    if (raw.FPDF_GetMetaText(document, b'Creator', creator, len(creator)) != len(expected)
            or creator.raw != expected):
        return {}

    # Some Qt font subsets expose a shared glyph as its Kangxi radical.
    # Normalize only these 214 single characters, never the query or page.
    import unicodedata
    aliases = {}
    for code in range(0x2f00, 0x2fd6):
        radical = chr(code)
        char = unicodedata.normalize('NFKC', radical)
        if len(char) == 1 and char in query:
            aliases[ord(char)] = radical
    return aliases


def pdf_page_matches(pdfium, page, text_page, query, aliases):
    with closing(text_page.search(query)) as matches:
        first = matches.get_next()
        if first is not None:
            yield first
            yield from iter(matches.get_next, None)
            return
    if not aliases:
        return
    try:
        if not 0 < text_page.count_chars() <= TEXT_CHARS:
            return
        layer, count = read_pdf_text_layer(pdfium.raw, page, text_page)
    except (pdfium.PdfiumError, ValueError):
        # Missing optional text must not hide exact matches on later pages.
        return
    if count > TEXT_CHARS:
        return
    # Retry at most once, and only for unambiguous page-local spellings.
    # PDFium still owns the indices, match lengths and highlight rectangles.
    alternate = query.translate({i: r for i, r in aliases.items() if r in layer and chr(i) not in layer})
    if alternate != query:
        with closing(text_page.search(alternate)) as matches:
            yield from iter(matches.get_next, None)


def find_pdf(data, query, password=None):
    if not valid_query(query):
        raise ValueError('Enter up to 256 characters to find in the PDF.')
    sys.path.insert(0, str(ROOT/'scripts'))
    from pdf_search_extract import load_pdfium
    pdfium = load_pdfium()
    hits = []
    with open_pdf(pdfium, data, password) as document:
        aliases = notes_pdf_aliases(pdfium.raw, document, query)
        pages = min(len(document), MAX_SEARCH_PAGES)
        for index in range(pages):
            with closing(document[index]) as page, closing(page.get_textpage()) as text_page:
                with closing(pdf_page_matches(pdfium, page, text_page, query, aliases)) as matches:
                    for occurrence in matches:
                        rects = min(text_page.count_rects(*occurrence), MAX_MATCH_RECTS)
                        boxes = [box for i in range(rects)
                                 if (box := match_rect(pdfium.raw, page, text_page.get_rect(i)))]
                        if boxes:
                            if len(hits) == MAX_MATCHES:
                                return dict(status='ready', hits=hits, limited=True)
                            hits.append(dict(page=index + 1, boxes=boxes))
        return dict(status='ready', hits=hits, limited=pages < len(document))


def destination_location(raw, destination):
    mode, params = destination.get_view()
    if mode == raw.PDFDEST_VIEW_XYZ:
        has_x, has_y, has_zoom = ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
        x, y, zoom = ctypes.c_float(), ctypes.c_float(), ctypes.c_float()
        if raw.FPDFDest_GetLocationInPage(destination, has_x, has_y, has_zoom, x, y, zoom):
            return {axis: value for axis, present, value in (('x', has_x.value, x.value), ('y', has_y.value, y.value))
                    if present and math.isfinite(value)}
    elif params and all(math.isfinite(value) for value in params):
        if mode in (raw.PDFDEST_VIEW_FITH, raw.PDFDEST_VIEW_FITBH):
            return dict(y=params[0])
        if mode in (raw.PDFDEST_VIEW_FITV, raw.PDFDEST_VIEW_FITBV):
            return dict(x=params[0])
        if mode == raw.PDFDEST_VIEW_FITR and len(params) == 4:
            left, bottom, right, top = params
            if left < right and bottom < top:
                return dict(x=left, y=top, right=right, bottom=bottom)
    return {}


def pdf_page_links(pdfium, document, page):
    raw = pdfium.raw
    index = ctypes.c_int()
    link = raw.FPDF_LINK()
    bounds = raw.FS_RECTF()
    pages = len(document)
    links = []
    for _ in range(MAX_PAGE_LINKS):
        if not raw.FPDFLink_Enumerate(page, index, link):
            break
        action = raw.FPDFLink_GetAction(link)
        if action and raw.FPDFAction_GetType(action) != raw.PDFACTION_GOTO:
            continue
        target = raw.FPDFLink_GetDest(document, link)
        if not target or not raw.FPDFLink_GetAnnotRect(link, bounds):
            continue
        annotation = raw.FPDFLink_GetAnnot(page, link)
        if not annotation:
            continue
        try:
            flags = raw.FPDFAnnot_GetFlags(annotation)
        finally:
            raw.FPDFPage_CloseAnnot(annotation)
        if flags & (raw.FPDF_ANNOT_FLAG_INVISIBLE | raw.FPDF_ANNOT_FLAG_HIDDEN | raw.FPDF_ANNOT_FLAG_NOVIEW):
            continue
        dest = pdfium.PdfDest(target, document)
        target_page = dest.get_index()
        box = match_rect(raw, page, (bounds.left, bounds.bottom, bounds.right, bounds.top))
        if 0 <= target_page < pages and box:
            links.append(dict(box, page=target_page + 1, position=destination_location(raw, dest)))
    return links


def pdf_outline(data, password=None):
    sys.path.insert(0, str(ROOT/'scripts'))
    from pdf_search_extract import load_pdfium
    entries = []
    limited = False
    pdfium = load_pdfium()
    with open_pdf(pdfium, data, password) as document:
        pages = len(document)
        for index, bookmark in enumerate(document.get_toc(max_depth=MAX_OUTLINE_DEPTH)):
            if index == MAX_OUTLINE_ENTRIES:
                limited = True
                break
            if bookmark.level == MAX_OUTLINE_DEPTH - 1 and bookmark.get_count():
                limited = True
            action = pdfium.raw.FPDFBookmark_GetAction(bookmark)
            if action and pdfium.raw.FPDFAction_GetType(action) != pdfium.raw.PDFACTION_GOTO:
                continue
            destination = bookmark.get_dest()
            page = destination.get_index() if destination is not None else None
            if page is None or not 0 <= page < pages:
                continue
            title = ''.join(char if char.isprintable() else ' ' for char in bookmark.get_title()[:MAX_OUTLINE_TITLE]).strip()
            entry = dict(title=title or f'Page {page + 1}', level=bookmark.level, page=page + 1)
            if position := destination_location(pdfium.raw, destination):
                entry['position'] = position
            entries.append(entry)
    return dict(status='ready', entries=entries, limited=limited)


def text(data,total):
    encoding='utf-8';bom=0
    if data.startswith(codecs.BOM_UTF16_LE):encoding='utf-16-le';bom=2
    elif data.startswith(codecs.BOM_UTF16_BE):encoding='utf-16-be';bom=2
    elif data.startswith(codecs.BOM_UTF8):bom=3
    if encoding=='utf-8':
        if b'\0'in data:return dict(status='unsupported',kind='binary',message='Preview is not available for this file type.')
        controls=sum(c<32 and c not in (9,10,13)for c in data)
        if controls>max(4,len(data)//100):return dict(status='unsupported',kind='binary',message='Preview is not available for this file type.')
    limited=len(data)>TEXT_BYTES or total>len(data)
    prefix=data[:TEXT_BYTES]
    decoder=codecs.getincrementaldecoder(encoding)(errors='replace')
    value=decoder.decode(prefix[bom:],final=not limited)
    truncated=limited or len(value)>TEXT_CHARS
    value=value[:TEXT_CHARS]
    value=''.join(c if (ord(c)>=32 and ord(c)!=127)or c in '\n\r\t'else '\\x'+format(ord(c),'02x')for c in value)
    truncated=truncated or len(value)>TEXT_CHARS
    value=value[:TEXT_CHARS]
    return dict(status='ready',kind='text',text=value,encoding=encoding,truncated=truncated,
                message='Preview limited to the first 256 KiB / 100,000 characters.' if truncated else ('Some bytes could not be decoded.'if '\ufffd'in value else ''))


def open_listed_file(path, expected, *, conflict=False):
    # Resolve a file descriptor before opening for reads. A replaced link
    # can lead to a special file even when the scanned target was regular.
    reference = os.open(path, os.O_PATH | (os.O_NOFOLLOW if conflict else 0))
    try:
        target = identity(os.fstat(reference))
        limit = CONFLICT_TEXT_BYTES if conflict else THUMBNAIL_MAX_FILE
        if target != expected or not stat.S_ISREG(target['mode']) or target['size'] > limit:
            if conflict:
                raise ValueError('The conflicting file is no longer available for text preview.')
            raise ValueError('The thumbnail source is no longer the listed image.')
        return os.open(f'/proc/self/fd/{reference}', os.O_RDONLY | os.O_NONBLOCK)
    finally:
        os.close(reference)


def conflict_text(item):
    path, expected = item['path'], item['identity']
    fd = open_listed_file(path, expected, conflict=True)
    try:
        data = os.read(fd, expected['size'])
        if (len(data) != expected['size'] or identity(os.fstat(fd)) != expected
                or identity(os.lstat(path)) != expected):
            raise ValueError('The file changed while reading its text.')
        result = text(data, len(data))
        if result['status'] != 'ready' or result['message']:
            raise ValueError('Text preview is unavailable.')
        return result['text']
    finally:
        os.close(fd)


def preview(request):
    if 'compare_with' in request:
        # Never send a conflict through the image, SVG or PDF decoders.
        return dict(status='ready', texts=[conflict_text(request), conflict_text(request['compare_with'])])
    path=request['path'];before=identity(os.lstat(path))
    thumbnail = request.get('thumbnail') is True
    clipboard=request.get('clipboard',False)
    searching = 'query' in request
    outlining = request.get('outline') is True
    labeling = 'page_label_query' in request
    reading_page_text = request.get('pdf_page_text') is True
    pdf_metadata = searching or outlining or labeling or reading_page_text
    playing = request.get('animation', False)
    password = request.get('password')
    if 'password' in request and not valid_pdf_password(password):
        raise ValueError('Enter a valid PDF password.')
    if before!=request['identity']:raise ValueError('The selected item changed. Refresh the folder and try again.')
    if thumbnail:
        fd = open_listed_file(path, request['listed_target_identity'])
    else:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        target=identity(os.fstat(fd))
        if ((password is not None or outlining or labeling or reading_page_text or request.get('expected_kind') == 'pdf')
                and target != request.get('target_identity')
                or searching and target != request.get('target_identity', target)):
            raise ValueError('The PDF changed. Reopen its preview and try again.')
        if ((playing and (clipboard or pdf_metadata or password is not None or 'target_identity' not in request))
                or target != request.get('target_identity', target)):
            raise ValueError('The image changed. Reopen its preview and try again.')
        if target != request.get('listed_target_identity', target):
            raise ValueError('The linked file changed. Choose Retry to preview the current target.')
        if not stat.S_ISREG(target['mode']):return dict(status='unsupported',kind='special',message='Preview is available for regular files only.')
        if identity(os.lstat(path))!=before:raise ValueError('The selected item changed while opening it.')
        head=bytearray();head_limit=min(target['size'],TEXT_BYTES+4)
        while len(head)<head_limit:
            part=os.read(fd,head_limit-len(head))
            if not part:break
            head.extend(part)
        head=bytes(head)
        width=max(64,min(MAX_RENDER,int(request.get('width',1024))));height=max(64,min(MAX_RENDER,int(request.get('height',768))))
        if thumbnail:
            width = height = THUMBNAIL_EDGE
        try:
            is_pdf=head.lstrip().startswith(b'%PDF-')
            if pdf_metadata and not is_pdf:
                if reading_page_text:
                    raise ValueError('Page Text is available for PDF previews only.')
                if labeling:
                    raise ValueError('Page labels are available for PDF previews only.')
                raise ValueError('Find is available for PDF previews only.' if searching
                                 else 'Contents are available for PDF previews only.')
            if password is not None and (not is_pdf or clipboard):
                raise ValueError('The selected item is no longer a PDF preview.')
            image_format = ''
            if not pdf_metadata:
                QImageReader = image_reader()
                from PySide6.QtCore import QBuffer, QByteArray, QCoreApplication, QIODevice
                extension = os.path.splitext(os.fsdecode(path))[1].lower().removeprefix('.')
                if head.startswith(b'\x1f\x8b'):
                    # Bound decompression explicitly instead of probing through Qt's SVGZ decoder.
                    if extension in SVG_FORMATS:
                        image_format = 'svgz'
                else:
                    probe=QBuffer();probe.setData(QByteArray(head));probe.open(QIODevice.ReadOnly)
                    image_format=bytes(QImageReader.imageFormat(probe)).decode()
                    if not image_format and extension in SVG_FORMATS:
                        image_format = 'svg'
            vector = image_format in SVG_FORMATS
            if thumbnail and (is_pdf or image_format not in FORMATS):
                return dict(status='unsupported')
            if playing and image_format not in ANIMATION_FORMATS:
                raise ValueError('Playback is available for animated GIF and WebP files.')
            if clipboard and (is_pdf or (image_format not in FORMATS and not vector)):
                raise ValueError('The selected file is not a supported image.')
            if is_pdf or image_format:
                if vector and target['size'] > MAX_SVG_BYTES:
                    raise ValueError('This SVG exceeds the 8 MiB file limit.')
                if target['size']>MAX_FILE:raise ValueError('This file exceeds the 64 MiB image/PDF preview limit.')
                if image_format and image_format not in FORMATS and not vector:
                    result=dict(status='unsupported',kind='image',message='Preview is not available for this image format.')
                else:
                    data=bytearray(head)
                    while len(data)<target['size']:
                        chunk=os.read(fd,min(1024*1024,target['size']-len(data)))
                        if not chunk:break
                        data.extend(chunk)
                    if searching:
                        result = find_pdf(bytes(data), request['query'], password)
                    elif outlining:
                        result = pdf_outline(bytes(data), password)
                    elif labeling:
                        result = find_pdf_label(bytes(data), request['page_label_query'], request.get('page'), password)
                    elif reading_page_text:
                        result = read_pdf_page_text(bytes(data), request.get('page'), password,
                                                    ocr_rotation=request.get('pdf_ocr_rotation'))
                    elif vector:
                        from PySide6.QtGui import QGuiApplication
                        from preview_svg import decode_svg
                        application = QGuiApplication(['luma-preview', '-platform', 'offscreen'])
                        image, size = decode_svg(bytes(data), width, height, image_format, original_size=clipboard)
                        result = png_result(image, clipboard=clipboard, kind='image', width=size.width(),
                                            height=size.height(), format=image_format)
                    elif is_pdf:
                        application = QCoreApplication([])
                        page_height = MAX_RENDER if request.get('fit_pdf_width') is True else height
                        result = pdf(bytes(data), width, page_height, int(request.get('page', 0)), password)
                    else:
                        application = QCoreApplication([])
                        if playing:
                            result = animation(bytes(data), width, height, image_format)
                        else:
                            page = int(request.get('page', 0)) if image_format == 'tiff' else 0
                            result = raster(bytes(data), width, height, image_format, page=page, clipboard=clipboard)
            else:result=text(head,target['size'])
        except PdfPasswordRequired:
            result = dict(status='password_required', kind='pdf',
                          message='Incorrect PDF password. Try again.' if password is not None
                          else 'Enter the password to preview this PDF.')
        except Exception as error:
            result=dict(status='error',message=str(error)or 'This preview could not be read.')
        if (identity(os.fstat(fd)) != target or identity(os.lstat(path)) != before
                or stat.S_ISLNK(before['mode']) and identity(os.stat(path)) != target):
            raise ValueError('The file changed while its preview was being read. Try again.')
        return dict(result,source_identity=before,target_identity=target,bytes_read=os.lseek(fd,0,os.SEEK_CUR))
    finally:os.close(fd)


def main():
    resource.setrlimit(resource.RLIMIT_CPU,(5,5))
    resource.setrlimit(resource.RLIMIT_AS,(1536*1024*1024,1536*1024*1024))
    resource.setrlimit(resource.RLIMIT_NOFILE,(64,64))
    libc=ctypes.CDLL(None,use_errno=True)
    if libc.prctl(1,9,0,0,0):raise OSError('Could not supervise the preview process')
    line=sys.stdin.buffer.readline(65537)
    if len(line)>65536:raise ValueError('The preview request exceeds its limit.')
    request=json.loads(line)
    if os.getppid()!=request['parent_pid']:return 1
    try:result=preview(request)
    except Exception as error:result=dict(status='error',message=str(error)or 'This preview could not be read.')
    print(json.dumps(result,ensure_ascii=True),flush=True)
    return 0


if __name__=='__main__':raise SystemExit(main())
