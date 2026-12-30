#!/usr/bin/env python3
"""Exercise the actual desktop widgets, provider failure and isolated input."""
import hashlib
import json
import os
from pathlib import Path
import resource
import runpy
import signal
import socket
import subprocess
import tempfile
import time

from PIL import ImageChops

from capture import capture
from control_client import ControlClient
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput
from validation_wallpaper import ASSET, filled, near
from widget_host import DEFAULT_WIDGETS, MAX_FRAME, MAX_MANIFEST, SNAPSHOT_NAME, WidgetProvider


ROOT = Path(__file__).resolve().parents[1]
HELPERS = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
PANEL = tuple(bytes.fromhex(HELPERS['read'](ROOT/'ui/tokens.json')['colors']['light']['panel'][1:]))
SAMPLE_X = (130, 258)


def read(path):
    return HELPERS['read'](path)


def manifest_cases(base):
    path = base/'invalid.json'
    bad_permission = dict(DEFAULT_WIDGETS[0], permissions=['read_clock', 'network'])
    script = dict(DEFAULT_WIDGETS[0], exec='/bin/true')
    cases = [
        (json.dumps(dict(version=1, widgets=[bad_permission])).encode(), 'requires exactly read_clock'),
        (json.dumps(dict(version=1, widgets=[script])).encode(), 'Widget fields'),
        (json.dumps(dict(version=1, widgets=[DEFAULT_WIDGETS[0]]*2)).encode(), 'unique lowercase'),
        (b'{"version":1,"version":1,"widgets":[]}', 'repeats a field'),
        (b' '* (MAX_MANIFEST + 1), 'must fit in 4096 bytes'),
    ]
    for data, expected in cases:
        path.write_bytes(data)
        reject(base, path, expected)
    pipe = base/'manifest.fifo'
    os.mkfifo(pipe)
    reject(base, pipe, 'must be a regular file')
    return len(cases) + 1


def reject(base, manifest, expected):
    run = base/'invalid-session'
    process = subprocess.run([ROOT/'scripts/run-session.sh', '--output-dir', run,
                              '--widget-manifest', manifest],
                             capture_output=True, text=True, timeout=5)
    assert process.returncode == 2 and expected in process.stderr, process.stderr
    assert not run.exists()


def packet_cases():
    cases = [(b'[true,2]', 'invalid_snapshot'), (b'x'*(MAX_FRAME+1), 'invalid_snapshot'),
             (b'[1,2]', 'frame_rate')]
    for packet, expected in cases:
        host = WidgetProvider(DEFAULT_WIDGETS)
        host.channel, provider = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with provider:
            try:
                provider.send(b'[1,2]')
                host.receive(time.monotonic_ns())
                assert host.status == 'running' and host.rows
                # Non-rate checks model a frame after a full polling interval.
                age = 0 if expected == 'frame_rate' else 1_000_000_000
                provider.send(packet)
                host.receive(time.monotonic_ns() + age)
                assert host.failure == expected and not host.rows
            finally:
                host.close()
    return [reason for _, reason in cases]


def provider_limits(pid):
    proc = Path('/proc')/str(pid)
    variables = sorted(entry.partition(b'=')[0].decode('ascii') for entry in
                       (proc/'environ').read_bytes().split(b'\0') if entry)
    descriptors = sorted(int(entry.name) for entry in (proc/'fd').iterdir())
    assert variables == ['LANG'] and descriptors == [0, 1, 2]
    limits = {
        'address_space': (resource.RLIMIT_AS, 64 << 20),
        'cpu_seconds': (resource.RLIMIT_CPU, 30),
        'core_dump': (resource.RLIMIT_CORE, 0),
        'descriptor_limit': (resource.RLIMIT_NOFILE, 3),
    }
    for limit, value in limits.values():
        assert resource.prlimit(pid, limit) == (value, value)
    return dict(environment=variables, descriptors=descriptors,
                resource_limits={name: value for name, (_, value) in limits.items()})


def state(desk):
    return read(desk.run/'session.json')


def widget_state(desk):
    return state(desk)['widgets']


def snapshot(desk):
    return read(Path(desk.session['runtime'])/SNAPSHOT_NAME)


def painted(desk, name, y=74, *, columns=SAMPLE_X, color=PANEL):
    def frame():
        session = desk.session
        image = capture(session['display'], session['xauthority'], desk.run/(name+'.png'), session['host_window'])
        if color is None:
            reference = filled(image.size)
            matches = all(near(image.getpixel((x, y)), reference.getpixel((x, y))) for x in columns)
        else:
            matches = all(image.getpixel((x, y)) == color for x in columns)
        return image if matches else None
    return wait(frame, 'rendered pixels of '+name)


def desktop(desk, shown):
    desk.send('key', 'Super_L+d')
    wait(lambda: desk.state()['workspaces']['desktop_shown'] is shown, 'Show Desktop state')


def active_note(desk):
    return wait(lambda: note if (note := desk.window('org.luma.Probe')) and note['active'] else None,
                'Notes has focus')


