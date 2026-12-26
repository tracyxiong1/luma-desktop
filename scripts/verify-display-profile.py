#!/usr/bin/env python3
"""Apply display settings through the real UI and recover them after Core loss."""
import argparse
from contextlib import closing, contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import tempfile
import traceback

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
SCALE = runpy.run_path(str(ROOT/'scripts/verify-live-output-scale.py'))
ROTATION = runpy.run_path(str(ROOT/'scripts/verify-virtual-output-rotation.py'))
APP = 'org.luma.Settings'
MODEL = 'display-settings.json'
SINGLE = {'topology':'single', 'width':960, 'height':592, 'scale':1.25}
VIRTUAL = {'topology':'virtual', 'connected':True, 'scale':1.5, 'rotation':90}


def physical(output):
    return (output['physical_width'], output['physical_height'], output['scale'])


def check_direct_profile(run, home, profile, product, bundle, launcher, build, dual):
    """A connected browser owns its viewport independently of native display preferences."""
    from playwright.sync_api import sync_playwright
    from browser_fixture import BrowserFixture
    from remote_measurement import ViewerMeasurement, check_capture, link_mode, set_fixed_viewer_size

    flags = ['--direct-desktop']
    if dual:
        flags.append('--with-virtual-dual-output')
    if not launcher:
        flags += ['--profile', build]
    files = [profile/'config'/name for name in ('display-single.json', 'display-virtual.json')]
    saved = [path.read_bytes() for path in files]
    with (SESSION['launch'](run, home, profile, demo=False, extra_args=flags, session_root=product,
                            launcher=launcher) as (_, live),
          ControlClient(live['runtime']) as control, sync_playwright() as driver,
          closing(BrowserFixture(run, driver)) as browser,
          closing(ViewerMeasurement(browser.page)) as observation):
        capture = check_capture(live, 'headless', product, bundle)
        if bundle:
            binary = Path(f"/proc/{live['compositor_pid']}/exe").resolve(strict=True)
            assert binary == product/'target'/bundle['profile']/'luma-compositor'
            assert hashlib.sha256(binary.read_bytes()).hexdigest() == live['compositor_build']['sha256']
        assert control.state()['state']['display_profile']['status'] == 'disabled'
        output_control = control.request('metrics').get('output_control')
        if not bundle or output_control is not None:
            assert output_control == 'remote'
        assert not (run/'backend-display.json').exists()
        page = browser.page
        cdp = page.context.new_cdp_session(page)
        cdp.send('Emulation.setDeviceMetricsOverride',
                 dict(width=1440, height=1040, deviceScaleFactor=2, mobile=False))
        link = (run/'remote-url').read_text().strip()
        assert link_mode(link) == 'hd'
        page.goto(link)
        page.locator('body[data-state=connected]').wait_for()
        modes = []
        # A dual canvas must keep at least 640 logical pixels per output.
        for width, height in ((1280, 800), (1360 if dual else 1120, 704)):
            set_fixed_viewer_size(page, width, height)

            def presented():
                state = control.state()['state']
                outputs = state['outputs']
                assert state['display_profile']['status'] == 'disabled'
                return (len(outputs) == (2 if dual else 1)
                        and all(physical(o) == (width if dual else width * 2, height * 2, 2)
                                and o['configuration_id'] == o['presented_configuration_id'] for o in outputs)
                        and outputs)

            outputs = wait(presented, 'HD viewport presented on every output')
            viewer = observation.read('hd')
            assert (viewer['width'], viewer['height'], viewer['dpr']) == (width * 2, height * 2, 2)
            modes.append(dict(viewport=[width, height], serial=outputs[0]['configuration_id'],
                              outputs=[physical(o) for o in outputs]))
            assert [path.read_bytes() for path in files] == saved
        assert modes[0]['serial'] < modes[1]['serial']
        page.close()
        wait(lambda: control.request('remote_input_status')['remote_input']['phase'] == 'fenced',
             'the viewer released its input lease')
        assert control.request('metrics').get('output_control') == output_control
        assert control.state()['state']['display_profile']['status'] == 'disabled'
    assert [path.read_bytes() for path in files] == saved
    assert not Path(live['runtime']).exists() and not (run/'remote-url').exists()
    return dict(capture=capture, modes=modes, viewer=viewer, compositor=live['compositor_build'],
                profile_sha256=[hashlib.sha256(data).hexdigest() for data in saved])


