#!/usr/bin/env python3
"""Check real application and portal controls on a persisted dark cold start."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import runpy
import tempfile
import time
from uuid import uuid4

from capture import capture
from control_client import ControlClient
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
PORTAL = runpy.run_path(str(ROOT/'scripts/verify-open-uri-portal.py'))
HELPERS = PORTAL['HELPERS']
FRONTEND, OBJECT, REQUEST = (PORTAL['PORTAL'][key] for key in ('FRONTEND', 'OBJECT', 'REQUEST'))
ACCESS = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
SAMPLE = runpy.run_path(str(ROOT/'scripts/verify-control-palette.py'))['sample']


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def geometry(rect, root_rect):
    x, y, width, height = rect
    return dict(x=x-root_rect[0], y=y-root_rect[1], width=width, height=height)


async def exercise(desk, base, result, high_contrast):
    session, run = desk.session, desk.run
    client = PORTAL['PORTAL']
    bus = await client['MessageBus'](bus_address=session['dbus_address']).connect()
    portal = client['PortalClient'](bus)
    await portal.init()
    actor = ACCESS(session, run)

    def visible_control(control, pid, title, accessible_name, *, selected=False):
        actor.request('retarget', pid=pid)
        root = wait(lambda: next((node['rect'] for node in actor.snapshot()
                                  if node.get('name') == title and node.get('rect')),
                                 None), 'accessible window geometry')
        return (control, geometry(actor.node(accessible_name, selected=selected)['rect'], root))

    def record(name, window, controls, pid=None):
        wait(lambda: (row := desk.window(window['app_id'])) and row['id'] == window['id']
             and row['active'] and not row.get('layout_pending'), 'original '+name+' frame')
        diagnostic = wait(lambda: HELPERS['read'](run/'appearance'/f"{pid or window['pid']}.json"),
                          'original appearance')
        assert diagnostic['scheme'] == 'dark' and diagnostic['high_contrast'] == high_contrast
        assert diagnostic['revision'] == 1, diagnostic['revision']
        desk.send('mousemove', 1, 240)
        time.sleep(.24)
        shot = base/(name+'.png')
        image = capture(session['display'], session['xauthority'], shot, session['host_window'])
        window = desk.window(window['app_id'])
        offset = window['geometry_offset']
        origin = window['x']-offset['x'], window['y']-offset['y']
        colors = {label: SAMPLE(image, box, origin=origin, inset=4) for label, box in controls}
        result['samples'][name] = dict(controls=colors, screenshot_sha256=digest(shot))
        print(name, {key: (value['contrast'], value['background']) for key, value in colors.items()}, flush=True)

    async def launch(interface, method, arguments, options=None):
        handle, = await portal.call(FRONTEND, OBJECT, interface, method, 'ssa{sv}',
            [*arguments, {'handle_token': client['Variant']('s', 'sample_'+uuid4().hex), **(options or {})}])
        return handle

    async def close(handle, app_id):
        await portal.call(FRONTEND, handle, REQUEST, 'Close')
        wait(lambda: desk.window(app_id) is None, 'actual portal window retired')

    try:
        title = 'Palette Save'
        handle = await launch('org.freedesktop.portal.FileChooser', 'SaveFile', ['', title],
                              {'current_name': client['Variant']('s', 'Design notes.txt')})
        chooser = wait(lambda: desk.window('org.luma.FileChooser'), 'original save chooser')
        state_path = run/(handle.rsplit('/',1)[-1]+'-chooser.json')
        ui = wait(lambda: HELPERS['read'](state_path).get('ui', {}).get('filename'),
                  'chooser file name field painted')
        desk.click(chooser, ui)
        record('file-chooser', chooser, [('filename', ui)])
        await close(handle, 'org.luma.FileChooser')

        handle = await launch('org.freedesktop.portal.OpenURI', 'OpenURI',
                              ['', 'https://example.invalid/palette%20preview'],
                              {'ask': client['Variant']('b', True)})
        link = wait(lambda: desk.window('org.luma.OpenLink'), 'original link chooser')
        pid = wait(lambda: next((row['pid'] for row in HELPERS['read'](run/'portal-state.json').get('requests', [])
                                if row['handle'] == handle and row['pid']), None), 'original link chooser process')
        record('open-link', link, [
            visible_control('address', pid, 'Open Link With', 'Link address'),
            visible_control('selected_handler', pid, 'Open Link With', 'URI Handler A', selected=True),
        ], pid=pid)
        await close(handle, 'org.luma.OpenLink')

        settings = desk.open_app('System Settings', 'org.luma.Settings')
        ui = wait(lambda: HELPERS['read'](run/'display-settings.json').get('ui', {}).get('appearance'),
                  'Settings navigation painted')
        record('settings', settings, [('appearance_navigation', ui)])

        notes = desk.open_app('Luma Notes', 'org.luma.Probe', desktop_id='org.luma.Notes.desktop')
        editor = visible_control('editor', notes['pid'], 'Luma Notes', 'Note text')
        desk.click(notes, editor[1])
        desk.send('type', '--clearmodifiers', '--', 'Luma Notes cold start')
        record('notes', notes, [editor])

    finally:
        actor.close()
        bus.disconnect()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--high-contrast', action='store_true')
    parser.add_argument('--baseline', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='window-control-palette-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, profile, run = (base/name for name in ('home', 'profile', 'desktop'))
    home.mkdir()
    PORTAL['install'](profile, base)
    lease = SessionProfile(profile)
    try:
        path = profile/'config/luma/appearance.json'
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(dict(version=1, scheme='dark', high_contrast=args.high_contrast)))
    finally:
        lease.close()
    inputs = (Path(__file__), *(ROOT/name for name in (
        'scripts/verify-control-palette.py', 'ui/tokens.json', 'ui/Luma/ControlPalette.qml',
        'settings/Displays.qml', 'settings/DefaultApplications.qml', 'shell/Probe.qml',
        'files/Chooser.qml', 'portal/OpenLink.qml',
        'shell/ContentOpenWindow.qml', 'shell/NotificationBanner.qml', 'shell/OverviewStatus.qml')))
    result = dict(passed=False, baseline=args.baseline, remote_input=args.remote_input,
                  high_contrast=args.high_contrast, samples={},
                  sources={str(p.relative_to(ROOT)):digest(p) for p in inputs})
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]
    try:
        with HELPERS['launch'](run, home, profile, demo=False, remote=args.remote_input,
                               extra_args=('--with-portal',),
                               extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (_, session):
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = HELPERS['Desktop'](run, session, control, remote)
                    if remote:
                        remote.configure_output(1120, 760, 1)
                        wait(lambda: any(o['width'] == 1120 for o in desk.state()['outputs']), 'actual RFB output')
                    asyncio.run(exercise(desk, base, result, args.high_contrast))
                finally:
                    if remote:
                        remote.close(control)
        assert before == [path_identity(p) for p in refs]
        values = [(name, row) for stage in result['samples'].values() for name, row in stage['controls'].items()]
        def legible(name, row):
            return row['contrast'] >= 4.5 and (name == 'selected_handler' or max(row['background']) <= 90)
        if args.baseline:
            assert not all(legible(name, row) for name, row in values)
        else:
            assert all(legible(name, row) for name, row in values), values
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result,indent=2)+'\n')


if __name__ == '__main__':
    main()
