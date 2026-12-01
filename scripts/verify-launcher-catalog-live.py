#!/usr/bin/env python3
"""Observe real application directory changes without reopening the Launcher."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import time

from application_model import install_fixture_entry
from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
IDENTITY = 'nested-live.desktop'
APP_ID = 'org.luma.LauncherProbe'
QUERY = 'Livecatalog Sentinel'
CHANGED_FEEDBACK = 'The application list changed. Choose from the updated results.'

spec = importlib.util.spec_from_file_location('session_validation', ROOT/'scripts/verify-session-profile.py')
helpers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)


def exercise(desk, process, external, record, evidence):
    run = desk.run
    system_entry = external/'applications/nested/live.desktop'
    user_entry = run/'data/applications'/IDENTITY
    editor = ROOT/'tests/clients/launcher_probe.py'
    python = ROOT/'.local/venv/bin/python'

    def shell():
        return helpers.read(run/'shell-state.json')

    def install(destination, name, marker, *, hidden=False):
        fixture = install_fixture_entry(run/'fixtures', 'source.desktop', name, [python, editor, marker],
                                        visible=True, app_ids=[APP_ID])
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix('.tmp')
        temporary.write_bytes(fixture.read_bytes() + (b'Hidden=true\n' if hidden else b''))
        temporary.replace(destination)

    def result(titles, description):
        def observed():
            view = shell()
            rows = view.get('filtered_catalog', [])
            return view if (view.get('catalog_popup_visible') and view.get('catalog_query') == QUERY
                            and [row['name'] for row in rows] == titles) else None

        view = wait(observed, description, 5)
        assert all(row['desktop_id'] == IDENTITY for row in view['filtered_catalog'])
        return view['filtered_catalog']

    def open_launcher():
        desk.send('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L')
        wait(lambda: shell().get('switcher_ui', {}).get('dock_focus') == 'launcher', 'trusted keyboard Launcher entry')
        desk.send('key', 'space')
        wait(lambda: shell().get('switcher_ui', {}).get('catalog_popup_native_focused'), 'real search popup focus')

    wait(lambda: shell().get('application_service_ready'), 'ready application directory')
    open_launcher()
    desk.send('type', '--clearmodifiers', QUERY)
    result([], 'the original search returns no applications')

    install(system_entry, QUERY + ' System', 'original')
    row, = result([QUERY + ' System'], 'the open search discovers a new nested XDG root')
    record('a new nested XDG root appears in the current query')

    install(user_entry, QUERY + ' User', 'override')
    override, = result([QUERY + ' User'], 'higher-priority entry appears in place')
    assert row['id'] == override['id']
    install(user_entry, QUERY + ' Hidden', 'hidden', hidden=True)
    result([], 'Hidden masks the system entry')
    user_entry.unlink()
    original, = result([QUERY + ' System'], 'removing the override restores the system entry')
    assert row['id'] == original['id']
    record('override, Hidden and fallback update in the same search with stable application identity')

    desk.send('keydown', 'Return')
    wait(lambda: shell().get('launch_actions', {}).get('presses') == 1, 'real held Return captures the original result')
    try:
        install(system_entry, QUERY + ' Replacement', 'replacement')
        replacement, = result([QUERY + ' Replacement'], 'atomic replacement appears before key release')
        assert replacement['entry_fingerprint'] != original['entry_fingerprint']
        assert replacement['id'] == original['id']
    finally:
        desk.send('keyup', 'Return')
    wait(lambda: shell()['launch_actions']['presses'] == 0, 'original gesture is revoked')
    assert not helpers.read(run/'application-service-state.json')['launches']
    record('a held Enter cannot launch a result replaced before release')

    outside = external/'retired-applications'
    (external/'applications').rename(outside)
    result([], 'renamed-away applications directory removes its results')
    install(system_entry, QUERY + ' Returned', 'new-directory')
    result([QUERY + ' Returned'], 'a replacement applications directory is watched')
    with system_entry.open('a') as destination:
        destination.write('Comment=updated in place\n')
    wait(lambda: any(row.get('comment') == 'updated in place' for row in shell().get('filtered_catalog', [])),
         'in-place metadata change arrives while the search is open')
    record('directory replacement and in-place file edits both update the same popup')

    visible, = result([QUERY + ' Returned'], 'the current entry is visible before replacement')
    # Keep Shell and real input running while preventing the private session's
    # application service from publishing the replacement before Enter.
    process.send_signal(signal.SIGSTOP)
    try:
        status = Path('/proc', str(process.pid), 'stat')
        wait(lambda: status.read_text().rsplit(') ', 1)[1].split()[0] == 'T',
             'the private application service is paused', 3)
        install(system_entry, QUERY + ' Updated', 'after-retry')
        desk.send('key', 'Return')
        def preparing():
            state = shell()
            action = state['launch_actions']
            if action['preparing'] == 1 and action['last']['desktop_id'] == IDENTITY:
                return state['filtered_catalog'][0]['entry_fingerprint']
        evidence['selected_fingerprint'] = wait(preparing, 'Enter prepares the old visible entry', 3)
        assert evidence['selected_fingerprint'] == visible['entry_fingerprint']
    finally:
        process.send_signal(signal.SIGCONT)

    updated, = result([QUERY + ' Updated'], 'the changed entry is published without reopening')
    evidence['updated_fingerprint'] = updated['entry_fingerprint']
    assert evidence['updated_fingerprint'] != evidence['selected_fingerprint']
    evidence['feedback'] = wait(lambda: shell()['switcher_ui']['catalog_actions']['error'],
                                'visible feedback for the stale Enter')
    evidence['launches_before_retry'] = len(helpers.read(run/'application-service-state.json')['launches'])
    assert evidence['launches_before_retry'] == 0
    assert evidence['feedback'] == CHANGED_FEEDBACK, evidence
    record('a stale Enter shows how to retry without launching either entry')

    desk.send('key', 'Return')
    window = wait(lambda: desk.window(APP_ID), 'a fresh Enter launches the currently listed application')
    launch, = helpers.read(run/'application-service-state.json')['launches']
    assert launch['desktop_id'] == IDENTITY and window['pid'] == launch['pid']
    probe = run/'applications'/launch['instance']/'probe.json'
    assert helpers.read(probe)['argv'] == ['after-retry']
    evidence['fresh_launch_window'] = window['id']
    record('fresh input launches only the current result after empty-to-populated recovery')

    other = 'second-live.desktop'
    install(external/'applications'/other, QUERY+' Z Choice', 'kept-selection')
    wait(lambda: not shell().get('catalog_popup_visible'), 'first successful launch closes the popup')
    open_launcher()
    wait(lambda: len(shell().get('filtered_catalog', [])) == 2, 'the unchanged query now shows both entries')
    desk.send('key', 'Down', 'key', 'End')

    def selected_other():
        view = shell()
        ui = view.get('switcher_ui', {})
        actions = ui.get('catalog_actions', {})
        return (view.get('catalog_query') == QUERY and ui.get('catalog_popup_native_focused')
                and actions.get('result_desktop_id') == other and actions.get('result_in_view')
                and actions.get('opening'))

    prior = wait(selected_other, 'the second application becomes the selected result')
    desk.send('key', 'Escape')
    wait(lambda: not shell().get('catalog_popup_visible'), 'close the menu without launching the selected result')
    if desk.state()['dock_keyboard']['active']:
        desk.send('key', 'Escape')
        wait(lambda: not desk.state()['dock_keyboard']['active'], 'restore the original application focus')
    assert len(helpers.read(run/'application-service-state.json')['launches']) == 1
    open_launcher()
    after = wait(selected_other, 'reopening Launcher restores the query and selected result')
    assert after != prior
    desk.send('key', 'Return')
    second = wait(lambda: next((item for item in helpers.read(run/'application-service-state.json').get('launches', [])
                               if item['desktop_id'] == other and item['state'] == 'running'), None),
                  'a fresh Enter launches the previously selected second application')
    probe = run/'applications'/second['instance']/'probe.json'
    wait(lambda: helpers.read(probe).get('argv') == ['kept-selection'], 'the real process receives the second entry arguments')
    record('Launcher retains its query and exact selected result across a new popup opening')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'launcher-catalog-live-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    external = base/'new-system-root/share'
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    source_paths = (str(Path(__file__).relative_to(ROOT)), 'scripts/application_catalog_watch.py',
                    'scripts/desktop_catalog.py', 'scripts/application_service.py', 'shell/Shell.qml',
                    'shell/main.py', 'scripts/verify-session-profile.py', 'scripts/validation_remote.py')
    output = dict(passed=False, checks=[], stale_activation={},
                  input_mode='authenticated RFB' if args.remote_input else 'native XTEST',
                  source_sha256={name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest()
                                 for name in source_paths if (ROOT/name).is_file()})

    def record(name):
        output['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    product, bundle, launch = ROOT, None, helpers.launch
    if args.installed_bundle:
        product, bundle, launch = helpers.installed_launch(*args.installed_bundle)
        output['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
    try:
        with launch(run, home, None, remote=args.remote_input, demo=False,
                            extra_env={'XDG_DATA_DIRS': str(external)},
                            extra_args=('--profile', bundle['profile'] if bundle else args.profile)) as (process, session):
            output['running_core_sha256'] = session['compositor_build']['sha256']
            if bundle:
                assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(helpers.Desktop(run, session, control, remote), process, external, record,
                             output['stale_activation'])
                finally:
                    if remote:
                        remote.close(control)
        assert [path_identity(path) for path in references] == before
        record('the isolated session cleans up and leaves the reference display intact')
        output['passed'] = True
    except Exception as error:
        output['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(output, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
