#!/usr/bin/env python3
"""Exercise repeated authenticated RFB output changes against a real desktop."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import socket
import statistics
import struct
import subprocess
import sys
import tempfile
import time
import traceback

from capture import capture
from control_client import ControlClient
from profile_record import write_private_json
from releasectl import Releases
from session_profile import SessionProfile
from validation import wait
from validation_dock import bottom_dock_width, side_dock_height, activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
MODES = ((640, 480, 2.0), (1024, 768, 1.25), (960, 640, 1.5), (640, 480, 1.0),
         (800, 600, 1.25), (1120, 720, 2.0), (800, 520, 1.5), (1280, 800, 1.0))
# Requested mode, expected Large Dock, and expected window work area.
SHORT_BOTTOM_MODES = (
    ((640, 480, 1.0), [16, 360, 608, 104], [0, 28, 640, 316]),
    ((320, 240, 1.0), [16, 186, 288, 48], [0, 28, 320, 152]),
    ((960, 640, 1.5), [172, 520, 616, 104], [0, 28, 960, 476]),
    ((400, 264, 1.5), [16, 196, 368, 52], [0, 28, 400, 152]),
    ((640, 480, 2.0), [16, 360, 608, 104], [0, 28, 640, 316]),
    ((400, 300, 2.0), [16, 196, 368, 88], [0, 28, 400, 152]),
    ((1024, 768, 1.25), [204, 648, 616, 104], [0, 28, 1024, 604]),
    ((400, 240, 1.25), [16, 186, 368, 48], [0, 28, 400, 152]),
)
TITLES = {'qt': 'Luma Notes', 'gtk': 'Luma GTK Probe', 'chromium': 'Luma Chromium Probe',
          'x11': 'Luma X11 Probe'}


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def geometry(window):
    return [window[name] for name in ('x', 'y', 'width', 'height')]


def physical_buffer(window, scale):
    # Qt rounds 755 logical pixels at 1.5x to 1133, not Python's even 1132.
    buffer = window['buffer']
    return buffer and (buffer['width'], buffer['height']) == (
        int(window['width'] * scale + 0.5), int(window['height'] * scale + 0.5))


def framebuffer_matches(log, offset, physical):
    with log.open('rb') as stream:
        stream.seek(offset)
        updates = re.findall(rb'rfbNewFramebuffer\([^,]+, [^,]+, (\d+), (\d+),', stream.read())
    return bool(updates) and list(map(int, updates[-1])) == physical


class FramebufferSample:
    """Request one lossless RFB pixel after each output change."""
    def __init__(self, remote):
        self.remote = remote
        self.size = [remote.handshake['width'], remote.handshake['height']]
        # Little-endian RGB888 in four bytes. Negotiate only Raw and DesktopSize
        # so the response cannot substitute a cached rectangle.
        remote.send(struct.pack('!BxxxBBBBHHHBBBxxx', 0, 32, 24, 0, 1, 255, 255, 255, 16, 8, 0),
                    'RFB pixel format')
        remote.send(struct.pack('!BxHii', 2, 2, 0, -223), 'RFB Raw and DesktopSize')

    def read(self, x, y):
        self.remote.send(struct.pack('!BBHHHH', 3, 0, x, y, 1, 1), 'actual RFB single-pixel refresh')
        color, resized = self.receive_update(x, y)
        if resized:
            # LibVNCServer sends DesktopSize separately and leaves the
            # requested region pending. Read its pixels before asking again.
            color, resized = self.receive_update(x, y)
            assert not resized, 'Two DesktopSize notifications for one settled mode'
        return color

    def receive_update(self, x, y):
        socket = self.remote.socket
        message, rectangles = struct.unpack('!BxH', socket.receive(4))
        assert message == 0, message
        color = None
        resized = False
        for _ in range(rectangles):
            left, top, width, height, encoding = struct.unpack('!HHHHi', socket.receive(12))
            if encoding == -223:
                self.size = [width, height]
                resized = True
            else:
                assert encoding == 0 and 0 < width <= self.size[0] - left and 0 < height <= self.size[1] - top
                # An unnegotiated cursor can add a second Raw rectangle.
                pixels = socket.receive(width * height * 4)
                if left <= x < left + width and top <= y < top + height:
                    offset = ((y - top) * width + x - left) * 4
                    blue, green, red, _ = pixels[offset:offset + 4]
                    color = (red, green, blue)
        return color, resized


def exercise(control, remote, session, run, count, expect_shm, dock_rounds, result, *, auto_hide, position,
             keyboard_dock, short_bottom):
    def state():
        return control.state()['state']

    def shell():
        path = run / 'shell-state.json'
        return json.loads(path.read_text()) if path.exists() else {}

    def original_roots():
        windows = {w['title']: w for w in state()['windows'] if w['mapped'] and w['visible'] and w['buffer']}
        if all(title in windows for title in TITLES.values()):
            return {kind: windows[title] for kind, title in TITLES.items()}

    originals = wait(original_roots, 'original Qt, GTK, Chromium and XWayland roots', 25)
    result['originals'] = {kind: {k: w[k] for k in ('id', 'pid', 'window_generation', 'backend')}
                           for kind, w in originals.items()}
    note = originals['qt']['id']

    def ready_shell():
        manifest = json.loads((run / 'session.json').read_text())
        return (manifest.get('shell_ready_ns') and manifest['shell_status'] == 'running'
                and manifest['shell_pid'] == session['shell_pid'] and shell().get('application_service_ready'))

    wait(ready_shell, 'original Shell registration, buffers and application directory ready')
    wait(lambda: state().get('dock_position', 'bottom') == position, 'Shell applies the saved Dock position')
    if short_bottom:
        wait(lambda: state()['dock_size'] == 'large', 'Shell applies the saved Large Dock size')
        activate_window_menu(control, run, note, remote.input, operation='maximize')
        wait(lambda: any(w['id'] == note and w['maximized'] and not w['layout_pending']
                         for w in state()['windows']), 'the original Notes fills the current work area')
    if auto_hide:
        wait(lambda: state().get('dock_auto_hide') is True, 'Shell applies the saved auto-hide preference')
        remote.input('key', 'Super_L+F6')
        wait(lambda: state()['dock_keyboard']['active'], 'real keyboard entry reveals the original Dock')
        activate_window_menu(control, run, note, remote.input, operation='maximize')
        wait(lambda: any(w['id'] == note and w['maximized'] and not w['layout_pending']
                         for w in state()['windows']), 'the maximized Notes starts with the expanded work area')
        if state()['dock_keyboard']['active']:
            remote.input('key', 'Escape')
            wait(lambda: not state()['dock_keyboard']['active'], 'exit the real Dock navigation after maximizing')
        remote.input('key', 'Super_L+F6')
        wait(lambda: state()['dock_keyboard']['active'], 'real navigation reveals the Dock before activation')
    activate_window_menu(control, run, note, remote.input)
    display = FramebufferSample(remote)
    wait(lambda: display.read(0, 0) is not None, 'initial RFB framebuffer')
    exporter = run / 'remote-exporter-1.log'
    accent = json.loads((ROOT / 'ui/tokens.json').read_text())['colors']['light']['accent']
    accent_rgb = tuple(bytes.fromhex(accent.lstrip('#')))
    seen_modes = set()

    def selected(identity):
        return next((w for w in state()['windows'] if w['id'] == identity), None)

    def move(point, target):
        remote.input('mousemove', *point)
        wait(lambda: control.request('metrics')['pointer_window'] == target, 'RFB pointer hits original surface', 4)

    def editor_point(editor, scale):
        inset = min(150, editor['height'] // 2) if short_bottom else 150
        return [round((editor['x'] + 110) * scale), round((editor['y'] + inset) * scale)]

    def enter_text(text):
        remote.input('key', 'ctrl+a')
        remote.input('type', text)
        output_file = run / 'input.txt'
        wait(lambda: output_file.is_file() and output_file.read_text() == text, 'original Notes receives RFB text', 4)

    for index in range(count):
        expected_work = None
        if short_bottom:
            mode, expected_dock, expected_work = SHORT_BOTTOM_MODES[index % len(SHORT_BOTTOM_MODES)]
            if expected_dock[3] == 104 and 'dock_bottom_thickness' in state():
                x, y, w, _ = expected_dock
                expected_dock = [x, y+14, w, 90]
                expected_work = [*expected_work[:3], expected_work[3]+14]
            if 'dock_bottom_edge_inset' in state():
                shift = mode[1] - expected_dock[1] - expected_dock[3] - 6
                expected_dock = [expected_dock[0], expected_dock[1]+shift, *expected_dock[2:]]
                expected_work = [*expected_work[:3], expected_work[3]+shift]
        else:
            mode = MODES[index % len(MODES)]
        width, height, scale = mode
        if short_bottom and "dock_icon_pitch" in state():
            dock_width = bottom_dock_width(state(), width, "large")
            expected_dock = [(width-dock_width)//2, expected_dock[1], dock_width, expected_dock[3]]
        physical = [round(width * scale), round(height * scale)]
        before = state()['outputs'][0]
        log_offset = exporter.stat().st_size
        check = dict(cycle=index + 1, requested=list(mode), physical=physical, previous=before['configuration_id'])
        result['last_attempt'] = check
        if keyboard_dock:
            move(editor_point(selected(note), before['scale']), note)
            remote.input('click', 1)
            wait(lambda: selected(note)['active'], 'the original editor has focus before the Dock borrows it')
            remote.input('key', 'Super_L+F6')

            def focused_dock():
                focus = state()['dock_keyboard']
                return focus if (focus['active'] and focus['panel'] == 'dock' and focus['return_window'] == note
                                 and shell().get('switcher_ui', {}).get('dock_focus') == 'launcher') else None

            focused = wait(focused_dock, 'Super+F6 gives the hidden Dock actual launcher focus')
            check['keyboard_dock'] = focused
        if expect_shm:
            assert control.request('trace_frames', enabled=True)['status'] == 'accepted'
        requested_at = time.monotonic()
        if short_bottom and height < 480:
            # The remote settings API starts at 640×480 logical pixels. A
            # real host resize can shrink further at the current scale.
            assert before['scale'] == scale and before['pending_configuration_id'] is None, before
            subprocess.run(['xdotool', 'windowsize', '--sync', str(session['host_window']), *map(str, physical)],
                           env=dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority']),
                           check=True, timeout=5)
            serial = before['configuration_id']
            check['resize_source'] = 'host'
        else:
            reply = remote.configure_output(*mode)
            serial = reply['configuration_id']
            assert serial == before['configuration_id'] + 1, (before, reply)
            check['resize_source'] = 'rfb'
        check['configuration_id'] = serial
        if not short_bottom and position == 'bottom':
            dock_height = state().get('dock_bottom_thickness', 88)
            dock_width = bottom_dock_width(state(), width)
            expected_dock = [(width - dock_width) // 2, height - state().get('dock_bottom_edge_inset', 16) - dock_height, dock_width, dock_height]
        elif not short_bottom:
            dock_height = side_dock_height(state(), height)
            expected_dock = [16 if position == 'left' else width - 104,
                             28 + (height - 28 - dock_height) // 2, 88, dock_height]

        def committed(*, dock_visible):
            snapshot = state()
            output = snapshot['outputs'][0]
            if (output['configuration_id'] != serial or output['presented_configuration_id'] != serial
                    or output['pending_configuration_id'] is not None
                    or [output[k] for k in ('width', 'height', 'scale')] != list(mode)
                    or [output[k] for k in ('physical_width', 'physical_height')] != physical):
                return None
            by_id = {w['id']: w for w in snapshot['windows']}
            for original in originals.values():
                w = by_id.get(original['id'])
                if not w or not w['mapped'] or not w['visible'] or not w['buffer'] or w['layout_pending']:
                    return None
                assert (w['pid'], w['window_generation']) == (original['pid'], original['window_generation']), w
                assert 0 <= w['x'] < width and 0 <= w['y'] < height, w
            panels = {w['shell_panel']: w for w in snapshot['windows'] if w['pid'] == session['shell_pid']
                      and w['mapped'] and w['shell_panel'] in ('dock', 'menu_bar')}
            if set(panels) != {'dock', 'menu_bar'}:
                return None
            dock, bar = panels['dock'], panels['menu_bar']
            if (geometry(dock) != expected_dock or snapshot.get('dock_position', 'bottom') != position
                    or dock['visible'] is not dock_visible or not bar['visible']):
                return None
            if dock_visible and not physical_buffer(dock, scale):
                return None
            if (geometry(bar) != [0, 0, width, 28] or not physical_buffer(bar, scale)
                    or not physical_buffer(by_id[note], scale)):
                return None
            if auto_hide and (not by_id[note]['maximized']
                              or geometry(by_id[note]) != geometry(output['work_area'])
                              or geometry(output['work_area']) != [0, 28, width, height - 28]):
                return None
            if expected_work and (snapshot['dock_size'] != 'large' or not by_id[note]['maximized']
                                  or geometry(by_id[note]) != expected_work
                                  or geometry(output['work_area']) != expected_work):
                return None
            # Use the layout snapshot received by the running Shell as well as
            # the compositor reply, so launcher coordinates belong to this mode.
            diagnostic = shell()
            shell_outputs = diagnostic.get('state', {}).get('outputs', [])
            if (not shell_outputs or shell_outputs[0]['configuration_id'] != serial
                    or [shell_outputs[0].get(key) for key in ('width', 'height', 'scale')] != list(mode)):
                return None
            launcher = diagnostic.get('switcher_ui', {}).get('buttons', {}).get('launcher')
            if dock_visible and (not launcher or not launcher['visible'] or not launcher['enabled']):
                return None
            metrics = control.request('metrics')
            if (not {bar['id'], note} <= set(metrics['presented_windows'])
                    or (dock['id'] in metrics['presented_windows']) is not dock_visible):
                return None
            return output, by_id, dock, bar, launcher

        output, windows, dock, bar, launcher = wait(lambda: committed(dock_visible=keyboard_dock or not auto_hide),
                                                     f'committed output and client layout for {mode}', 7)
        check['work_area'] = output['work_area']
        check['dock'], check['bar'] = geometry(dock), geometry(bar)
        check['window_rectangles'] = {kind: geometry(windows[w['id']]) for kind, w in originals.items()}
        check['qt_buffer'] = windows[note]['buffer']
        if physical != [before['physical_width'], before['physical_height']]:
            wait(lambda: framebuffer_matches(exporter, log_offset, physical), 'exporter changed framebuffer size', 6)
            check['new_framebuffer'] = True
        else:
            check['new_framebuffer'] = False
        check['commit_and_framebuffer_ms'] = round((time.monotonic() - requested_at) * 1000, 2)

        if keyboard_dock:
            assert wait(focused_dock, 'the same Dock still has native keyboard focus after resizing') == focused
            assert focused['shell_window'] == dock['id']
            remote.input('key', 'Escape')
            wait(lambda: not state()['dock_keyboard']['active'] and selected(note)['active'],
                 'Escape returns focus to the original Notes without a pointer click')
            wait(lambda: committed(dock_visible=False), 'the Dock hides again after returning keyboard focus')
            text = f'keyboard-{index + 1}'
            enter_text(text)
            check['keyboard_edit'] = text

        if auto_hide:
            if position == 'bottom':
                edge = [physical[0] // 2, physical[1] - 2]
            else:
                edge = [2 if position == 'left' else physical[0] - 2,
                        round((dock['y'] + dock['height'] / 2) * scale)]
            remote.input('mousemove', *edge)
            _, _, shown, _, launcher = wait(lambda: committed(dock_visible=True),
                                            f'the actual {position} edge reveals the current Dock', 7)
            assert shown['id'] == dock['id']
            check['edge_reveal'] = edge
        point = [round((dock['x'] + launcher['x'] + launcher['width'] / 2) * scale),
                 round((dock['y'] + launcher['y'] + launcher['height'] / 2) * scale)]
        sample_x = dock['x'] + launcher['x'] + launcher['width'] / 10
        sample = (round(sample_x * scale) if short_bottom else round(point[0] - 18 * scale), point[1])
        rgb = accent_rgb
        # The centre tile has a gloss gradient that varies with physical
        # scale and icon size. Verify its blue hue, then require byte-exact
        # agreement between the native frame and the RFB client.
        if 'dock_bottom_edge_inset' in state():
            sample = tuple(point)
            def blue_center():
                pixel = display.read(*sample)
                if pixel and pixel[0] < 110 and 85 < pixel[1] < 185 and pixel[2] > 205:
                    return pixel
            rgb = wait(blue_center, 'Launcher blue center tile through RFB', 8)
        elif position == 'bottom' and dock['width'] >= (586 if short_bottom else 496) and 'dock_bottom_thickness' in state():
            sample = (point[0], point[1] + round(2*scale))
            rgb = (38, 129, 251)
        wait(lambda: display.read(*sample) == rgb and display.size == physical,
             'exact visible Launcher pixel and size through the live RFB connection', 8)
        check['rfb_sample'] = dict(point=sample, pixel=rgb, physical=display.size)
        if mode not in seen_modes or index + 1 == count:
            path = run / f'mode-{index + 1:04}.png'

            def frame():
                image = capture(session['display'], session['xauthority'], path, session['host_window'])
                return list(image.size) == physical and image.getpixel(sample) == rgb

            wait(frame, 'native pixels at the projected RFB launcher position', 5)
            check['screenshot'] = dict(file=path.name, point=sample, pixel=rgb, sha256=digest(path))
            seen_modes.add(mode)
        assert not shell()['catalog_popup_visible']
        move(point, dock['id'])
        remote.input('click', 1)
        wait(lambda: (view := shell())['catalog_popup_visible']
             and view['switcher_ui']['catalog_popup_native_focused'], 'actual click opens Launcher', 4)
        if short_bottom or position != 'bottom':
            def committed_popup():
                frame = control.request('metrics')['shell_popup_geometry']
                return frame if frame and frame['width'] > 0 and frame['height'] > 0 else None

            popup = wait(committed_popup, 'the focused Launcher commits native geometry')
            assert 0 <= popup['x'] and popup['x'] + popup['width'] <= width, popup
            assert 28 <= popup['y'] and popup['y'] + popup['height'] <= height, popup
            if position == 'bottom':
                assert popup['y'] + popup['height'] <= dock['y'], popup
            elif position == 'left':
                assert popup['x'] >= dock['x'] + dock['width'], popup
            else:
                assert popup['x'] + popup['width'] <= dock['x'], popup
            check['launcher_popup'] = popup
        remote.input('key', 'Escape')
        wait(lambda: not shell()['catalog_popup_visible'], 'actual Escape closes Launcher', 4)

        editor = windows[note]
        center = editor_point(editor, scale)
        move(center, note)
        if auto_hide:
            _, hidden_windows, hidden, _, _ = wait(lambda: committed(dock_visible=False),
                                                   'moving out of the Dock restores the expanded view', 7)
            assert hidden['id'] == dock['id'] and geometry(hidden_windows[note]) == geometry(editor)
            move(point, note)
            pixel = wait(lambda: color if (color := display.read(*sample)) not in (None, rgb)
                         and display.size == physical else None, 'lossless RFB reads the underlying window', 8)
            check['hidden_sample'] = dict(point=sample, pixel=pixel, pointer_target=note,
                                          qt_rect=geometry(hidden_windows[note]))
            move(center, note)
        remote.input('click', 1)
        wait(lambda: selected(note)['active'], 'actual click focuses original Notes', 4)
        text = f'output-{index + 1}'
        enter_text(text)
        check['launcher_hit'], check['edited'] = point, text
        if expect_shm:
            size = physical[0] * physical[1]

            def shared_uploads():
                samples = control.request('metrics')['frame_trace']['samples']
                return [frame['host_shm_pixels'] for frame in samples
                        if frame['physical_size'] == physical and frame.get('host_shm_pixels', 0) > 0]

            uploads = wait(shared_uploads, f'shared-memory upload at {physical}', 4)
            assert all(pixels <= size for pixels in uploads), uploads
            check['shm_uploads'] = {'full': uploads.count(size),
                                    'partial': sum(pixels < size for pixels in uploads)}
            assert control.request('trace_frames', enabled=False)['status'] == 'accepted'
        result['cycles'].append(check)
        if (index + 1) % 25 == 0 or index + 1 == count:
            print(f'Committed and checked {index + 1}/{count} output changes', flush=True)

    for round_number in range(1, dock_rounds + 1):
        for kind, original in originals.items():
            result['last_activation_attempt'] = {'round': round_number, 'client': kind}
            if auto_hide:
                remote.input('key', 'Super_L+F6')
                wait(lambda: state()['dock_keyboard']['active'], 'keyboard reveals the Dock for original activation')
            activate_window_menu(control, run, original['id'], remote.input)
            wait(lambda: selected(original['id'])['active'], f'original {kind} still accepts Dock activation', 5)
            result.setdefault('final_activations', []).append(original['id'])
    durations = [c['commit_and_framebuffer_ms'] for c in result['cycles']]
    result['total_commit_and_framebuffer_seconds'] = round(sum(durations) / 1000, 3)
    result['median_commit_and_framebuffer_ms'] = statistics.median(durations)
    result['max_commit_and_framebuffer_ms'] = max(durations)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cycles', type=int, default=500)
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--expect-shm', action='store_true', help='require actual MIT-SHM uploads throughout the test')
    parser.add_argument('--dock-rounds', type=int, default=1, help='repeat Dock activation of all four original windows')
    parser.add_argument('--dock-auto-hide', action='store_true', help='verify both Dock hit-test states every cycle')
    parser.add_argument('--keyboard-dock', action='store_true', help='keep an auto-hidden Dock keyboard-focused through each output change')
    parser.add_argument('--dock-position', choices=('left', 'bottom', 'right'), default='bottom',
                        help='select the Dock edge used by the test profile')
    parser.add_argument('--short-bottom', action='store_true',
                        help='alternate real host shrink with expansion and verify a fixed Large Dock')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.cycles < 1 or args.dock_rounds < 1:
        parser.error('--cycles and --dock-rounds must be positive')
    if args.keyboard_dock and not args.dock_auto_hide:
        parser.error('--keyboard-dock requires --dock-auto-hide')
    if args.short_bottom and (args.dock_auto_hide or args.dock_position != 'bottom'):
        parser.error('--short-bottom exercises the fixed bottom Dock')
    run = ROOT / '.local/verification' / f'output-churn-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    sources = [Path(__file__), ROOT / 'ui/tokens.json',
               *sorted((ROOT / 'crates/luma-compositor/src').rglob('*.rs')),
               *sorted((ROOT / 'shell').glob('*.qml')), *sorted((ROOT / 'shell').glob('*.py')),
               ROOT / 'remote/gateway.py', ROOT / 'remote/input_owner.py', ROOT / 'remote/input_state.py',
               ROOT / 'tests/clients/gtk_probe.py', ROOT / 'tests/clients/chromium.html',
               ROOT / 'dependencies/smithay/source.json', ROOT / 'dependencies/remote-exporter/source.json',
               *(ROOT / 'scripts' / name for name in ('run-session.sh', 'run-session.py', 'validation.py',
                  'validation_dock.py', 'validation_remote.py', 'verify-remote-input-integration.py',
                  'control_client.py', 'capture.py', 'appearance.py', 'appearance_preferences.py'))]
    hashes = {str(path.relative_to(ROOT)): digest(path) for path in sources}
    result = dict(scope='isolated Xvfb output, RFB output, input and lossless pixel samples, native screenshot samples',
                  requested_cycles=args.cycles, requested_profile=args.profile, expect_shm=args.expect_shm,
                  dock_rounds=args.dock_rounds, dock_auto_hide=args.dock_auto_hide, dock_position=args.dock_position,
                  keyboard_dock=args.keyboard_dock, short_bottom=args.short_bottom,
                  source_sha256=hashes, cycles=[], passed=False)
    product, launcher = ROOT, [str(ROOT / 'scripts/run-session.sh')]
    if args.installed_bundle:
        store, name = args.installed_bundle
        release = Releases(Path(store))
        product, manifest = release.validate(name)
        assert manifest['profile'] == args.profile
        launcher = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'), '--store', str(release.store),
                    'launch', '--bundle', name, '--']
        result['bundle'] = manifest
    needs_profile = args.short_bottom or args.dock_auto_hide or args.dock_position != 'bottom'
    profile = tempfile.TemporaryDirectory(prefix='luma-churn-profile-') if needs_profile else None
    flags = []
    if profile:
        profile_path = Path(profile.name) / 'profile'
        lease = SessionProfile(profile_path)
        try:
            path = Path(lease.environment()['XDG_CONFIG_HOME']) / 'luma/appearance.json'
            path.parent.mkdir(mode=0o700)
            appearance = dict(version=1, scheme='light', dock_auto_hide=args.dock_auto_hide)
            if args.short_bottom:
                appearance['dock_size'] = 'large'
            if args.dock_position != 'bottom':
                appearance['dock_position'] = args.dock_position
            write_private_json(path, appearance)
        finally:
            lease.close()
        flags = ['--session-profile', str(profile_path)]
    print(run, flush=True)
    env = dict(os.environ)
    for variable in ('WAYLAND_DEBUG', 'LUMA_CLIENT_WAYLAND_DEBUG', 'DBUS_SESSION_BUS_ADDRESS', 'AT_SPI_BUS_ADDRESS'):
        env.pop(variable, None)
    process = subprocess.Popen([*launcher, '--with-demo', '--with-gtk', '--with-chromium',
                                '--with-x11', '--with-remote', '--profile', args.profile,
                                '--output-dir', str(run), *flags],
                               cwd=product, env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    session = remote = None
    try:
        wait(lambda: (run / 'session.json').exists() or process.poll() is not None, 'private desktop starts', 40)
        if process.poll() is not None:
            raise RuntimeError('Private desktop exited, see launcher.log')
        session = json.loads((run / 'session.json').read_text())
        assert session['compositor_build']['profile'] == args.profile
        assert digest(f'/proc/{session["compositor_pid"]}/exe') == session['compositor_build']['sha256']
        if args.installed_bundle:
            assert Path(f'/proc/{session["compositor_pid"]}/exe').resolve().is_relative_to(product)
        result.update(compositor_build=session['compositor_build'], qt_build=session['qt_build'],
                      remote_exporter_sha256=session['remote_exporter']['binary_sha256'])
        if args.expect_shm:
            assert 'Luma private Xvfb SHM presentation active' in (run / 'compositor.log').read_text()
        with ControlClient(session['runtime']) as control:
            remote = RemoteInput(session, run, control)
            result['handshake'] = remote.handshake
            try:
                started = time.monotonic()
                exercise(control, remote, session, run, args.cycles, args.expect_shm, args.dock_rounds, result,
                         auto_hide=args.dock_auto_hide, position=args.dock_position, keyboard_dock=args.keyboard_dock,
                         short_bottom=args.short_bottom)
                result['exercise_seconds'] = round(time.monotonic() - started, 3)
            except Exception:
                try:
                    metrics = control.request('metrics')
                    shell_path = run / 'shell-state.json'
                    shell = json.loads(shell_path.read_text()) if shell_path.exists() else {}
                    result['failure_before_disconnect'] = {
                        'dock_keyboard': control.state()['state']['dock_keyboard'],
                        'core_dock_entry': metrics['shell_input']['dock_entry'],
                        'shell_dock_entry': shell.get('dock_entry'),
                        'shell_root_focused': shell.get('shell_root_focused'),
                        'native_host_keys': metrics['native_host_keys'],
                        'presented_windows': metrics['presented_windows'],
                        'pointer_window': metrics['pointer_window'],
                        'remote_input': control.request('remote_input_status')['remote_input'],
                    }
                except Exception as observer_error:
                    result['input_observer_error'] = str(observer_error)
                raise
            finally:
                result['terminal'] = remote.close(control)
        if args.installed_bundle:
            assert release.validate(name) == (product, manifest)
        result['passed'] = True
    except BaseException as error:
        result.update(error=str(error), traceback=traceback.format_exc())
        if session and process.poll() is None:
            try:
                capture(session['display'], session['xauthority'], run / 'failure.png', session['host_window'])
                with ControlClient(session['runtime']) as control:
                    result['failure_state'] = control.state()['state']
            except Exception as observer_error:
                result['failure_observer_error'] = str(observer_error)
    finally:
        if process.poll() is None:
            if session:
                os.kill(session['session_pid'], signal.SIGTERM)
            else:
                os.killpg(process.pid, signal.SIGTERM)
        try:
            out, err = process.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            out, err = process.communicate(timeout=5)
        if profile:
            profile.cleanup()
        run.mkdir(parents=True, exist_ok=True)
        (run / 'launcher.log').write_bytes(out + err)
        cleanup = False
        if session:
            displays = [value.lstrip(':') for value in (session['display'], session['xwayland_display']) if value]
            pids = [v for k, v in session.items() if k.endswith('_pid') and type(v) is int] + session['remote_pids']
            with socket.socket() as port:
                port_closed = port.connect_ex(('127.0.0.1', session['remote']['port'])) != 0
            cleanup = (process.returncode == 0 and port_closed and not Path(session['runtime']).exists()
                       and all(not Path(f'/tmp/.X11-unix/X{display}').exists() for display in displays)
                       and all(not Path(f'/tmp/.X{display}-lock').exists() for display in displays)
                       and all(not Path(f'/proc/{pid}').exists() for pid in pids))
        unchanged = all(digest(ROOT / path) == value for path, value in hashes.items())
        result.update(cleanup=cleanup, sources_unchanged=unchanged, passed=result['passed'] and cleanup and unchanged)
        (run / 'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False) + '\n')
        print(run, flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