def wait_provider(desk, previous=None):
    return wait(lambda: widget if (widget := widget_state(desk))['status'] == 'running'
                and widget['pid'] != previous else None, 'running widget provider', 12)


def native(desk, record):
    provider = wait_provider(desk)
    environment = provider_limits(provider['pid'])
    assert provider['pid'] not in (desk.session['shell_pid'], desk.session['compositor_pid'])
    record('the provider has an isolated environment, descriptors and resource limits', **environment)

    note = wait(lambda: desk.window('org.luma.Probe'), 'Notes is mapped')
    desk.click(note, dict(x=100, y=180, width=0, height=0))
    assert active_note(desk)['id'] == note['id']
    desk.send('type', '--clearmodifiers', '--', 'before')
    wait(lambda: read(desk.run/'qt-ime.json').get('text') == 'before', 'Notes receives initial text')
    desktop(desk, True)
    first_image = painted(desk, 'built-in')
    initial = snapshot(desk)
    assert [row['id'] for row in initial['rows']] == ['clock', 'uptime']
    assert abs(initial['rows'][0]['value'] - int(time.time())) <= 3
    assert abs(initial['rows'][1]['value'] - int(time.clock_gettime(time.CLOCK_BOOTTIME))) <= 3
    wait(lambda: (later := snapshot(desk)) and later['received_ns'] > initial['received_ns']
         and all(x['value'] > y['value'] for x, y in zip(later['rows'], initial['rows'])), 'real values tick')
    def changed_pixels():
        second = painted(desk, 'updated')
        return all(ImageChops.difference(first_image.crop(rect), second.crop(rect)).getbbox()
                   for rect in ((24, 68, 122, 82), (152, 68, 250, 82)))
    wait(changed_pixels, 'both card values update in the composed frame')
    record('Show Desktop exposes both widgets and their actual values tick on screen')

    desktop(desk, False)
    active_note(desk)
    background = wait(lambda: next((w['id'] for w in desk.state()['windows']
                                    if w.get('shell_panel') == 'wallpaper' and w['buffer']), None),
                      'background surface')
    activate_window_menu(desk.control, desk.run, note['id'], desk.send, operation='fullscreen')
    wait(lambda: note['id'] in (windows := desk.control.request('metrics')['presented_windows'])
         and background not in windows, 'fullscreen covers the widgets')
    activate_window_menu(desk.control, desk.run, note['id'], desk.send, operation='unfullscreen')
    restored = wait(lambda: w if (w := desk.window('org.luma.Probe')) and w['id'] == note['id']
                    and not w['fullscreen'] and not w['layout_pending'] else None,
                    'original Notes leaves fullscreen')
    desk.click(restored, dict(x=100, y=180, width=0, height=0))
    assert active_note(desk)['id'] == note['id']
    record('the widget background is omitted from the fullscreen scene')

    os.kill(provider['pid'], signal.SIGSTOP)
    replacement = wait_provider(desk, provider['pid'])
    assert replacement['last_failure'] == 'no_snapshot' and replacement['restarts'] == 1
    assert state(desk)['shell_pid'] == desk.session['shell_pid']
    assert state(desk)['compositor_pid'] == desk.session['compositor_pid']
    assert active_note(desk)['id'] == note['id']
    desk.send('key', 'End', 'x')
    wait(lambda: read(desk.run/'qt-ime.json').get('text') == 'beforex', 'original Notes survives provider hang')
    record('a stalled provider is replaced while Notes, Shell and the compositor keep running')

    assert HELPERS['command'](desk.run, 'restart-shell').returncode == 0
    wait(lambda: (s := state(desk))['shell_pid'] != desk.session['shell_pid'] and s['shell_status'] == 'running',
         'new Shell reaches readiness')
    assert wait_provider(desk)['pid'] == replacement['pid']
    desktop(desk, True)
    painted(desk, 'after-shell-restart')
    record('a replacement Shell redraws from the original live widget provider')

    os.kill(replacement['pid'], signal.SIGKILL)
    last = wait_provider(desk, replacement['pid'])
    assert last['restarts'] == 2
    os.kill(last['pid'], signal.SIGKILL)
    wait(lambda: (w := widget_state(desk))['status'] == 'restart_limited' and w['pid'] is None,
         'provider restart budget is exhausted')
    assert not snapshot(desk)
    painted(desk, 'after-restart-limit', color=None)
    desktop(desk, False)
    assert active_note(desk)['id'] == note['id']
    desk.send('key', 'End', 'y')
    wait(lambda: read(desk.run/'qt-ime.json').get('text') == 'beforexy', 'Notes accepts input after the widgets stop')
    assert state(desk)['compositor_pid'] == desk.session['compositor_pid']
    record('the retry budget removes the cards and original Notes still accepts input')


