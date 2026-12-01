#!/usr/bin/env python3
"""Recover a presented Wayland layout while a newer mode is still pending."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import signal
import tempfile

from capture import capture
from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_launch import build_fixture, launch_fifo_fixture
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
STOP_CORE = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))['stop_core']
APP = 'org.luma.Settings'
DESKTOP = APP+'.desktop'
FILL = dict(base='maximized',fullscreen=False)
FULL = dict(base='maximized',fullscreen=True)
TILE = dict(base={'tiled':'top_right'},fullscreen=False)


def rect(window):
    return [window[key] for key in ('x','y','width','height')]


def exercise(launch, base, home, profile, binary, remote_input, result):
    placement = profile/'state/window-placements.json'
    applications = profile/'state/applications.json'
    run = base/'original'
    flags = ('--profile','release')
    with launch(run,home,profile,remote=remote_input,demo=False,extra_args=flags) as (process,session):
        result['original_core'] = session['compositor_build']
        with ControlClient(session['runtime']) as control:
            remote = RemoteInput(session,run,control) if remote_input else None
            desk = SESSION['Desktop'](run,session,control,remote)
            fixture = None
            try:
                settings = desk.open_app('System Settings',APP,desktop_id=DESKTOP)
                wait(lambda: SESSION['read'](applications).get('applications') == [DESKTOP],
                     'the real Settings launch is in the application recovery document')
                recovery = applications.read_bytes()
                activate_window_menu(control,run,settings['id'],desk.send,operation='close')
                wait(lambda: desk.window(APP) is None and SESSION['read'](applications).get('applications') == [],
                     'the real Settings process closes before the isolated fixture takes its place')

                client_log = run/'placement-client.json'
                fixture = launch_fifo_fixture(
                    control,session,run,desk.send,desktop_id=DESKTOP,name='Placement Probe',
                    argv=[binary],app_ids=[APP],data_home=profile/'data',
                    environment={'LUMA_MODAL_PROTOCOL_LOG':str(client_log),
                                 'LUMA_MODAL_PROTOCOL_APP_ID':APP,'LUMA_MODAL_PROTOCOL_FIT_CONFIGURES':'1'})
                sequence = 0

                def send(command):
                    nonlocal sequence
                    fixture.stdin.write((command+' 0\n').encode())
                    sequence += 1
                    wait(lambda: SESSION['read'](client_log).get('sequence') == sequence,
                         'the protocol fixture completes '+command)

                def window():
                    return next((w for w in desk.state()['windows'] if w['pid'] == fixture.pid
                                 and w['mapped'] and w['buffer'] and w['title'] == 'Luma Protocol 0'),None)

                def saved():
                    return SESSION['read'](placement).get('windows',{}).get('settings')

                def checkpoint(layout):
                    return wait(lambda: item if (item := saved()) and item.get('layout') == layout
                                and desk.state()['window_placement_storage']['status'] == 'saved' else None,
                                'Settings placement records the displayed layout')

                original = wait(window,'the managed Wayland fixture maps')
                send('maximize')
                checkpoint(FILL)
                send('unmaximize')
                assert rect(checkpoint(None)) == rect(original)
                geometry = desk.state()['outputs'][0]['work_area']

                activate_window_menu(control,run,original['id'],desk.send,operation='tile_top_right',
                                     inspect_action=lambda _: send('hold'))
                wait(lambda: window()['layout_pending'], 'the top-right tile is configured')
                send('sync')
                send('maximize')
                send('ack_first')
                x,y,width,height = rect(geometry)
                applied_tile = result['presented_tile'] = wait(
                    lambda: w if (w := window()) and w['layout_pending'] and w['tile'] == 'top_right'
                    and not w['maximized'] else None,
                    'the earlier tile is presented while Fill is pending')
                assert rect(applied_tile) == [x+width//2,y,width-width//2,height//2]
                assert rect(checkpoint(TILE)) == rect(original)
                send('ack_latest')
                assert rect(checkpoint(FILL)) == rect(original)
                send('unmaximize')
                assert rect(checkpoint(None)) == rect(original)
                result['checks'].append('the presented earlier tile reaches durable storage before the newer Fill')

                activate_window_menu(control,run,original['id'],desk.send,operation='tile_top_right')
                checkpoint(TILE)
                tiled = window()
                assert tiled['tile'] == 'top_right' and not tiled['layout_pending']
                tile_journal = placement.read_bytes()
                activate_window_menu(control,run,original['id'],desk.send,operation='untile',
                                     inspect_action=lambda _: send('hold'))
                send('sync')
                send('ack_without_buffer')
                held = result['tile_with_empty_untile'] = window()
                assert held['layout_pending'] and held['tile'] == 'top_right', held
                assert rect(held) == rect(tiled) and held['buffer'] == tiled['buffer']
                assert placement.read_bytes() == tile_journal
                send('draw_held')
                assert rect(checkpoint(None)) == rect(original)
                result['checks'].append('restoring a tile preserves its checkpoint until the floating buffer is committed')

                def present_earlier_fill():
                    send('hold')
                    send('maximize')
                    send('fullscreen')
                    send('ack_first')
                    presented = wait(
                        lambda: w if (w := window()) and w['layout_pending'] and w['maximized']
                        and not w['fullscreen'] and rect(w) == rect(geometry) else None,
                        'the earlier Fill frame is presented and Full Screen remains pending')
                    sample = (geometry['x']+geometry['width']-32, geometry['y']+geometry['height']//2)
                    wait(lambda: capture(session['display'],session['xauthority'],run/'staged-fill.png',
                                         session['host_window']).getpixel(sample) == (32,64,96),
                         'the earlier Fill frame actually paints outside the original window')
                    return presented

                result['presented_fill'] = present_earlier_fill()
                result['placement_after_fill'] = saved()
                recorded = result['committed_fill'] = checkpoint(FILL)
                assert rect(recorded) == rect(original)
                result['checks'].append('the displayed older Fill reaches durable storage while Full Screen is pending')
                send('ack_latest')
                assert rect(checkpoint(FULL)) == rect(original)
                result['checks'].append('a subsequently displayed Full Screen replaces the earlier Fill checkpoint')
                send('unfullscreen')
                send('unmaximize')
                assert rect(checkpoint(None)) == rect(original)

                presented = present_earlier_fill()
                assert rect(checkpoint(FILL)) == rect(original)
                send('ack_without_buffer')
                assert (w := window())['id'] == presented['id'] and w['layout_pending'] and not w['fullscreen']
                journal = placement.read_bytes()
                assert saved()['layout'] == FILL
                assert rect(saved()) == rect(original)
                result['checks'].append('the newer bare acknowledgement preserves the saved Fill')
                if remote:
                    remote.close(control)
                    remote = None
                old_epoch = control.epoch
                STOP_CORE(process,session)
                failure = SESSION['read'](run/'session.json')['session_failure']
                assert (failure['pid'],failure['exit_code']) == (session['compositor_pid'],-signal.SIGKILL)
                assert not Path('/proc',str(fixture.pid)).exists()
                assert placement.read_bytes() == journal
                result['checks'].append('Core loss leaves the placement document intact')
            finally:
                if fixture:
                    if process.poll() is None and fixture.poll() is None:
                        fixture.terminate()
                        fixture.wait()
                    fixture.close()
                if remote:
                    remote.close(control)

    # The temporary protocol client is intentionally excluded from app recovery.
    # Reuse the genuine Settings launch intent with the placement under test.
    applications.write_bytes(recovery)
    applications.chmod(0o600)
    run = base/'restored'
    with launch(run,home,profile,remote=remote_input,restore_apps=True,demo=False,
                extra_args=flags) as (process,session):
        result['restored_core'] = session['compositor_build']
        assert result['restored_core']['sha256'] == result['original_core']['sha256']
        with ControlClient(session['runtime']) as control:
            assert control.epoch != old_epoch
            recovered = result['restored_window'] = wait(
                lambda: next((w for w in control.state()['state']['windows'] if w['app_id'] == APP
                             and w['mapped'] and w['visible'] and w['buffer'] and w['maximized']
                             and not w['fullscreen'] and not w['layout_pending']),None),
                'the genuine Settings application restores Fill on the new Core')
            assert recovered['pid'] != presented['pid'] and recovered['title'] != presented['title']
            assert rect(recovered) == rect(control.state()['state']['outputs'][0]['work_area'])
            assert placement.read_bytes() == journal
            result['checks'].append('a new Core restores the genuine Settings window in the last displayed Fill')
            remote = RemoteInput(session,run,control) if remote_input else None
            try:
                desk = SESSION['Desktop'](run,session,control,remote)
                activate_window_menu(control,run,recovered['id'],desk.send,operation='unmaximize')
                floated = wait(lambda: w if (w := desk.window(APP)) and not w['maximized']
                               and not w['layout_pending'] and rect(w) == rect(original) else None,
                               'the recovered app returns to the stored floating geometry')
                assert floated['id'] == recovered['id']
                result['checks'].append('exiting the recovered Fill restores the original floating rectangle')
            finally:
                if remote:
                    remote.close(control)
    assert process.returncode == 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input',action='store_true')
    parser.add_argument('--installed-bundle',nargs=2,metavar=('STORE','NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='staged-layout-recovery-',dir=ROOT/'.local/verification'))
    print(base,flush=True)
    home, profile = base/'home', base/'profile'
    home.mkdir(mode=0o700)
    references = [Path('/tmp/.X11-unix/X1'),Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    result = dict(passed=False,remote_input=args.remote_input,checks=[])
    try:
        launch = SESSION['launch']
        if args.installed_bundle:
            _, result['bundle'], launch = SESSION['installed_launch'](*args.installed_bundle)
        with tempfile.TemporaryDirectory(prefix='client-',dir=base) as build:
            binary, result['protocol_sha256'] = build_fixture(Path(build))
            result['fixture_sha256'] = hashlib.sha256(binary.read_bytes()).hexdigest()
            exercise(launch,base,home,profile,binary,args.remote_input,result)
        assert [path_identity(path) for path in references] == before
        result['passed'] = True
        for check in result['checks']:
            print(check,flush=True)
    except Exception as error:
        result['error'] = str(error) or repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result,indent=2)+'\n')


if __name__ == '__main__':
    main()
