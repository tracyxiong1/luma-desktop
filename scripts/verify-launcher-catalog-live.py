#!/usr/bin/env python3
"""Observe real application directory changes without reopening the Launcher."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import time

from application_model import install_fixture_entry
from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
IDENTITY = 'nested-live.desktop'
APP_ID = 'org.luma.LauncherProbe'
QUERY = 'Livecatalog Sentinel'

spec = importlib.util.spec_from_file_location('session_validation', ROOT/'scripts/verify-session-profile.py')
helpers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)


def exercise(desk, external, record):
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

    wait(lambda: shell().get('application_service_ready'), 'ready application directory')
    desk.send('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L')
    wait(lambda: shell().get('switcher_ui', {}).get('dock_focus') == 'launcher', 'trusted keyboard Launcher entry')
    desk.send('key', 'space')
    wait(lambda: shell().get('switcher_ui', {}).get('catalog_popup_native_focused'), 'real search popup focus')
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

    desk.send('key', 'Return')
    window = wait(lambda: desk.window(APP_ID), 'a fresh Enter launches the currently listed application')
    launch, = helpers.read(run/'application-service-state.json')['launches']
    assert launch['desktop_id'] == IDENTITY and window['pid'] == launch['pid']
    probe = run/'applications'/launch['instance']/'probe.json'
    assert helpers.read(probe)['argv'] == ['new-directory']
    record('fresh input launches only the current result after empty-to-populated recovery')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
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
    output = dict(passed=False, checks=[], input_mode='authenticated RFB' if args.remote_input else 'native XTEST',
                  source_sha256={name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest()
                                 for name in source_paths if (ROOT/name).is_file()})

    def record(name):
        output['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        with helpers.launch(run, home, None, remote=args.remote_input, demo=False,
                            extra_env={'XDG_DATA_DIRS': str(external)}) as (_, session):
            output['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(helpers.Desktop(run, session, control, remote), external, record)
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
