#!/usr/bin/env python3
"""Validate full-size Files image clipboard offers with GTK and Chromium consumers."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import random
import runpy
import signal
import subprocess
import time

from PIL import Image

from capture import capture
from control_client import ControlClient
from preview_fixtures import EXIF_RGBA, JPEG_QUADRANTS, VECTOR_SVG, oriented_jpeg, oriented_raster
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('application_validation', ROOT/'scripts/verify-application-recovery.py')
application = importlib.util.module_from_spec(spec)
spec.loader.exec_module(application)
helpers = application.helpers
TIFF_PAGES = (((960, 640), (30, 60, 90)), ((640, 960), (240, 200, 160)), ((720, 720), (60, 140, 220)))


def images(folder):
    folder.mkdir()
    rng = random.Random(237)
    original = Image.new('RGBA', (2475, 1100), (255, 0, 0, 128))
    original.paste(Image.frombytes('RGBA', (720, 320), rng.randbytes(720 * 320 * 4)), (1200, 380))
    original.save(folder/'01-full-size.png')
    large = Image.frombytes('RGBA', (1280, 1024), rng.randbytes(1280 * 1024 * 4))
    large.save(folder/'02-over-limit.png')
    Image.new('RGB', (4600, 4600), (30, 50, 70)).save(folder/'03-cancel.png')
    (folder/'04-vector.svg').write_bytes(VECTOR_SVG)
    oriented_jpeg(folder/'05-camera.jpg', 6)
    pages = [Image.new('RGB', size, color) for size, color in TIFF_PAGES]
    pages[0].save(folder/'06-scan.tiff', compression='tiff_lzw', save_all=True, append_images=pages[1:])
    oriented_raster(folder/'07-camera.webp', 6)
    target = folder.parent/'linked-target.png'
    Image.new('RGB', (160, 120), (230, 35, 20)).save(target)
    (folder/'08-linked.png').symlink_to(target)
    rgba = original.tobytes()
    return dict(size=original.size, rgba_sha256=hashlib.sha256(rgba).hexdigest(),
                sample=list(original.getpixel((0, 0))))


def exercise(desk, folder, original, record):
    run, control = desk.run, desk.control

    def state():
        return application.files_state(run)

    def generation():
        return control.request('metrics')['clipboard_generation']

    def named(title):
        return next((window for window in desk.state()['windows']
                     if window['title'] == title and window['mapped'] and window['buffer']), None)

    def activate(window):
        activate_window_menu(control, run, window['id'], desk.send)

    def preview_ready(name, page=None):
        def ready():
            value = state()
            preview = value['preview']
            if (value['ui']['previewOpened'] and value['ui']['previewImageStatus'] == 1
                    and preview['name'] == name and preview['status'] == 'ready'
                    and (page is None or preview['page'] == page)):
                return value
        return wait(ready, 'rendered preview for '+name)

    def preview_frame(ui):
        frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
        viewport, painted = ui['previewViewport'], ui['previewImagePainted']
        window = desk.window(application.FILES)
        scale = desk.state()['outputs'][0]['scale']
        left = window['x'] - window['geometry_offset']['x'] + viewport['x'] + (viewport['width'] - painted['width']) / 2
        top = window['y'] - window['geometry_offset']['y'] + viewport['y'] + (viewport['height'] - painted['height']) / 2
        return frame, left * scale, top * scale, painted['width'] * scale, painted['height'] * scale

    files = desk.open_app('Files', application.FILES)
    application.expect_tabs(run, [folder.parent], 0)
    application.navigate(desk, folder)
    application.expect_tabs(run, [folder], 0)
    desk.send('key', 'Home', 'space')
    value = preview_ready('01-full-size.png')
    assert value['preview']['render_width'] < original['size'][0]
    before = generation()
    accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
    copied_text = 'Image copied.'
    limit_text = 'The full-size PNG exceeds the 4 MiB clipboard limit.'

    def last_event(actor):
        events = actor.request('events')
        return events[-1]['sequence'] if events else 0

    def announcements(actor, after, text):
        return [event for event in actor.request('events', after=after)
                if event['member'] == 'Announcement' and event['args'][3] == text]

    def keyboard_copy_result(actor, text):
        status = actor.node(text, 'label')
        assert 'focusable' in status['states'] and 'focused' not in status['states'], status
        desk.send('key', 'shift+Tab')
        focused = actor.node(text, 'label', focused=True)
        assert focused['path'] == status['path']
        desk.send('key', 'Tab')
        actor.node('Copy Image', 'push button', focused=True)
        return focused

    actor = accessibility(desk.session, run)
    try:
        wait(lambda: actor.request('retarget', pid=files['pid']), 'Files AT-SPI for image copy')
        assert 'Object:Announcement:' not in actor.request('registered_event_types')
        image = actor.node('01-full-size.png', 'graphic', focused=True)
        mark = last_event(actor)
        desk.send('key', 'ctrl+c')
        wait(lambda: state()['preview'].get('copy_message') == copied_text and generation() > before,
             'real preview Ctrl+C publishes an image')
        notice = actor.node(copied_text, 'notification')
        assert {'focused', 'focusable'}.isdisjoint(notice['states'])
        shown = [event for event in actor.request('events', after=mark)
                 if event['path'] == notice['path'] and event['member'] == 'StateChanged'
                 and event['args'][:2] == ['showing', 1]]
        assert len(shown) == 1 and shown[0]['sender'] == notice['service'], shown
        assert actor.node('01-full-size.png', 'graphic', focused=True)['path'] == image['path']
        desk.send('key', 'shift+Tab')
        actor.node('Copy Image', 'push button', focused=True)
        readable_success = keyboard_copy_result(actor, copied_text)
    finally:
        actor.close()
    record('Qt preview Ctrl+C publishes an image and a legacy result notification without moving graphic focus',
           showing=shown[0])
    record('keyboard focus can return to the visible copied result and continue to Copy Image', status=readable_success)

    gtk = wait(lambda: named('Luma GTK Probe'), 'native GTK window')
    legacy = wait(lambda: named('Luma X11 Probe'), 'XWayland GTK window')
    assert files['backend'] == gtk['backend'] == 'wayland' and legacy['backend'] == 'x11'

    def portrait_pixels(image, x, y, width, height):
        samples = [image.getpixel((round(x + width * column / 4), round(y + height * row / 4)))[:3]
                   for row in (1, 3) for column in (1, 3)]
        expected = [JPEG_QUADRANTS[index] for index in (2, 0, 3, 1)]
        return samples if all(max(abs(a - b) for a, b in zip(pixel, color)) <= 4
                              for pixel, color in zip(samples, expected)) else None

    def paste_image(window, kind, count):
        activate(window)
        desk.send('key', 'ctrl+v')
        wait(lambda: helpers.read(run/f'{kind}-state.json').get('image_pastes') == count,
             'real GTK receives and decodes a clipboard image: '+kind)
        with Image.open(run/f'{kind}-state.png') as image:
            return image.convert('RGBA')

    def paste_gtk(window, kind, count, *, vector=False, portrait=False):
        rgba = paste_image(window, kind, count)
        if vector:
            assert rgba.size == (240, 160)
            assert rgba.getpixel((60, 80)) == (255, 0, 0, 255)
            assert rgba.getpixel((180, 80)) == (0, 0, 255, 255)
            assert rgba.getpixel((230, 10))[3] == 0
        elif portrait:
            assert rgba.size == (800, 1200) and portrait_pixels(rgba, 0, 0, *rgba.size)
        else:
            assert rgba.size == tuple(original['size'])
            assert hashlib.sha256(rgba.tobytes()).hexdigest() == original['rgba_sha256']

    paste_gtk(gtk, 'gtk', 1)
    record('native GTK paste decodes all full-resolution RGBA pixels exactly')
    paste_gtk(legacy, 'x11', 1)
    record('XWayland GTK paste decodes all full-resolution RGBA pixels exactly')

    chrome = wait(lambda: named('Luma Chromium Probe'), 'actual Chromium probe')
    assert chrome['backend'] == 'wayland'
    activate(chrome)
    desk.click(chrome, dict(x=100, y=135, width=40, height=30))
    desk.send('key', 'ctrl+v')
    size = 'x'.join(map(str, original['size']))
    sample = ','.join(map(str, original['sample']))
    wait(lambda: named(f'Luma Chromium image | {size} | {sample}'), 'Chromium DOM paste, decode and canvas pixel')
    record('actual Chromium paste decodes an image in the DOM and paints its translucent sample')

    activate(legacy)
    before = generation()
    desk.send('key', 'ctrl+c')
    wait(lambda: generation() > before, 'XWayland GTK republishes the decoded image')
    paste_gtk(gtk, 'gtk', 2)
    record('native GTK receives exact image pixels when the clipboard owner is XWayland GTK')

    activate(files)
    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: state()['ui'].get('scale') == 1.5 and not desk.window(application.FILES)['layout_pending'],
             'narrow RFB output at 1.5×')
    value = preview_ready('01-full-size.png')
    active_files = desk.window(application.FILES)
    desk.click(active_files, value['ui']['previewNext'])
    value = preview_ready('02-over-limit.png')
    assert value['ui']['previewCopyImage']['enabled']
    before = generation()
    actor = accessibility(desk.session, run)
    try:
        scope = wait(lambda: actor.request('retarget', pid=files['pid']), 'Files AT-SPI for copy limit')
        assert actor.request('subscribe_announcements')
        assert 'Object:Announcement:' in actor.request('registered_event_types')
        mark = last_event(actor)
        desk.click(active_files, value['ui']['previewCopyImage'])
        wait(lambda: state()['preview'].get('copy_message') == limit_text,
             'the actual Copy Image button shows a bounded output error')
        events = wait(lambda: announcements(actor, mark, limit_text), 'copy limit has an AT-SPI Announcement')
        assert len(events) == 1 and events[0]['sender'] == scope['service'] and events[0]['args'][1] == 1
        assert not actor.find(limit_text, 'notification')
        button = actor.node('Copy Image', 'push button')
        assert actor.request('focus', path=button['path'])
        actor.node('Copy Image', 'push button', focused=True)
        readable_error = keyboard_copy_result(actor, limit_text)
        desk.send('key', 'shift+Tab')
        actor.node(limit_text, 'label', focused=True)
        mark = last_event(actor)
        desk.send('key', 'ctrl+c')
        actor.node('02-over-limit.png', 'graphic', focused=True)
        repeat_events = wait(lambda: announcements(actor, mark, limit_text), 'retry announces the current copy limit')
        assert len(repeat_events) == 1, repeat_events
    finally:
        actor.close()
    assert generation() == before
    assert state()['ui']['previewImageStatus'] == 1
    paste_gtk(gtk, 'gtk', 3)
    record('oversized copy sends one polite AT-SPI Announcement and keeps the preview and old clipboard usable',
           announcement=events[0])
    record('keyboard focus exposes the complete copy error even in the narrow preview', status=readable_error)
    record('retrying a copy from the focused result returns focus to the image and reports the new result')

    activate(files)
    desk.click(desk.window(application.FILES), state()['ui']['previewPrevious'])
    value = preview_ready('01-full-size.png')
    before = generation()
    desk.click(desk.window(application.FILES), value['ui']['previewCopyImage'])
    wait(lambda: state()['preview']['copy_message'] == 'Image copied.' and generation() > before,
         'the actual Copy Image button publishes the current preview')
    paste_gtk(gtk, 'gtk', 4)
    record('the Copy Image button publishes the valid image again after the failed copy')

    activate(files)
    for name in ('02-over-limit.png', '03-cancel.png'):
        active_files = desk.window(application.FILES)
        desk.click(active_files, state()['ui']['previewNext'])
        value = preview_ready(name)
    before = generation()
    desk.click(active_files, value['ui']['previewCopyImage'])

    def copying():
        preview = state()['preview']
        return preview['worker_pid'] if preview.get('copying') else None

    worker = wait(copying, 'active full-resolution worker for the selected preview')
    descriptor = os.pidfd_open(worker)
    try:
        signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
        def stopped():
            return Path('/proc', str(worker), 'stat').read_text().rsplit(') ', 1)[1].startswith('T ')
        wait(stopped, 'actual image clipboard worker suspended')
        activate(gtk)
        wait(lambda: state()['preview'].get('copy_message') == 'Image copy cancelled.'
             and not Path('/proc', str(worker)).exists(), 'losing focus cancels and reaps the stopped clipboard worker')
    finally:
        os.close(descriptor)
    assert generation() == before
    paste_gtk(gtk, 'gtk', 5)
    record('losing focus cancels a stopped copy worker, preserves the original offer, and still lets GTK paste')

    activate(files)
    desk.click(desk.window(application.FILES), state()['ui']['previewNext'])
    value = preview_ready('04-vector.svg')
    before = generation()
    desk.click(desk.window(application.FILES), value['ui']['previewCopyImage'])
    wait(lambda: state()['preview']['copy_message'] == 'Image copied.' and generation() > before,
         'Copy Image publishes the SVG as PNG')
    paste_gtk(gtk, 'gtk', 6, vector=True)
    paste_gtk(legacy, 'x11', 2, vector=True)
    record('native and XWayland GTK paste the actual SVG copy as a 240×160 PNG with correct colors and transparency')

    activate(files)
    camera = folder/'05-camera.jpg'
    camera_hash = hashlib.sha256(camera.read_bytes()).hexdigest()
    desk.click(desk.window(application.FILES), state()['ui']['previewNext'])
    value = preview_ready(camera.name)
    preview, ui = value['preview'], value['ui']
    reported = preview['width'], preview['height']
    rendered = preview['render_width'], preview['render_height']
    requested = preview['request_width'], preview['request_height']
    fit = min(1, requested[0] / 800, requested[1] / 1200)
    assert reported == (800, 1200) and all(abs(actual - side * fit) <= 1
        for actual, side in zip(rendered, (800, 1200))), (reported, rendered, requested)

    def painted_portrait():
        frame, *geometry = preview_frame(ui)
        samples = portrait_pixels(frame, *geometry)
        if samples:
            frame.save(run/'camera-orientation.png')
            return samples
        return None

    corners = wait(painted_portrait, 'actual preview paints all four upright JPEG regions')
    record('the actual Files portrait preview reports upright dimensions and uses the fitted pixel budget',
           reported=reported, rendered=rendered, requested=requested, pixels=corners)
    before = generation()
    desk.click(desk.window(application.FILES), ui['previewCopyImage'])
    wait(lambda: state()['preview']['copy_message'] == 'Image copied.' and generation() > before,
         'Copy Image publishes the upright portrait PNG')
    paste_gtk(gtk, 'gtk', 7, portrait=True)
    paste_gtk(legacy, 'x11', 3, portrait=True)
    assert hashlib.sha256(camera.read_bytes()).hexdigest() == camera_hash
    record('native and XWayland GTK paste the upright full-size JPEG PNG and preserve the source bytes')

    activate(files)
    scan_name = '06-scan.tiff'
    scan_path = folder/scan_name
    scan_hash = hashlib.sha256(scan_path.read_bytes()).hexdigest()
    # Switch the selection, then open it directly to check the popup's initial focus.
    desk.click(desk.window(application.FILES), state()['ui']['previewNext'])
    preview_ready(scan_name)
    desk.send('key', 'Escape')
    wait(lambda: not state()['ui']['previewVisible'] and state()['ui']['listingFocused'],
         'closing the TIFF preview returns focus to the listing')
    desk.send('key', 'space')

    def tiff_page(page):
        value = preview_ready(scan_name, page)
        size, color = TIFF_PAGES[page - 1]
        preview = value['preview']
        assert preview['format'] == 'tiff' and preview['pages'] == len(TIFF_PAGES)
        assert (preview['width'], preview['height']) == size and not preview['animated']
        assert value['ui']['previewPageNumberVisible'] and value['ui']['previewPageNumberText'] == str(page)

        def painted():
            frame, left, top, width, height = preview_frame(value['ui'])
            if width and height and frame.getpixel((round(left + width / 4), round(top + height / 4))) == color:
                return frame
            return None

        return value, wait(painted, f'TIFF page {page} paints the expected color')

    actor = accessibility(desk.session, run)
    try:
        wait(lambda: actor.request('retarget', pid=files['pid']), 'Files AT-SPI for TIFF')
        scan, _ = tiff_page(1)
        assert not scan['ui']['previewPagePrevious']['enabled'] and scan['ui']['previewPageNext']['enabled']
        actor.node(f'{scan_name}, page 1 of 3', 'graphic', focused=True)
        desk.send('key', 'Page_Down')
        tiff_page(2)
        desk.send('key', 'Page_Up')
        scan, _ = tiff_page(1)
        desk.click(desk.window(application.FILES), scan['ui']['previewPageNext'])
        scan, _ = tiff_page(2)
        record('TIFF Page Down, Page Up and Next show the actual page pixels and page-specific dimensions')

        entry = actor.node('TIFF page number', 'text')
        assert actor.request('focus', path=entry['path'])
        desk.send('key', 'ctrl+a')
        desk.send('type', '4')
        desk.send('key', 'Return')
        wait(lambda: state()['ui']['previewPageNumberError'] == 'Enter a page from 1 to 3.',
             'invalid TIFF page is reported without navigation')
        assert state()['preview']['page'] == 2
        desk.send('key', 'ctrl+a')
        desk.send('type', '3')
        desk.send('key', 'Return')
        scan, frame = tiff_page(3)
        actor.node(f'{scan_name}, page 3 of 3', 'graphic', focused=True)
        assert not scan['ui']['previewPageNext']['enabled']
        if desk.remote:
            frame.save(run/'tiff-page-3.png')
    finally:
        actor.close()
    record('the accessible TIFF page field rejects page four, opens page three and returns focus to its graphic')

    before = generation()
    desk.click(desk.window(application.FILES), scan['ui']['previewCopyImage'])
    wait(lambda: state()['preview']['copy_message'] == 'Image copied.' and generation() > before,
         'the Files UI copies the current TIFF page after the preview reader exits')
    for consumer, kind, count in ((gtk, 'gtk', 8), (legacy, 'x11', 4)):
        rgba = paste_image(consumer, kind, count)
        assert rgba.size == (720, 720) and rgba.getpixel((360, 360)) == (60, 140, 220, 255)
    assert hashlib.sha256(scan_path.read_bytes()).hexdigest() == scan_hash
    activate(files)
    desk.click(desk.window(application.FILES), state()['ui']['previewPagePrevious'])
    second_page, _ = tiff_page(2)
    assert not second_page['preview']['copy_message']
    record('moving to a different TIFF page clears the copy result from the previous page')
    desk.click(desk.window(application.FILES), state()['ui']['previewPrevious'])
    camera_again = preview_ready('05-camera.jpg')
    assert not camera_again['ui']['previewPageNumberVisible']
    assert desk.window(application.FILES)['pid'] == files['pid']
    record('native and XWayland GTK get the full third TIFF page; returning to JPEG removes the page controls')

    for name in ('06-scan.tiff', '07-camera.webp'):
        desk.click(desk.window(application.FILES), state()['ui']['previewNext'])
        value = preview_ready(name)
    assert (value['preview']['width'], value['preview']['height']) == (800, 1200)
    path = folder/'07-camera.webp'
    original_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    before = generation()
    desk.click(desk.window(application.FILES), value['ui']['previewCopyImage'])
    wait(lambda: state()['preview']['copy_message'] == 'Image copied.' and generation() > before,
         'the Files UI publishes the upright WebP pixels')
    for consumer, kind, count in ((gtk, 'gtk', 9), (legacy, 'x11', 5)):
        rgba = paste_image(consumer, kind, count)
        assert rgba.size == (800, 1200)
        assert [rgba.getpixel(point) for point in ((200, 300), (600, 300), (200, 900), (600, 900))] == [
            EXIF_RGBA[index] for index in (2, 0, 3, 1)]
    assert hashlib.sha256(path.read_bytes()).hexdigest() == original_hash
    record('native and XWayland GTK paste the upright full-size WebP pixels with the original alpha intact')

    def preview_center():
        frame, left, top, width, height = preview_frame(state()['ui'])
        return frame.getpixel((round(left + width / 2), round(top + height / 2)))[:3]

    activate(files)
    desk.click(desk.window(application.FILES), state()['ui']['previewNext'])
    linked = preview_ready('08-linked.png')
    wait(lambda: preview_center() == (230, 35, 20), 'the original linked image is painted')
    target = (folder/'08-linked.png').resolve(strict=True)
    replacement = target.with_name('replacement.png')
    Image.new('RGB', (160, 120), (20, 160, 85)).save(replacement)

    def invalidated(previous):
        def rejected():
            view = state()
            preview = view['preview']
            if (preview['name'] == '08-linked.png' and preview.get('target_changed')
                    and preview['generation'] > previous and not preview['busy']
                    and not view['ui']['previewCopyImage']['enabled']
                    and not view['ui']['previewZoomIn']['enabled']):
                return view
        view = wait(rejected, 'the watcher invalidates the linked image and disables old actions')
        preview = view['preview']
        assert preview['status'] == 'error' and 'image changed' in preview['message'].lower()
        assert not preview['image_url'] and not preview['copy_message']
        return view

    original_inode = target.stat().st_ino
    before = generation()
    # Exercise both orderings. The copy worker must reject a new inode
    # even before the listing notifies the UI. Then the watcher clears it.
    reader = linked['worker_pid']
    with os.fdopen(os.pidfd_open(reader), 'rb', buffering=0) as process:
        signal.pidfd_send_signal(process.fileno(), signal.SIGSTOP)
        try:
            wait(lambda: '\nState:\tT' in Path(f'/proc/{reader}/status').read_text(),
                 'the private directory reader pauses before target replacement')
            replacement.replace(target)
            assert target.stat().st_ino != original_inode and preview_center() == (230, 35, 20)
            desk.click(desk.window(application.FILES), linked['ui']['previewCopyImage'])
            message = wait(lambda: text if (text := state()['preview']['copy_message'])
                           not in ('', 'Copying image…') else None, 'the independent copy worker checks the link')
            assert 'image changed' in message.lower(), message
            assert generation() == before and preview_center() == (230, 35, 20)
            record('the copy worker refuses the replacement before the watcher notification', message=message)
        finally:
            signal.pidfd_send_signal(process.fileno(), signal.SIGCONT)
    rejected = invalidated(linked['preview']['generation'])
    desk.click(desk.window(application.FILES), rejected['ui']['previewCopyImage'])
    desk.send('key', 'ctrl+c')
    message = invalidated(linked['preview']['generation'])['preview']['message']
    assert generation() == before
    rgba = paste_image(gtk, 'gtk', 10)
    assert rgba.size == (800, 1200) and rgba.getpixel((200, 300)) == EXIF_RGBA[2]
    record('a replaced symlink target clears the image and preserves the previous real clipboard offer', message=message)

    activate(files)
    desk.send('key', 'Escape')
    wait(lambda: not state()['ui']['previewVisible'] and state()['ui']['listingFocused'], 'close the old linked preview')
    desk.send('key', 'space')
    reopened = preview_ready('08-linked.png')
    wait(lambda: preview_center() == (20, 160, 85), 'reopening paints the replacement image')
    before = generation()
    desk.click(desk.window(application.FILES), reopened['ui']['previewCopyImage'])
    wait(lambda: state()['preview']['copy_message'] == copied_text and generation() > before,
         'the refreshed linked preview publishes the visible image')
    rgba = paste_image(gtk, 'gtk', 11)
    assert rgba.size == (160, 120) and rgba.getpixel((80, 60)) == (20, 160, 85, 255)
    record('reopening the link previews and copies the replacement pixels at full size')

    activate(files)
    old = preview_ready('08-linked.png')
    assert old['preview']['copy_message'] == copied_text
    Image.new('RGB', (160, 120), (25, 80, 210)).save(replacement)
    before = generation()
    replacement.replace(target)
    assert target.stat().st_ino != old['preview']['target_identity']['ino']
    rejected = invalidated(old['preview']['generation'])
    desk.click(desk.window(application.FILES), rejected['ui']['previewZoomIn'])
    refused = rejected['preview']
    assert generation() == before

    response = (desk.remote.configure_output(800, 600, 1.25) if desk.remote else
                control.request('configure_output', width=800, height=600, scale=1.25))
    assert response['status'] == 'accepted', response
    wait(lambda: state()['ui'].get('scale') == 1.25 and not desk.window(application.FILES)['layout_pending'],
         'the original preview window settles on the resized output')
    resized = invalidated(old['preview']['generation'])['preview']
    assert resized['generation'] == refused['generation']
    assert resized['status'] == 'error' and 'image changed' in resized['message'].lower()
    assert not resized['image_url'] and generation() == before
    record('zoom and a later output change refuse a replaced image without restoring a previous success message')

    desk.click(desk.window(application.FILES), state()['ui']['previewRetry'])
    updated = preview_ready('08-linked.png')['preview']
    assert updated['generation'] > resized['generation'] and updated['target_identity']['ino'] == target.stat().st_ino
    wait(lambda: preview_center() == (25, 80, 210), 'Retry paints the new image')
    desk.click(desk.window(application.FILES), state()['ui']['previewCopyImage'])
    wait(lambda: state()['preview']['copy_message'] == copied_text and generation() > before,
         'the refreshed preview copies the new image')
    rgba = paste_image(gtk, 'gtk', 12)
    assert rgba.size == (160, 120) and rgba.getpixel((80, 60)) == (25, 80, 210, 255)
    record('explicit Retry reads the replacement and makes its full-size pixels available to GTK')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'image-clipboard-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    folder = home/'Pictures'
    original = images(folder)
    paths = ('files/preview.py', 'files/preview_worker.py', 'files/preview_svg.py',
             'files/file_clipboard.py', 'scripts/raster_image.py', 'scripts/preview_fixtures.py', 'scripts/capture.py',
             'scripts/validation_dock.py', 'scripts/verify-shell-accessibility.py', 'tests/clients/atspi_probe.py',
             'tests/clients/gtk_probe.py', 'tests/clients/chromium.html',
             str(Path(__file__).relative_to(ROOT)))
    sources = application.sources() | {path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in paths}
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    reference_before = [path_identity(path) for path in references]
    result = dict(passed=False, checks=[], source_sha256=sources, original=original,
                  chromium_version=subprocess.check_output(['chromium','--version'], text=True).strip(),
                  input_mode='authenticated RFB' if args.remote_input else 'native XTEST')

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        with helpers.launch(run, home, base/'profile', remote=args.remote_input, demo=False,
                            extra_args=('--with-gtk', '--with-x11', '--with-chromium', '--profile', args.profile),
                            extra_env={'LUMA_GTK_IMAGE_CLIPBOARD': '1', 'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (_, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(helpers.Desktop(run, session, control, remote), folder, original, record)
                finally:
                    if remote:
                        remote.close(control)
        assert [path_identity(path) for path in references] == reference_before
        record('isolated session stops and leaves the reference display intact')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
