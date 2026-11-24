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

    def click(self, name):
        box = wait(lambda: self.view().get(name), 'clipboard '+name)
        scale = self.desktop.state()['outputs'][0]['scale']
        with (self.desktop.run/'history-input.jsonl').open('a') as trace:
            trace.write(json.dumps({'click':name, 'box':box, 'view':self.view()})+'\n')
        self.desktop.send('mousemove', round((box['x']+box['width']/2)*scale),
                          round((box['y']+box['height']/2)*scale), 'click', 1)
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
        for _ in range(3):
            if self.view().get('open'):
                break
            box = self.click('entry')
            # Optional service rows can reflow the panel before the entry is pressed.
            wait(lambda: self.view().get('open') or self.view().get('entry') != box,
                 'clipboard history opens or the panel reports a new entry position')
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


def exercise(desk, base, commands, selection_binary, record, *, keyboard=False, images=False,
             orca_runtime=None, speech=None, png_evidence=None):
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
            wait(lambda: (commands/'painted').exists(), 'locker painted')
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

            desk.send('key', 'Down', 'End')
            a11y.node(ALPHA, focused=True)
            desk.send('key', 'Return')
            wait(lambda: not ui.center().get('visible'), 'keyboard copy closes the popup')
            paste_text(ALPHA)
            record('End scrolls to an older focused item and Return restores its original text')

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
    activate_window_menu(control, run, legacy['id'], desk.send)
    wait(lambda: any(w['id'] == legacy['id'] and w['active'] for w in desk.state()['windows']),
         'real XWayland focus')
    x11 = X11Selection(s['xwayland_display'], s['xwayland_authority'])
    try:
        requester = x11.create('Clipboard History paste')
        x11.convert(requester, 'UTF8_STRING')
        reply = wait(lambda: x11.take(31, lambda e: e.requestor == requester and
                                                e.target == x11.atom('UTF8_STRING')), 'XWayland paste response')
        assert reply.property and x11.property_value(requester, reply.property)[2] == ALPHA.encode()
    finally:
        x11.close()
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

        def offer(payload, *marker):
            file = base/f'selection-{generation()}.txt'
            file.write_bytes(payload)
            activate_window_menu(control, run, native['id'], desk.send)
            desk.send('key', 'Shift_L')
            fixture.wait(lambda v: v.get('keyboard_focus') and v.get('input_serial'), 'real clipboard input serial')
            previous = generation()
            fixture.command('offer', MIME, file, *marker)
            wait(lambda: generation() > previous, 'ordinary fixture clipboard published')
            fixture.command('sync')
            return fixture.state()

        offer(b'Marked confidential', 'x-kde-passwordManagerHint')
        ui.open()
        ui.expect(count=0)
        ui.close()
        paste_text('Marked confidential')
        record('a password-manager marker suppresses recording without suppressing ordinary paste')

        large = offer(b'Z'*(64*1024+1))['source']['generation']
        fixture.wait(lambda v: any(job['source_generation'] == large and job['done']
                                   for job in v.get('send', {}).get('transfers', [])),
                     'bounded handling of the large offer completed')
        ui.open()
        ui.expect(count=0)
        ui.close()
        record('an over-limit plain text offer is dropped from history')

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

    copy_text('Clear at lock')
    ui.open()
    ui.expect(count=1)
    ui.close()
    desk.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
    wait(lambda: control.request('metrics')['session_lock'] == 'locked', 'confirmed lock')
    (commands/'draw').touch()
    wait(lambda: (commands/'painted').exists(), 'interactive locker painted')
    desk.send('key', 'a', 'Return')
    wait(lambda: control.request('metrics')['session_lock'] == 'unlocked', 'legitimate unlock')
    ui.open()
    ui.expect(enabled=True, count=0)
    ui.close()
    record('locking purges history while the original opt-in applies again after unlock')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--keyboard', action='store_true', help='verify native keyboard and AT-SPI history actions')
    mode.add_argument('--images', action='store_true', help='verify native PNG capture and clipboard replay')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--orca-runtime', type=Path, help='verify Orca speech from native keyboard navigation')
    args = parser.parse_args()
    if (args.keyboard or args.images) and args.remote_input:
        parser.error('Clipboard History is only available to native sessions')
    if args.orca_runtime and not args.keyboard:
        parser.error('--orca-runtime requires --keyboard')
    mode = 'clipboard-history-images' if args.images else 'clipboard-history-keys' if args.keyboard else 'clipboard-history'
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
                             orca_runtime=args.orca_runtime, speech=result.get('speech'), png_evidence=result.get('png'))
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
