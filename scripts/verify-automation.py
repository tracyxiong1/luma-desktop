#!/usr/bin/env python3
"""Exercise reviewed desktop plans through the real Launcher input path."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import tempfile
import time

from capture import capture
from control_client import ControlClient
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
HELPERS = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def exercise(desk, record, short_output=None):
    send = desk.send

    def shell():
        return HELPERS['read'](desk.run/'shell-state.json')

    def state():
        return desk.state()['workspaces']

    def ui():
        return shell().get('switcher_ui', {}).get('catalog_actions', {})

    def panel(name):
        return next((window for window in desk.state()['windows']
                     if window.get('shell_panel') == name and window['visible']), None)

    def open_launcher():
        if not shell().get('catalog_popup_visible'):
            box = wait(lambda: shell().get('switcher_ui', {}).get('buttons', {}).get('launcher'),
                       'real Launcher button')
            desk.click(wait(lambda: panel('dock'), 'real Dock'), box)
        wait(lambda: shell()['catalog_popup_visible'] and ui()['search_focused']
             and shell()['switcher_ui']['catalog_popup_native_focused'], 'Launcher search focus')

    def plan(status, steps, applied=0):
        def matching():
            view = shell().get('automation', {})
            return view if (view.get('status') == status and view['applied'] == applied
                            and [step['status'] for step in view['steps']] == steps) else None

        return wait(matching, f'plan {status}, {steps}, {applied} applied')

    def edit(text):
        open_launcher()
        send('key', 'ctrl+a', 'BackSpace')
        send('type', '--clearmodifiers', '--', '>> ' + text)
        wait(lambda: shell()['catalog_query'] == '>>', 'automation entry mode')

    def draft(*names):
        return wait(lambda: (view if (view := shell()['automation'])['status'] == 'draft'
                             and [row['name'] for row in view['steps']] == list(names) else None),
                    f'exact draft {names}')

    def launcher_click(name):
        box = wait(lambda: (geometry if (geometry := ui().get(name))
                            and geometry['visible'] and geometry['enabled'] else None), f'Launcher {name} control')
        desk.click(wait(lambda: panel('dock'), 'parent Dock'), box)

    def screenshot(name):
        time.sleep(.25)
        capture(desk.session['display'], desk.session['xauthority'], desk.run/(name+'.png'),
                desk.session['host_window'])

    def review(*statuses):
        send('key', 'Tab')
        wait(lambda: ui().get('review_focused'), 'native Review plan button focus')
        send('key', 'space')
        plan('ready', list(statuses))

    def step(operation, destination='', *, click=False):
        open_launcher()
        wait(lambda: ui().get('result', {}).get('visible') if ui().get('result') else False,
             'visible next step')
        previous = (shell()['system_actions']['last'] or {}).get('action_id')
        if click:
            launcher_click('result')
        else:
            send('key', 'Return')

        def accepted():
            reply = shell()['system_actions']['last'] or {}
            return (reply if reply.get('event') == 'reply' and reply.get('action_id') != previous
                    and reply.get('consumed') is True and reply.get('action_state') == 'applied'
                    and reply['action']['operation'] == operation
                    and reply['action'].get('workspace', '') == destination else None)

        return wait(accepted, f'actual accepted gesture for {operation}')

    notes = wait(lambda: desk.window('org.luma.Probe'), 'existing Notes window')
    if short_output is not None:
        output_size = (640, 480) if desk.remote else (320, 240)
        short_output['output'] = list(output_size)

        def resize(size):
            width, height = size
            if desk.remote:
                desk.remote.configure_output(width, height, 1)
            else:
                send('windowsize', '--sync', desk.session['host_window'], width, height)

            def presented():
                output, = desk.state()['outputs']
                return ((output['width'], output['height']) == size
                        and output['configuration_id'] == output['presented_configuration_id']
                        and shell().get('top_panel', {}).get('width') == width)

            wait(presented, f'the private output presents {size}')

        def in_popup(name, label, opening):
            def current():
                view = ui()
                box = view.get(name)
                popup = desk.control.request('metrics')['shell_popup_geometry']
                tray = panel('dock')
                if not (popup and tray and box and box['visible'] and box['enabled']
                        and view.get('opening') == opening):
                    return None
                x, y = tray['x'] + box['x'], tray['y'] + box['y']
                width = desk.state()['outputs'][0]['width']
                short_output[label] = dict(control=box, popup=popup, absolute=dict(x=x, y=y))
                if (popup['height'] == min(484, tray['y'] - 36)
                        and 0 <= popup['x'] < popup['x'] + popup['width'] <= width
                        and 28 <= popup['y'] < popup['y'] + popup['height'] <= tray['y']
                        and popup['x'] <= x < x + box['width'] <= popup['x'] + popup['width']
                        and popup['y'] <= y < y + box['height'] <= popup['y'] + popup['height']
                        and (name != 'result' or view['result_in_view'])):
                    return box

            return wait(current, f'{name} is fully visible inside the same plan popup')

        def preview_contains(index, label):
            def current():
                preview = ui().get('plan_preview')
                if preview and index in preview['visible_steps']:
                    short_output[label] = preview
                    return preview

            return wait(current, f'preview row {index + 1} is fully visible')

        resize((1280, 800))
        edit('switch to desktop 4 then switch to desktop 1 then show desktop then restore windows'
             ' then switch to desktop 7 then switch to desktop 1')
        draft('Switch to Desktop 4', 'Switch to Desktop 1', 'Show Desktop',
              'Restore Windows', 'Switch to Desktop 7', 'Switch to Desktop 1')
        opening = ui()['opening']
        in_popup('review', 'review_wide', opening)
        resize(output_size)
        in_popup('review', 'review_short', opening)
        review('Next', *(['Pending'] * 5))
        in_popup('result', 'first_action', opening)
        in_popup('cancel_plan', 'first_cancel', opening)
        record('a six-step plan keeps Review, Run step and Cancel inside the resized popup')

        preview_contains(0, 'preview_start')
        send('key', *(['Page_Down'] * 6))
        preview_contains(5, 'preview_end')
        send('key', *(['Page_Up'] * 6))
        preview_contains(0, 'preview_return')
        assert ui()['search_focused'] and ui()['opening'] == opening and state()['active'] == '1'
        record('paging the preview from the search field reaches the last and first steps without running them')
        if not desk.remote:
            screenshot('short-reviewed-plan')

        step('switch', '4', click=True)
        plan('ready', ['Applied', 'Next'] + ['Pending'] * 4, 1)
        wait(lambda: state()['active'] == '4' and not shell()['catalog_popup_visible'],
             'resized plan executes only its first individually confirmed step')
        open_launcher()
        opening = ui()['opening']
        preview_contains(1, 'preview_next')
        in_popup('result', 'next_action', opening)
        resize((1280, 800))
        resize(output_size)
        in_popup('result', 'next_action_after_resize', opening)
        preview_contains(1, 'preview_after_resize')
        in_popup('cancel_plan', 'next_cancel', opening)
        launcher_click('cancel_plan')
        plan('canceled', ['Applied'] + ['Canceled'] * 5, 1)
        preview_contains(0, 'preview_canceled_applied')
        send('key', 'Return')
        assert state()['active'] == '4' and not shell()['filtered_catalog']
        if not desk.remote:
            screenshot('short-canceled-plan')
        record('resizing preserves the next step and cancel leaves the applied workspace switch intact')
        return

    prev = shell()['system_actions']['last']
    edit('show desktop then run an unknown command')
    wait(lambda: shell()['automation']['summary'] == 'Step 2 could not be interpreted.', 'invalid draft feedback')
    send('key', 'Return')
    assert not shell()['filtered_catalog'] and shell()['system_actions']['last'] == prev
    assert not state()['desktop_shown']
    record('an unsupported instruction invalidates the whole draft and submits nothing')

    edit('show desktop then switch to desktop 99')
    view = draft('Show Desktop', 'Switch to Desktop 99')
    assert not view['canReview'] and 'Desktop 99 is unavailable' in view['summary']
    edit('show desktop, then restore windows')
    draft('Show Desktop', 'Restore Windows')
    send('key', 'Return')
    assert shell()['system_actions']['last'] == prev and not state()['desktop_shown']
    record('fixing the draft updates both reviewed steps and preview alone cannot change the desktop')

    review('Next', 'Pending')
    assert not state()['desktop_shown']
    send('keydown', 'Return')
    try:
        wait(lambda: shell()['system_actions']['pending'] == 1, 'original real key press')
        edit('switch to desktop 4 then switch to desktop 1')
        draft('Switch to Desktop 4', 'Switch to Desktop 1')
        wait(lambda: shell()['system_actions']['pending'] == 0, 'draft edit invalidates the original press')
    finally:
        send('keyup', 'Return')
    assert not state()['desktop_shown'] and state()['active'] == '1'
    record('editing while confirmation is held invalidates its original gesture and review')

    screenshot('editable-draft')
    launcher_click('review')
    plan('ready', ['Next', 'Pending'])
    screenshot('reviewed-plan')
    step('switch', '4', click=True)
    plan('ready', ['Applied', 'Next'], 1)
    wait(lambda: state()['active'] == '4' and not shell()['catalog_popup_visible'],
         'first confirmation switches only to its selected workspace')
    step('switch', '1')
    plan('completed', ['Applied', 'Applied'], 2)
    wait(lambda: state()['active'] == '1' and not shell()['catalog_popup_visible'],
         'fresh confirmation applies the second step')
    assert desk.window('org.luma.Probe')['id'] == notes['id']
    record('two pointer and keyboard confirmations apply exactly two independently authorized workspace switches')

    edit('show desktop then restore windows')
    draft('Show Desktop', 'Restore Windows')
    review('Next', 'Pending')
    step('show_desktop')
    plan('ready', ['Applied', 'Next'], 1)
    wait(lambda: state()['desktop_shown'] and not shell()['catalog_popup_visible'], 'original desktop gets shown')
    open_launcher()
    launcher_click('cancel_plan')
    plan('canceled', ['Applied', 'Canceled'], 1)
    send('key', 'Return')
    assert state()['desktop_shown'] and not shell()['filtered_catalog']
    send('key', 'Escape', 'Super_L+d')
    wait(lambda: not state()['desktop_shown'] and not shell()['catalog_popup_visible']
         and not desk.control.request('metrics')['shell_popup_geometry'],
         'normal Show Desktop shortcut restores windows and the previous Launcher closes')
    record('canceling the remaining work preserves the applied step and removes execution controls')

    edit('switch to desktop 4 then switch to desktop 7 then restore windows')
    draft('Switch to Desktop 4', 'Switch to Desktop 7', 'Restore Windows')
    review('Next', 'Pending', 'Pending')
    step('switch', '4')
    plan('ready', ['Applied', 'Next', 'Pending'], 1)
    wait(lambda: state()['active'] == '4' and not shell()['catalog_popup_visible'], 'first desktop switch applies')

    def choose_desktop_action(label):
        top = wait(lambda: shell().get('top_panel', {}).get('desktop_button'), 'real Desktops button')
        desk.click(wait(lambda: panel('menu_bar'), 'native menu bar'), top)
        box = wait(lambda: next((row['geometry'] for row in shell()['top_panel']['menu']['actions']
                                 if shell()['top_panel']['menu']['native_focused'] and row['name'] == label
                                 and row['visible'] and row['enabled']), None), label)
        desk.click(wait(lambda: panel('menu_bar'), 'menu bar popup owner'), box)

    choose_desktop_action('Switch to Desktop 7')
    wait(lambda: state()['active'] == '7', 'third workspace becomes active')
    choose_desktop_action('Close current Desktop')
    wait(lambda: all(row['id'] != '7' for row in state()['entries']), 'desktop 7 has been closed')
    view = plan('failed', ['Applied', 'Failed', 'Not run'], 1)
    assert 'Desktop 7 was closed.' in view['summary']
    open_launcher()
    prev = shell()['system_actions']['last']
    send('key', 'Return')
    assert shell()['system_actions']['last'] == prev and not shell()['filtered_catalog']
    record('closing the next target marks the partly completed plan failed and leaves later work unexecuted')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--short-output', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='automation-', dir=ROOT/'.local/verification'))
    home, run, profile = base/'home', base/'session', base/'profile'
    home.mkdir(mode=0o700)
    storage = SessionProfile(profile)
    (profile/'state/workspaces.json').write_text(json.dumps({'version': 1, 'ids': [1, 4, 7], 'active': 1, 'next': 8}))
    storage.close()
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]
    paths = [Path(__file__).resolve(), *(ROOT/'shell'/name for name in
             ('automation.py', 'system_actions.py', 'main.py', 'Shell.qml', 'workspace_actions.py',
              'launch_owners.py', 'switcher_actions.py', 'catalog_search.py')),
             ROOT/'crates/luma-compositor/src/shell_actions.rs', ROOT/'crates/luma-compositor/src/workspaces.rs']
    result = dict(passed=False, remote=args.remote_input, checks=[],
                  short_output={} if args.short_output else None, source_sha256={
        str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths})

    def record(check):
        result['checks'].append(check)
        print(check, flush=True)

    try:
        product, bundle, launch = ROOT, None, HELPERS['launch']
        if args.installed_bundle:
            product, bundle, launch = HELPERS['installed_launch'](*args.installed_bundle)
            result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
        flags = ('--profile', bundle['profile'] if bundle else args.profile)
        with launch(run, home, profile, remote=args.remote_input, extra_args=flags) as (process, session):
            if bundle:
                assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                    product/'target'/bundle['profile']/'luma-compositor')
            result['compositor_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(HELPERS['Desktop'](run, session, control, remote), record, result['short_output'])
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0 and [path_identity(path) for path in refs] == before
        record('the real isolated session retires with the reference display untouched')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
