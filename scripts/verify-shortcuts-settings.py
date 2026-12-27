#!/usr/bin/env python3
"""Exercise system shortcut preferences via real native and authenticated RFB input."""
import argparse
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import runpy
import shlex
import stat
import tempfile
import time
import traceback

from capture import capture
from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
LOCK = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))
APP = 'org.luma.Settings'
LEGACY = dict(version=1, show_desktop='j', lock_session='F4', stop_sharing='F1')
DEFAULTS = dict(version=1, show_desktop='d', lock_session='l', stop_sharing='F7',
                workspace_overview='F9', application_overview='F10')
CUSTOM = dict(LEGACY, workspace_overview='F5', application_overview='u')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='shortcut-settings-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, profile, commands = base/'home', base/'profile', base/'locker-commands'
    home.mkdir(mode=0o700)
    commands.mkdir(mode=0o700)
    path = profile/'config/shortcuts.json'
    reference = (Path('/tmp/.X1-lock'), Path('/tmp/.X11-unix/X1'))
    original = tuple(map(path_identity,reference))
    result = dict(passed=False, checks=[], remote_input=args.remote_input, compositor_builds=[])
    product, bundle, launch = ROOT, None, SESSION['launch']

    def check(description):
        result['checks'].append(description)
        print(description, flush=True)

    @contextmanager
    def desktop(name, *flags):
        run = base/name
        with launch(run,home,profile,remote=args.remote_input,extra_args=('--profile','release',*flags)) as (process,session):
            result['compositor_builds'].append(session['compositor_build']['sha256'])
            if bundle:
                runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))['verify_compositor'](session,product,bundle)
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session,run,control) if args.remote_input else None
                try:
                    yield SESSION['Desktop'](run,session,control,remote)
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0

    def view(desk):
        return SESSION['read'](desk.run/'display-settings.json').get('ui', {})

    def panel(desk):
        return view(desk).get('keyboard', {}).get('shortcuts', {})

    def state(desk):
        return desk.state()['shortcuts']

    def show_page(desk):
        settings = desk.open_app('System Settings', APP)
        # Mapping can precede both presentation and the Qt focus event.
        wait(lambda: (w := desk.window(APP)) and w['id'] == settings['id'] and w['active']
             and not w['layout_pending'] and w['id'] in desk.control.request('metrics')['presented_windows']
             and (ui := view(desk)).get('native_focused')
             and ui.get('finder', {}).get('field', {}).get('enabled'),
             'Settings is presented and has native keyboard focus')
        desk.send('key','ctrl+f')
        wait(lambda: view(desk).get('finder',{}).get('field',{}).get('focused'), 'Settings search focus')
        desk.send('type','--clearmodifiers','--','keyboard shortcuts')
        wait(lambda: view(desk)['finder']['names']==['Keyboard shortcuts'], 'shortcut search result')
        desk.send('key','Return')
        # Search can focus the first choice while the hidden page still has
        # zero width and a provisional height larger than the window.
        wait(lambda: (ui := view(desk))['section'] == 'keyboard'
             and ui['keyboard']['shortcuts']['show_desktop']['focused']
             and (area := ui['viewport'])['width'] > 0
             and 0 < area['height'] <= ui['window_height'] - area['y'],
             'search focuses the first shortcut control on the laid-out keyboard page')

    def click(desk, action):
        window = desk.window(APP)
        for _ in range(12):
            ui = view(desk)
            viewport, item = ui['viewport'], ui['keyboard']['shortcuts'][action]
            center = item['y'] + item['height']/2
            if viewport['y'] <= center < viewport['y']+viewport['height']:
                assert item['enabled'], (action,item)
                desk.click_settled(APP, lambda: panel(desk).get(action), action + ' shortcut control settles')
                return
            scale = desk.state()['outputs'][0]['scale']
            offset = window['geometry_offset']
            desk.send('mousemove',round((window['x']-offset['x']+viewport['x']+viewport['width']-24)*scale),
                      round((window['y']-offset['y']+viewport['y']+viewport['height']/2)*scale),
                      'click', 4 if center < viewport['y'] else 5)
            time.sleep(.12)
        raise AssertionError(f'Shortcut control is outside the viewport: {action}')

    def choose(desk, action, key):
        expected = state(desk)['keys'].index(key)
        click(desk, action)
        try:
            wait(lambda: panel(desk)[action]['popup'], f'{action} shortcut choice opens')
        except AssertionError:
            capture(desk.session['display'],desk.session['xauthority'],base/f'{action}-failure.png',
                    window=desk.session['host_window'])
            raise
        desk.send('mousemove',8,30,'key','Home')
        wait(lambda: panel(desk)[action]['highlight']==0, 'first shortcut choice')
        for index in range(1,expected+1):
            desk.send('key','Down')
            wait(lambda: panel(desk)[action]['highlight']==index, 'next shortcut choice')
        desk.send('key','Return')
        wait(lambda: panel(desk)['draft'].get(action)==key and not panel(desk)[action]['popup_visible'],
             f'{action} draft is {key} and its popup has closed')

    def request(desk, bindings, revision=None):
        if revision is None:
            revision = state(desk)['revision']
        return desk.control.request('set_shortcuts',revision=revision,bindings=bindings)

    def neutral(desk):
        wait(lambda: not desk.control.request('metrics')['system_keys']['physical_keys'], 'shortcut has released')

    def verify_overview(desk, key, scope, inactive_key=None):
        def overview():
            return desk.control.request('metrics')['overview']

        assert overview() is None
        if inactive_key:
            desk.send('key', 'Super_L+'+inactive_key)
            neutral(desk)
            assert overview() is None
        desk.send('key', 'Super_L+'+key)
        scene = wait(overview, f'{scope} overview opens with Super+{key}')
        assert scene['scope']==scope
        if inactive_key:
            desk.send('key', 'Super_L+'+inactive_key)
            neutral(desk)
            assert overview()['scope']==scope
        desk.send('key', 'Super_L+'+key)
        wait(lambda: overview() is None, f'Super+{key} closes the overview')

    def verify_actions(desk):
        notes = wait(lambda: desk.window('org.luma.Probe'), 'original Notes')
        activate_window_menu(desk.control,desk.run,notes['id'],desk.send)
        desk.click(notes,dict(x=100,y=180,width=0,height=0))
        desk.send('key','d','j')
        wait(lambda: SESSION['read'](desk.run/'qt-ime.json')['text']=='dj', 'plain letters still reach Notes')
        desk.send('key','Super_L+d','Super_L+l')
        neutral(desk)
        assert not desk.state()['workspaces']['desktop_shown']
        assert desk.control.request('metrics')['session_lock']=='unlocked'
        desk.send('key','Super_L+j')
        wait(lambda: desk.state()['workspaces']['desktop_shown'], 'configured Show Desktop')
        desk.send('key','Super_L+j')
        wait(lambda: not desk.state()['workspaces']['desktop_shown'] and desk.window('org.luma.Probe')['active'],
             'configured shortcut restores the same Notes')
        verify_overview(desk, 'F5', 'workspace', 'F9')
        verify_overview(desk, 'u', 'application', 'F10')
        assert desk.window('org.luma.Probe')['active']
        check('stored overview chords open their own scope, dismiss it and leave the original window focused')
        desk.send('key','Super_L+F4')
        wait(lambda: (commands/'locked').exists() and desk.control.request('metrics')['session_lock']=='locked',
             'configured shortcut locks the session')
        assert request(desk,DEFAULTS)['reason']=='shortcuts_unavailable'
        (commands/'draw').touch()
        wait(lambda: (commands/'painted').exists() and (commands/'keyboard').exists(),
             'real lock surface and keyboard focus')
        desk.send('key','a','Return')
        wait(lambda: desk.control.request('metrics')['session_lock']=='unlocked', 'locker unlocks')
        assert desk.window('org.luma.Probe')['id']==notes['id']
        check('restored shortcuts act on the real desktop and lock; the old bindings are inactive and plain text still works')

    try:
        if args.installed_bundle:
            product,bundle,launch = SESSION['installed_launch'](*args.installed_bundle)
            result['installed_bundle'] = {key:bundle[key] for key in ('name','commit','profile')}
        with desktop('first') as desk:
            show_page(desk)
            assert state(desk)['bindings']==DEFAULTS and not path.exists()
            choose(desk,'show_desktop','l')
            wait(lambda: panel(desk)['conflict'] and 'different key' in panel(desk)['message'],
                 'UI shows conflict and retains the original group')
            assert not panel(desk)['apply']['enabled']
            for change, reason in ((dict(DEFAULTS,show_desktop='l'),'shortcut_conflict'),
                                   (dict(DEFAULTS,show_desktop='F9'),'shortcut_conflict'),
                                   (dict(DEFAULTS,workspace_overview='F8'),'invalid_shortcut_key'),
                                   (dict(DEFAULTS,stop_sharing='F6'),'invalid_shortcut_key'),
                                   (dict(DEFAULTS,show_desktop='Tab'),'invalid_shortcut_key')):
                assert request(desk,change)['reason']==reason
            assert state(desk)['bindings']==DEFAULTS and state(desk)['revision']==0 and not path.exists()
            check('duplicate and fixed system chords cannot replace any of the active bindings')

            choose(desk,'show_desktop','j')
            choose(desk,'lock_session','F4')
            choose(desk,'stop_sharing','F1')
            choose(desk,'workspace_overview','F5')
            choose(desk,'application_overview','u')
            desk.send('keydown','Shift_L')
            try:
                wait(lambda: desk.control.request('metrics')['system_keys']['physical_keys']==1,'held Shift')
                assert request(desk,CUSTOM)['reason']=='keyboard_input_busy'
                assert state(desk)['bindings']==DEFAULTS
            finally:
                desk.send('keyup','Shift_L')
            neutral(desk)
            check('editing bindings while a physical key is held cannot split a shortcut press from its release')
            path.mkdir(mode=0o700)
            click(desk,'apply')
            wait(lambda: state(desk)['bindings']==CUSTOM and panel(desk)['storage']=='write_failed',
                 'new bindings active while the write failure is visible')
            assert 'profile could not be saved' in panel(desk)['message'] and path.is_dir()
            path.rmdir()
            click(desk,'apply')
            wait(lambda: panel(desk)['storage']=='saved','retry persists current shortcuts')
            assert json.loads(path.read_text())==CUSTOM and stat.S_IMODE(path.stat().st_mode)==0o600
            assert request(desk,DEFAULTS,revision=0)['reason']=='shortcuts_changed'
            check('Settings retries a failed save and stale edits cannot replace the committed revision')
            capture(desk.session['display'],desk.session['xauthority'],base/'shortcuts.png',window=desk.session['host_window'])

        binary, _ = LOCK['build_fixture'](base)
        locker = base/'locker'
        locker.write_text('#!/bin/sh\nexec '+shlex.join([str(binary),str(commands)])+'\n')
        locker.chmod(0o700)
        with desktop('reopened','--session-locker',str(locker),'--keyboard-layout','us','--keyboard-variant','dvorak') as desk:
            assert state(desk)['bindings']==CUSTOM
            verify_actions(desk)
            show_page(desk)
            click(desk,'defaults')
            # A focus change can publish the new draft before the buttons
            # have processed the same QML binding update.
            wait(lambda: (current := panel(desk))['draft'] == DEFAULTS
                 and current['active'] == CUSTOM and current['apply']['enabled']
                 and not current['defaults']['enabled'], 'default choices are staged and ready to apply')
            assert state(desk)['bindings']==CUSTOM
            click(desk,'apply')
            wait(lambda: panel(desk)['storage']=='saved' and state(desk)['bindings']==DEFAULTS,
                 'the defaults apply and replace the profile record')
            assert json.loads(path.read_text())==DEFAULTS
            check('Restore Defaults stages the choices and Apply replaces all bindings together')
            verify_overview(desk, 'F9', 'workspace', 'F5')
            verify_overview(desk, 'F10', 'application', 'u')

        path.write_text(json.dumps(LEGACY))
        with desktop('legacy-record') as desk:
            assert state(desk)['bindings']==dict(LEGACY, workspace_overview='F9', application_overview='F10')
            assert not state(desk)['read_failed'] and json.loads(path.read_text())==LEGACY
            notes = wait(lambda: desk.window('org.luma.Probe'), 'legacy session Notes window')
            desk.click(notes, dict(x=100, y=180, width=0, height=0))
            wait(lambda: desk.window('org.luma.Probe')['active'], 'Notes is the front application')
            verify_overview(desk, 'F9', 'workspace')
            verify_overview(desk, 'F10', 'application')
            check('legacy profiles preserve customized bindings and get both default overview chords')

        if not args.remote_input:
            invalid = json.dumps(dict(DEFAULTS, show_desktop='l'))
            path.write_text(invalid)
            with desktop('invalid-record') as desk:
                show_page(desk)
                assert state(desk)['read_failed'] and state(desk)['bindings']==DEFAULTS
                wait(lambda: 'defaults are active' in panel(desk)['message'], 'invalid stored shortcuts are explained')
                assert path.read_text()==invalid
                click(desk,'apply')
                wait(lambda: panel(desk)['storage']=='saved' and not state(desk)['read_failed'],
                     'profile is repaired by applying the defaults')
                assert json.loads(path.read_text())==DEFAULTS
                check('an invalid profile starts with the defaults and can be repaired explicitly')

        assert tuple(map(path_identity,reference))==original
        check('private sessions exit without touching the reference display')
        result['passed']=True
    except Exception:
        result['error']=traceback.format_exc()
        print(result['error'],flush=True)
    (base/'result.json').write_text(json.dumps(result,indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__=='__main__':
    raise SystemExit(main())
