#!/usr/bin/env python3
"""Actual bounded preview worker with private text, raster, SVG and PDF sources."""
import base64
from contextlib import closing
import ctypes
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import signal
import struct
import subprocess
import sys
import tempfile
import time
import traceback
import zlib

from PIL import Image
from pdf_search_extract import load_pdfium
from preview_fixtures import animated, bookmarked_pdf, create, oriented_jpeg, oriented_raster, pdf_page_text_fixture, png, EXIF_RGBA, JPEG_QUADRANTS, VECTOR_SVG, PDF_SCAN_TEXT, PROTECTED_FIXTURE, PROTECTED_PASSWORD
ROOT=Path(__file__).resolve().parents[1];WORKER=ROOT/'files/preview_worker.py'


def identity(path):
    s=os.lstat(path);return dict(dev=s.st_dev,ino=s.st_ino,mode=s.st_mode,size=s.st_size,mtime=s.st_mtime_ns,ctime=s.st_ctime_ns)


def sample_raster(encoded):
    with Image.open(io.BytesIO(base64.b64decode(encoded))) as raster:
        assert raster.getexif().get(274, 1) == 1
        canvas = raster.convert('RGBA')
    samples = [canvas.getpixel((canvas.width * x // 4, canvas.height * y // 4))
               for y in (1, 3) for x in (1, 3)]
    return dict(size=canvas.size, samples=samples)


def main():
    run=ROOT/'.local/verification'/f'preview-reader-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}';run.mkdir(parents=True)
    paths = [WORKER, WORKER.with_name('preview_svg.py'), ROOT/'scripts/preview_runtime.py',
             ROOT/'dependencies/preview/source.json', Path(__file__), ROOT/'scripts/preview_fixtures.py',
             ROOT/'scripts/raster_image.py', ROOT/'scripts/pdf_search_extract.py', ROOT/'scripts/pdf_search_ocr.py',
             ROOT/'scripts/ocr_runtime.py', ROOT/'dependencies/ocr/runtime.sha256',
             ROOT/'dependencies/ocr/orientation.sha256', PROTECTED_FIXTURE]
    result=dict(scope=__doc__,checks=[],sources={str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest()for p in paths})
    children=[]
    libc=ctypes.CDLL(None,use_errno=True);assert libc.prctl(36,1,0,0,0)==0
    try:
        with tempfile.TemporaryDirectory(prefix='fixture-',dir=run)as temporary:
            folder=Path(temporary);expected=create(folder,protected=True)
            animated(folder)
            def read(name,**values):
                path=folder/name;request=dict(path=str(path),identity=identity(path),parent_pid=os.getpid(),width=640,height=480,page=0);request.update(values)
                process=subprocess.Popen([str(ROOT/'.local/venv/bin/python'),str(WORKER)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE);children.append(process)
                out,err=process.communicate(json.dumps(request,ensure_ascii=True).encode()+b'\n',timeout=20)
                assert process.returncode==0,err.decode()
                value=json.loads(out)
                if 'password' in request:
                    escaped = json.dumps(request['password'], ensure_ascii=True)[1:-1].encode()
                    assert escaped not in out and request['password'].encode() not in err
                    request['password'] = '<redacted>'
                details = {k:v for k,v in value.items() if k not in ('image', 'frames')}
                if 'frames' in value:
                    details['frame_delays'] = [frame['delay'] for frame in value['frames']]
                result.setdefault('runs',[]).append(dict(request=request,result=details,stderr=err.decode()[-4096:]))
                return value
            def check(name):result['checks'].append(dict(name=name,passed=True));print(name,flush=True)
            value=read('01-text.txt');assert value['status']=='ready'and value['text']==expected and not value['truncated']
            check('actual UTF8 plaintext retains literal HTML, Chinese, emoji, combining mark and RTL without execution')
            value=read('02-image.png');image=Image.open(io.BytesIO(base64.b64decode(value['image']))).convert('RGB')
            assert value['format']=='png'and image.size==(240,160)and image.getpixel((60,80))==(255,0,0)and image.getpixel((180,80))==(0,0,255)
            check('actual PNG is decoded outside GUI and returned pixels match both source color regions')

            orientations = ((0, 1, 2, 3), (1, 0, 3, 2), (3, 2, 1, 0), (2, 3, 0, 1),
                            (0, 2, 1, 3), (2, 0, 3, 1), (3, 1, 2, 0), (1, 3, 0, 2))
            jpeg_views = result['jpeg_orientation'] = []
            for orientation, order in enumerate(orientations, 1):
                name = f'camera-orientation-{orientation}.jpg'
                path = folder/name
                oriented_jpeg(path, orientation)
                original_hash = hashlib.sha256(path.read_bytes()).hexdigest()
                for clipboard in (False, True):
                    value = read(name, width=320, height=600, clipboard=clipboard)
                    assert value['status'] == 'ready' and value['format'] == 'jpeg', value.get('message')
                    with Image.open(io.BytesIO(base64.b64decode(value['image']))) as raster:
                        canvas = raster.convert('RGB')
                    samples = [canvas.getpixel((canvas.width * x // 4, canvas.height * y // 4))
                               for y in (1, 3) for x in (1, 3)]
                    expected_colors = [JPEG_QUADRANTS[index] for index in order]
                    assert all(max(abs(a - b) for a, b in zip(actual, wanted)) <= 4
                               for actual, wanted in zip(samples, expected_colors)), (orientation, samples)
                    jpeg_views.append(dict(orientation=orientation, clipboard=clipboard, image_dimensions=canvas.size,
                                           reported_size=(value['width'], value['height']), samples=samples))
                assert hashlib.sha256(path.read_bytes()).hexdigest() == original_hash
            for view in jpeg_views:
                swap_axes = view['orientation'] >= 5
                displayed_size = (800, 1200) if swap_axes else (1200, 800)
                fitted_size = (320, 480) if swap_axes else (320, 213)
                assert view['reported_size'] == displayed_size, view
                assert view['image_dimensions'] == (displayed_size if view['clipboard'] else fitted_size), view
            check('all eight JPEG orientations report upright dimensions and fit the display bounds')
            check('full-resolution JPEG PNG copies mirror and rotate the same four source regions')

            raster_views = result['png_webp_orientation'] = []
            for file_format in ('png', 'webp'):
                for orientation in range(1, 10):
                    name = f'camera-orientation-{orientation}.{file_format}'
                    path = folder/name
                    oriented_raster(path, orientation)
                    original_hash = hashlib.sha256(path.read_bytes()).hexdigest()
                    view = read(name, width=320, height=600)
                    copy = read(name, clipboard=True, target_identity=view['target_identity'])
                    assert view['status'] == copy['status'] == 'ready', (view.get('message'), copy.get('message'))
                    raster_views.append(dict(format=file_format, orientation=orientation,
                                             reported_size=(view['width'], view['height']),
                                             preview=sample_raster(view['image']), copy=sample_raster(copy['image'])))
                    assert hashlib.sha256(path.read_bytes()).hexdigest() == original_hash

            name = '20-oriented.webp'
            poster = read(name, width=320, height=600)
            assert poster['status'] == 'ready' and poster['animated']
            frames = read(name, width=320, height=600, animation=True, target_identity=poster['target_identity'])
            assert frames['status'] == 'ready' and frames['repeats'] == 0
            assert [frame['delay'] for frame in frames['frames']] == [480, 720]
            copied = read(name, clipboard=True, target_identity=poster['target_identity'])
            assert copied['status'] == 'ready', copied.get('message')
            motion = result['oriented_webp_motion'] = dict(
                reported_size=(poster['width'], poster['height']), poster=sample_raster(poster['image']),
                copy=sample_raster(copied['image']), frames=[sample_raster(frame['png']) for frame in frames['frames']])

            for view in raster_views:
                orientation = view['orientation'] if view['orientation'] <= 8 else 1
                swap_axes = orientation >= 5
                upright = (800, 1200) if swap_axes else (1200, 800)
                fitted = (320, 480) if swap_axes else (320, 213)
                expected_colors = [EXIF_RGBA[index] for index in orientations[orientation - 1]]
                assert view['reported_size'] == upright and view['preview']['size'] == fitted, view
                assert view['copy']['size'] == upright and view['copy']['samples'] == expected_colors, view
                assert view['preview']['samples'] == expected_colors, view
            check('PNG and WebP mirror and rotate all eight ways, preserving RGBA and copy size, and ignore an invalid tag')

            opaque = [(*color, 255) for color in JPEG_QUADRANTS]
            first = [opaque[index] for index in orientations[5]]
            second = [opaque[3 - index] for index in orientations[5]]
            assert motion['reported_size'] == (800, 1200), motion
            assert motion['copy'] == dict(size=(800, 1200), samples=first), motion
            assert motion['poster'] == dict(size=(320, 480), samples=first), motion
            assert motion['frames'] == [dict(size=(320, 480), samples=pixels) for pixels in (first, second)], motion
            check('animated WebP uses the same upright orientation for its poster, full-size copy and every composed frame')

            first_page = Image.new('RGB', (96, 64), (30, 60, 90))
            second_page = Image.new('RGB', (64, 96), (240, 200, 160))
            tiff_pages = result['tiff_pages'] = {}
            for codec in ('raw', 'tiff_lzw'):
                name = f'scan-{codec}.tiff'
                first_page.save(folder/name, compression=codec, save_all=True, append_images=[second_page])
                value = read(name)
                assert value['status'] == 'ready' and value['format'] == 'tiff' and not value['animated'], value.get('message')
                with Image.open(io.BytesIO(base64.b64decode(value['image']))) as frame:
                    assert frame.size == first_page.size and frame.convert('RGB').getpixel((48, 32)) == (30, 60, 90)
                second = read(name, page=1, target_identity=value['target_identity'])
                assert second['status'] == 'ready', second.get('message')
                with Image.open(io.BytesIO(base64.b64decode(second['image']))) as frame:
                    sample = frame.convert('RGB').getpixel((frame.width // 2, frame.height // 2))
                    tiff_pages[codec] = dict(pages=value.get('pages'), size=frame.size, sample=sample)
                    assert value.get('pages') == second.get('pages') == 2 and second.get('page') == 1, tiff_pages
                    assert frame.size == second_page.size and sample == (240, 200, 160), tiff_pages
                copied = read(name, page=1, clipboard=True, target_identity=value['target_identity'])
                assert copied['status'] == 'ready', copied.get('message')
                with Image.open(io.BytesIO(base64.b64decode(copied['image']))) as frame:
                    assert frame.size == second_page.size and frame.convert('RGB').getpixel((32, 48)) == (240, 200, 160)
                for invalid in (-1, 2):
                    rejected = read(name, page=invalid)
                    assert rejected['status'] == 'error' and 'image' not in rejected, rejected
            check('raw and LZW TIFF count both pages, render and copy the requested raster, and reject out-of-range pages')

            target = folder/'scan-tiff_lzw.tiff'
            (folder/'scan-link.tiff').symlink_to(target.name)
            selected = read('scan-link.tiff')
            replacement = folder/'replacement.tiff'
            second_page.save(replacement)
            replacement.replace(target)
            rejected = read('scan-link.tiff', page=1, clipboard=True, target_identity=selected['target_identity'])
            assert rejected['status'] == 'error' and 'changed' in rejected['message'] and 'image' not in rejected, rejected
            check('a TIFF page request bound to a selected symlink target refuses its replacement')

            (folder/'truncated.tiff').write_bytes((folder/'scan-raw.tiff').read_bytes()[:256])
            damaged_tiff = read('truncated.tiff')
            assert damaged_tiff['status'] == 'error' and 'image' not in damaged_tiff, damaged_tiff
            check('a TIFF with incomplete pixel data returns a bounded worker error')

            for name, repeats in (('17-animation.gif', -1), ('18-animation.webp', 0)):
                poster = read(name)
                assert poster['status'] == 'ready' and poster['animated'] and 'frames' not in poster
                playback = read(name, width=120, height=80, animation=True, target_identity=poster['target_identity'])
                assert playback['status'] == 'ready' and playback['repeats'] == repeats, playback.get('message')
                frames = playback['frames']
                assert [frame['delay'] for frame in frames] == [480, 720]
                for frame, color in zip(frames, ((255, 0, 0), (0, 0, 255))):
                    canvas = Image.open(io.BytesIO(base64.b64decode(frame['png']))).convert('RGB')
                    assert canvas.size == (120, 80) and canvas.getpixel((60, 40)) == color
                copied = read(name, width=120, height=80, clipboard=True)
                canvas = Image.open(io.BytesIO(base64.b64decode(copied['image']))).convert('RGB')
                assert canvas.size == (240, 160) and canvas.getpixel((120, 80)) == (255, 0, 0)
            assert read('19-still.gif')['animated'] is False
            check('animated GIF and WebP decode timed frames and loop counts separately from the still preview and full-size copy')

            for image_format in ('gif', 'webp'):
                name = f'transparent.{image_format}'
                if image_format == 'gif':
                    palette = [0, 0, 0, 255, 0, 0, 0, 0, 255] + [0]*759
                    layers = [Image.new('P', (24, 16), 0) for _ in range(2)]
                    for layer in layers:
                        layer.putpalette(palette)
                    layers[0].paste(1, (0, 0, 12, 16))
                    layers[1].paste(2, (12, 0, 24, 16))
                    encoding = dict(transparency=0, disposal=2, optimize=False)
                else:
                    layers = [Image.new('RGBA', (24, 16)) for _ in range(2)]
                    for layer in layers:
                        layer.paste((125, 125, 125, 127), (0, 0, 24, 4))
                        layer.paste((125, 125, 125, 127), (0, 12, 24, 16))
                    layers[0].paste((255, 0, 0, 255), (0, 4, 12, 12))
                    layers[1].paste((0, 0, 255, 255), (12, 4, 24, 12))
                    encoding = dict(lossless=True, background=(0, 0, 0, 0))
                layers[0].save(folder/name, save_all=True, append_images=layers[1:], duration=120, **encoding)
                playback = read(name, animation=True, target_identity=identity(folder/name))
                first, second = [Image.open(io.BytesIO(base64.b64decode(frame['png']))).convert('RGBA')
                                 for frame in playback['frames']]
                assert first.getpixel((2, 8)) == (255, 0, 0, 255) and first.getpixel((18, 8))[3] == 0
                assert second.getpixel((2, 8))[3] == 0 and second.getpixel((18, 8)) == (0, 0, 255, 255)
            roi = folder/'webp-region-disposal.webp'
            left, right = [Image.new('RGBA', (24, 16)) for _ in range(2)]
            left.paste((255, 0, 0, 255), (0, 0, 12, 16))
            right.paste((0, 0, 255, 255), (12, 0, 24, 16))
            left.save(roi, save_all=True, append_images=[right], duration=120, lossless=True)
            playback = read(roi.name, animation=True, target_identity=identity(roi))
            last = Image.open(io.BytesIO(base64.b64decode(playback['frames'][1]['png']))).convert('RGB')
            assert last.getpixel((2, 8)) == (0, 0, 0) and last.getpixel((18, 8)) == (0, 0, 255)
            check('transparent GIF disposal and full or partial WebP frame compositing clear the previous frame pixels')

            red, blue = Image.new('RGB', (10, 10), 'red'), Image.new('RGB', (10, 10), 'blue')
            red.save(folder/'too-many.gif', save_all=True, append_images=[blue, red] * 60, duration=100)
            poster = read('too-many.gif')
            limited = read('too-many.gif', animation=True, target_identity=poster['target_identity'])
            assert limited['status'] == 'error' and '120 frame' in limited['message'] and 'frames' not in limited
            changed = read('17-animation.gif', animation=True, target_identity=identity(folder/'19-still.gif'))
            assert changed['status'] == 'error' and 'changed' in changed['message'] and 'frames' not in changed
            check('playback enforces the frame budget and independently rechecks the still preview source identity')

            vector_pixels = []
            for name, image_format in (('08-vector.svg', 'svg'), ('08-vector.svgz', 'svgz')):
                rendered = read(name, width=480, height=320)
                assert rendered['status'] == 'ready', rendered.get('message')
                assert (rendered['format'], rendered['width'], rendered['height']) == (image_format, 240, 160)
                canvas = Image.open(io.BytesIO(base64.b64decode(rendered['image']))).convert('RGBA')
                assert canvas.size == (480, 320)
                assert canvas.getpixel((120, 160)) == (255, 0, 0, 255)
                assert canvas.getpixel((360, 160)) == (0, 0, 255, 255)
                assert canvas.getpixel((460, 20))[3] == 0
                assert canvas.crop((0, 0, 250, 60)).getchannel('A').getextrema() == (0, 255)
                vector_pixels.append(canvas.tobytes())
                copied = read(name, width=480, height=320, clipboard=True)
                assert copied['status'] == 'ready', copied.get('message')
                canvas = Image.open(io.BytesIO(base64.b64decode(copied['image']))).convert('RGBA')
                assert canvas.size == (240, 160)
                assert canvas.getpixel((60, 80)) == (255, 0, 0, 255)
                assert canvas.getpixel((180, 80)) == (0, 0, 255, 255)
                assert canvas.getpixel((230, 10))[3] == 0
            assert vector_pixels[0] == vector_pixels[1]
            check('SVG and SVGZ paint identical scaled vector shapes, glyphs and alpha; copy renders natural-size PNG')

            def svg_image(reference, attribute='href'):
                return (f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
                        f'width="240" height="160"><image width="240" height="160" '
                        f'{attribute}="{reference}"/></svg>').encode()

            (folder/'embedded.svg').write_bytes(svg_image('data:image/png;base64,' + base64.b64encode(png()).decode()))
            embedded = read('embedded.svg', width=240, height=160)
            assert embedded['status'] == 'ready', embedded.get('message')
            canvas = Image.open(io.BytesIO(base64.b64decode(embedded['image']))).convert('RGBA')
            assert canvas.getpixel((60, 80)) == (255, 0, 0, 255)
            assert canvas.getpixel((180, 80)) == (0, 0, 255, 255)
            check('valid embedded raster data paints inside the SVG document')

            (folder/'linked.svg').write_bytes(svg_image((folder/'02-image.png').as_uri(), 'xlink:href'))
            (folder/'stylesheet.svg').write_bytes(b'<?xml-stylesheet type="text/css" href="fixture.css"?>' + VECTOR_SVG)
            (folder/'doctype.svg').write_bytes(b'<!DOCTYPE svg [<!ENTITY label "Test">]>' + VECTOR_SVG)
            (folder/'mislabeled.svg').write_bytes(svg_image('data:image/png;base64,' + base64.b64encode(VECTOR_SVG).decode()))
            for name, message in (('linked.svg', 'embedded'), ('stylesheet.svg', 'processing instructions'),
                                  ('doctype.svg', 'document types'), ('mislabeled.svg', 'raster format')):
                rejected = read(name)
                assert rejected['status'] == 'error' and message in rejected['message'] and 'image' not in rejected, rejected
            check('SVG rejects external image and stylesheet references, document types and mislabeled embedded contents')

            oversized_svg = folder/'oversized.svg'
            oversized_svg.write_bytes(VECTOR_SVG)
            with oversized_svg.open('r+b') as output:
                output.truncate(8 * 1024**2 + 1)
            (folder/'oversized.svgz').write_bytes(gzip.compress(VECTOR_SVG + b' '*(8 * 1024**2), mtime=0))
            (folder/'oversized-canvas.svg').write_bytes(VECTOR_SVG.replace(b'width="240" height="160"', b'width="10000" height="10000"'))
            (folder/'malformed.svg').write_bytes(VECTOR_SVG[:-1])
            for name, message in (('oversized.svg', '8 MiB file'), ('oversized.svgz', '8 MiB document'),
                                  ('oversized-canvas.svg', '64 megapixel'), ('malformed.svg', 'malformed')):
                rejected = read(name)
                assert rejected['status'] == 'error' and message in rejected['message'] and 'image' not in rejected, rejected
            check('SVG checks input, inflated document and canvas limits and reports malformed XML')

            pages=[]
            for page in (0,1):
                value=read('03-pages.pdf',page=page);assert value['status']=='ready'and value['pages']==2 and value['page']==page
                image=Image.open(io.BytesIO(base64.b64decode(value['image']))).convert('RGB');pages.append(image)
                color=image.getpixel((round(image.width*.2),round(image.height*.1)))
                assert color==((255,0,0)if page==0 else(0,0,255)),color
            check('real two-page Qt PDF is rendered by pinned PDFium with distinct correct page pixels')
            found = read('03-pages.pdf', query='pdf page')
            assert found['status'] == 'ready' and not found['limited']
            assert [hit['page'] for hit in found['hits']] == [1, 2]
            assert read('03-pages.pdf', query='absent')['hits'] == []
            assert read('03-pages.pdf', query='ignore\0tail')['status'] == 'error'
            assert read('03-pages.pdf', query='x'*257)['status'] == 'error'
            assert read('03-pages.pdf', query='pdf', target_identity=identity(folder/'01-text.txt'))['status'] == 'error'
            for image, hit in zip(pages, found['hits']):
                assert hit['boxes']
                for box in hit['boxes']:
                    x, y, w, h = (box[key] for key in ('x', 'y', 'width', 'height'))
                    area = image.crop((int(x*image.width), int(y*image.height),
                                       int((x+w)*image.width)+1, int((y+h)*image.height)+1))
                    assert area.width > 0 and area.height > 0 and area.convert('L').getextrema()[0] < 50
            check('case-insensitive PDF search returns actual text rectangles, rejects invalid queries and checks the rendered target identity')
            pdfium = load_pdfium()
            turned = folder/'rotated.pdf'
            with pdfium.PdfDocument(folder/'03-pages.pdf') as document:
                with closing(document[1]) as page:
                    page.set_cropbox(10, 70, 570, 780)
                    page.set_rotation(90)
                document.save(turned)
            rotated = read(turned.name, page=1)
            hits = read(turned.name, query='Page Two')['hits']
            assert [hit['page'] for hit in hits] == [2]
            canvas = Image.open(io.BytesIO(base64.b64decode(rotated['image']))).convert('L')
            boxes = hits[0]['boxes']
            left, top = min(b['x'] for b in boxes), min(b['y'] for b in boxes)
            right, bottom = max(b['x']+b['width'] for b in boxes), max(b['y']+b['height'] for b in boxes)
            assert (bottom-top)*canvas.height > (right-left)*canvas.width
            for box in boxes:
                x, y, w, h = (box[k] for k in ('x', 'y', 'width', 'height'))
                area = canvas.crop((int(x*canvas.width), int(y*canvas.height),
                                    int((x+w)*canvas.width)+1, int((y+h)*canvas.height)+1))
                assert area.getextrema()[0] < 50 and area.getextrema()[1] > 240
            check('rectangles on a cropped and rotated PDF page still align with actual glyph pixels')
            value=read('03-pages.pdf',page=99);assert value['status']=='error'
            value=read('07-broken.pdf');assert value['status']=='error'
            check('invalid page and malformed PDF return errors while the parent process remains usable')
            locked = read('15-protected.pdf')
            assert locked['status'] == 'password_required' and locked['kind'] == 'pdf' and 'image' not in locked
            target = locked['target_identity']
            wrong = read('15-protected.pdf', password='wrong-document-key', target_identity=target)
            assert wrong['status'] == 'password_required' and 'Incorrect' in wrong['message'] and 'image' not in wrong
            assert read('15-protected.pdf', password='try\0truncated', target_identity=target)['status'] == 'error'
            check('encrypted PDF and incorrect password return a typed challenge without pixels or echoed credentials')
            unlocked = read('15-protected.pdf', password=PROTECTED_PASSWORD, target_identity=target, page=1)
            assert unlocked['status'] == 'ready' and unlocked['pages'] == 3 and unlocked['page'] == 1
            unlocked_image = Image.open(io.BytesIO(base64.b64decode(unlocked['image']))).convert('RGB')
            assert unlocked_image.getpixel((80, 60)) == (0,0,255)
            matches = read('15-protected.pdf', query='Search marker', password=PROTECTED_PASSWORD, target_identity=target)
            assert [hit['page'] for hit in matches['hits']] == [2,3,3]
            check('the authorized render and text search open the same protected PDF in bounded workers')

            outline = read('15-protected.pdf', outline=True, password=PROTECTED_PASSWORD, target_identity=target)
            assert outline['status'] == 'ready' and isinstance(outline['entries'], list) and 'image' not in outline
            assert read('15-protected.pdf', outline=True, target_identity=target)['status'] == 'password_required'
            assert read('16-another.pdf', outline=True, target_identity=target)['status'] == 'error'
            check('the PDF outline worker reuses the authenticated password and requires the original target identity')
            bookmarked = folder/'outline.pdf'
            bookmarked_pdf(bookmarked)
            before = hashlib.sha256(bookmarked.read_bytes()).hexdigest()
            outline = read(bookmarked.name, outline=True, target_identity=identity(bookmarked))
            assert outline['status'] == 'ready' and not outline['limited'] and 'image' not in outline
            assert [(row['title'], row['level'], row['page']) for row in outline['entries']] == [
                ('Introduction', 0, 1), ('中文章节', 1, 2), ('Appendix', 0, 3)]
            assert hashlib.sha256(bookmarked.read_bytes()).hexdigest() == before
            check('PDF contents lists literal nested local bookmarks without executing external actions or changing the file')

            positioned = folder/'outline-with-locations.pdf'
            bookmarked_pdf(positioned, positioned=True)
            outline = read(positioned.name, outline=True, target_identity=identity(positioned))
            assert outline['status'] == 'ready' and [row.get('position') for row in outline['entries']] == [
                None, {'y': 176.0}, {'y': 84.0}, {'x': 84.0}, {'x': 80.0, 'y': 180.0, 'right': 120.0, 'bottom': 92.0}]
            cropped = read(positioned.name, page=2)
            assert cropped['status'] == 'ready' and cropped['page_frame'] == [20.0, 40.0, 220.0, 280.0, 90]
            check('the PDF worker preserves positioned local actions and page transforms and excludes cross-document actions')
            linked = folder/'local-links.pdf'
            bookmarked_pdf(linked, positioned=True, links=True)
            first, second, third = (read(linked.name, page=page)['page_links'] for page in range(3))
            assert [(row['page'], row['position']) for row in first] == [(2, {'y': 280.0})], first
            assert [(row['page'], row['position']) for row in second] == [(2, {'y': 84.0})], second
            assert len(third) == 1 and third[0]['page'] == 1 and third[0]['position'] == {}, third
            assert all(abs(third[0][key] - expected) < .001 for key, expected in
                       dict(x=.3, y=.29, width=.2, height=.31).items()), third
            check('PDF link regions follow the page crop and rotation and carry only visible local navigation')
            labelled = folder/'labelled-pages.pdf'
            bookmarked_pdf(labelled, page_label_prefix='#附录-')
            numbered = [read(labelled.name, page=index) for index in range(3)]
            assert all(value['has_page_labels'] for value in numbered)
            assert [value['page_label'] for value in numbered] == ['i', '1', '#附录-7']
            for label, page in [('1', 2), ('#附录-7', 3), ('i', 1), ('I', None)]:
                value = read(labelled.name, page_label_query=label, page=2, target_identity=identity(labelled))
                assert value['status'] == 'ready' and value['page'] == page and not value['limited'] and 'image' not in value
            assert read(labelled.name, page_label_query='i', target_identity=target)['status'] == 'error'
            assert not read('03-pages.pdf')['has_page_labels']
            check('PDF page labels preserve Unicode, decimal restarts and exact case, and lookups remain bound to the document')
            page_text = folder/'page-text.pdf'
            pdf_page_text_fixture(page_text)
            for index, expected_page_text in enumerate(('Visible page <text>', 'Second page line', '')):
                value = read(page_text.name, pdf_page_text=True, page=index, target_identity=identity(page_text))
                assert value['status'] == 'ready' and value['page'] == index + 1
                assert value['text'] == expected_page_text and not value['limited'] and 'image' not in value, value
            assert read(page_text.name, pdf_page_text=True, target_identity=target)['status'] == 'error'
            assert read(page_text.name, pdf_page_text=True, page=3, target_identity=identity(page_text))['status'] == 'error'
            assert read('15-protected.pdf', pdf_page_text=True, target_identity=target)['status'] == 'password_required'
            unlocked = read('15-protected.pdf', pdf_page_text=True, password=PROTECTED_PASSWORD, target_identity=target)
            assert unlocked['status'] == 'ready' and unlocked['text'], unlocked
            check('PDF page text is copied only from the visible crop and requires the original identity and password')
            from ocr_runtime import verify as verify_ocr
            try:
                _, result['ocr_runtime_lock'] = verify_ocr()
            except FileNotFoundError:
                value = read(page_text.name, pdf_page_text=True, pdf_ocr_rotation=270, page=2,
                             target_identity=identity(page_text))
                assert value['status'] == 'error' and 'offline OCR runtime is unavailable' in value['message']
                check('the optional OCR runtime is reported missing without affecting ordinary PDF page text')
            else:
                for rotation in (0, 270):
                    value = read(page_text.name, pdf_page_text=True, pdf_ocr_rotation=rotation, page=2,
                                 target_identity=identity(page_text))
                    assert value['status'] == 'ready' and value['text'] == PDF_SCAN_TEXT and 'image' not in value, value
                assert read(page_text.name, pdf_page_text=True, pdf_ocr_rotation=0, page=2,
                            target_identity=target)['status'] == 'error'
                check('offline PDF page OCR respects the page crop, corrects rotation and stays bound to its source identity')
            same_bytes = read('16-another.pdf', password=PROTECTED_PASSWORD, target_identity=target)
            assert same_bytes['status'] == 'error' and 'changed' in same_bytes['message']
            assert read('15-protected.pdf', password=PROTECTED_PASSWORD)['status'] == 'error'
            assert (folder/'15-protected.pdf').read_bytes() == PROTECTED_FIXTURE.read_bytes()
            check('a password bound to one protected PDF cannot be replayed by a worker against a distinct file identity')
            value=read('04-binary.bin');assert value['status']=='unsupported'
            value=read('10-fifo');assert value['status']=='unsupported'
            check('binary and actual FIFO are rejected without blocking on the FIFO')
            value=read('05-large.txt');assert value['status']=='ready'and value['truncated'] and len(value['text'])<=100000 and value['bytes_read']<=256*1024+4
            value=read('06-utf16.txt');assert value['text']=='UTF16 中文\n'and value['encoding']=='utf-16-le'
            check('large text is bounded and marked truncated; actual BOM UTF16 text is decoded')
            value=read('09-link.txt');assert value['text']==expected and value['source_identity']!=value['target_identity']
            raw=os.fsencode(folder)+b'/raw-\xff.txt';fd=os.open(raw,os.O_CREAT|os.O_WRONLY,0o600);os.write(fd,b'raw path');os.close(fd)
            value=read(os.fsdecode(b'raw-\xff.txt'));assert value['text']=='raw path'
            check('actual symlink target and undecodable Linux filename keep their original filesystem paths')
            stale=identity(folder/'01-text.txt');(folder/'01-text.txt').write_text('later change')
            value=read('01-text.txt',identity=stale);assert value['status']=='error'and'later change'==(folder/'01-text.txt').read_text()
            check('a stale selected identity is refused before previewing a later replacement')
            large=folder/'large.png';large.write_bytes((folder/'02-image.png').read_bytes())
            with large.open('r+b')as output:output.truncate(65*1024*1024)
            value=read('large.png');assert value['status']=='error'and'64 MiB'in value['message']and value['bytes_read']<=256*1024+4
            def chunk(kind,data):return struct.pack('>I',len(data))+kind+data+struct.pack('>I',zlib.crc32(kind+data)&0xffffffff)
            compressor=zlib.compressobj();parts=[]
            for _ in range(10000):parts.append(compressor.compress(b'\0'*(1+10000*3)))
            parts.append(compressor.flush())
            (folder/'huge.png').write_bytes(b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',10000,10000,8,2,0,0,0))+chunk(b'IDAT',b''.join(parts))+chunk(b'IEND',b''))
            value=read('huge.png');assert value['status']=='error'and'64 megapixel'in value['message']
            check('actual oversized file and excessive PNG dimensions are rejected before full decode')
            ready=folder/'read-held';source=folder/'changing.txt';source.write_text('before read')
            code=f'''import sys,os,signal
sys.path.insert(0,{str(WORKER.parent)!r})
import preview_worker as w
original=os.read
held=False
def read(fd,size):
    global held
    data=original(fd,size)
    if fd>2 and not held and os.readlink('/proc/self/fd/'+str(fd))=={str(source)!r}:
        held=True
        open({str(ready)!r},'w').write(str(len(data)))
        os.kill(os.getpid(),signal.SIGSTOP)
    return data
os.read=read
raise SystemExit(w.main())
'''
            req=dict(path=str(source),identity=identity(source),parent_pid=os.getpid())
            process=subprocess.Popen([str(ROOT/'.local/venv/bin/python'),'-c',code],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE);children.append(process)
            process.stdin.write(json.dumps(req).encode()+b'\n');process.stdin.flush()
            deadline=time.monotonic()+10
            while not ready.exists():
                assert process.poll()is None and time.monotonic()<deadline
                time.sleep(.02)
            source.write_text('changed after actual read');process.send_signal(signal.SIGCONT);out,err=process.communicate(timeout=20)
            assert process.returncode==0 and json.loads(out)['status']=='error'and'changed while'in json.loads(out)['message']
            result['held_source']=dict(wrapper=code,wrapper_sha256=hashlib.sha256(code.encode()).hexdigest(),request=req,response=json.loads(out))
            check('actual first read held while source changes cannot publish the old preview')

            outside = folder/'external-link'
            outside.mkdir()
            bridge = outside/'bridge'
            bridge.symlink_to(source)
            link = folder/'displayed-link.txt'
            link.symlink_to(bridge)
            next_target = outside/'new.txt'
            next_target.write_text('new external target')
            new_bridge = outside/'replacement'
            new_bridge.symlink_to(next_target)
            link_ready = folder/'linked-read-held'
            link_code = code.replace(str(ready), str(link_ready))
            link_request = dict(path=str(link), identity=identity(link), parent_pid=os.getpid(),
                                listed_target_identity=identity(source))
            process = subprocess.Popen([str(ROOT/'.local/venv/bin/python'), '-c', link_code],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            children.append(process)
            process.stdin.write(json.dumps(link_request).encode() + b'\n')
            process.stdin.flush()
            deadline = time.monotonic() + 10
            process_stat = Path('/proc', str(process.pid), 'stat')
            while not (link_ready.exists() and process_stat.read_text().rsplit(') ', 1)[1].startswith('T ')):
                assert process.poll() is None and time.monotonic() < deadline
                time.sleep(.02)
            new_bridge.replace(bridge)
            assert identity(link) == link_request['identity'] and identity(source) == link_request['listed_target_identity']
            process.send_signal(signal.SIGCONT)
            out, err = process.communicate(timeout=20)
            response = json.loads(out)
            assert process.returncode == 0 and not err
            assert response['status'] == 'error' and 'changed while' in response['message'] and 'text' not in response
            result['held_link_target'] = dict(request=link_request, response=response,
                                             wrapper_sha256=hashlib.sha256(link_code.encode()).hexdigest())
            check('retargeting an intermediate symlink during a real read discards bytes from the old open descriptor')
            stale_target = read(link.name, listed_target_identity=link_request['listed_target_identity'])
            assert stale_target['status'] == 'error' and 'linked file changed' in stale_target['message']
            current_target = read(link.name, listed_target_identity=identity(next_target))
            assert current_target['status'] == 'ready' and current_target['text'] == 'new external target'
            check('a new worker rejects a stale listing target and can render the newly listed target')

            parent_ready=folder/'parent-ready.json';child_ready=folder/'parent-child-held'
            parent_code=f"""import json,os,signal,subprocess,time
from pathlib import Path
request={req!r}
request['identity']={identity(source)!r}
request['parent_pid']=os.getpid()
p=subprocess.Popen([{str(ROOT/'.local/venv/bin/python')!r},'-c',{code.replace(str(ready),str(child_ready))!r}],stdin=subprocess.PIPE,stdout=open({str(folder/'orphan-output')!r},'wb'),stderr=subprocess.STDOUT)
p.stdin.write(json.dumps(request).encode()+b'\\n');p.stdin.flush()
while not Path({str(child_ready)!r}).exists():
    if p.poll() is not None:raise RuntimeError('preview ended before parent-death gate')
    time.sleep(.02)
ticks=Path('/proc',str(p.pid),'stat').read_text().rsplit(') ',1)[1].split()[19]
Path({str(parent_ready)!r}).write_text(json.dumps(dict(pid=p.pid,parent=os.getpid(),start_ticks=ticks)))
signal.pause()
"""
            parent=subprocess.Popen([sys.executable,'-c',parent_code],stdout=subprocess.PIPE,stderr=subprocess.PIPE);children.append(parent)
            deadline=time.monotonic()+10
            while not parent_ready.exists():
                assert parent.poll()is None,parent.communicate()
                assert time.monotonic()<deadline
                time.sleep(.02)
            proof=json.loads(parent_ready.read_text());parent.kill();parent.wait(timeout=5)
            deadline=time.monotonic()+10
            while True:
                pid,status=os.waitpid(proof['pid'],os.WNOHANG)
                if pid:break
                assert time.monotonic()<deadline
                time.sleep(.02)
            assert os.WIFSIGNALED(status)and os.WTERMSIG(status)==signal.SIGKILL
            result['parent_death']=dict(proof=proof,wait_status=status,wrapper=parent_code)
            check('actual owning parent SIGKILL terminates and reaps its stopped readonly preview worker')
            result['passed']=True
    except BaseException:
        result['passed']=False;result['error']=traceback.format_exc();print(result['error'],flush=True)
    finally:
        for p in children:
            if p.poll()is None:p.kill()
            p.wait(timeout=5)
        result['all_children_reaped']=all(p.poll()is not None for p in children)
        result['sources_unchanged']=all(hashlib.sha256(p.read_bytes()).hexdigest()==result['sources'][str(p.relative_to(ROOT))]for p in paths)
        result['passed']=result.get('passed',False)and result['all_children_reaped']and result['sources_unchanged']
        (run/'result.json').write_text(json.dumps(result,ensure_ascii=True,indent=2));print(run,flush=True)
    return 0 if result['passed']else 1


if __name__=='__main__':raise SystemExit(main())
