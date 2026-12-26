#!/usr/bin/env python3
"""Check the actual headless scene via the consented Screenshot portal."""
import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import runpy
import secrets
import shutil
import tempfile
from urllib.parse import unquote, urlsplit

from PIL import Image

from control_client import ControlClient
from validation import path_identity, wait

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
PORTAL = runpy.run_path(str(ROOT/'scripts/verify-screenshot-portal.py'))
SEAT = runpy.run_path(str(ROOT/'scripts/verify-remote-seat-control.py'))


def check_backend(run, session, control):
    assert session['host_backend'] == 'headless' and not session['gpu_validation']
    assert all(session[field] is None for field in ('display', 'xauthority', 'host_window'))
    assert not (run/'backend-display.json').exists() and not (run/'xvfb.log').exists()
    assert SESSION['read'](run/'host-keyboard.json')['status'] == 'disabled_headless'
    env = Path(f"/proc/{session['compositor_pid']}/environ").read_bytes().split(b'\0')
    assert not any(item.startswith((b'DISPLAY=', b'XAUTHORITY=', b'WAYLAND_DISPLAY=', b'WAYLAND_SOCKET='))
                   for item in env)
    metrics = control.request('metrics')
    assert metrics['render_backend']['kind'] == 'headless' and metrics['rendered_frames'] > 0
    if 'frame_export' in metrics['render_backend']:
        assert metrics['render_backend']['frame_export'] is True
        assert metrics['render_backend']['host_window'] is False
        assert metrics['render_backend']['synchronous_resize'] is True
        assert metrics['output_control'] == ('remote' if session['remote_input_source'] else 'local')
    return metrics['render_backend']


def visible(control, app):
    return next((w for w in control.state()['state']['windows'] if w['app_id'] == app
                 and w['mapped'] and w['visible'] and w['buffer'] and not w['layout_pending']), None)


def acquire(control, session):
    source = dict(source_epoch=session['remote_input_source'])
    registration = control.request('register_remote_owner', **source)
    assert registration['status'] == 'accepted', registration
    identity = dict(source, owner_generation=registration['remote_input']['owner_generation'],
                    browser_lease='headless-validation')
    reply = control.request('remote_input_acquire', **identity, previous_terminal=0)
    assert reply['status'] == 'accepted' and reply['remote_input']['delivery'] == 'control', reply
    return dict(identity, lease_generation=reply['remote_input']['lease_generation'])


def send(control, lease, *events):
    reply = control.request('remote_seat_input', **lease, events=events)
    assert reply['status'] == 'accepted', reply


def resize(control, lease, width, height, scale):
    reply = control.request('configure_output', **lease, width=width, height=height, scale=scale)
    assert reply['status'] == 'accepted', reply
    serial = reply['configuration_id']

    def presented():
        output = control.state()['state']['outputs'][0]
        return (output['configuration_id'] == output['presented_configuration_id'] == serial
                and output['pending_configuration_id'] is None
                and (output['width'], output['height'], output['scale']) == (width, height, scale)
                and (output['physical_width'], output['physical_height']) == (width*scale, height*scale))

    wait(presented, f'presented {width}x{height} at {scale}')


def notes_chrome(run):
    # Probe.qml publishes this state on frameSwapped.
    return SESSION['read'](run/'qt-ime.json').get('chrome', {}).get('chrome', {})


def position_notes(run, control, lease, notes):
    # Keep the title controls clear of the next cascading consent window.
    # Move the floating window through the real title grab, without resizing.
    output = control.state()['state']['outputs'][0]
    assert output['scale'] == 1
    left = output['work_area']['x'] + 8
    drag = wait(lambda: notes_chrome(run).get('drag'), 'Notes title drag area')
    x = round(notes['x'] + drag['x'] + drag['width']/2)
    y = round(notes['y'] + drag['y'] + drag['height']/2)
    pointer = SEAT['pointer']
    held = (x-24, y)
    send(control, lease, pointer((x, y)), pointer((x, y), 1), pointer(held, 1))
    try:
        wait(lambda: control.request('metrics')['pointer_move_window'] == notes['id'], 'Notes owns the title drag')
        held = (x-notes['x']+left, y)
        send(control, lease, pointer(held, 1))
    finally:
        send(control, lease, pointer(held))
    wait(lambda: (w := visible(control, 'org.luma.Probe')) and w['id'] == notes['id']
         and w['x'] == left and w['width'] == notes['width'] and w['height'] == notes['height']
         and not control.request('metrics')['pointer_grabbed'], 'floating Notes moved and released')


