"""Generate disposable text, raster, SVG and PDF preview sources."""
import codecs
import gzip
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import zlib

ROOT=Path(__file__).resolve().parents[1]
PROTECTED_FIXTURE = ROOT/'tests/fixtures/preview-protected.pdf'
PROTECTED_PASSWORD = 'FixturePreview-43'
PDF_SCAN_TEXT = 'COPPER HARBOR RECEIPT'
JPEG_QUADRANTS = ((255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0))
EXIF_RGBA = ((255, 0, 0, 255), (0, 255, 0, 255), (0, 0, 255, 127), (255, 255, 0, 255))


def png(width=240,height=160):
    def chunk(kind,data):return struct.pack('>I',len(data))+kind+data+struct.pack('>I',zlib.crc32(kind+data)&0xffffffff)
    pixels=b''.join(b'\0'+(b'\xff\0\0'*(width//2)+b'\0\0\xff'*(width-width//2))for _ in range(height))
    return b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',width,height,8,2,0,0,0))+chunk(b'IDAT',zlib.compress(pixels))+chunk(b'IEND',b'')


VECTOR_SVG = b'''<svg xmlns="http://www.w3.org/2000/svg" width="240" height="160">
  <defs><rect id="tile" width="120" height="120"/></defs>
  <use href="#tile" y="40" fill="#ff0000"/>
  <rect x="120" y="40" width="120" height="120" fill="#0000ff"/>
  <text x="8" y="25" font-size="18">SVG preview</text>
</svg>'''


def animated(directory):
    from PIL import Image

    red = Image.new('RGB', (240, 160), (255, 0, 0))
    blue = Image.new('RGB', red.size, (0, 0, 255))
    red.save(directory/'17-animation.gif', save_all=True, append_images=[blue], duration=[480, 720], loop=0)
    red.save(directory/'18-animation.webp', save_all=True, append_images=[blue], duration=[480, 720],
             loop=1, lossless=True)
    red.save(directory/'19-still.gif')
    oriented_raster(directory/'20-oriented.webp', 6, animated=True)


def quadrant_image(colors):
    from PIL import Image

    image = Image.new('RGBA' if len(colors[0]) == 4 else 'RGB', (1200, 800))
    for index, color in enumerate(colors):
        x, y = index % 2 * 600, index // 2 * 400
        image.paste(color, (x, y, x + 600, y + 400))
    return image


def oriented_jpeg(path, orientation):
    from PIL import Image

    exif = Image.Exif()
    exif[274] = orientation
    quadrant_image(JPEG_QUADRANTS).save(path, quality=100, subsampling=0, exif=exif)


def oriented_raster(path, orientation, *, animated=False):
    from PIL import Image

    exif = Image.Exif()
    exif[274] = orientation
    if animated:
        first = quadrant_image(JPEG_QUADRANTS)
        second = quadrant_image(JPEG_QUADRANTS[::-1])
        first.save(path, save_all=True, append_images=[second], duration=[480, 720], loop=1, lossless=True, exif=exif)
    else:
        quadrant_image(EXIF_RGBA).save(path, lossless=True, exif=exif)


def bookmarked_pdf(path, *, positioned=False, links=False, page_label_prefix=None):
    chapter = ('\ufeff中文章节').encode('utf-16-be').hex().encode()
    labels = b''
    if page_label_prefix is not None:
        prefix = ('\ufeff' + page_label_prefix).encode('utf-16-be').hex().encode()
        labels = b' /PageLabels << /Nums [0 << /S /r >> 1 << /S /D >> 2 << /P <' + prefix + b'> /S /D /St 7 >>] >>'
    objects = [
        b'<< /Type /Catalog /Pages 2 0 R /Outlines 9 0 R' + labels + b' >>',
        b'<< /Type /Pages /Count 3 /Kids [3 0 R 5 0 R 7 0 R] >>',
    ]
    for stream_id, rgb in ((4, b'1 0 0'), (6, b'0 0 1'), (8, b'0 1 0')):
        crop = ' /CropBox [20 40 220 280] /Rotate 90' if positioned and stream_id == 8 else ''
        annotations = {4: '17 0 R 18 0 R 19 0 R 20 0 R', 6: '21 0 R', 8: '22 0 R'}
        annots = f' /Annots [{annotations[stream_id]}]' if links else ''
        page = f'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 240 320] /Contents {stream_id} 0 R{crop}{annots} >>'.encode()
        paint = rgb + b' rg 0 0 240 320 re f\n'
        if positioned and stream_id == 6:
            paint += b'1 0 0 rg 0 122 240 58 re f\n1 1 0 rg 0 26 240 55 re f\n'
        objects.extend((page, b'<< /Length %d >>\nstream\n' % len(paint) + paint + b'endstream'))
    children = b'/Last 15 0 R /Count 3' if positioned else b'/Last 11 0 R /Count 1'
    chapter_location = b'/XYZ null 176 null] /Next 14 0 R' if positioned else b'/Fit]'
    appendix_location = b'/FitR 80 92 120 180' if positioned else b'/Fit'
    last_bookmark = b'/Last 16 0 R /Count 7' if positioned else b'/Last 13 0 R /Count 4'
    appendix_next = b' /Next 16 0 R' if positioned else b''
    objects.extend((
        b'<< /Type /Outlines /First 10 0 R ' + last_bookmark + b' >>',
        b'<< /Title (Introduction) /Parent 9 0 R /Dest [3 0 R /Fit] /Next 12 0 R /First 11 0 R ' + children + b' >>',
        b'<< /Title <' + chapter + b'> /Parent 10 0 R /Dest [5 0 R ' + chapter_location + b' >>',
        b'<< /Title (External reference) /Parent 9 0 R /Prev 10 0 R /Next 13 0 R '
        b'/A << /S /URI /URI (https://example.invalid/) >> >>',
        b'<< /Title (Appendix) /Parent 9 0 R /Prev 12 0 R /Dest [7 0 R ' + appendix_location + b']' + appendix_next + b' >>',
    ))
    if positioned:
        objects.extend((
            b'<< /Title (Later chapter) /Parent 10 0 R /A << /S /GoTo /D [5 0 R /FitH 84] >> /Prev 11 0 R /Next 15 0 R >>',
            b'<< /Title (Left column) /Parent 10 0 R /Dest [5 0 R /FitV 84] /Prev 14 0 R >>',
            b'<< /Title (Another document) /Parent 9 0 R /Prev 13 0 R /A << /S /GoToR /F (sample.pdf) /D [1 /Fit] >> >>',
        ))
    if links:
        assert positioned
        objects.extend((
            b'<< /Subtype /Link /Rect [60 238 180 280] /Dest [5 0 R /XYZ null 280 null] >>',
            b'<< /Subtype /Link /Rect [60 180 180 222] /A << /S /URI /URI (https://example.invalid/) >> >>',
            b'<< /Subtype /Link /Rect [60 122 180 164] /A << /S /GoToR /F (another.pdf) /D [2 /Fit] >> >>',
            b'<< /Subtype /Link /Rect [60 64 180 106] /F 2 /Dest [7 0 R /Fit] >>',
            b'<< /Subtype /Link /Rect [60 227 180 267] /A << /S /GoTo /D [5 0 R /FitH 84] >> >>',
            b'<< /Subtype /Link /Rect [78 112 140 160] /Dest [3 0 R /Fit] >>',
        ))
    write_pdf_objects(path, objects)


def write_pdf_objects(path, objects):
    pdf = bytearray(b'%PDF-1.4\n')
    offsets = [0]
    for number, value in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(b'%d 0 obj\n' % number + value + b'\nendobj\n')
    xref = len(pdf)
    pdf.extend(b'xref\n0 %d\n0000000000 65535 f \n' % len(offsets))
    for offset in offsets[1:]:
        pdf.extend(b'%010d 00000 n \n' % offset)
    pdf.extend(b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % (len(offsets), xref))
    path.write_bytes(pdf)


def pdf_page_text_fixture(path):
    from PIL import Image, ImageDraw, ImageFont

    objects = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Count 3 /Kids [3 0 R 5 0 R 7 0 R] >>',
    ]
    pages = (
        b'BT /F1 14 Tf 20 230 Td (Visible page <text>) Tj 0 115 Td (Outside the crop) Tj ET\n',
        b'BT /F1 14 Tf 20 230 Td (Second page line) Tj ET\n',
        b'q 276 0 0 60 12 140 cm /Scan Do Q\nq 276 0 0 60 12 325 cm /Outside Do Q\n',
    )
    for index, paint in enumerate(pages):
        crop = b' /CropBox [0 0 220 300]' if index == 0 else b''
        xobjects = b''
        if index == 2:
            crop = b' /CropBox [0 0 300 300] /Rotate 90'
            xobjects = b' /XObject << /Scan 10 0 R /Outside 11 0 R >>'
        objects.extend((
            b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 400]' + crop
            + b' /Resources << /Font << /F1 9 0 R >>' + xobjects + b' >> /Contents %d 0 R >>' % (index * 2 + 4),
            b'<< /Length %d >>\nstream\n' % len(paint) + paint + b'endstream',
        ))
    objects.append(b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>')
    for text in (PDF_SCAN_TEXT, 'OUTSIDE THE CROP'):
        scan = Image.new('L', (1100, 250), color=255)
        font = ImageFont.truetype('DejaVuSans-Bold.ttf', 70)
        ImageDraw.Draw(scan).text((36, 80), text, fill=0, font=font)
        pixels = zlib.compress(scan.tobytes())
        objects.append(b'<< /Type /XObject /Subtype /Image /Width 1100 /Height 250 /ColorSpace /DeviceGray '
                       b'/BitsPerComponent 8 /Filter /FlateDecode /Length %d >>\nstream\n' % len(pixels)
                       + pixels + b'\nendstream')
    write_pdf_objects(path, objects)


def create(directory, *, third_page=False, search_text=False, protected=False, center_marker=False):
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    content='<b>Literal preview</b>\n中文与 emoji 🐱 · e\u0301\nمرحبا — Hello\n'
    (directory/'01-text.txt').write_text(content)
    (directory/'02-image.png').write_bytes(png())
    (directory/'04-binary.bin').write_bytes(b'\0\1\2binary')
    (directory/'05-large.txt').write_bytes(('bounded text 中文\n'*50000).encode())
    (directory/'06-utf16.txt').write_bytes(codecs.BOM_UTF16_LE+'UTF16 中文\n'.encode('utf-16-le'))
    (directory/'07-broken.pdf').write_bytes(b'%PDF-1.7\nnot a PDF\n')
    (directory/'08-vector.svg').write_bytes(VECTOR_SVG)
    (directory/'08-vector.svgz').write_bytes(gzip.compress(VECTOR_SVG, mtime=0))
    (directory/'09-link.txt').symlink_to('01-text.txt')
    (directory/'10-fifo').unlink(missing_ok=True);os.mkfifo(directory/'10-fifo')
    request=str(directory/'03-pages.pdf')
    code='''import os,sys
os.environ['QT_QPA_PLATFORM']='offscreen'
from PySide6.QtGui import QGuiApplication,QPdfWriter,QPainter,QColor,QFont
app=QGuiApplication([])
writer=QPdfWriter(sys.argv[1]);writer.setResolution(72)
painter=QPainter(writer)
painter.fillRect(0,0,writer.width(),writer.height(),QColor('white'))
painter.fillRect(20,20,180,120,QColor('red'));painter.setPen(QColor('black'));painter.setFont(QFont('sans',24));painter.drawText(20,190,'PDF Page One')
assert writer.newPage()
painter.fillRect(0,0,writer.width(),writer.height(),QColor('white'))
painter.fillRect(20,20,180,120,QColor('blue'));painter.drawText(20,190,'PDF Page Two')
if sys.argv[4] == 'True':
    painter.fillRect(150,330,300,240,QColor('blue'))
if sys.argv[3] == 'True':
    painter.drawText(30,300,'Search marker')
if sys.argv[2] == 'True':
    assert writer.newPage()
    painter.fillRect(0,0,writer.width(),writer.height(),QColor('white'))
    painter.fillRect(20,20,180,120,QColor('lime'));painter.drawText(20,190,'PDF Page Three')
    if sys.argv[3] == 'True':
        painter.drawText(250,660,'search marker')
        painter.drawText(45,710,'SEARCH MARKER')
painter.end()
'''
    subprocess.run([str(ROOT/'.local/venv/bin/python'), '-c', code, request, str(third_page), str(search_text),
                    str(center_marker)],
                   check=True, capture_output=True)
    if protected:
        shutil.copyfile(PROTECTED_FIXTURE, directory/'15-protected.pdf')
        shutil.copyfile(PROTECTED_FIXTURE, directory/'16-another.pdf')
    return content
