#!/usr/bin/env python3
"""Keep ordinary Wayland windows with Shell titles out of the real panel set."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import runpy
import tempfile

from control_client import ControlClient
from validation import DesktopTarget, record_bundle_seal, source_digests, verification_root, wait
from validation_dock import focus_dock
from validation_launch import launch_fifo_fixture
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
HEADLESS = runpy.run_path(str(ROOT/'scripts/verify-headless.py'))
TITLES = (
    'Luma Desktop Background', 'Luma Desktop Items',
    'Luma Menu Bar', 'Luma Overview', 'Luma Switcher Preview', 'Luma Work Rail Status',
    'Luma Notification', 'Luma Screen Sharing', 'Luma Screen Keyboard', 'Luma Open With',
    'Luma Desktop Open With', 'Luma Search Open With', 'Luma', 'Luma Dock',
)
PANELS = {'menu_bar': 'panel', 'wallpaper': 'background', 'dock': 'shell'}


def real_panels(windows, pid):
    panels = {}
    for window in windows:
        name = window['shell_panel']
        if not name:
            continue
        assert window['pid'] == pid and window['backend'] == 'wayland', window['id']
        if name in PANELS and window['mapped'] and window['buffer']:
            assert name not in panels and window['role'] == PANELS[name], name
            panels[name] = window['id']
    return panels if panels.keys() == PANELS.keys() else None


def exercise(product, control, run, session, result):
    shell = session['shell_pid']
    original = wait(lambda: real_panels(control.state()['state']['windows'], shell),
                    'the real Dock, menu bar and wallpaper are mapped')
    initial, = control.state()['state']['outputs']
    wallpaper = 'Luma Desktop Background: ' + initial['name']
    titles = TITLES + (wallpaper, wallpaper + '-disconnected')
    with ExitStack() as stack:
        remote = RemoteInput(session, run, control)
        stack.callback(remote.close, control)

        def open_launcher():
            focus_dock(control, lambda: HEADLESS['SESSION']['read'](run/'shell-state.json'),
                       remote.input, lambda: 'launcher', reuse_entry=True)
            remote.input('key', 'space')

        fixture = launch_fifo_fixture(
            control, session, run, remote.input, open_launcher=open_launcher,
            desktop_id='org.luma.SwitcherBudget.desktop', name='Panel Title Probe',
            argv=[product/'.local/venv/bin/python', ROOT/'tests/clients/switcher_budget.py', *titles],
            app_ids=['org.luma.SwitcherBudget'],
            environment={'LUMA_SWITCHER_BUDGET_LOG': run/'applications.json',
                         'LUMA_SWITCHER_BUDGET_WINDOWS': len(titles)})
        stack.callback(fixture.close)
        stack.callback(fixture.wait)
        stack.callback(fixture.terminate)
        assert fixture.pid != shell

        def ready():
            state = control.state()['state']
            windows = state['windows']
            apps = [w for w in windows if w['pid'] == fixture.pid and w['mapped'] and w['buffer']]
            if len(apps) == len(titles) and all(w['visible'] and not w['layout_pending'] for w in apps):
                return state, apps

        state, apps = wait(ready, 'all application windows with matching titles are visible')
        windows = state['windows']
        output, = state['outputs']
        assert output['name'] == initial['name']
        result['output'] = output['name']
        result['arrange_output'] = {w['title']: w['arrange_output'] for w in apps}
        result['transferable'] = [w['id'] for w in windows if w['can_move_to_other_display']]
        assert all(w['can_center'] and w['arrange_output'] == output['name'] for w in apps)
        assert not result['transferable']
        result['applications'] = {w['title']: [w['backend'], w['role'], w['shell_panel']] for w in apps}
        result['visible_windows'] = {w['title']: w['id'] for w in apps}
        assert len({w['id'] for w in apps}) == len(titles)
        assert result['applications'] == {title: ['wayland', 'application', None] for title in titles}
        assert real_panels(windows, shell) == original
        result['panels'] = original
    wait(lambda: not any(w['pid'] == fixture.pid for w in control.state()['state']['windows']),
         'all probe windows retire')
    assert real_panels(control.state()['state']['windows'], shell) == original


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    target = DesktopTarget(HEADLESS['SESSION'], args.installed_bundle)
    base = Path(tempfile.mkdtemp(prefix='panel-roles-', dir=verification_root(ROOT)))
    print(base, flush=True)
    run, home = base/'live', base/'home'
    home.mkdir(mode=0o700)
    result = dict(passed=False)
    profile = target.manifest['profile'] if target.manifest else args.profile
    try:
        runtime = ['scripts/run-session.py', 'crates/luma-compositor/src/control.rs',
                   'crates/luma-compositor/src/window_layout.rs']
        for source in ('control/shell_panel.rs', 'shell_panel.rs'):
            panels = 'crates/luma-compositor/src/'+source
            if (target.root/panels).is_file():
                runtime.append(panels)
        result['sources'] = source_digests(ROOT, target.root,
            drivers=('scripts/verify-shell-panel-roles.py', 'scripts/verify-headless.py',
                     'scripts/validation.py', 'scripts/validation_dock.py',
                     'scripts/validation_launch.py', 'scripts/validation_remote.py', 'scripts/verify-session-profile.py',
                     'tests/clients/switcher_budget.py', 'tests/clients/stdin_fixture.py'),
            runtime=runtime)
        flags = ['--headless', '--profile', profile]
        with target.launch(run, home, None, remote=True, extra_args=flags) as (process, session):
            with ControlClient(session['runtime']) as control:
                result['backend'] = HEADLESS['check_backend'](run, session, control)
                result['compositor'] = session['compositor_build']
                exercise(target.root, control, run, session, result)
        assert process.returncode == 0 and not (run/'remote-url').exists()
        result['passed'] = True
    finally:
        if target.manifest:
            result['bundle'] = {key: target.manifest[key] for key in ('name', 'commit', 'profile', 'payload')}
            record_bundle_seal(result, *args.installed_bundle, target.root, target.manifest)
        (base/'result.json').write_text(json.dumps(result, indent=2) + '\n')
    if not result['passed']:
        raise SystemExit(result.get('seal_error', 'Installed bundle changed during verification'))
    print(f"{len(result['applications'])} matching titles kept ordinary application roles")


if __name__ == '__main__':
    main()