@contextmanager
def paused_client(pid):
    descriptor = os.pidfd_open(pid)
    try:
        signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
        try:
            yield
        finally:
            signal.pidfd_send_signal(descriptor, signal.SIGCONT)
    finally:
        os.close(descriptor)


def settings(desk):
    return SESSION['read'](desk.run/MODEL)


def open_settings(desk):
    window = desk.open_app('System Settings', APP)
    if not window['active']:
        activate_window_menu(desk.control, desk.run, window['id'], desk.send)
    wait(lambda: desk.window(APP)['active'] and settings(desk).get('model', {}).get('ready')
         and window['id'] in desk.control.request('metrics')['presented_windows'],
         'the actual Settings window is active and presented')


def click(desk, name):
    def visible():
        ui = settings(desk).get('ui', {})
        return ui if name in ui and not ui['scrolling'] else None

    for _ in range(12):
        ui = wait(visible, f'Settings lays out {name}')
        box = ui[name]
        view = ui['viewport']
        if view['y'] <= box['y'] and box['y']+box['height'] <= ui['window_height']:
            desk.control_click(MODEL, APP, name)
            return
        direction = 4 if box['y'] < view['y'] else 5
        target = desk.window(APP)
        s = desk.state()['outputs'][0]['scale']
        x = target['x'] - target['geometry_offset']['x'] + view['x'] + view['width']/2
        y = target['y'] - target['geometry_offset']['y'] + view['y'] + view['height']/2
        desk.send('mousemove', round(x*s), round(y*s), 'click', '--repeat', 3, direction)
        wait(lambda: settings(desk)['ui']['content_y'] != ui['content_y'], 'real settings viewport scrolls')
    raise AssertionError(f'{name} never becomes visible')


def edit_single(desk):
    click(desk, 'scale')
    desk.send('key', 'Home', 'Down', 'Return')
    for name in ('width', 'height'):
        click(desk, name)
        desk.send('key', 'ctrl+a', 'type', '--clearmodifiers', str(SINGLE[name]))
        desk.send('key', 'Tab')
        wait(lambda: settings(desk)['model']['draft'][name] == SINGLE[name], 'actual '+name+' edit')
    click(desk, 'apply')


def confirm_if_preview(desk):
    wait(lambda: settings(desk)['ui'].get('confirmation_visible')
         or settings(desk)['model']['message'] in ('Display settings applied.',
            'Display settings applied. Could not save them to this session profile.'),
         'Settings presents the mode for confirmation')
    if settings(desk)['ui'].get('confirmation_visible'):
        desk.control_click(MODEL, APP, 'keep_display')


def choose_primary_scale(desk, scale):
    wait(lambda: settings(desk)['model']['can_edit_virtual_primary'], 'primary scale can be edited')
    click(desk, 'virtual_primary_scale')
    wait(lambda: settings(desk)['ui']['virtual_primary_popup'], 'the actual primary scale menu opens')
    scales = settings(desk)['model']['supported_scales']
    desk.send('key', 'Home', *['Down'] * scales.index(scale), 'Return')
    wait(lambda: settings(desk)['model']['draft']['primary_scale'] == scale
         and not settings(desk)['ui']['virtual_primary_popup'], 'the primary scale draft changes')


def dual_scales(desk, left_scale, right_scale, rotation):
    outputs = desk.state()['outputs']
    if len(outputs) == 2:
        left, right = outputs
        if (left['scale'], right['scale'], right['rotation']) == (left_scale, right_scale, rotation):
            assert right['x'] == left['width'], outputs
            return outputs