async def capture(client, run, session, control, lease, destination):
    # Consent takes keyboard focus. Keep the discs colored through the focus
    # transition with a real hover between Close and Minimize, without a click.
    notes = wait(lambda: visible(control, 'org.luma.Probe'), 'Notes before consent')
    output = control.state()['state']['outputs'][0]
    scale = output['scale']
    point = (round((notes['x']+32)*scale), round((notes['y']+22)*scale))
    send(control, lease, SEAT['pointer'](point))
    wait(lambda: control.request('metrics')['pointer_window'] == notes['id'], 'pointer over Notes')
    handle = await client.request()
    prompt = wait(lambda: (w := visible(control, PORTAL['PROMPT'])) and w['active'] and w, 'focused consent dialog')
    assert not prompt['fullscreen'] and control.request('metrics')['pointer_window'] == notes['id']

    def inactive_hover():
        chrome = notes_chrome(run)
        return chrome and not chrome['active'] and all(
            symbol['target'] == symbol['progress'] == 1 and not symbol['running']
            for symbol in (chrome[name]['symbol'] for name in ('close', 'minimize', 'fullscreen')))

    wait(inactive_hover, 'inactive Notes renders the real hover on all three controls')
    assert control.request('metrics')['pointer_window'] == notes['id']
    # As with the RFB test, move from the default Cancel to Allow Once, then press Space.
    send(control, lease, *(SEAT['key'](code, pressed) for code in (23, 65) for pressed in (True, False)))
    response, values = await client.response(handle)
    assert response == 0 and set(values) == {'uri'}, (response, values)
    path = Path(unquote(urlsplit(values['uri'].value).path))
    assert path.parent == Path(session['runtime'])/'screenshots'
    shutil.copyfile(path, destination)
    with Image.open(path) as shot:
        assert shot.size == (output['physical_width'], output['physical_height'])
        # Check orientation and actual window contents using the three title-bar buttons.
        assert visible(control, 'org.luma.Probe')['id'] == notes['id']
        rgb = shot.convert('RGB')
        # Sample clear of the hover glyphs, especially the green diagonal.
        colors = [rgb.getpixel((round((notes['x']+x)*scale), round((notes['y']+19)*scale)))
                  for x in (22, 42, 64)]
        (r, g, b), (r2, g2, b2), (r3, g3, b3) = colors
        assert r > g+70 and r > b+70 and r2 > b2+90 and g2 > b2+70 and g3 > r3+70 and g3 > b3+50, colors
    return dict(width=shot.width, height=shot.height, scale=scale, colors=colors,
                notes_origin=[notes['x'], notes['y']], consent_origin=[prompt['x'], prompt['y']],
                pointer=point, inactive_hover=True,
                file=destination.name, sha256=hashlib.sha256(destination.read_bytes()).hexdigest())


