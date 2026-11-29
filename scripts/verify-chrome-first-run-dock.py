#!/usr/bin/env python3
"""Check the stock Google Chrome first-run window through the actual Luma Dock."""
import argparse
import base64
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import traceback

from control_client import ControlClient
from releasectl import Releases
from validation import wait
from validation_dock import activate_window
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
DESKTOP_ID = 'google-chrome.desktop'


def exercise(desk, result):
    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    def snapshot():
        state = desk.state()
        window = next((window for window in state['windows'] if window['role'] == 'application'
                       and window['backend'] == 'wayland' and window['mapped'] and window['active']
                       and window['app_id'] == '' and window.get('launch_instance_generation')), None)
        if window is None:
            return None
        diagnostic = shell()
        dock = next((row for row in diagnostic.get('dock_applications', [])
                     if window['id'] in row['window_ids']), None)
        catalog = next((row for row in diagnostic.get('application_catalog', [])
                        if row['desktop_id'] == DESKTOP_ID), None)
        launches = SESSION['read'](desk.run/'application-service-state.json').get('launches', [])
        launch = next((row for row in launches if row['desktop_id'] == DESKTOP_ID and row['pid'] == window['pid']
                       and row['instance_generation'] == window['launch_instance_generation']), None)
        if not dock or not catalog or not launch:
            return None
        return window, dock, catalog, launch

    notes = wait(lambda: desk.window('org.luma.Probe'), 'Notes is visible')
    desk.request_app(DESKTOP_ID)
    window, dock, catalog, launch = wait(snapshot, 'the real Chrome setup dialog appears in the Dock', 20)
    result['window'] = {key: window[key] for key in ('id', 'title', 'backend', 'app_id', 'launch_instance_generation')}
    result['dock'] = {key: dock[key] for key in ('id', 'name', 'desktop_id', 'identity_source', 'icon_url',
                                             'entry_fingerprint', 'desktop_actions', 'window_ids')}
    assert window['title'].startswith('Google Chrome') and window['title'] != launch['name'], result['window']
    assert dock['name'] == launch['name'] and catalog.get('icon'), (result['dock'], catalog)
    icon_key = base64.urlsafe_b64encode(catalog['icon'].encode()).decode().rstrip('=')
    assert dock['icon_url'] == f'image://application-icons/{icon_key}', result['dock']
    assert dock['identity_source'] == 'window' and dock['desktop_id'] is None
    assert not dock['entry_fingerprint'] and not dock['desktop_actions']
    result['checks'].append('the anonymous setup dialog has the launch name and icon, with its own window identity')

    activate_window(desk.control, desk.run, notes['id'], desk.send)
    result['reactivation'] = activate_window(desk.control, desk.run, window['id'], desk.send)
    result['reactivation']['input'] = result['input']
    current, row, _, _ = wait(snapshot, 'the same Chrome dialog regains focus through the Dock')
    assert (current['id'], row['id'], row['name']) == (window['id'], dock['id'], dock['name'])
    result['checks'].append('the displayed Chrome item returns to the original setup window')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--report-dir', type=Path, required=True)
    args = parser.parse_args()
    run = args.report_dir.resolve()
    run.mkdir(mode=0o700)
    product, launcher = ROOT, None
    result = {'passed': False, 'checks': [], 'input': 'authenticated RFB' if args.remote_input else 'native XTEST'}
    if args.installed_bundle:
        path, name = args.installed_bundle
        store = Releases(Path(path))
        product, bundle = store.validate(name)
        launcher = [sys.executable, str(ROOT/'scripts/releasectl.py'), '--store', str(store.store),
                    'launch', '--bundle', name, '--']
        result['bundle'] = {'name': name, 'commit': bundle['commit']}
    result['shell_sha256'] = hashlib.sha256((product/'shell/main.py').read_bytes()).hexdigest()
    try:
        result['chrome'] = subprocess.check_output(['/usr/bin/google-chrome-stable', '--version'],
                                                    text=True, timeout=5).strip()
        with tempfile.TemporaryDirectory(prefix='luma-chrome-first-run-') as temporary:
            home = Path(temporary)
            env = {'CHROME_CONFIG_HOME': str(home/'config'), 'CHROME_USER_DATA_DIR': str(home/'chrome')}
            with SESSION['launch'](run/'live', home, None, remote=args.remote_input, extra_env=env,
                                   extra_args=('--profile', 'release') if launcher is None else (),
                                   session_root=product, launcher=launcher) as (_, session), ExitStack() as stack:
                control = stack.enter_context(ControlClient(session['runtime']))
                remote = RemoteInput(session, run/'live', control) if args.remote_input else None
                if remote:
                    stack.callback(remote.close, control)
                exercise(SESSION['Desktop'](run/'live', session, control, remote), result)
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        raise
    finally:
        (run/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(run, flush=True)


if __name__ == '__main__':
    main()
