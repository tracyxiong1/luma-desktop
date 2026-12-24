#!/usr/bin/env python3
"""Exercise Clipboard History through the real Shell and application clipboard."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import runpy
import shlex
import tempfile

from PIL import Image

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from selection_fixture import SelectionFixture, build_client
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_orca import OrcaSpeech
from validation_remote import RemoteInput
from x11_selection_client import X11Selection

ROOT = Path(__file__).resolve().parents[1]
LOCK = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))
HELPERS = LOCK['HELPERS']
NOTES = 'org.luma.Probe'
MIME = 'text/plain;charset=utf-8'
ALPHA = 'Alpha notebook'
BETA = 'Beta report'


class HistoryUI:
    def __init__(self, desktop):
        self.desktop = desktop

    def panel(self):
        return HELPERS['read'](self.desktop.run/'shell-state.json').get('top_panel', {})

    def center(self):
        return self.panel().get('control_center', {})

    def view(self):
        return self.center().get('clipboard', {})

    def trace(self, **entry):
        with (self.desktop.run/'history-input.jsonl').open('a') as trace:
            trace.write(json.dumps(entry)+'\n')

    def click(self, name, opening=None):
        def target():
            center = self.center()
            if opening and center.get('opening') != opening:
                raise RuntimeError('The original Control Center opening ended before the clipboard click')
            box = center.get('clipboard', {}).get(name)
            if not box or not center.get('native_focused'):
                return None
            popup = self.desktop.control.request('metrics').get('shell_popup_geometry')
            x, y = box['x'] + box['width']/2, box['y'] + box['height']/2
            if (popup and popup['x'] <= x < popup['x'] + popup['width']
                    and popup['y'] <= y < popup['y'] + popup['height']):
                return center, box, popup, x, y
            return None

        previous = None

        def presented():
            nonlocal previous
            current = target()
            # Service discovery and output resizing can reflow the last tile
            # between the first native configure and the next panel snapshot.
            geometry = current[1:3] if current else None
            stable = geometry == previous
            previous = geometry
            return current if not opening or stable else None

        try:
            center, box, popup, x, y = wait(presented, 'a presented clipboard '+name+' target')
        except (RuntimeError, AssertionError) as error:
            self.trace(click=name, stage='before', error=str(error), center=self.center(),
                       popup=self.desktop.control.request('metrics').get('shell_popup_geometry'))
            raise
        scale = self.desktop.state()['outputs'][0]['scale']
        point = (round(x*scale), round(y*scale))
        self.trace(click=name, box=box, view=center['clipboard'], opening=center['opening'],
                   popup=popup, scale=scale, point=point)
        self.desktop.send('mousemove', *point, 'click', 1)
        return box

    def open(self):
        desk = self.desktop
        if not self.center().get('native_focused'):
            root = wait(lambda: next((w for w in desk.state()['windows']
                                      if w.get('shell_panel') == 'menu_bar' and w['visible']), None),
                        'real top panel')
            control = wait(lambda: self.panel().get('control_button'), 'Controls geometry')
            desk.click(root, dict(control, y=0, height=root['height']))
            wait(lambda: self.center().get('native_focused') and self.center().get('opening'),
                 'real Control Center popup opens')
        opening = self.center()['opening']
        for attempt in range(3):
            if self.view().get('open'):
                break
            box = self.click('entry', opening)

            def changed():
                center = self.center()
                view = center.get('clipboard', {})
                if center.get('opening') != opening or view.get('open') or view.get('entry') != box:
                    return center,
                return None

            # Optional service rows can reflow the panel before the entry is pressed.
            try:
                center, = wait(changed, 'the original Controls opening reports the clipboard click outcome', timeout=1)
            except AssertionError:
                self.trace(click='entry', stage='after', outcome='unchanged', center=self.center())
                if attempt == 2:
                    raise
            else:
                self.trace(click='entry', stage='after', center=center)
                if center.get('opening') != opening:
                    raise AssertionError('The original Control Center closed before opening Clipboard History')
        def ready():
            view = self.view()
            if not view.get('open') or not view.get('loaded'):
                return None
            if not view['available'] or (view['enable'] and view['back'] and view['enable']['y'] > view['back']['y']):
                return view
        return wait(ready, 'Clipboard History page laid out')

    def close(self):
        self.desktop.send('key', 'Escape')
        wait(lambda: not self.center().get('visible'), 'Control Center closes')

    def expect(self, **fields):
        return wait(lambda: view if (view := self.view()) and
                    all(view.get(name) == value for name, value in fields.items()) else None,
                    'clipboard history UI '+str(fields))


def cancelled_boundary_copy(desk, ui, key, generation):
    before = generation()
    desk.send('keydown', 'Return')
    try:
        ui.expect(activation_pending=True)
        desk.send('key', key)
        ui.expect(activation_pending=False)
    finally:
        desk.send('keyup', 'Return')
    assert ui.center().get('visible') and generation() == before


def exercise_formatting(desk, base, selection_binary, record, evidence):
    ui = HistoryUI(desk)
    transfer = runpy.run_path(str(ROOT/'scripts/verify-selection-requestor-close.py'))
    html, markdown = 'text/html', 'text/markdown'
    plain = 'Formatted paragraph'
    text_types = {MIME, 'text/plain'}
    body = {
        MIME: plain.encode(),
        'text/html;charset=utf-8': b'<p><b>Markup-only marker</b> ' + b' sample' * 7700 + b'</p>',
        markdown: b'# Markdown-only marker\n',
    }

    def generation():
        return desk.control.request('metrics')['clipboard_generation']

    def restore(query):
        ui.open()
        ui.click('search')
        desk.send('type', '--clearmodifiers', '--', query)
        ui.expect(matches=1)
        desk.send('key', 'Down')
        cancelled_boundary_copy(desk, ui, 'End', generation)
        before = generation()
        desk.send('key', 'Return')
        wait(lambda: generation() > before and not ui.center().get('visible'), 'keyboard restores the selected text')

    ui.open()
    ui.click('enable')
    ui.expect(enabled=True, count=0, formatting_enabled=False)
    ui.close()
    with SelectionFixture(selection_binary, desk.session, desk.run, name='history-formatting') as source:
        window = wait(lambda: desk.window('org.luma.SelectionProtocol'), 'native formatting client')

        def focus():
            activate_window_menu(desk.control, desk.run, window['id'], desk.send)
            source.wait(lambda value: value['keyboard_focus'], 'formatting client focus')

        def offer(mimes, *marker):
            focus()
            transfer['selection_serial'](desk, source, 'formatting clipboard')
            arguments = []
            for index, (mime, payload) in enumerate(mimes.items()):
                path = base/f'format-{source.seq}-{index}.bin'
                path.write_bytes(payload)
                arguments.extend((mime, path))
            before = generation()
            value = source.command('offer', *arguments, *marker)
            wait(lambda: generation() > before, 'native client selection published')
            return value['source']['generation']

        def jobs(identity):
            return [job for job in source.state()['send']['transfers'] if job['source_generation'] == identity]

        def completed(identity, formats=()):
            def ready(_state):
                value = jobs(identity)
                # The live selection snapshot also reads plain text for paste.
                if (any(job['mime'] == MIME for job in value)
                        and sorted(job['mime'] for job in value if job['mime'] != MIME) == sorted(formats)
                        and not any(job['active'] for job in value)):
                    return value
            return source.wait(ready, 'history processes each requested MIME')

        def receive(mime, name, *, held=False):
            path = base/name
            source.command('receive-held' if held else 'receive', mime, path, '0')
            source.wait(lambda value: value['receive']['eof'], 'clipboard pipe closes')
            return path.read_bytes()

        first = offer(body)
        assert all(job['done'] for job in completed(first))
        restore(plain)
        focus()
        source.wait(lambda value: set(value['mimes']) == text_types, 'plain offer without format consent')
        record('a rich source is restored as plain text while formatting history is off')
        ui.open()
        ui.click('formatting')
        ui.expect(formatting_enabled=True, count=1)
        ui.close()
        focus()
        assert set(source.state()['mimes']) == text_types
        record('enabling formatting history does not replay markup from an earlier copy')

        captured = completed(offer(body), ('text/html;charset=utf-8', markdown))
        assert {job['mime'] for job in captured} == set(body) and all(job['done'] for job in captured)
        evidence['capture'] = captured
        ui.open()
        ui.expect(count=1)
        ui.close()
        restore(plain)
        focus()
        source.wait(lambda value: set(value['mimes']) == text_types | {html, markdown}, 'combined text and format offer')
        expected = {MIME: body[MIME], html: body['text/html;charset=utf-8'], markdown: body[markdown]}
        evidence['wayland'] = {}
        for index, (mime, payload) in enumerate(expected.items()):
            received = receive(mime, f'wayland-{index}.bin')
            assert received == payload
            evidence['wayland'][mime] = dict(bytes=len(received), sha256=hashlib.sha256(received).hexdigest())
        assert 'Markup-only marker' not in json.dumps(desk.control.state())
        assert 'Markdown-only marker' not in (desk.run/'shell-state.json').read_text()
        record('one native history item restores plain text, HTML and Markdown byte for byte')

        legacy = wait(lambda: next((w for w in desk.state()['windows']
                                    if w['title'] == 'Luma X11 Probe' and w['visible']), None), 'XWayland client')
        activate_window_menu(desk.control, desk.run, legacy['id'], desk.send)
        x11 = X11Selection(desk.session['xwayland_display'], desk.session['xwayland_authority'])
        evidence['xwayland'] = {}
        try:
            requestor = x11.create('Formatting history paste')
            for mime in (html, markdown):
                x11.convert(requestor, mime)
                reply = wait(lambda: transfer['notice_for'](x11, requestor, 'CLIPBOARD', mime), 'actual '+mime+' response')
                assert reply.property
                kind, encoding, payload = x11.property_value(requestor, reply.property)
                if kind == x11.atom('INCR'):
                    assert encoding == 32
                    wait(lambda: transfer['property_event'](x11, requestor, reply.property), 'incremental format header')
                    receipt = transfer['finish_transfer'](x11, requestor, mime, reply.property, expected[mime])
                    evidence['xwayland'][mime] = dict(receipt, incremental=True)
                else:
                    assert (kind, encoding, payload) == (x11.atom(mime), 8, expected[mime])
                    evidence['xwayland'][mime] = dict(bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest(),
                                                       incremental=False)
        finally:
            x11.close()
        record('XWayland sees both restored formatting targets and their original bytes')

        focus()
        source.wait(lambda value: html in value['mimes'], 'rich offer ready before revocation')
        source.command('hold-offer')
        partial = base/'partially-delivered-html.bin'
        paused = source.command('receive-held', html, partial, '1', 'page')['receive']
        assert paused['active'] and not paused['reading'] and 0 < paused['pipe_capacity'] < len(expected[html])
        source.command('sync')
        ui.open()
        ui.click('formatting')
        ui.expect(formatting_enabled=False, count=1)
        ui.close()
        focus()
        source.wait(lambda value: set(value['mimes']) == text_types, 'plain-only offer after revocation')
        source.command('read')
        source.wait(lambda value: value['receive']['eof'], 'in-flight formatting pipe closes after revocation')
        received = partial.read_bytes()
        assert 0 < len(received) <= paused['pipe_capacity']
        assert expected[html].startswith(received)
        evidence['revocation'] = dict(queued_bytes=len(received), pipe_capacity=paused['pipe_capacity'])
        assert receive(html, 'revoked-html.bin', held=True) == b''
        assert receive(markdown, 'revoked-markdown.bin', held=True) == b''
        assert receive(MIME, 'retained-plain.bin') == body[MIME]
        ui.open()
        ui.click('formatting')
        ui.expect(formatting_enabled=True, count=1)
        ui.close()
        restore(plain)
        focus()
        source.wait(lambda value: set(value['mimes']) == text_types, 'former markup remains purged after reenable')
        record('disabling formatting closes pending sends, revokes held offers and keeps plain text')

        sensitive = offer({**body, MIME: b'Separate sensitive sample'}, 'application/x-luma-sensitive')
        ui.open()
        ui.expect(count=1)
        ui.close()
        assert all(job['mime'] == MIME for job in jobs(sensitive))
        evidence['sensitive_source_requests'] = jobs(sensitive)
        malformed = offer({MIME: b'Plain fallback', html: b'\xff', markdown: b'a'*(192*1024)})
        verdicts = {job['mime']:job for job in completed(malformed, (html, markdown))}
        assert verdicts[MIME]['done'] and verdicts[html]['done'] and not verdicts[markdown]['done']
        evidence['invalid_formats'] = verdicts
        restore('Plain fallback')
        focus()
        source.wait(lambda value: set(value['mimes']) == text_types, 'invalid formats are excluded')
        assert receive(MIME, 'fallback.bin') == b'Plain fallback'
        record('sensitive offers are skipped and invalid or over-limit formatting keeps the valid plain text')

        source.command('hold-send', html)
        pending = offer({MIME: b'Text while markup waits', html: b'<p>Delayed markup</p>'})
        source.wait(lambda _: any(job['mime'] == html and job['active'] for job in jobs(pending)),
                    'formatting source is holding HTML indefinitely')
        ui.open()
        ui.expect(count=3)
        ui.close()
        assert all(job['done'] for job in completed(offer({MIME: b'Next independent copy'})))
        source.command('resume-send')
        restore('Next independent copy')
        focus()
        source.wait(lambda value: set(value['mimes']) == text_types, 'old markup cannot attach to new copy')
        assert receive(MIME, 'after-stale.bin') == b'Next independent copy'
        record('a stalled formatting source leaves plain text visible and cannot affect a later copy')

        ui.open()
        ui.click('search')
        desk.send('type', '--clearmodifiers', '--', 'Next independent copy')
        ui.expect(matches=1)
        ui.click('remove')
        ui.expect(matches=0)
        ui.close()
        focus()
        source.wait(lambda value: not value['mimes'], 'the native client loses the deleted history offer')
        record('a real native clipboard client sees the restored offer withdrawn after deleting its history row')


def exercise(desk, base, commands, selection_binary, record, *, keyboard=False, images=False,
             formatting=False, orca_runtime=None, speech=None, png_evidence=None, format_evidence=None):
    ui = HistoryUI(desk)
    control = desk.control
    run = desk.run
    notes = wait(lambda: desk.window(NOTES), 'real Notes editor')

    def generation():
        return control.request('metrics')['clipboard_generation']

    def input_text():
        return (run/'input.txt').read_text() if (run/'input.txt').exists() else ''

    def focus_notes():
        if not desk.window(NOTES)['active']:
            activate_window_menu(control, run, notes['id'], desk.send)
        window = wait(lambda: w if (w := desk.window(NOTES)) and w['active'] else None,
                      'real Notes window activation')
        desk.click(window, dict(x=110, y=180, width=0, height=0))
        wait(lambda: HELPERS['read'](run/'qt-ime.json').get('focused'), 'Notes editor focus')

    def copy_text(text):
        focus_notes()
        desk.send('key', 'ctrl+a', 'type', '--clearmodifiers', '--', text)
        wait(lambda: input_text() == text, 'real Notes text '+text)
        before = generation()
        desk.send('key', 'ctrl+a', 'key', 'ctrl+c')
        wait(lambda: generation() > before, 'real Ctrl+C writes ordinary clipboard')

    def paste_text(expected):
        focus_notes()
        desk.send('key', 'ctrl+a', 'key', 'ctrl+v')
        wait(lambda: input_text() == expected, 'real Notes consumes clipboard')

    if formatting:
        exercise_formatting(desk, base, selection_binary, record, format_evidence)
        return

    if images:
        transfer = runpy.run_path(str(ROOT/'scripts/verify-selection-requestor-close.py'))
        png = 'image/png'
        original = base/'original.png'
        Image.frombytes('RGBA', (470, 450), random.Random(43).randbytes(470*450*4)).save(original)
        expected = original.read_bytes()
        assert 512*1024 < len(expected) <= 1024*1024
        png_evidence.update(bytes=len(expected), sha256=hashlib.sha256(expected).hexdigest(), dimensions=[470, 450])
        oversized = base/'oversized.png'
        Image.frombytes('RGBA', (540, 540), random.Random(65).randbytes(540*540*4)).save(oversized)
        assert oversized.stat().st_size > 1024*1024
        too_wide = base/'wide.png'
        Image.new('RGB', (4097, 2)).save(too_wide)
        truncated = base/'truncated.png'
        truncated.write_bytes(expected[:-8])
        s = desk.session

        ui.open()
        ui.click('enable')
        ui.expect(enabled=True, images_enabled=False)
        ui.close()
        copy_text('Text beside the image')
        with SelectionFixture(selection_binary, s, run, name='history-image') as fixture:
            source = wait(lambda: desk.window('org.luma.SelectionProtocol'), 'native PNG clipboard client')

            def focus_source():
                activate_window_menu(control, run, source['id'], desk.send)
                fixture.wait(lambda value: value['keyboard_focus'], 'real focus on PNG fixture')

            def offer(path, *extra):
                focus_source()
                transfer['selection_serial'](desk, fixture, 'ordinary clipboard')
                previous = generation()
                state = fixture.command('offer', png, path, *extra)
                wait(lambda: generation() > previous, 'real PNG clipboard selection')
                return state['source']['generation']

            def finish_capture(source_generation):
                return fixture.wait(lambda status: next((job for job in status['send']['transfers']
                                    if job['source_generation'] == source_generation and not job['active']), None),
                                    'PNG capture completed or rejected')

            def restore():
                ui.open()
                ui.click('search')
                desk.send('type', '--clearmodifiers', '--', 'PNG image')
                ui.expect(matches=1)
                desk.send('key', 'Down')
                cancelled_boundary_copy(desk, ui, 'End', generation)
                before = generation()
                desk.send('key', 'Return')
                wait(lambda: generation() > before and not ui.center().get('visible'), 'keyboard restores PNG')

            offer(original)
            ui.open()
            ui.expect(count=1, images_enabled=False)
            ui.click('images')
            ui.expect(count=1, images_enabled=True)
            ui.close()
            assert not fixture.state()['send']['transfers']
            record('PNG history requires its own permission and enabling it does not capture the previous PNG')

            created = offer(original)
            finish_capture(created)
            ui.open()
            ui.expect(count=2)
            ui.close()
            duplicate = offer(original)
            finish_capture(duplicate)
            ui.open()
            ui.expect(count=2)
            assert 'PNG image, 470' not in json.dumps(control.state())
            assert 'PNG image, 470' not in (run/'shell-state.json').read_text()
            ui.close()
            record('a native PNG adds a single searchable dimensions label and repeated bytes are deduplicated')

            copy_text('Text beside the image')
            restore()
            focus_source()
            fixture.wait(lambda value: value['mimes'] == [png], 'history offers only the image MIME')
            received = base/'restored.png'
            fixture.command('receive', png, received, '0')
            fixture.wait(lambda value: value['receive']['eof'], 'native PNG paste finishes')
            assert received.read_bytes() == expected
            fixture.command('hold-offer')
            record('keyboard selection restores all original PNG bytes to a native Wayland client')

            x11 = X11Selection(s['xwayland_display'], s['xwayland_authority'])
            try:
                legacy = wait(lambda: next((w for w in desk.state()['windows']
                                            if w['title'] == 'Luma X11 Probe' and w['visible']), None),
                              'original XWayland client')
                activate_window_menu(control, run, legacy['id'], desk.send)
                requestor = x11.create('History PNG paste')
                x11.convert(requestor, png)
                reply = wait(lambda: transfer['notice_for'](x11, requestor, 'CLIPBOARD', png), 'XWayland PNG reply')
                assert reply.property
                kind, encoding, data = x11.property_value(requestor, reply.property)
                if kind == x11.atom('INCR'):
                    assert encoding == 32
                    wait(lambda: transfer['property_event'](x11, requestor, reply.property), 'INCR header delivered')
                    png_evidence['xwayland_incremental'] = transfer['finish_transfer'](x11, requestor, png, reply.property, expected)
                else:
                    assert (kind, encoding, data) == (x11.atom(png), 8, expected)
            finally:
                x11.close()
            record('XWayland receives the same PNG bytes through the ordinary clipboard bridge')

            ui.open()
            ui.click('images')
            ui.expect(count=1, images_enabled=False)
            ui.close()
            focus_source()
            fixture.wait(lambda value: not value['mimes'], 'turning off image history withdraws the restored offer')
            revoked = base/'revoked.png'
            fixture.command('receive-held', png, revoked, '0')
            fixture.wait(lambda value: value['receive']['eof'], 'old PNG offer is closed')
            assert not revoked.read_bytes()
            record('disabling PNG history purges images and old offers while preserving text history')

            ui.open()
            ui.click('images')
            ui.expect(images_enabled=True, count=1)
            ui.close()
            sensitive = offer(original, 'x-kde-passwordManagerHint')
            ui.open()
            ui.expect(count=1)
            assert not any(job['source_generation'] == sensitive for job in fixture.state()['send']['transfers'])
            ui.close()
            for path in (truncated, too_wide):
                assert finish_capture(offer(path))['done']
                ui.open()
                ui.expect(count=1)
                ui.close()
            rejected = finish_capture(offer(oversized))
            assert not rejected['done'] and rejected['bytes'] < rejected['size'] and rejected['error']
            ui.open()
            ui.expect(count=1)
            ui.close()
            record('sensitive offers, truncated PNGs and images over either limit are not retained')

            finish_capture(offer(original))
            ui.open()
            ui.expect(count=2)
            ui.click('clear')
            ui.expect(images_enabled=True, count=0)
            ui.close()
            focus_source()
            fixture.wait(lambda value: png in value['mimes'], 'clear retains the original application PNG')
            finish_capture(offer(original))
            ui.open()
            ui.expect(count=1)
            ui.close()
            desk.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
            wait(lambda: control.request('metrics')['session_lock'] == 'locked', 'protected PNG history lock')
            (commands/'draw').touch()
            wait(lambda: (commands/'painted').exists() and (commands/'keyboard').exists(), 'locker painted with keyboard focus')
            desk.send('key', 'a', 'Return')
            wait(lambda: control.request('metrics')['session_lock'] == 'unlocked', 'PNG history unlock')
            ui.open()
            ui.expect(images_enabled=True, count=0)
            ui.close()
            record('clear and lock purge PNG history while the setting remains enabled')
        return

    if keyboard:
        Access = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
        a11y = Access(desk.session, run)
        orca = OrcaSpeech(orca_runtime, desk.session, run) if orca_runtime else None
        try:
            wait(lambda: a11y.request('locate'), 'native Shell on AT-SPI')
            if orca:
                speech['startup'] = orca.start()
            ui.open()
            ui.click('enable')
            ui.expect(enabled=True)
            ui.close()
            copy_text(ALPHA)
            for index in range(7):
                copy_text(f'Clipboard sample {index}')
            ui.open()
            ui.expect(count=8, matches=8)
            ui.click('search')
            a11y.node('Search copied text', focused=True)
            desk.send('key', 'Tab')
            a11y.node('Clipboard sample 6', focused=True)
            desk.send('key', 'Shift+Tab')
            a11y.node('Search copied text', focused=True)
            checkpoint = orca.checkpoint() if orca else None
            desk.send('key', 'Down')
            a11y.node('Clipboard sample 6', focused=True)
            if orca:
                speech['first_result'] = orca.hear(checkpoint, 'Clipboard sample 6')
                checkpoint = orca.checkpoint()
            desk.send('key', 'Down')
            a11y.node('Clipboard sample 5', focused=True)
            if orca:
                speech['next_result'] = orca.hear(checkpoint, 'Clipboard sample 5')
                record('Orca synthesizes the names of consecutive rows after keyboard navigation')
            desk.send('key', 'Home', 'Up')
            a11y.node('Search copied text', focused=True)
            record('Tab and arrow navigation move real accessible focus between search and individual results')

            desk.send('key', 'Down')
            a11y.node('Clipboard sample 6', focused=True)
            cancelled_boundary_copy(desk, ui, 'Home', generation)
            a11y.node('Clipboard sample 6', focused=True)
            desk.send('key', 'End')
            a11y.node(ALPHA, focused=True)
            cancelled_boundary_copy(desk, ui, 'Down', generation)
            cancelled_boundary_copy(desk, ui, 'End', generation)
            a11y.node(ALPHA, focused=True)
            record('navigation at either end keeps the focused row and cancels a held copy')
            opening = ui.center()['opening']
            output = desk.state()['outputs'][0]
            original_size = (output['width'], output['height'])

            def resize(width, height):
                desk.send('windowsize', '--sync', desk.session['host_window'], width, height)
                wait(lambda: (desk.state()['outputs'][0]['width'], desk.state()['outputs'][0]['height'])
                     == (width, height) and ui.panel()['width'] == width, 'the isolated host presents the new size')

            def focused_paint(name, reference=None):
                observed = {}

                def visible():
                    item = a11y.find(name, focused=True)
                    popup = control.request('metrics').get('shell_popup_geometry')
                    history = ui.view()
                    viewport, selected = history.get('list_viewport'), history.get('selected')
                    observed.update(item=item, popup=popup, viewport=viewport, selected=selected)
                    if not item or not popup or ui.center()['opening'] != opening:
                        return None
                    if viewport and selected and not (
                            viewport['y'] <= selected['y'] < selected['y'] + selected['height']
                            <= viewport['y'] + viewport['height']):
                        return None
                    x, y, w, h = item['rect']
                    if not (popup['x'] <= x < x + w <= popup['x'] + popup['width']
                            and popup['y'] <= y < y + h <= popup['y'] + popup['height']):
                        return None
                    frame = capture(desk.session['display'], desk.session['xauthority'], None,
                                    desk.session['host_window'])
                    if x + w > frame.width or y + h > frame.height:
                        return None
                    pixels = [frame.getpixel((x + w - 14, row)) for row in (y + 5, y + h - 6)]
                    observed['pixels'] = pixels
                    return pixels if reference is None or pixels == reference else None

                try:
                    return wait(visible, 'the same focused clipboard row is wholly painted inside the popup')
                except AssertionError as error:
                    raise AssertionError(f'{error}: {observed}') from error

            paint = focused_paint(ALPHA)
            order = [f'Clipboard sample {index}' for index in range(6, -1, -1)] + [ALPHA]
            view = ui.view()['list_viewport']
            row = ui.view()['selected']
            step = max(1, int(view['height'] // row['height']))
            assert 1 < step < len(order)
            desk.send('key', 'Home')
            focused_paint(order[0], paint)
            preserved = generation()
            desk.send('keydown', 'Return')
            try:
                ui.expect(activation_pending=True)
                desk.send('key', 'Page_Down')
                focused_paint(order[step], paint)
                ui.expect(activation_pending=False)
            finally:
                desk.send('keyup', 'Return')
            desk.send('key', 'Page_Up')
            focused_paint(order[0], paint)
            assert ui.center()['opening'] == opening and generation() == preserved

            desk.send('key', 'End')
            focused_paint(ALPHA, paint)
            desk.send('keydown', 'Return')
            try:
                ui.expect(activation_pending=True)
                desk.send('key', 'Page_Down')
                ui.expect(activation_pending=False)
                focused_paint(ALPHA, paint)
            finally:
                desk.send('keyup', 'Return')
            desk.send('key', 'Page_Up')
            focused_paint(order[-1 - step], paint)
            assert ui.center()['opening'] == opening and generation() == preserved
            desk.send('key', 'End')
            focused_paint(ALPHA, paint)
            resize(320, 240)
            focused_paint(ALPHA, paint)
            assert ui.view()['list_viewport']['height'] == ui.view()['selected']['height']
            desk.send('key', 'Page_Up')
            focused_paint(order[-2], paint)
            desk.send('key', 'Page_Down')
            focused_paint(ALPHA, paint)
            record('clipboard paging follows the visible rows at both sizes and retires a held copy')
            resize(640, 480)
            focused_paint(ALPHA, paint)
            desk.send('key', 'Return')
            wait(lambda: not ui.center().get('visible'), 'keyboard copy closes the popup')
            resize(*original_size)
            paste_text(ALPHA)
            record('the older result stays fully visible across compact resize and Return restores its original text')

            ui.open()
            ui.click('search')
            desk.send('key', 'Down')
            a11y.node('Clipboard sample 6', focused=True)
            before = generation()
            desk.send('keydown', 'Return')
            try:
                ui.expect(activation_pending=True)
                desk.send('key', 'Down')
                a11y.node('Clipboard sample 5', focused=True)
                ui.expect(activation_pending=False)
            finally:
                desk.send('keyup', 'Return')
            assert ui.center().get('visible') and generation() == before
            record('moving between rows while Return is held cancels the original row activation')

            ui.click('search')
            desk.send('type', '--clearmodifiers', '--', 'sample 2')
            ui.expect(matches=1)
            desk.send('key', 'Return')
            wait(lambda: not ui.center().get('visible'), 'search-entry keyboard copy closes the popup')
            paste_text('Clipboard sample 2')
            record('Return in the search field restores the first matching result')

            ui.open()
            ui.click('search')
            desk.send('type', '--clearmodifiers', '--', 'Alpha')
            ui.expect(matches=1)
            before = generation()
            desk.send('keydown', 'Return')
            try:
                ui.expect(activation_pending=True)
                assert generation() == before
                desk.send('key', 'ctrl+a')
                desk.send('type', '--clearmodifiers', '--', 'sample 3')
                ui.expect(matches=1, activation_pending=False)
            finally:
                desk.send('keyup', 'Return')
            assert ui.center().get('visible') and generation() == before
            record('changing the search while Return is held cancels the old copy')

            a11y.press('Clipboard sample 3')
            wait(lambda: not ui.center().get('visible'), 'native AT-SPI copy closes the popup')
            paste_text('Clipboard sample 3')
            record('native AT-SPI Press restores the specifically selected search result')

            ui.open()
            ui.click('search')
            desk.send('type', '--clearmodifiers', '--', 'sample')
            ui.expect(count=8, matches=7)
            desk.send('key', 'Down')
            a11y.node('Clipboard sample 6', focused=True)
            before = generation()
            desk.send('keydown', 'Return')
            try:
                ui.expect(activation_pending=True)
                desk.send('key', 'Delete')
                ui.expect(count=7, matches=6, activation_pending=False)
            finally:
                desk.send('keyup', 'Return')
            a11y.node('Clipboard sample 5', focused=True)
            assert generation() == before
            ui.close()
            paste_text('Clipboard sample 3')
            record('Delete removes the focused history row, cancels a held copy, and focuses the next match')

            # Every proper prefix matches the older samples too. One match
            # therefore means the final keystroke has reached the results.
            owner = 'Clipboard sample 7'
            copy_text(owner)
            ui.open()
            ui.click('search')
            desk.send('type', '--clearmodifiers', '--', owner)
            ui.expect(count=8, matches=1)
            a11y.node('Search copied text', focused=True)
            a11y.node(owner)
            before = generation()
            desk.send('key', 'Down', 'Delete')
            ui.expect(count=7, matches=0)
            a11y.node('Search copied text', focused=True)
            assert generation() == before
            ui.close()
            paste_text(owner)
            record('removing a history record for an ordinary clipboard copy preserves the regular clipboard owner')

            ui.open()
            ui.click('search')
            desk.send('type', '--clearmodifiers', '--', 'sample 3')
            ui.expect(matches=1)
            desk.send('key', 'Return')
            wait(lambda: not ui.center().get('visible'), 'the copied history record owns the clipboard')
            paste_text('Clipboard sample 3')
            ui.open()
            ui.click('search')
            desk.send('type', '--clearmodifiers', '--', 'sample 3')
            ui.expect(matches=1)
            before = generation()
            ui.click('remove')
            ui.expect(count=6, matches=0)
            a11y.node('Search copied text', focused=True)
            assert generation() == before + 1
            record('Remove Selected purges the restored record and revokes its clipboard offer')
        finally:
            try:
                if orca:
                    assert orca.close()
            finally:
                a11y.close()
        return

    rejected = control.request('clipboard_history', operation='list')
    assert rejected['status'] == 'rejected' and rejected['reason'] == 'shell_registration_required'
    record('ordinary control client cannot read the history')

    copy_text('Before opting in')
    initial = ui.open()
    assert not initial['enabled'] and initial['count'] == 0
    if desk.remote:
        assert not initial['available'] and initial['enable'] is None
        assert initial['images'] is None and not initial['images_enabled']
        assert initial['formatting'] is None and not initial['formatting_enabled']
        assert initial['remove'] is None
        ui.close()
        focus_notes()
        desk.send('key', 'ctrl+End', 'key', 'ctrl+v')
        wait(lambda: input_text() == 'Before opting inBefore opting in', 'ordinary remote paste after history UI')
        record('authenticated RFB keeps history unavailable while normal session-local paste works')
        return

    assert initial['available']
    s = desk.session
    capture(s['display'], s['xauthority'], run/'history-before-enable.png', s['host_window'])
    ui.click('enable')
    ui.expect(enabled=True, count=0)
    ui.close()
    record('history is off by default and enable does not ingest the earlier clipboard')

    copy_text(ALPHA)
    ui.open()
    ui.expect(count=1, matches=1)
    ui.close()
    copy_text(BETA)
    ui.open()
    ui.expect(count=2, matches=2)
    ui.click('search')
    desk.send('type', '--clearmodifiers', '--', 'ALPHA')
    ui.expect(count=2, matches=1)
    assert 'Alpha notebook' not in json.dumps(control.state())
    assert 'Alpha notebook' not in (run/'shell-state.json').read_text()
    s = desk.session
    capture(s['display'], s['xauthority'], run/'history-search.png', s['host_window'])
    ui.click('first')
    wait(lambda: not ui.center().get('visible'), 'choosing a history entry closes the popup')
    paste_text(ALPHA)
    record('search finds older text without putting contents in generic snapshots; choosing it pastes the original text')

    legacy = wait(lambda: next((w for w in desk.state()['windows']
                                if w['title'] == 'Luma X11 Probe' and w['visible']), None), 'XWayland GTK')

    def x11_paste(expected):
        activate_window_menu(control, run, legacy['id'], desk.send)
        wait(lambda: any(w['id'] == legacy['id'] and w['active'] for w in desk.state()['windows']),
             'real XWayland focus')
        x11 = X11Selection(s['xwayland_display'], s['xwayland_authority'])
        try:
            requester = x11.create('Luma clipboard paste')
            x11.convert(requester, 'UTF8_STRING')
            reply = wait(lambda: x11.take(31, lambda e: e.requestor == requester and
                                                    e.target == x11.atom('UTF8_STRING')), 'XWayland paste response')
            if expected is None:
                assert not reply.property
            else:
                assert reply.property and x11.property_value(requester, reply.property)[2] == expected
        finally:
            x11.close()

    x11_paste(ALPHA.encode())
    record('replayed text can be pasted through the existing XWayland selection bridge')

    with SelectionFixture(selection_binary, s, run, name='history-source') as fixture:
        native = wait(lambda: desk.window('org.luma.SelectionProtocol'), 'native byte clipboard source')
        activate_window_menu(control, run, native['id'], desk.send)
        fixture.wait(lambda v: MIME in v.get('mimes', []), 'fixture receives restored history offer')
        fixture.command('hold-offer')

        ui.open()
        ui.expect(count=2)
        ui.click('clear')
        ui.expect(count=0, matches=0)
        ui.close()
        activate_window_menu(control, run, native['id'], desk.send)
        fixture.wait(lambda v: v['keyboard_focus'] and not v['mimes'], 'restored selection withdrawn')
        received = base/'expired-offer.txt'
        fixture.command('receive-held', MIME, received, '0')
        fixture.wait(lambda v: v['receive']['eof'], 'retired Wayland offer opened no transfer')
        assert received.read_bytes() == b''
        record('Clear History revokes a replayed clipboard offer even for a client that retained it')

        def offer(payload, *marker, shortcut='Shift_L'):
            file = base/f'selection-{generation()}.txt'
            file.write_bytes(payload)
            activate_window_menu(control, run, native['id'], desk.send)
            desk.send('key', shortcut)
            fixture.wait(lambda v: v.get('keyboard_focus') and v.get('input_serial'), 'real clipboard input serial')
            previous = generation()
            fixture.command('offer', MIME, file, *marker)
            wait(lambda: generation() > previous, 'ordinary fixture clipboard published')
            fixture.command('sync')
            return fixture.state()

        offer(b'Marked confidential', 'x-kde-passwordManagerHint', shortcut='ctrl+c')
        ui.open()
        ui.expect(count=0)
        ui.close()
        paste_text('Marked confidential')
        record('a password-manager marker suppresses recording without suppressing ordinary paste')
        before = generation()
        fixture.command('retire-source')
        fixture.command('sync')
        assert generation() > before
        x11_paste(None)
        record('destroying a sensitive clipboard source leaves no retained data')

        large_text = b'Z'*(64*1024+1)
        large = offer(large_text)['source']['generation']
        fixture.wait(lambda v: any(job['source_generation'] == large and job['done']
                                   for job in v.get('send', {}).get('transfers', [])),
                     'bounded handling of the large offer completed')
        ui.open()
        ui.expect(count=0)
        ui.close()
        record('an over-limit plain text offer is dropped from history')
        activate_window_menu(control, run, native['id'], desk.send)
        fixture.wait(lambda v: v['keyboard_focus'] and MIME in v['mimes'],
                     'the large source remains available for ordinary clipboard reads')
        received = base/'large-offer.txt'
        fixture.command('receive', MIME, received, '0')
        fixture.wait(lambda v: v['receive']['eof'], 'the large clipboard read completes')
        assert received.read_bytes() == large_text
        record('text above the snapshot limit is still pasted byte for byte from its live source')

        offer(b'pending final capture')
        ui.open()
        ui.expect(enabled=True, count=1)
        ui.click('enable')
        ui.expect(enabled=False, count=0)
        ui.close()
        copy_text('Off-period copy')
        ui.open()
        ui.expect(enabled=False, count=0)
        ui.click('enable')
        ui.expect(enabled=True, count=0)
        ui.close()
        record('turning history off clears data and later opt-in starts empty')

        retained = b'Clear the retained copy at lock'
        offer(retained, shortcut='ctrl+c')
        wait(lambda: control.request('metrics')['clipboard_snapshot_formats'] == 1, 'ordinary copy is prepared')
        before = generation()
        assert fixture.close() == 0
        wait(lambda: generation() > before, 'source exit changes clipboard ownership')
        x11_paste(retained)
        record('XWayland reads the exact prepared text after its Wayland producer exits')

    ui.open()
    ui.expect(count=1)
    ui.close()
    desk.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
    wait(lambda: control.request('metrics')['session_lock'] == 'locked', 'confirmed lock')
    (commands/'draw').touch()
    wait(lambda: (commands/'painted').exists() and (commands/'keyboard').exists(), 'locker painted with keyboard focus')
    desk.send('key', 'a', 'Return')
    wait(lambda: control.request('metrics')['session_lock'] == 'unlocked', 'legitimate unlock')
    ui.open()
    ui.expect(enabled=True, count=0)
    ui.close()
    x11_paste(None)
    assert control.request('metrics')['clipboard_snapshot_formats'] == 0
    record('locking purges history and the retained current copy while history remains enabled')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--keyboard', action='store_true', help='verify native keyboard and AT-SPI history actions')
    mode.add_argument('--images', action='store_true', help='verify native PNG capture and clipboard replay')
    mode.add_argument('--formatting', action='store_true', help='verify native HTML and Markdown clipboard history')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--orca-runtime', type=Path, help='verify Orca speech from native keyboard navigation')
    args = parser.parse_args()
    if (args.keyboard or args.images or args.formatting) and args.remote_input:
        parser.error('Clipboard History is only available to native sessions')
    if args.orca_runtime and not args.keyboard:
        parser.error('--orca-runtime requires --keyboard')
    if args.formatting:
        mode = 'clipboard-history-formatting'
    elif args.images:
        mode = 'clipboard-history-images'
    elif args.keyboard:
        mode = 'clipboard-history-keys'
    else:
        mode = 'clipboard-history'
    base = Path(tempfile.mkdtemp(prefix=mode+'-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run, commands = base/'home', base/'live', base/'commands'
    home.mkdir(0o700)
    commands.mkdir(0o700)
    sources = [Path(__file__).resolve(), ROOT/'shell/clipboard_history.py', ROOT/'shell/ClipboardHistoryPage.qml',
               ROOT/'shell/ControlCenter.qml', ROOT/'shell/TopPanel.qml', ROOT/'shell/main.py',
               ROOT/'tests/clients/selection_protocol.c', ROOT/'scripts/selection_fixture.py',
               ROOT/'crates/luma-compositor/Cargo.toml']
    sources.extend(sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs')))
    product, bundle, options = ROOT, {}, {}
    if args.installed_bundle:
        directory, name = args.installed_bundle
        releases = Releases(Path(directory))
        product, bundle = releases.validate(name)
        options = dict(session_root=product, launcher=[
            '/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
            'launch', '--bundle', name, '--',
        ])
    result = dict(passed=False, remote_input=args.remote_input, gpu_validation=False, checks=[], keyboard=args.keyboard,
                  source_sha256={str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                                 for path in sources})
    if args.orca_runtime:
        result['speech'] = {}
    if args.images:
        result['png'] = {}
    if args.formatting:
        result['formatting'] = {}
    reference = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    before = [path_identity(path) for path in reference]

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        extra = [] if bundle else ['--profile', args.profile]
        client = None
        if not args.remote_input and not args.keyboard:
            binary, _ = LOCK['build_fixture'](base)
            locker = base/'locker'
            locker.write_text('#!/bin/sh\nexec '+shlex.join([str(binary), str(commands)])+'\n')
            locker.chmod(0o700)
            extra += ['--with-x11', '--session-locker', str(locker)]
            client = build_client(base/'selection')
        env = {'QT_LINUX_ACCESSIBILITY_ALWAYS_ON':'1'} if args.keyboard else None
        with HELPERS['launch'](run, home, None, remote=args.remote_input, extra_args=extra,
                               extra_env=env, **options) as (_, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            if bundle:
                release_check = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
                release_check['verify_compositor'](session, product, bundle)
                release_check['verify_qt'](session['shell_pid'], product, 'shell/main.py')
                record('the real compositor and Shell run from the sealed installation')
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(HELPERS['Desktop'](run, session, control, remote),
                             base, commands, client, record, keyboard=args.keyboard, images=args.images,
                             formatting=args.formatting, orca_runtime=args.orca_runtime,
                             speech=result.get('speech'), png_evidence=result.get('png'),
                             format_evidence=result.get('formatting'))
                finally:
                    if remote:
                        remote.close(control)
        assert before == [path_identity(path) for path in reference]
        if bundle:
            assert releases.validate(name) == (product, bundle)
            result['bundle'] = dict(commit=bundle['commit'], payload_sha256=bundle['payload']['sha256'])
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