def exercise_primary_preview(desk, path, retained, record):
    desk.send('windowsize', '--sync', desk.session['host_window'], 1920, 960)
    wait(lambda: desk.state()['outputs'][0]['physical_width'] == 960, 'large mixed-DPI host canvas')
    note = wait(lambda: desk.window('org.luma.Probe'), 'original native Qt Notes')
    activate_window_menu(desk.control, desk.run, note['id'], desk.send, operation='maximize')
    open_settings(desk)
    previous = path.read_bytes()
    updated = dict(retained, primary_scale=1.5, scale=2.0, rotation=0)
    _, secondary = dual_scales(desk, 1.25, 1.5, 90)
    for invalid in (1.3, '1.5'):
        assert desk.control.request('preview_virtual_output', output=secondary['name'], scale=2.0,
                                    rotation=0, primary_scale=invalid)['status'] == 'rejected'

    def note_fits(scale, output):
        window = desk.window('org.luma.Probe')
        area = output['work_area']
        return (window and window['id'] == note['id'] and window['pid'] == note['pid']
                and not window['layout_pending'] and window['maximized']
                and all(window[key] == area[key] for key in ('x', 'y', 'width', 'height'))
                and window['buffer']['width'] == round(window['width'] * scale))

    def new_preview():
        choose_primary_scale(desk, 1.5)
        SCALE['choose'](desk, 2.0)
        ROTATION['choose'](desk, 0)
        assert dual_scales(desk, 1.25, 1.5, 90)
        click(desk, 'apply')
        wait(lambda: settings(desk)['ui']['confirmation_visible'] and settings(desk)['model']['can_decide'],
             'mixed-DPI settings are presented for confirmation')
        outputs = dual_scales(desk, 1.5, 2.0, 0)
        assert outputs and [physical(output) for output in outputs] == [(960,960,1.5), (960,960,2.0)]
        assert outputs[0]['width'] == 640 and outputs[1]['width'] == 480
        assert note_fits(1.5, outputs[0]) and path.read_bytes() == previous
        return outputs

    outputs = new_preview()
    capture(desk.session['display'], desk.session['xauthority'], desk.run/'primary-scale-preview.png',
            desk.session['host_window'])
    desk.send('key', 'Escape')
    wait(lambda: (restored := dual_scales(desk, 1.25, 1.5, 90)) and note_fits(1.25, restored[0])
         and not settings(desk)['ui']['confirmation_visible'], 'Escape restores both output modes and original Notes')
    assert path.read_bytes() == previous
    record('real Displays previews both scales together and Escape restores the original Qt layout', outputs=outputs)

    new_preview()
    assert desk.control.request('set_virtual_secondary_connected', connected=False)['status'] == 'accepted'
    saved(desk, path, dict(retained, connected=False))
    assert physical(desk.state()['outputs'][0]) == (1920,960,1.25)
    assert desk.state()['display_preview'] is None
    assert desk.control.request('set_virtual_secondary_connected', connected=True)['status'] == 'accepted'
    saved(desk, path, retained)
    wait(lambda: not settings(desk)['ui']['confirmation_visible'], 'topology change clears the preview')
    record('disconnecting in a mixed-DPI trial restores the retained primary scale and secondary mode')

    new_preview()
    preview = desk.state()['display_preview']
    with paused_client(note['pid']):
        desk.send('windowsize', '--sync', desk.session['host_window'], 2080, 880)

        def waiting_for_client():
            snapshot = desk.state()
            left = snapshot['outputs'][0]
            window = desk.window('org.luma.Probe')
            view = settings(desk)
            model, ui = view['model'], view['ui']
            if (left['physical_width'] == 1040 and left['physical_height'] == 880
                    and window['layout_pending'] and model['output']['physical_width'] == 1040
                    and ui['confirmation_visible']
                    and ui['keep_display']['enabled'] == model.get('can_keep', model['can_decide'])):
                return snapshot['display_preview'], ui

        pending, ui = wait(waiting_for_client, 'the new host canvas awaits the original Notes buffer')
        assert pending['configuration_id'] == preview['configuration_id']
        assert ui['revert_display']['enabled'] and path.read_bytes() == previous
        desk.click(desk.window(APP), ui['keep_display'])
        if ui['keep_display']['enabled']:
            saved(desk, path, updated)
            raise AssertionError('Keep saved the trial while the resized Notes layout was pending')
        assert not pending['presented']
        elapsed = wait(lambda: trial if (trial := desk.state()['display_preview'])
                       and trial['seconds'] < pending['seconds'] else None,
                       'the original deadline counts down while the client is paused', 4)
        assert not elapsed['presented'] and elapsed['configuration_id'] == preview['configuration_id']
        assert path.read_bytes() == previous
    wait(lambda: (trial := desk.state()['display_preview']) and trial['presented']
         and settings(desk)['ui']['keep_display']['enabled'], 'Keep returns when the original Notes presents the resize')
    presented = desk.state()['display_preview']
    assert presented['configuration_id'] == preview['configuration_id']
    assert presented['seconds'] <= elapsed['seconds']
    record('host resize holds Keep until the new layout presents and leaves Revert available',
           preview=preview, waiting=pending, elapsed=elapsed, presented=presented)
    confirm_if_preview(desk)
    saved(desk, path, updated)
    record('Keep writes both independent scales and the secondary orientation in one profile update')

    retained_after_keep = path.read_bytes()
    reply = desk.control.request('preview_virtual_output', output=secondary['name'], scale=1.25,
                                 rotation=90, primary_scale=1.25)
    assert reply['status'] == 'accepted', reply
    serial = reply['configuration_id']
    wait(lambda: (trial := desk.state()['display_preview']) and trial['presented'],
         'the control peer presents its own trial')
    with paused_client(note['pid']):
        desk.send('windowsize', '--sync', desk.session['host_window'], 1920, 920)
        wait(lambda: physical(desk.state()['outputs'][0]) == (960, 920, 1.25)
             and desk.window('org.luma.Probe')['layout_pending'], 'the second resize waits for the Qt client')
        reply = desk.control.request('confirm_output_preview', configuration_id=serial)
        assert reply['status'] == 'rejected' and reply['reason'] == 'output_preview_not_presented', reply
        assert desk.control.request('revert_output_preview', configuration_id=serial)['status'] == 'accepted'
    wait(lambda: (restored := dual_scales(desk, 1.5, 2.0, 0)) and note_fits(1.5, restored[0]),
         'the owner can revert without waiting for the resized client to present')
    assert desk.state()['display_preview'] is None and path.read_bytes() == retained_after_keep
    record('the owning control peer cannot confirm an unpresented resize and can still revert', reply=reply)

    activate_window_menu(desk.control, desk.run, note['id'], desk.send)
    window = desk.window('org.luma.Probe')
    desk.send('mousemove', round((window['x'] + 100) * 1.5), round((window['y'] + 180) * 1.5),
              'click', 1, 'type', '--clearmodifiers', 'mixed-scale-input')
    typed = desk.run/'input.txt'
    wait(lambda: typed.is_file() and typed.read_text() == 'mixed-scale-input',
         'real pointer positions and keyboard reach the original Notes on the scaled primary')
    record('pointer and keyboard still edit the original native client after confirming mixed DPI')
    return updated