def remote(desk, client, expected, record):
    request = client.configure_output(1600, 900, 1)
    outputs = wait(lambda: rows if len(rows := desk.state()['outputs']) == 2
                   and rows[0]['configuration_id'] == request['configuration_id'] else None,
                   'RFB presents the requested virtual outputs')
    assert outputs[0]['physical_width'] == 800 and outputs[1]['scale'] == 1.5
    provider = wait_provider(desk)
    rows = snapshot(desk)['rows']
    assert [(row['id'], row['label']) for row in rows] == expected
    note = wait(lambda: desk.window('org.luma.Probe'), 'Notes is mapped')
    desk.click(note, dict(x=100, y=180, width=0, height=0))
    assert active_note(desk)['id'] == note['id']
    desktop(desk, True)
    def visible_calendar():
        page = read(desk.run/'shell-state.json').get('desktop_calendar_ui', {})
        return page if page.get('shown') else None
    calendar = wait(visible_calendar, 'existing calendar is visible')
    widget_y = round(calendar['y'] + calendar['height'] + 8 + 32)
    image = painted(desk, 'custom-calendar', widget_y)
    # The calendar floats on a tinted gradient. Only the widgets below it use
    # an opaque panel colour. Check the empty inset and actual day marker.
    left, top = round(calendar['x']) + 8, round(calendar['y'])
    upper = image.getpixel((left, top + 24))
    lower = image.getpixel((left, top + round(calendar['height']) - 24))
    assert min(lower) > 200 and upper[0] - lower[0] > 5, (upper, lower)
    today = calendar['today']
    x, y = round(today['x']), round(today['y'])
    marker = tuple(bytes.fromhex(calendar['highlight'][1:]))
    pixels = image.crop((x, y, x + round(today['width']), y + round(today['height'])))
    assert sum(pixel == marker for pixel in pixels.get_flattened_data()) > 100, (today, marker)
    reference = filled((outputs[1]['physical_width'], outputs[1]['physical_height']))
    assert near(image.getpixel((800+130, widget_y)), reference.getpixel((130, widget_y)))
    painted(desk, 'custom-second-row', widget_y+56)
    record('authenticated RFB exposes four custom cards below the calendar on only the primary output',
           secondary_scale=outputs[1]['scale'], widget_rows=len(rows))
    desktop(desk, False)
    assert active_note(desk)['id'] == note['id']
    desk.click(note, dict(x=100, y=180, width=0, height=0))
    desk.send('type', '--clearmodifiers', '--', 'remote')
    wait(lambda: read(desk.run/'qt-ime.json').get('text') == 'remote', 'Notes accepts real RFB key events')
    record('the default input route still reaches the foreground Notes through authenticated RFB')
    return provider['pid']


def main():
    directory = ROOT/'.local/verification'
    directory.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='widget-host-', dir=directory))
    paths = [Path(__file__), ROOT/'scripts/run-session.py', ROOT/'scripts/widget_host.py',
             ROOT/'shell/main.py', ROOT/'shell/WallpaperWindow.qml', ROOT/'shell/DesktopWidgets.qml',
             ROOT/'shell/desktop_widgets.py', ROOT/'shell/DesktopCalendar.qml', ROOT/'ui/tokens.json', ROOT/'scripts/validation_wallpaper.py',
             ROOT/'ui/Luma/WallpaperImage.qml', ASSET]
    result = dict(passed=False, checks=[], source_sha256={
        str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths})

    def record(name, **details):
        result['checks'].append(dict(name=name, **details))
        print(name, flush=True)

    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identities = [path_identity(path) for path in reference]
    home = base/'home'
    home.mkdir(mode=0o700)
    try:
        record('invalid manifests are rejected before opening a session', cases=manifest_cases(base))
        record('the broker drops invalid, oversized and over-rate packets', cases=packet_cases())
        run = base/'disabled'
        with HELPERS['launch'](run, home, None, demo=False) as (_, session):
            assert read(run/'session.json')['widgets'] == {'status': 'disabled'}
            assert not (Path(session['runtime'])/SNAPSHOT_NAME).exists()
        record('a default session starts with widgets disabled')

        run = base/'native'
        with HELPERS['launch'](run, home, base/'native-profile', extra_args=['--with-widgets']) as (_, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                native(HELPERS['Desktop'](run, session, control), record)

        run, profile = base/'remote', base/'remote-profile'
        SessionProfile(profile).close()
        (profile/'config/show-desktop-calendar').write_text('1\n')
        widgets = [dict(widget, id=f'custom-{i}', label=f'Session {i}')
                   for i, widget in enumerate(DEFAULT_WIDGETS*2, 1)]
        chosen = base/'custom.json'
        chosen.write_text(json.dumps(dict(version=1, widgets=widgets)))
        args = ['--widget-manifest', chosen, '--with-virtual-dual-output', '--virtual-secondary-scale', '1.5']
        with HELPERS['launch'](run, home, profile, remote=True, extra_args=args) as (_, session):
            assert result['compositor_sha256'] == session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                client = RemoteInput(session, run, control)
                try:
                    desk = HELPERS['Desktop'](run, session, control, client)
                    pid = remote(desk, client, [(row['id'], row['label']) for row in widgets], record)
                finally:
                    client.close(control)
        assert not Path(f'/proc/{pid}').exists()
        assert read(run/'session.json')['widgets']['status'] == 'stopped'
        assert [path_identity(path) for path in reference] == identities
        record('session shutdown reaps the provider and leaves the reference display intact')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