async def exercise(base, run, session, control, result, product):
    lease = acquire(control, session)
    key, pointer = SEAT['key'], SEAT['pointer']
    gtk = wait(lambda: visible(control, 'gtk_probe.py'), 'GTK window')
    notes = wait(lambda: visible(control, 'org.luma.Probe'), 'Notes window')
    # Window placement can put either app on the left. Click the exposed
    # end of the entry, then the opposite end of the Notes editing area.
    gtk_on_right = gtk['x'] > notes['x']
    x, y, width, height = SESSION['read'](run/'gtk-geometry.json')['entry']
    point = (gtk['x']-gtk['geometry_offset']['x']+x+(width-12 if gtk_on_right else 12),
             gtk['y']-gtk['geometry_offset']['y']+y+height//2)
    send(control, lease, pointer(point), pointer(point, 1), pointer(point), key(38, True), key(38, False))
    wait(lambda: SESSION['read'](run/'gtk-state.json').get('text') == 'a', 'GTK receives pointer and key')
    point = (notes['x']+(60 if gtk_on_right else notes['width']-60), notes['y']+90)
    send(control, lease, pointer(point), pointer(point, 1), pointer(point))
    wait(lambda: (w := visible(control, 'org.luma.Probe')) and w['active'], 'Notes is raised')
    result['checks'].append('GTK text entry and Notes focus through the supervised seat')
    position_notes(run, control, lease, notes)
    result['checks'].append('real title drag keeps Notes controls clear of screenshot consent')

    bus = await PORTAL['MessageBus'](bus_address=session['dbus_address']).connect()
    try:
        client = PORTAL['PortalClient'](bus)
        await client.init()
        for index, mode in enumerate(((1280, 800, 1), (1440, 900, 1.25), (1024, 768, 1))):
            if index:
                resize(control, lease, *mode)
            if index == 2:
                assert SESSION['command'](run, 'restart-shell', session_root=product).returncode == 0

                def replaced():
                    current = SESSION['read'](run/'session.json')
                    if current.get('shell_status') != 'running' or current['shell_pid'] == session['shell_pid']:
                        return False
                    assert current['compositor_pid'] == session['compositor_pid']
                    return any(w['pid'] == current['shell_pid'] and w['shell_panel'] == 'dock'
                               and w['mapped'] and w['buffer'] for w in control.state()['state']['windows'])

                wait(replaced, 'new Shell Dock on original Core', 20)
                assert visible(control, 'org.luma.Probe')['id'] == notes['id']
                result['checks'].append('Shell restart preserves Core and Notes')
            receipt = await capture(client, run, session, control, lease, base/f'frame-{index}.png')
            assert (receipt['width'], receipt['height']) == (mode[0]*mode[2], mode[1]*mode[2])
            result['frames'].append(receipt)
            result['checks'].append(f'approved screenshot with oriented Notes controls at {mode}')
    finally:
        bus.disconnect()
        await bus.wait_for_disconnect()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='headless-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    result = dict(passed=False, checks=[], frames=[])
    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = list(map(path_identity, reference))
    product, launch = ROOT, SESSION['launch']
    if args.installed_bundle:
        product, manifest, launch = SESSION['installed_launch'](*args.installed_bundle)
        result['bundle'] = manifest
    flags = ['--headless', '--max-output-size', '3200x2400']
    if not args.installed_bundle:
        flags += ['--profile', args.profile]
    home = base/'home'
    home.mkdir(mode=0o700)
    try:
        with launch(base/'plain', home, None, extra_args=flags) as (process, session):
            with ControlClient(session['runtime']) as control:
                wait(lambda: visible(control, 'org.luma.Probe'), 'ordinary headless Notes')
                result['backend'] = check_backend(base/'plain', session, control)
                if not args.installed_bundle:
                    assert result['backend']['model'] == 'Headless'
                result['compositor'] = session['compositor_build']
                assert session['remote_input_source'] is None
        assert process.returncode == 0
        result['checks'].append('standalone desktop without host display or exporter')
        run = base/'live'
        with launch(run, home, None, extra_args=[*flags, '--with-gtk', '--with-portal',
                    '--remote-input-source', secrets.token_hex(16)]) as (process, session):
            with ControlClient(session['runtime']) as control:
                assert check_backend(run, session, control) == result['backend']
                assert session['compositor_build'] == result['compositor']
                asyncio.run(exercise(base, run, session, control, result, product))
        assert process.returncode == 0 and before == list(map(path_identity, reference))
        result['checks'].append('both sessions retired with reference display intact')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(*result['checks'], sep='\n')


if __name__ == '__main__':
    main()