def saved(desk, path, mode):
    def check():
        state = desk.state()
        output = state['outputs'][0]
        serial = output['configuration_id']
        storage = state['display_profile']
        return (serial and output['presented_configuration_id'] == serial
                and storage.get('saved_revision') == str(serial)
                and SESSION['read'](path) == {'version':1, 'mode':mode})
    wait(check, 'durable settings for the actual presented configuration')


def crash(process, session, run):
    identity = os.pidfd_open(session['compositor_pid'])
    try:
        signal.pidfd_send_signal(identity, signal.SIGKILL)
    finally:
        os.close(identity)
    assert process.wait(timeout=30) != 0
    state = SESSION['read'](run/'session.json')
    assert state['session_status'] == 'failed' and state['session_failure']['component'] == 'compositor'
    assert not Path(session['runtime']).exists()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--profile', choices=('debug','release'), default='debug')
    parser.add_argument('--virtual-primary-scale', action='store_true')
    parser.add_argument('--direct-desktop', action='store_true', help='also check both saved profiles with HD Headless')
    args = parser.parse_args()
    root = Path(tempfile.mkdtemp(prefix='display-profile-', dir=ROOT/'.local/verification'))
    home, profile = root/'home', root/'profile'
    home.mkdir(mode=0o700)
    print(root, flush=True)
    single = profile/'config/display-single.json'
    virtual = profile/'config/display-virtual.json'
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    result = dict(passed=False, checks=[], runs={})

    def record(name, **data):
        result['checks'].append(dict(name=name, **data))
        print(name, flush=True)

    launcher = None
    product, bundle = ROOT, None
    try:
        if args.installed_bundle:
            store, bundle_name = args.installed_bundle
            releases = Releases(Path(store))
            product, bundle = releases.validate(bundle_name)
            launcher = ['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                        'launch', '--bundle', bundle_name, '--']
            result['bundle_commit'] = bundle['commit']

        @contextmanager
        def session(name, *, remote=False, dual=False, selected=profile):
            run = root/name
            flags = ['--with-virtual-dual-output', '--max-output-size', '3200x2400'] if dual else []
            if not launcher:
                flags += ['--profile',args.profile]
            with SESSION['launch'](run, home, selected, remote=remote, extra_args=flags,
                                   launcher=launcher) as (process, manifest):
                result['runs'][name] = manifest['compositor_build']
                if bundle:
                    image = Path(f"/proc/{manifest['compositor_pid']}/exe").resolve(strict=True)
                    assert image == product/'target'/bundle['profile']/'luma-compositor'
                    assert hashlib.sha256(image.read_bytes()).hexdigest() == manifest['compositor_build']['sha256']
                with ControlClient(manifest['runtime']) as control, ExitStack() as cleanup:
                    metrics = control.request('metrics')
                    if not bundle or 'output_control' in metrics:
                        assert metrics['output_control'] == ('remote' if remote else 'local')
                        backend = metrics['render_backend']
                        assert backend['kind'] == 'winit' and backend['host_window'] is True
                        assert backend['frame_export'] is False and backend['synchronous_resize'] is False
                    device = RemoteInput(manifest, run, control) if remote else None
                    if device:
                        cleanup.callback(device.close, control)
                    yield SESSION['Desktop'](run, manifest, control, device), process

        with session('first-single') as (desk, process):
            assert desk.state()['display_profile']['startup'] == 'missing'
            open_settings(desk)
            edit_single(desk)
            confirm_if_preview(desk)
            saved(desk, single, SINGLE)
            assert physical(desk.state()['outputs'][0]) == (1200,740,1.25)
            record('real Settings applies and saves its presented native size and scale')

            desk.send('windowsize', '--sync', desk.session['host_window'], 1100, 720)
            wait(lambda: physical(desk.state()['outputs'][0]) == (1100,720,1.25), 'ordinary host resize takes effect')
            assert SESSION['read'](single)['mode'] == SINGLE
            crash(process, desk.session, desk.run)
        with session('reopened-single') as (desk, _):
            state = desk.state()
            assert state['display_profile']['startup'] == 'loaded'
            assert physical(state['outputs'][0]) == (1200,740,1.25)
            assert state['outputs'][0]['configuration_id'] == 0
            wait(lambda: (w := desk.window('org.luma.Probe')) and w['buffer']['width'] == round(w['width']*1.25),
                 'Notes maps a fractional-scale buffer on the restored output')
            record('new Core exposes the saved mode from startup after host resize and compositor loss')

        content = single.read_bytes()
        with session('browser', remote=True) as (desk, _):
            state = desk.state()
            assert state['display_profile']['status'] == 'disabled'
            assert physical(state['outputs'][0]) == (1280,800,1.0)
            response = desk.remote.configure_output(1040, 640, 1.5)
            wait(lambda: desk.state()['outputs'][0]['presented_configuration_id'] == response['configuration_id'],
                 'RFB authorized size presents')
            assert single.read_bytes() == content
            record('an authenticated RFB lease negotiates its own viewport without replacing the native profile')

        with session('first-virtual', dual=True) as (desk, process):
            assert desk.state()['display_profile']['startup'] == 'missing'
            desk.send('windowsize', '--sync', desk.session['host_window'], 1920, 960)
            wait(lambda: desk.state()['outputs'][0]['physical_width'] == 960, 'virtual viewport expands')
            open_settings(desk)
            SCALE['choose'](desk, 1.5)
            ROTATION['choose'](desk, 90)
            click(desk, 'apply')
            confirm_if_preview(desk)
            saved(desk, virtual, VIRTUAL)
            assert single.read_bytes() == content
            record('real Displays saves the secondary rotation and scale in the independent virtual profile')
            click(desk, 'secondary_toggle')
            saved(desk, virtual, dict(VIRTUAL, connected=False))
            crash(process, desk.session, desk.run)

        virtual_mode = VIRTUAL
        with session('reopened-virtual', dual=True) as (desk, _):
            state = desk.state()
            assert state['display_profile']['startup'] == 'loaded'
            assert not state['virtual_secondary_connected'] and len(state['outputs']) == 1
            open_settings(desk)
            if args.virtual_primary_scale:
                assert state['outputs'][0]['scale'] == 1 and 'primary_scale' not in SESSION['read'](virtual)['mode']
                choose_primary_scale(desk, 1.25)
                click(desk, 'apply')
                confirm_if_preview(desk)
                virtual_mode = dict(VIRTUAL, primary_scale=1.25)
                saved(desk, virtual, dict(virtual_mode, connected=False))
                record('the legacy virtual profile opens at 100 percent and can save primary scale while disconnected')
            click(desk, 'secondary_toggle')
            saved(desk, virtual, virtual_mode)
            secondary = desk.state()['outputs'][1]
            assert secondary['scale'] == 1.5 and secondary['rotation'] == 90
            record('a disconnected virtual secondary persists across a crash and reconnects with its prior mode')

        with session('connected-virtual', dual=True) as (desk, _):
            state = desk.state()
            assert state['virtual_secondary_connected'] and state['outputs'][1]['scale'] == 1.5
            assert state['outputs'][1]['rotation'] == 90
            record('a connected virtual secondary starts in its saved rotated fractional mode')
            if args.virtual_primary_scale:
                assert state['outputs'][0]['scale'] == 1.25
                virtual_mode = exercise_primary_preview(desk, virtual, virtual_mode, record)

        if args.direct_desktop:
            for dual in (False, True):
                name = 'direct-virtual' if dual else 'direct-single'
                result['runs'][name] = check_direct_profile(root/name, home, profile, product, bundle,
                                                           launcher, args.profile, dual)
                record('HD Headless changes its viewport without updating either local display profile', run=name)

        checkpoint = root/'checkpoint'
        subprocess.run(['/usr/bin/python3', str(product/'scripts/profilectl.py'), 'checkpoint',
                        str(profile), str(checkpoint)], check=True, capture_output=True, timeout=10)
        assert (checkpoint/'config/display-single.json').read_bytes() == content
        assert (checkpoint/'config/display-virtual.json').read_bytes() == virtual.read_bytes()
        assert not list((checkpoint/'state').iterdir())
        with session('checkpoint-single', selected=checkpoint) as (desk, _):
            assert physical(desk.state()['outputs'][0]) == (1200,740,1.25)
            assert desk.state()['display_profile']['startup'] == 'loaded'
        record('an offline configuration checkpoint restores the selected mode in a fresh profile')
        if args.virtual_primary_scale:
            with session('checkpoint-virtual', dual=True, selected=checkpoint) as (desk, _):
                state = desk.state()
                assert state['display_profile']['startup'] == 'loaded'
                assert dual_scales(desk, virtual_mode['primary_scale'], virtual_mode['scale'], virtual_mode['rotation'])
                assert state['outputs'][0]['configuration_id'] == 0
            record('a fresh dual-output session starts at the two independently retained scales')

        broken = root/'broken-profile'
        owned = SessionProfile(broken)
        invalid = broken/'config/display-single.json'
        invalid.mkdir(mode=0o700)
        owned.close()
        with session('storage-fault', selected=broken) as (desk, _):
            state = desk.state()
            assert state['display_profile']['startup'] == 'invalid'
            assert physical(state['outputs'][0]) == (1280,800,1.0)
            open_settings(desk)
            wait(lambda: 'could not be restored' in settings(desk)['model']['message'], 'Settings explains startup fallback')
            edit_single(desk)
            confirm_if_preview(desk)
            wait(lambda: 'Could not save' in settings(desk)['model']['message'], 'Settings reports actual writer failure')
            assert physical(desk.state()['outputs'][0]) == (1200,740,1.25)
            invalid.rmdir()
            click(desk, 'apply')
            saved(desk, invalid, SINGLE)
            record('an invalid storage entry falls back and a failed save can be retried through the real UI')

        assert [path_identity(path) for path in references] == before
        record('all private displays and sockets close while the reference display is retained')
        if bundle:
            assert releases.validate(bundle_name) == (product, bundle)
            result['sealed_after_run'] = True
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (root/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
