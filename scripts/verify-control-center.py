#!/usr/bin/env python3
"""Exercise the actual panel against an isolated PulseAudio server and real output changes."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import tempfile
import time

from capture import capture
from profile_record import write_private_json
from session_profile import SessionProfile
from control_client import ControlClient
from validation import focus_control_center, path_identity, wait
from validation_dock import activate_window_menu
from validation_compact import fills_compact_primary
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
common = runpy.run_path(str(ROOT/'scripts/verify-overview-accessibility.py'))
helpers = common['helpers']
Accessibility = common['accessibility_helpers'].Accessibility


class PulseFixture:
    def __init__(self, bundle, directory, log):
        self.bundle, self.directory, self.log = bundle.resolve(), directory, log
        self.socket = directory/'native.sock'
        self.server = f'unix:{self.socket}'
        self.process = None

    def start(self):
        libraries = self.bundle/'usr/lib/x86_64-linux-gnu'
        modules = next(self.bundle.rglob('module-null-sink.so')).parent
        config = self.directory/'fixture.pa'
        config.write_text(f'load-module module-native-protocol-unix socket={self.socket} auth-anonymous=true\n'
                          'load-module module-null-sink sink_name=luma_a sink_properties=device.description=Luma_Speakers\n'
                          'load-module module-null-sink sink_name=luma_b sink_properties=device.description=Luma_Headphones\n'
                          'set-default-sink luma_a\n')
        environment = dict(os.environ, HOME=str(self.directory), XDG_CONFIG_HOME=str(self.directory),
                           XDG_RUNTIME_DIR=str(self.directory), PULSE_RUNTIME_PATH=str(self.directory),
                           LD_LIBRARY_PATH=f'{libraries}:{libraries}/pulseaudio:{modules}')
        environment.pop('DBUS_SESSION_BUS_ADDRESS', None)
        with self.log.open('ab') as log:
            self.process = subprocess.Popen([self.bundle/'usr/bin/pulseaudio', '-n', '-F', config,
                                            '--daemonize=no', '--exit-idle-time=-1', '--use-pid-file=no',
                                            '--fail=yes', f'--dl-search-path={modules}'],
                                           env=environment, stdout=log, stderr=log)
        wait(lambda: self.socket.is_socket() or self.process.poll() is not None, 'owned audio daemon', 8)
        if self.process.poll() is not None:
            raise RuntimeError(f'Owned audio daemon did not start. See {self.log}')
        self.call('set-sink-volume', 'luma_a', '40%', '20%')
        self.call('set-sink-volume', 'luma_b', '30%')

    def stop(self):
        if self.process and self.process.poll() is None:
            self.process.send_signal(signal.SIGCONT)
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()

    def call(self, *args):
        return subprocess.check_output(['pactl', '--server', self.server, '--format=json', *args], timeout=4)

    def sink(self, name):
        return next(row for row in json.loads(self.call('list', 'sinks')) if row['name'] == name)

    def volumes(self, name):
        return tuple(round(v['value']*100/65536, 2) for v in self.sink(name)['volume'].values())

    def default(self):
        return json.loads(self.call('info'))['default_sink_name']


def exercise(desk, a11y, audio, record, configured, check_audio_layout=True):
    run, state, send = desk.run, desk.state, desk.send

    def panel():
        return helpers.read(run/'shell-state.json').get('top_panel', {})

    def center():
        return panel().get('control_center', {})

    def display():
        o = state()['outputs'][0]
        return f'Display 1 · {o["width"]} × {o["height"]} · {o["scale"]:g}×'

    def point(name, role='push button', fraction=.5):
        x, y, w, h = a11y.node(name, role)['rect']
        scale = state()['outputs'][0]['scale']
        at = w * fraction if role != 'slider' else 9 + (w-18)*fraction
        return round((x+at)*scale), round((y+h/2)*scale)

    def focus(name):
        a11y.node(name, 'push button', focused=True)

    def click(name, role='push button'):
        send('mousemove', *point(name, role), 'click', 1)

    def pressed(name, role):
        node = a11y.find(name, role)
        return node and 'pressed' in node['states']

    def default_device(name, label):
        node = a11y.node(label, 'radio button')
        wait(lambda: (node := a11y.find(label, 'radio button')) and 'checked' in node['states'],
             'selected output is checked')
        assert audio.default() == name and node

    def volume(value):
        return a11y.node(f'Output volume {value} percent', 'label')

    def activate_controls():
        send('key', 'Super_L+F2')
        wait(lambda: panel().get('native_focused') and panel().get('desktop_focused'), 'real menu bar focus')
        focus_control_center(send, panel)
        send('key', 'Down')
        wait(lambda: center().get('native_focused') and center().get('opening'), 'actual Controls popup is focused')

    notes = wait(lambda: next((w for w in state()['windows'] if w['title'] == 'Luma Notes' and w['visible']), None),
                 'Notes opens on the private display')
    activate_window_menu(desk.control, run, notes['id'], send)
    wait(lambda: helpers.read(run/'qt-ime.json').get('focused'), 'Notes has the original edit focus')
    activate_controls()
    a11y.node(display(), 'label')

    if not configured:
        a11y.node('Audio service is not configured for this session', 'label')
        assert not a11y.find('Increase volume', 'push button') and audio.volumes('luma_a') == (40, 20)
        record('a session with no audio device configured still shows real display state')
        return

    device = a11y.node('Luma_Speakers', 'label')['rect']
    readout = volume(40)['rect']
    track = a11y.node('Output volume', 'slider')['rect']
    assert readout[1]+readout[3] <= track[1] and track[2] >= 200, (readout, track)
    if check_audio_layout:
        mute = a11y.node('Mute', 'push button')['rect']
        picker = a11y.node('Show output devices', 'push button')['rect']
        assert mute[0]+mute[2] <= device[0] and readout[0]+readout[2] <= picker[0], (mute, device, readout, picker)
        assert all(box[1]+box[3] <= track[1] for box in (mute, device, picker)), (mute, device, picker, track)
        assert track[2] >= 240, track
        record('mute and output selection flank the device name above the slider', mute=mute, picker=picker)
    record('volume readout sits above the expanded track', readout=readout, track=track)
    send('key', 'Tab')
    focus('Decrease volume')
    send('key', 'Tab')
    a11y.node('Output volume', 'slider', focused=True)
    send('key', 'Right')
    volume(45)
    assert audio.volumes('luma_a') == (45, 22.5)
    record('keyboard volume changes the actual default sink and preserves its channel balance')

    if check_audio_layout:
        def speaker_frame():
            return capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
        x, y = point('Mute')
        scale = state()['outputs'][0]['scale']
        def outer_wave(image):
            return image.crop((x+round(5*scale), y-round(7*scale),
                               x+round(9*scale), y+round(7*scale))).convert('L')
        medium = speaker_frame()
        medium.save(run/'volume-medium.png')
        # Probe the empty track and the white fill independently of the
        # popup position. Avoid the focus ring and the thumb outline.
        def track_light(fraction, dx=0, dy=0):
            left, top, width, height = track
            px = round((left + 9 + (width-18)*fraction + dx)*scale)
            py = round((top + height/2 + dy)*scale)
            return medium.getpixel((px, py))[0]
        levels = [track_light(.85, dy=dy) for dy in (-9, 0, 9)]
        assert levels[0] + 10 < levels[1] < levels[2] - 5, levels
        knob = [track_light(.45, dy=dy) for dy in (-5, 5)]
        assert knob[0] - knob[1] >= 15, knob
        record("the thumb has a distinct lower shade at keyboard focus", knob_red=knob)
        shadow = min(track_light(.45, dx=dx) for dx in (-12, -11))
        assert shadow + 10 < min(track_light(.25), track_light(.45)), shadow
        record('recessed track and thumb shadow separate the handle from the fill',
               track_red=levels, shadow_red=shadow)
        for name in ('Decrease volume', 'Increase volume'):
            cx, cy = point(name)
            assert abs(cy - round((track[1] + track[3]/2)*scale)) <= 1
            def ink(dx, dy):
                return min(medium.getpixel((cx+round(dx*scale)+i, cy+round(dy*scale)+j))[0]
                           for i in (-1, 0) for j in (-1, 0)) < 130
            assert ink(-5, 0) and ink(5, 0), name
            assert ink(0, -4) == ink(0, 4) == (name == 'Increase volume'), name
        record('volume step marks share the track center and have distinct vertical strokes')
        before_wave = outer_wave(medium)
    send('mousemove', *point('Output volume', 'slider', .45), 'mousedown', 1)
    wait(lambda: pressed('Output volume', 'slider'), 'the actual slider captures the held pointer')
    send('mousemove', *point('Output volume', 'slider', .70))
    volume(70)
    if check_audio_layout:
        def third_wave():
            image = speaker_frame()
            current = outer_wave(image)
            if sum(a-b > 35 for a, b in zip(before_wave.tobytes(), current.tobytes())) >= 5:
                return image
        wait(third_wave, 'third speaker wave appears during preview').save(run/'volume-preview.png')
    else:
        capture(desk.session['display'], desk.session['xauthority'], run/'volume-preview.png',
                desk.session['host_window'])
    assert audio.volumes('luma_a') == (45, 22.5)
    send('mouseup', 1)
    volume(70)
    assert audio.volumes('luma_a') == (70, 35)
    slider = a11y.node('Output volume', 'slider', focused=True)
    assert a11y.request('action', name='increase', path=slider['path'])
    if desk.remote:
        time.sleep(.2)
        volume(70)
        assert audio.volumes('luma_a') == (70, 35)
    else:
        volume(75)
        assert audio.volumes('luma_a') == (75, 37.5)
    record('pointer drag writes just the released position and the slider supports native AT-SPI steps')

    audio.call('set-sink-volume', 'luma_a', '63%')
    volume(63)
    if desk.remote:
        a11y.press('Mute', 'push button')
        time.sleep(.2)
        assert not audio.sink('luma_a')['mute']
        click('Mute')
    else:
        a11y.press('Mute', 'push button')
    a11y.node('Unmute', 'push button')
    assert audio.sink('luma_a')['mute']
    capture(desk.session['display'], desk.session['xauthority'], run/'volume-muted.png',
            desk.session['host_window'])
    click('Unmute')
    a11y.node('Mute', 'push button')
    assert not audio.sink('luma_a')['mute']
    record('external volume and mute are confirmed by the daemon and the live Controls panel')

    send('mousemove', *point('Increase volume'), 'mousedown', 1)
    wait(lambda: (button := a11y.find('Increase volume', 'push button')) and 'pressed' in button['states'],
         'original audio button press captured by Qt')
    audio.call('set-default-sink', 'luma_b')
    a11y.node('Luma_Headphones', 'label')
    volume(30)
    send('mouseup', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0, 'real release')
    assert audio.volumes('luma_b') == (30, 30)
    click('Increase volume')
    volume(35)
    assert audio.volumes('luma_b') == (35, 35) and audio.volumes('luma_a') == (63, 63)
    record('changing the default device invalidates its held operation and a fresh click targets the new device')

    check_hint = check_audio_layout and not desk.remote
    if check_hint:
        px, py = point('Show output devices')
        def hint_pixels(image):
            return image.crop((px-106, py-60, px+20, py-30)).convert('L').tobytes()
        baseline = speaker_frame()
        baseline.save(run/'before-devices-hint.png')
        clear = hint_pixels(baseline)
        def hint_frame():
            frame = speaker_frame()
            if sum(a-b > 50 for a,b in zip(clear, hint_pixels(frame))) > 80:
                return frame
        send('mousemove', px, py)
        shown = wait(hint_frame, 'device hint appears above the picker')
        shown.save(run/'show-devices-hint.png')
    click('Show output devices')
    default_device('luma_b', 'Luma_Headphones')
    if check_hint:
        # Remain on the button past the tooltip delay. A click must disarm it.
        time.sleep(.65)
        expanded = speaker_frame()
        expanded.save(run/'output-devices.png')
        # Resizing the blurred popup can round its upper reflection by one
        # gray level. A remaining border or glyph changes pixels by much more.
        drift = max(abs(a-b) for a, b in zip(hint_pixels(expanded), clear))
        assert drift <= 1, ('stale action remains above expanded output list', drift)
        record('device hint leaves the heading clear after expansion', max_gray_delta=drift)
        send('mousemove', px-80, py)
        send('mousemove', *point('Hide output devices'))
        hidden = wait(hint_frame, 'updated hint appears on fresh hover')
        hidden.save(run/'hide-devices-hint.png')
        assert hint_pixels(hidden) != hint_pixels(shown)
        record('device hint clears on expansion and changes on fresh hover')
    else:
        capture(desk.session['display'], desk.session['xauthority'], run/'output-devices.png',
                desk.session['host_window'])
    if desk.remote:
        send('key', 'Tab')
        a11y.node('Luma_Speakers', 'radio button', focused=True)
        send('key', 'space')
    else:
        a11y.press('Luma_Speakers', 'radio button')
    default_device('luma_a', 'Luma_Speakers')
    volume(63)
    assert audio.volumes('luma_a') == (63, 63) and audio.volumes('luma_b') == (35, 35)
    tabs = ('Tab',) if desk.remote else ('Tab', 'Tab')
    send('key', *tabs)
    a11y.node('Luma_Headphones', 'radio button', focused=True)
    send('key', 'space')
    default_device('luma_b', 'Luma_Headphones')
    volume(35)
    record('selecting a real output changes the daemon default and reads back that device’s own volume')

    temporary = json.loads(audio.call('load-module', 'module-null-sink', 'sink_name=luma_disposable',
                                      'sink_properties=device.description=Luma_Disposable'))['index']
    send('mousemove', *point('Luma_Disposable', 'radio button'), 'mousedown', 1)
    wait(lambda: pressed('Luma_Disposable', 'radio button'), 'the original device selection is physically held')
    audio.call('unload-module', str(temporary))
    wait(lambda: not a11y.find('Luma_Disposable', 'radio button'), 'the withdrawn device leaves the live list')
    send('mouseup', 1)
    default_device('luma_b', 'Luma_Headphones')
    send('mousemove', *point('Output volume', 'slider', .35), 'mousedown', 1)
    wait(lambda: pressed('Output volume', 'slider'), 'an absolute volume press is captured for the unchanged output')
    send('mousemove', *point('Output volume', 'slider', .45))
    temporary = json.loads(audio.call('load-module', 'module-null-sink', 'sink_name=luma_new',
                                      'sink_properties=device.description=Luma_New'))['index']
    a11y.node('Luma_New', 'radio button')
    send('mouseup', 1)
    volume(45)
    assert audio.volumes('luma_b') == (45, 45)
    audio.call('unload-module', str(temporary))
    click('Decrease volume')
    volume(40)
    click('Decrease volume')
    volume(35)
    click('Hide output devices')
    record('device hotplug invalidates a withdrawn selection while an unchanged default keeps its slider gesture')

    send('mousemove', *point('Output volume', 'slider', .35), 'mousedown', 1)
    wait(lambda: pressed('Output volume', 'slider'), 'slider holds the current device and revision')
    send('mousemove', *point('Output volume', 'slider', .85))
    audio.call('set-default-sink', 'luma_a')
    volume(63)
    send('mouseup', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0, 'slider release drains')
    assert audio.volumes('luma_a') == (63, 63) and audio.volumes('luma_b') == (35, 35)
    audio.call('set-default-sink', 'luma_b')
    volume(35)
    record('a default-output change invalidates the old slider drag at release')

    a11y.node('Output volume', 'slider', focused=True)
    send('key', 'Home')
    volume(0)
    assert audio.volumes('luma_b') == (0, 0)
    if check_audio_layout:
        def empty_track():
            frame = speaker_frame()
            cx, cy = point('Output volume', 'slider', 0)
            # Immediately above the thumb the recessed track must remain visible.
            return frame if frame.getpixel((cx + round(3*scale), cy - round(10*scale)))[0] < 210 else None
        wait(empty_track, 'zero volume leaves no white fill around the thumb').save(run/'volume-zero.png')
    send('key', 'End')
    volume(100)
    assert audio.volumes('luma_b') == (100, 100)
    send('mousemove', *point('Output volume', 'slider', .35), 'click', 1)
    volume(35)
    record('Home and End select real range endpoints and a track click picks an absolute volume')

    audio.process.send_signal(signal.SIGSTOP)
    try:
        click('Increase volume')
        a11y.node('Could not change audio. Try again.', 'label')
    finally:
        audio.process.send_signal(signal.SIGCONT)
    volume(35)
    assert audio.volumes('luma_b') == (35, 35)
    click('Increase volume')
    volume(40)
    assert audio.volumes('luma_b') == (40, 40) and not a11y.find('Could not change audio. Try again.')
    record('a stalled real write reports failure and a fresh request succeeds after the daemon resumes')

    audio.stop()
    a11y.node('Audio service unavailable', 'label')
    assert not a11y.find('Increase volume', 'push button')
    audio.start()
    a11y.node('Luma_Speakers', 'label')
    volume(40)
    click('Decrease volume')
    volume(35)
    assert audio.volumes('luma_a') == (35, 17.5)
    record('disconnect hides stale controls and the same open panel recovers when the service returns')

    send('key', 'Escape')
    wait(lambda: not center().get('visible') and panel().get('native_focused'), 'the borrowed bar focus returns')
    send('key', 'Escape')
    send('key', 'f')
    wait(lambda: helpers.read(run/'qt-ime.json').get('text') == 'f', 'the original Notes input works again')
    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: state()['outputs'][0]['width'] == 640 and state()['outputs'][0]['scale'] == 1.5,
             'actual remote fractional output')
    else:
        send('windowsize', '--sync', desk.session['host_window'], 900, 660)
        wait(lambda: state()['outputs'][0]['width'] == 900, 'actual host output resize')
    activate_controls()
    a11y.node(display(), 'label')
    # Adjacent hit targets share an edge in the continuous status strip.
    strip = panel()
    button, clock = strip['control_button'], strip['clock_geometry']
    assert button['width'] > 0 and clock['width'] > 0 and button['x'] + button['width'] <= clock['x'], strip
    click('Show output devices')
    default_device('luma_a', 'Luma_Speakers')
    output = state()['outputs'][0]
    popup = wait(lambda: box if (box := desk.control.request('metrics')['shell_popup_geometry'])
                 and box['width'] > 0 and box['height'] > 0 else None, 'the resized Controls popup is mapped')

    def status_sections_visible():
        for name in ('Power', 'Network', 'Bluetooth'):
            node = a11y.find(name, 'heading')
            if not node:
                return False
            _, y, _, height = node['rect']
            if not popup['y'] <= y <= popup['y'] + popup['height'] - height:
                return False
        return True

    if not status_sections_visible():
        scale = output['scale']
        send('mousemove', round((popup['x']+18)*scale), round((popup['y']+24)*scale))
        for _ in range(4):
            send('click', 5)
            time.sleep(.12)
            if status_sections_visible():
                break
    wait(status_sections_visible, 'the status section headings are visible together inside Controls')
    frame = capture(desk.session['display'], desk.session['xauthority'], run/'controls-resized.png',
                    desk.session['host_window'])
    assert frame.size == (output['width'] * output['scale'], output['height'] * output['scale'])
    for section in ('Power', 'Network', 'Bluetooth'):
        x, y, width, height = a11y.node(section, 'heading')['rect']
        assert 0 <= x < x+width <= output['width'], (section, (x, y, width, height), output)
        assert 0 <= y < y+height <= output['height'], (section, (x, y, width, height), output)
    record('display readout follows the actual output and keyboard close returns editing', output=state()['outputs'][0])


def verify_status_tiles(desk, a11y, record, appearance, worktree):
    contrast = (appearance or "").endswith("contrast")
    names = ('Displays', 'Power', 'Network', 'Bluetooth')

    def aligned():
        headings = [a11y.find(name, 'heading') for name in names]
        if not all(headings):
            return None
        boxes = [node['rect'] for node in headings]
        if contrast:
            return boxes if all(a[1]+a[3] < b[1] for a, b in zip(boxes, boxes[1:])) else None
        left, right, lower, last = boxes
        if (left[0] == lower[0] < right[0] == last[0]
                and left[1] == right[1] < lower[1] == last[1]
                and max(left[0]+left[2], lower[0]+lower[2]) < right[0]):
            return boxes

    boxes = wait(aligned, 'stacked status headings' if contrast else 'two aligned pairs of status headings')
    if contrast and worktree:
        output = desk.state()['outputs'][0]
        details = f'Display 1 · {output["width"]} × {output["height"]} · {output["scale"]:g}×'
        label = a11y.node(details, 'label')['rect']
        assert label[3] < 2 * boxes[0][3], (details, label, boxes[0])
        record('the full display summary fits a single row on the standard desktop')
    # Compact visual summaries must retain the complete accessible names.
    for heading, detail in [('Sound output', 'Audio service is not configured for this session'),
                            ('Power', 'Battery status unavailable'),
                            ('Bluetooth', 'Bluetooth service unavailable')]:
        label = a11y.node(detail, 'label')['rect']
        title = a11y.node(heading, 'heading')['rect']
        if not contrast:
            assert label[0] == title[0] and label[1] >= title[1]+title[3], (heading, title, label)
    record('sound, battery and Bluetooth details remain accessible')
    popup = desk.control.request('metrics')['shell_popup_geometry']
    if worktree:
        panel = helpers.read(desk.run/'shell-state.json')['top_panel']
        gap = popup['y'] - panel['height']
        assert gap == 6, (popup, panel['height'])
        record('Control Center clears the menu bar on a full-height desktop', gap=gap, popup=popup)
    for x, y, width, height in boxes:
        assert popup['x'] <= x < x+width <= popup['x']+popup['width'], (boxes, popup)
        assert popup['y'] <= y < y+height <= popup['y']+popup['height'], (boxes, popup)
    frame = capture(desk.session['display'], desk.session['xauthority'], desk.run/'status-panel.png',
                    desk.session['host_window'])
    if worktree and appearance == 'light' and not desk.remote:
        # Walk from the popup into the top-left arc of Displays, above the icon.
        # A clipped gradient used to leave dark notches inside the white rim.
        x, y = boxes[0][:2]
        rows = [[frame.getpixel((x+dx, y+dy))[0] for dx in range(-44, -26)]
                for dy in range(-9, -3)]
        for row in rows:
            assert row[-1] - row[0] >= 15 and max(a-b for a, b in zip(row, row[1:])) <= 3, row
        record('the Displays tile brightens smoothly across the upper arc', arc=rows)
    record('status headings fit inside the native popup', headings=boxes, popup=popup)
    if worktree and desk.remote:
        assert not a11y.find('Saved Wi-Fi Networks…', 'push button')
        record('remote network status has no local management action')
    elif worktree and not contrast:
        entry = 'Saved Wi-Fi Networks…'
        x, y, w, h = a11y.node(entry, 'push button')['rect']
        nx, ny, nw, nh = boxes[2]
        assert x < nx and y < ny and x+w > nx+nw and y+h > ny+nh, (boxes, x, y, w, h)
        for dx in (26, w-16):
            desk.send('mousemove', round(x+dx), round(y+h/2), 'click', 1)
            a11y.node('Saved Wi-Fi Networks', 'heading')
            a11y.node('Back to Control Center', 'push button', focused=True)
            desk.send('key', 'space')
            a11y.node(entry, 'push button', focused=True)
        record('network symbol and disclosure open saved networks and Back restores tile focus')
    if worktree:
        def quiet_state():
            return helpers.read(desk.run/'shell-state.json')['top_panel']['notification_center']

        def click_quiet(name, role):
            x, y, width, height = a11y.node(name, role)['rect']
            desk.send('mousemove', round(x+width/2), round(y+height/2), 'click', 1)

        switch = 'Do Not Disturb'
        assert not quiet_state()['quiet']
        click_quiet('Turn on Do Not Disturb for 1 hour', 'push button')
        wait(lambda: quiet_state()['quiet_until_ms'] > time.time()*1000 + 3500000
             and 'checked' in a11y.node(switch, 'check box')['states'], 'one hour of quiet from Control Center')
        click_quiet(switch, 'check box')
        wait(lambda: not quiet_state()['quiet'] and not quiet_state()['quiet_until_ms'], 'quiet timer cancelled')
        desk.send('key', 'space')
        wait(lambda: quiet_state()['quiet'] and not quiet_state()['quiet_until_ms'], 'keyboard Do Not Disturb')
        desk.send('key', 'space')
        wait(lambda: not quiet_state()['quiet'], 'keyboard restores notifications')
        record('Control Center and Notifications share timed and keyboard Do Not Disturb state')
        cx, cy, cw, ch = a11y.node('Clipboard History', 'push button')['rect']
        if not contrast:
            assert cx == popup['x']+10 and cw == popup['width']-20 and ch == 52, (cx, cy, cw, ch)
        desk.send('mousemove', round(cx+cw-18), round(cy+ch/2), 'click', 1)
        bx, by, bw, bh = a11y.node('Back to Control Center', 'push button')['rect']
        desk.send('mousemove', round(bx+bw/2), round(by+bh/2), 'click', 1)
        a11y.node('Clipboard History', 'push button', focused=True)
        record('clipboard disclosure opens history and Back restores focus')


def verify_appearance_picker(desk, a11y, record, preference, initial):
    def choose(mode):
        name = mode.title() + ' appearance' if mode != 'auto' else 'Automatic appearance'
        x, y, width, height = a11y.node(name, 'radio button')['rect']
        if mode == 'auto':
            desk.send('key', 'Right' if initial.startswith('light') else 'Left')
        else:
            desk.send('mousemove', round(x+width/2), round(y+height/2), 'click', 1)
        wait(lambda: (node := a11y.find(name, 'radio button', focused=True)) and 'checked' in node['states'],
             'appearance selected: ' + mode)
        saved = json.loads(preference.read_text())
        assert saved['scheme'] == mode, saved
        assert (saved['light_at'], saved['dark_at']) == ('06:15', '20:45'), saved
        assert saved.get('high_contrast', False) == initial.endswith('contrast')
        capture(desk.session['display'], desk.session['xauthority'], desk.run/('picker-'+mode+'.png'),
                desk.session['host_window'])
    start = initial.split('-')[0]
    for mode in ('dark' if start == 'light' else 'light', 'auto', start):
        choose(mode)
    record('Control Center saves appearance without closing or changing schedule and contrast')
    original = json.loads(preference.read_text())
    motion = 'Reduce motion'
    x, y, width, height = a11y.node(motion, 'check box')['rect']
    scale = desk.state()['outputs'][0]['scale']
    palette = helpers.read(ROOT/'ui/tokens.json')['highContrastColors' if initial.endswith('contrast') else 'colors'][start]

    def thumb_is_visible(reduced):
        # The accessible state can update before the switch has finished sliding.
        # Sample the two ends so a stationary thumb cannot pass by changing colour.
        frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
        left, right = [frame.getpixel((round((x + width - dx)*scale), round((y + height/2)*scale)))
                       for dx in (31, 17)]
        thumb, track = (right, left) if reduced else (left, right)
        expected = tuple(bytes.fromhex(palette['onAccent' if reduced else 'surface'][1:]))
        return thumb == expected and abs(thumb[1] - track[1]) >= 60

    desk.send('mousemove', round(x + width/2), round(y + height/2), 'click', 1)
    for reduced in (True, False):
        if not reduced:
            desk.send('key', 'space')
        wait(lambda: (node := a11y.find(motion, 'check box', focused=True))
             and ('checked' in node['states']) == reduced,
             'Control Center reports the motion preference')
        saved = json.loads(preference.read_text())
        assert saved == dict(original, reduce_motion=reduced), saved
        wait(lambda: thumb_is_visible(reduced), f'visible switch thumb and track, reduced motion {reduced}')
    record('pointer and Space toggle reduced motion without changing other appearance preferences')
    def material_radius():
        return helpers.read(desk.run/'shell-state.json').get('popup_material_radius', -1)
    contrast = initial.endswith('contrast')
    assert material_radius() == (None if contrast else 24)
    desk.send('key', 'Escape')
    wait(lambda: not desk.control.request('metrics').get('shell_popup_geometry')
         and material_radius() == (None if contrast else 16), 'menu blur mask restored after closing Control Center')
    record('high contrast disables blur' if contrast else 'Control Center restores the default menu blur radius on exit')


def exercise_settings(desk, a11y, audio, record, configured):
    app_id = 'org.luma.Settings'
    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        wait(lambda: desk.state()['outputs'][0]['scale'] == 1.5 and desk.state()['outputs'][0]['width'] == 640,
             'the browser selected a small scaled output')
    settings = desk.open_app('System Settings', app_id)
    wait(lambda: a11y.request('retarget', pid=settings['pid']), 'Settings AT-SPI process')

    def ui():
        return helpers.read(desk.run/'display-settings.json').get('ui', {})

    def page():
        return ui().get('sound', {})

    def point(name, role, fraction=.5):
        a11y.node(name, role)
        view = page()
        if role == 'radio button':
            box = next(item['box'] for item in view['devices'] if item['name'] == name)
        else:
            box = view['slider' if role == 'slider' else 'mute']
        window = desk.window(app_id)
        offset = window['geometry_offset']
        scale = desk.state()['outputs'][0]['scale']
        x = window['x'] - offset['x'] + box['x'] + box['width']*fraction
        y = window['y'] - offset['y'] + box['y'] + box['height']/2
        return round(x*scale), round(y*scale)

    def click(name, role='push button'):
        desk.send('mousemove', *point(name, role), 'click', 1)

    def volume(sink, volumes):
        wait(lambda: page().get('state', {}).get('volume') == round(volumes[0]), 'the daemon volume is shown')
        assert audio.volumes(sink) == volumes

    def has_native_focus():
        window = desk.window(app_id)
        return window and window['id'] == settings['id'] and window['active'] and ui().get('native_focused')

    wait(has_native_focus, 'Settings has native focus before the search shortcut')
    desk.send('key', 'ctrl+f')
    a11y.node('Find a setting', 'text', focused=True)
    desk.send('type', '--clearmodifiers', '--', 'volume')
    wait(lambda: ui()['finder']['names'] == ['Sound'], 'setting search matches Sound')
    desk.send('key', 'Return')
    a11y.node('Sound', 'heading')
    if not configured:
        a11y.node('Audio service is not configured for this session', 'label')
        assert not a11y.find('Mute', 'push button')
        assert not page()['state']['configured'] and audio.volumes('luma_a') == (40, 20)
        record('Sound ignores an ambient Pulse server without an explicit session audio device')
        return

    for label in ('Luma_Speakers', 'Luma_Headphones'):
        a11y.node(label, 'radio button')
    volume('luma_a', (40, 20))
    record('search opens the live Sound page and reads the two real outputs and the default volume')
    capture(desk.session['display'], desk.session['xauthority'], desk.run/'sound-settings.png',
            desk.session['host_window'])

    click('Mute')
    a11y.node('Unmute', 'push button')
    assert audio.sink('luma_a')['mute']
    if desk.remote:
        a11y.press('Unmute', 'push button')
        time.sleep(.2)
        assert audio.sink('luma_a')['mute']
        click('Unmute')
    else:
        a11y.press('Unmute', 'push button')
    a11y.node('Mute', 'push button')
    assert not audio.sink('luma_a')['mute']
    record('real input changes mute and only native AT-SPI can invoke the same change')

    desk.send('mousemove', *point('Output volume', 'slider', .65), 'mousedown', 1)
    wait(lambda: page()['dragging'], 'the configured slider holds the original output revision')
    assert audio.volumes('luma_a') == (40, 20)
    desk.send('mouseup', 1)
    changed = wait(lambda: (v if 60 <= (v := page()['state']['volume']) <= 70 else None),
                   'drag release applies one absolute volume')
    assert audio.volumes('luma_a') == (changed, changed/2)
    a11y.node('Output volume', 'slider', focused=True)
    desk.send('key', 'End')
    volume('luma_a', (100, 50))
    desk.send('key', 'Home')
    volume('luma_a', (0, 0))
    desk.send('key', 'Right')
    volume('luma_a', (5, 5))
    record('pointer release and keyboard endpoints write actual channel values')
    slider = a11y.node('Output volume', 'slider', focused=True)
    assert a11y.request('action', name='increase', path=slider['path'])
    if desk.remote:
        time.sleep(.2)
    start = (5, 5) if desk.remote else (10, 10)
    volume('luma_a', start)
    record('accessible volume adjustment honors native and remote input boundaries')

    desk.send('mousemove', *point('Output volume', 'slider', .70), 'mousedown', 1)
    wait(lambda: page()['dragging'], 'the second slider gesture begins')
    audio.call('set-default-sink', 'luma_b')
    volume('luma_b', (30, 30))
    wait(lambda: not page()['dragging'], 'a replaced output cancels the old gesture')
    desk.send('mouseup', 1)
    wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 0, 'the actual release reaches the core')
    assert audio.volumes('luma_a') == start and audio.volumes('luma_b') == (30, 30)
    click('Luma_Speakers', 'radio button')
    wait(lambda: audio.default() == 'luma_a', 'a new pointer selection reaches the daemon')
    volume('luma_a', start)
    record('changing the default cancels the old drag and a new device selection reads back actual state')

    temporary = json.loads(audio.call('load-module', 'module-null-sink', 'sink_name=luma_temporary',
                                      'sink_properties=device.description=Luma_Temporary'))['index']
    desk.send('mousemove', *point('Luma_Temporary', 'radio button'), 'mousedown', 1)
    wait(lambda: 'pressed' in a11y.node('Luma_Temporary', 'radio button')['states'], 'temporary selection is held')
    audio.call('unload-module', str(temporary))
    wait(lambda: not a11y.find('Luma_Temporary', 'radio button'), 'the unplugged device is gone')
    desk.send('mouseup', 1)
    assert audio.default() == 'luma_a'
    record('a removed output does not change the chosen device when the old click is released')

    audio.stop()
    a11y.node('Audio service unavailable', 'label')
    assert not a11y.find('Mute', 'push button')
    audio.start()
    a11y.node('Luma_Speakers', 'radio button')
    volume('luma_a', (40, 20))
    assert settings['id'] == desk.window(app_id)['id']
    record('the service recovers inside the original Settings window after the stale controls disappear')


def exercise_compact_settings(desk, a11y, audio, record, result):
    app = 'org.luma.Settings'
    original = desk.open_app('System Settings', app)
    wait(lambda: a11y.request('retarget', pid=original['pid']), 'real Settings AT-SPI registration')

    def ui():
        return helpers.read(desk.run/'display-settings.json').get('ui', {})

    def target(name):
        state = ui()
        sound = state['sound']
        return sound[name] if name in ('slider', 'mute') else next(
            row['box'] for row in sound['devices'] if row['name'] == name)

    def reveal(name, stage):
        def visible():
            state = ui()
            box, view = target(name), state['viewport']
            result['last_focus_check'] = dict(stage=stage, control=box, viewport=view, content_y=state['content_y'])
            if (box['focused'] and not state['scrolling'] and view['x'] <= box['x']
                    and box['x'] + box['width'] <= view['x'] + view['width']
                    and view['y'] <= box['y'] and box['y'] + box['height'] <= view['y'] + view['height']):
                return result['last_focus_check']

        return wait(visible, 'the focused Sound control is visible after ' + stage, 5)

    def tab_to(name, direction='Tab'):
        for _ in range(48):
            if target(name)['focused']:
                return
            previous = ui()['focus_item']
            desk.send('key', direction)
            wait(lambda: ui()['focus_item'] != previous, 'keyboard focus moves towards ' + name)
        raise AssertionError(f'Settings did not focus {name}')

    wait(lambda: (window := desk.window(app)) and window['active'] and not window['layout_pending']
         and ui().get('native_focused') and ui().get('finder', {}).get('field', {}).get('enabled'), 'Settings is ready for search')
    desk.send('key', 'ctrl+f')
    a11y.node('Find a setting', 'text', focused=True)
    desk.send('type', '--clearmodifiers', '--', 'volume')
    wait(lambda: ui()['finder']['names'] == ['Sound'], 'setting search matches the Sound page')
    desk.send('key', 'Return')
    a11y.node('Sound', 'heading')
    wait(lambda: len(ui()['sound']['devices']) == 6, 'six real PulseAudio outputs arrive')
    tab_to('slider')
    before = reveal('slider', 'keyboard focus on the wide page')

    subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '640', '480'],
                   env=desk.env, check=True, timeout=5)

    def narrowed():
        window = desk.window(app)
        if (fills_compact_primary(desk.state()['outputs'][0], window)
                and ui()['compact_width'] and ui()['viewport']['width'] == 320):
            return window

    compact = wait(narrowed, 'the original Sound window shrinks to the compact primary')
    assert (compact['id'], compact['pid']) == (original['id'], original['pid'])
    assert target('slider')['focused']
    resized = reveal('slider', 'shrinking the viewport')
    desk.send('key', 'Right')
    wait(lambda: ui()['sound']['state']['volume'] == 45 and audio.volumes('luma_a') == (45, 22.5),
         'the original focused slider still updates both actual channels')
    record('the focused slider stays visible and connected to the same output after narrowing', before=before, after=resized)

    for index in (5, 6):
        audio.call('load-module', 'module-null-sink', f'sink_name=luma_extra{index}',
                   f'sink_properties=device.description=Luma_Display_{index}')
    wait(lambda: len(ui()['sound']['devices']) == 8, 'two additional PulseAudio outputs arrive')
    expanded = reveal('slider', 'adding output rows')
    assert expanded['content_y'] > resized['content_y'], (resized, expanded)
    record('hotplug scrolls the same focused slider into view as the output list grows', after=expanded)

    tab_to('mute')
    reveal('mute', 'moving keyboard focus to Mute')
    desk.send('key', 'space')
    wait(lambda: ui()['sound']['state']['muted'] and audio.sink('luma_a')['mute'], 'the visible Mute updates the daemon')
    tab_to('Luma_Display_6', 'shift+Tab')
    selected = reveal('Luma_Display_6', 'reverse keyboard navigation to an output')
    desk.send('key', 'space')
    wait(lambda: audio.default() == 'luma_extra6', 'the visible output row becomes the actual default')
    record('Tab and Shift+Tab reveal both Mute and the last audio device on the compact page', device=selected)


def exercise_compact_panel(desk, a11y, audio, record, result, height, *, live_resize=False):
    def center():
        return helpers.read(desk.run/'shell-state.json').get('top_panel', {}).get('control_center', {})

    def popup():
        box = desk.control.request('metrics').get('shell_popup_geometry')
        return box if box and box['width'] > 0 and box['height'] > 0 else None

    def focused(name, role='push button', direction='Tab'):
        for _ in range(32):
            node = a11y.find(name, role, focused=True)
            if node:
                return node
            desk.send('key', direction)
            time.sleep(.08)
        raise AssertionError(f'The compact panel did not focus {name}')

    def visible(name, role='push button'):
        node = a11y.node(name, role, focused=True)
        x, y, width, height = node['rect']
        box = popup()
        assert box and box['x'] <= x <= box['x']+box['width']-width, (name, box, node['rect'])
        assert box['y'] <= y <= box['y']+box['height']-height, (name, box, node['rect'])
        return node

    def resize(width, height):
        count = 1 if live_resize else 2
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']),
                        str(width * count), str(height)], env=desk.env, check=True, timeout=5)
        wait(lambda: (outputs := desk.state()['outputs']) and len(outputs) == count
             and (outputs[0]['width'], outputs[0]['height']) == (width, height)
             and outputs[0]['presented_configuration_id'] == outputs[0]['configuration_id']
             and helpers.read(desk.run/'shell-state.json')['top_panel']['width'] == width,
             'the private host has presented the primary output size')

    resize(320, height)
    note = wait(lambda: desk.window('org.luma.Probe'), 'the original Notes window')
    activate_window_menu(desk.control, desk.run, note['id'], desk.send)
    desk.send('key', 'Super_L+F2')
    a11y.node('Desktops menu', 'push button', focused=True)
    if 'clock_geometry' not in helpers.read(desk.run/'shell-state.json')['top_panel']:
        desk.send('key', 'Right', 'Right')
    else:
        desk.send('key', 'End')
        wait(lambda: helpers.read(desk.run/'shell-state.json')['top_panel']['selected_menu'] == 'clock',
             'End reaches the menu bar clock')
        desk.send('key', 'Left')
    a11y.node('Control Center', 'push button', focused=True)
    desk.send('key', 'Down')
    wait(lambda: center().get('native_focused'), 'the actual control center is focused')
    focused('Show output devices')
    desk.send('key', 'space')
    visible('Hide output devices')
    assert len(json.loads(audio.call('list', 'sinks'))) == 6
    box = wait(popup, 'the expanded popup geometry is available')
    result['expanded_popup'] = box
    assert 0 <= box['x'] <= 320-box['width'] and 28 <= box['y'] <= height-box['height'], box
    dock = next(window for window in desk.state()['windows'] if window.get('shell_panel') == 'dock' and window['visible'])
    assert box['x'] < dock['x'] + dock['width'] and box['x'] + box['width'] > dock['x']
    assert box['y'] + box['height'] <= dock['y'], (box, dock)
    record('six expanded outputs fit between the top bar and the visible Dock', viewport=box, dock_top=dock['y'])

    def clipboard_y():
        return center()['clipboard']['entry']['y']

    def settled_scroll(key, before=None):
        last, since = None, 0
        def settled():
            nonlocal last, since
            value = wheel_sample[key] = clipboard_y()
            now = time.monotonic()
            if value != last:
                last, since = value, now
            if value != before and now-since >= .15:
                return (value,)
        value, = wait(settled, 'the outer popup settles after the '+key+' wheel step')
        return value

    wheel_sample = result['wheel_sample'] = {}
    start = settled_scroll('start')
    desk.send('mousemove', box['x']+box['width']//2, box['y']+36, 'click', 5)
    down = settled_scroll('down', start)
    assert down < start, wheel_sample
    desk.send('click', 4)
    up = settled_scroll('up', down)
    assert abs(up-start) < 1, wheel_sample
    a11y.node('Hide output devices', 'push button', focused=True)
    record('the pointer wheel scrolls the outer popup without moving keyboard focus')

    focused('Luma_Display_4', 'radio button')
    device = visible('Luma_Display_4', 'radio button')
    if 'installed_bundle' not in result:
        _, y, _, h = device['rect']
        margin = min(y-box['y'], box['y']+box['height']-y-h)
        assert margin >= 20, (box, device['rect'])
        record('focused output stays clear of both scroll fades', focus_margin=margin)
    if live_resize:
        opening = center()['opening']

        def anchored(label, width, height):
            resize(width, height)

            def fitted():
                box = popup()
                panel = helpers.read(desk.run/'shell-state.json')['top_panel']
                anchor = panel[result.get('legacy_anchor', 'clock_geometry')]
                view = panel['control_center']
                result.setdefault('resize_observed', {})[label] = dict(popup=box, width=panel['width'],
                    focused=view.get('native_focused'), same_opening=view.get('opening') == opening)
                if (not box or panel['width'] != width or box['width'] != min(360, width-24)
                        or not view['native_focused'] or view['opening'] != opening):
                    return None
                expected_x = max(0, anchor['x'] + anchor['width'] - box['width'])
                result.setdefault('live_anchors', {})[label] = dict(popup=box, expected_x=expected_x, anchor=anchor)
                gap = 6 if height >= 600 and not result.get('legacy_status_gap') else 0
                if (abs(expected_x - box['x']) <= 1 and box['y'] == panel['height'] + gap
                        and box['y']+box['height'] <= height):
                    return box

            return wait(fitted, f'the original Control Center follows its right anchor at {width}x{height}')

        grown_popup = anchored('grown', 900, 660)

        group_gap = json.loads((ROOT/'ui/tokens.json').read_text())['space']['xs']

        def last_in_list():
            row = a11y.find('Luma_Display_4', 'radio button', focused=True)
            toggle = a11y.find('Hide output devices', 'push button')
            slider = a11y.find('Output volume', 'slider')
            if not (row and toggle and slider):
                return None
            x, y, w, h = row['rect']
            # The picker now sits beside the heading, above the volume slider.
            top = max(node['rect'][1] + node['rect'][3] for node in (toggle, slider)) + group_gap
            result['expanded_focused_device'] = dict(rect=row['rect'], list_y=top, list_height=128,
                                                     popup=grown_popup, opening=opening)
            if (grown_popup['x'] <= x < x+w <= grown_popup['x']+grown_popup['width']
                    and max(grown_popup['y'], top) <= y < y+h <= min(grown_popup['y']+grown_popup['height'], top+128)):
                return row

        wait(last_in_list, 'the still-focused last device is inside the independently scrolling list')
        if not desk.remote:
            screenshot = desk.run/'controls-focused-device-expanded.png'
            capture(desk.session['display'], desk.session['xauthority'], screenshot, desk.session['host_window'])
            result['expanded_screenshot'] = str(screenshot.relative_to(ROOT))
        record('growing the same panel reveals the original focused row inside its newly scrolling device list')
        wider = anchored('width_only', 1040, 660)
        assert wider['x'] > grown_popup['x'] and wider['width'] == grown_popup['width']
        x, y, w, h = visible('Luma_Display_4', 'radio button')['rect']
        record('a width-only change moves the same popup with its header and keeps the device focused')
        desk.send('mousemove', round(x+w/2), round(y+h/2), 'click', 1)
        wait(lambda: audio.default() == 'luma_extra4', 'a real click follows the relocated popup to its original audio output')
        record('clicking the original device in the relocated popup selects its actual PulseAudio sink')
        short_popup = anchored('short', 320, height)

        def short_device():
            row = next((node for node in a11y.snapshot()
                        if node.get('name') == 'Luma_Display_4' and node.get('role') == 'radio button'
                        and 'focused' in node.get('states', [])), None)
            if not row:
                return None
            x, y, w, h = row['rect']
            seen = result['short_focused_device'] = dict(rect=row['rect'], states=row['states'],
                                                        popup=short_popup, opening=opening)
            if (short_popup['x'] <= x < x+w <= short_popup['x']+short_popup['width']
                    and short_popup['y'] <= y < y+h <= short_popup['y']+short_popup['height']
                    and 'showing' in row['states']):
                return seen

        wait(short_device, 'the original focused device fully fits after resizing and selecting it')
        if not desk.remote:
            screenshot = desk.run/'controls-focused-device-short.png'
            capture(desk.session['display'], desk.session['xauthority'], screenshot, desk.session['host_window'])
            result['short_screenshot'] = str(screenshot.relative_to(ROOT))
        record('shrinking the same panel restores the focused row in the outer scrolling page')
    else:
        desk.send('key', 'space')
        wait(lambda: audio.default() == 'luma_extra4', 'selecting the visible row changes the private default output')
        record('keyboard scrolling reveals the nested last device and selects its real PulseAudio sink')

    focused('Clipboard History')
    x, y, width, height = visible('Clipboard History')['rect']
    if not desk.remote:
        screenshot = desk.run/'compact-controls.png'
        capture(desk.session['display'], desk.session['xauthority'], screenshot, desk.session['host_window'])
        result['compact_screenshot'] = str(screenshot.relative_to(ROOT))
    desk.send('mousemove', round(x+width/2), round(y+height/2), 'click', 1)
    visible('Back to Control Center')
    desk.send('key', 'space')
    visible('Clipboard History')
    record('the bottom action responds to a real click and returning from its subpage restores focus')

    focused('Decrease volume', direction='shift+Tab')
    visible('Decrease volume')
    desk.send('key', 'Escape')
    def panel_returned():
        panel = helpers.read(desk.run/'shell-state.json').get('top_panel', {})
        return not panel.get('control_center', {}).get('visible') and panel.get('native_focused')
    wait(panel_returned, 'the scrolled popup returns focus to the menu bar')
    desk.send('key', 'Escape')
    wait(lambda: (current := desk.window('org.luma.Probe')) and current['id'] == note['id'] and current['active'],
         'the same Notes window receives focus again')
    record('reverse keyboard navigation reveals the top action and Escape restores the original editor')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pulse-root', type=Path, required=True)
    parser.add_argument('--status-appearance', choices=('light', 'dark', 'light-contrast', 'dark-contrast'))
    parser.add_argument('--remote-input', action='store_true')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--status-panel', action='store_true', help='check the two-column status layout without audio')
    modes.add_argument('--settings', action='store_true', help='exercise System Settings Sound')
    modes.add_argument('--compact-settings', action='store_true', help='exercise focused Sound controls while the layout shrinks and grows')
    modes.add_argument('--compact-panel', action='store_true', help='exercise an expanded popup on a compact dual output')
    modes.add_argument('--live-panel-resize', action='store_true', help='grow and shrink an open Control Center with a device focused')
    parser.add_argument('--panel-height', type=int, choices=(240, 480), default=480)
    parser.add_argument('--expect-deferred-services', action='store_true',
                        help='check Shell service allocation before and after the popup is used')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    if args.panel_height != 480 and not args.compact_panel:
        parser.error('--panel-height requires --compact-panel')
    if args.status_appearance and not args.status_panel:
        parser.error('--status-appearance requires --status-panel')
    settings_mode = args.settings or args.compact_settings
    compact_topology = args.compact_panel or args.compact_settings
    compact_mode = compact_topology or args.live_panel_resize
    panel_height = 240 if args.live_panel_resize else args.panel_height
    feature = 'settings-sound' if settings_mode else 'control-center'
    base = ROOT/'.local/verification'/f'{feature}-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home = base/'home'
    home.mkdir(parents=True, mode=0o700)
    if args.status_appearance:
        SessionProfile(base/'profile').close()
        preference = base/'profile/config/luma/appearance.json'
        preference.parent.mkdir(mode=0o700, exist_ok=True)
        write_private_json(preference, dict(version=1, translucent_popups=True, scheme=args.status_appearance.split('-')[0],
                                            high_contrast=args.status_appearance.endswith('contrast'), light_at='06:15', dark_at='20:45'))
    paths = [Path(__file__), ROOT/'ui/tokens.json', ROOT/'ui/Luma/PowerStatusLabel.qml', *[ROOT/'shell'/name for name in ('audio_output.py', 'ControlCenter.qml', 'TopPanel.qml', 'PanelSymbol.qml', 'NetworkSymbol.qml', 'BatterySymbol.qml',
                 'main.py', 'PopupTrigger.qml', 'popup_authority.py', 'network_status.py', 'power_status.py',
                 'system_service_status.py', 'bluetooth_status.py', 'system_bus.py', 'power_profiles.py')],
             *[ROOT/'scripts'/name for name in ('run-session.py', 'verify-session-profile.py',
                 'verify-shell-accessibility.py', 'validation_dock.py', 'validation_compact.py', 'validation_remote.py', 'capture.py')],
             ROOT/'tests/clients/atspi_probe.py', *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    if settings_mode:
        paths += [ROOT/'settings'/name for name in ('main.py', 'Displays.qml', 'Sound.qml', 'SettingsFinder.qml')]
    result = dict(passed=False, remote=args.remote_input, status_panel=args.status_panel, status_appearance=args.status_appearance, compact_panel=args.compact_panel,
                  compact_settings=args.compact_settings, panel_height=panel_height, live_panel_resize=args.live_panel_resize,
                  checks=[], source_sha256={
        str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths})

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    original = [path_identity(p) for p in references]
    try:
        product, bundle, launch = ROOT, None, helpers.launch
        if args.installed_bundle:
            product, bundle, launch = helpers.installed_launch(*args.installed_bundle)
            result['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
            if 'statusPopupGap' not in (product/'shell/TopPanel.qml').read_text():
                result['legacy_status_gap'] = True
            if 'controlButton.x + controlButton.parent.x\n' in (product/'shell/TopPanel.qml').read_text():
                result['legacy_anchor'] = 'control_button'
            result['control_center_sha256'] = hashlib.sha256((product/'shell/ControlCenter.qml').read_bytes()).hexdigest()
        with tempfile.TemporaryDirectory(prefix='luma-pulse-') as temporary:
            audio = PulseFixture(args.pulse_root, Path(temporary), base/'pulse.log')
            audio.start()
            try:
                if compact_mode:
                    for index in range(1, 5):
                        audio.call('load-module', 'module-null-sink', f'sink_name=luma_extra{index}',
                                   f'sink_properties=device.description=Luma_Display_{index}')
                configurations = (False,) if args.status_panel else (True,) if compact_mode else (True, False)
                for configured in configurations:
                    run = base/('session' if configured else 'unconfigured')
                    extra = ('--profile', bundle['profile'] if bundle else args.profile)
                    if configured:
                        extra += ('--audio-socket', str(audio.socket))
                    if compact_topology:
                        extra += ('--with-virtual-dual-output', '--virtual-secondary-scale', '1.25')
                    with launch(run, home, base/'profile', remote=args.remote_input,
                                extra_args=extra, extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1',
                                    'PULSE_SERVER': audio.server}) as (proc, session):
                        result['running_core_sha256'] = session['compositor_build']['sha256']
                        if bundle:
                            assert Path('/proc', str(session['shell_pid']), 'cwd').resolve() == product
                            assert Path('/proc', str(session['compositor_pid']), 'exe').resolve() == (
                                product/'target'/bundle['profile']/'luma-compositor')
                        with ControlClient(session['runtime']) as control:
                            remote = RemoteInput(session, run, control) if args.remote_input else None
                            a11y = Accessibility(session, run)
                            try:
                                wait(lambda: a11y.request('locate'), 'real AT-SPI registration')
                                desk = helpers.Desktop(run, session, control, remote)

                                def services_initialized(expected):
                                    state = helpers.read(run/'shell-state.json')
                                    return state.get('control_services_initialized') is expected

                                if args.expect_deferred_services:
                                    wait(lambda: services_initialized(False), 'Shell begins without Control Center services')
                                    record('cold Shell leaves Control Center services uninitialized', audio_configured=configured)
                                if args.compact_panel or args.live_panel_resize:
                                    exercise_compact_panel(desk, a11y, audio, record, result, panel_height,
                                                           live_resize=args.live_panel_resize)
                                elif args.compact_settings:
                                    exercise_compact_settings(desk, a11y, audio, record, result)
                                else:
                                    if args.settings:
                                        exercise_settings(desk, a11y, audio, record, configured)
                                    else:
                                        exercise(desk, a11y, audio, record, configured, check_audio_layout=not bundle)
                                if args.status_panel:
                                    verify_status_tiles(desk, a11y, record, args.status_appearance, not bundle)
                                    if args.status_appearance and not bundle:
                                        verify_appearance_picker(desk, a11y, record, preference, args.status_appearance)
                                if args.expect_deferred_services:
                                    wait(lambda: services_initialized(not settings_mode),
                                         'Control Center services initialize only if its popup was used')
                                    record('service initialization follows the use of the Control Center popup',
                                           initialized=not settings_mode, audio_configured=configured)
                            finally:
                                a11y.close()
                                if remote:
                                    remote.close(control)
                    assert proc.returncode == 0
                    if configured:
                        audio.call('set-sink-volume', 'luma_a', '40%', '20%')
            finally:
                audio.stop()
        assert not audio.socket.exists() and [path_identity(p) for p in references] == original
        record('isolated sessions and owned PulseAudio daemon exit without touching the reference display')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
