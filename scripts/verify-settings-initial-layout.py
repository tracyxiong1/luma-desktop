#!/usr/bin/env python3
"""Exercise Settings startup with and without a work-area snapshot."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import tempfile
import traceback

from application_model import install_fixture_entry
from control_client import ControlClient
from desktop_catalog import read_entry
from validation import wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
APP_ID = 'org.luma.Settings'
DESKTOP_ID = APP_ID + '.desktop'


def delay_settings_connection(run, hold):
    wrapper = run/'settings-layout-fixture.py'
    wrapper.write_text(f"""
from pathlib import Path
import sys

sys.path.insert(0, {str(ROOT/'settings')!r})
from main import Displays, QTimer, main

hold = Path({str(hold)!r})
original_connect = Displays.connect

def connect(self):
    if not hold.exists():
        if hasattr(self, '_layout_fixture'):
            self._layout_fixture.stop()
        original_connect(self)
        return
    if not hasattr(self, '_layout_fixture'):
        hold.with_suffix('.observed').touch()
        self._layout_fixture = QTimer(self)
        self._layout_fixture.timeout.connect(self.connect)
        self._layout_fixture.start(10)

Displays.connect = connect
raise SystemExit(main())
""")
    data = run/'data'
    entry = data/'applications'/DESKTOP_ID
    argv = read_entry(DESKTOP_ID, entry, {}).argv({})
    argv[argv.index(str(ROOT/'settings/main.py'))] = str(wrapper)
    install_fixture_entry(data, DESKTOP_ID, 'System Settings', argv,
                          visible=True, app_ids=[APP_ID])


def exercise(desk, remote, result, record):
    if remote:
        reply = remote.configure_output(640, 480, 1.5)
    else:
        reply = desk.control.request('configure_output', width=640, height=480, scale=1.5)
    assert reply['status'] == 'accepted', reply
    output = wait(lambda: o if (o := desk.state()['outputs'][0])['configuration_id'] == reply['configuration_id']
                  and o['pending_configuration_id'] is None and o['presented_configuration_id'] == reply['configuration_id']
                  else None, 'the narrow output is presented')
    area = output['work_area']
    result['work_area'] = area
    hold = desk.run/'settings-layout.hold'
    delay_settings_connection(desk.run, hold)

    def view():
        return SESSION['read'](desk.run/'display-settings.json')

    def shown(label, width, height):
        mapped = desk.open_app('System Settings', APP_ID)
        wait(lambda: mapped['id'] in desk.control.request('metrics')['presented_windows'],
             'the original Settings buffer is presented')
        observed = desk.window(APP_ID)
        result[label] = {k:observed[k] for k in ('id','pid','x','y','width','height','buffer')}
        assert (observed['width'], observed['height']) == (width, height), result[label]
        assert area['x'] <= observed['x'] and observed['x'] + width <= area['x'] + area['width']
        assert area['y'] <= observed['y'] and observed['y'] + height <= area['y'] + area['height']
        return observed

    def close(window):
        desk.control_click('display-settings.json', APP_ID, 'close')
        wait(lambda: not desk.window(APP_ID), 'the real title-bar Close removes Settings')
        wait(lambda: any(row.get('pid') == window['pid'] and row.get('exit_code') == 0
                         for row in SESSION['read'](desk.run/'application-service-state.json').get('launches', [])),
             'the application worker sees Settings exit normally')

    hold.touch()
    fallback = shown('fallback', 580, 300)
    wait(lambda: hold.with_suffix('.observed').exists() and view().get('model', {}).get('ready') is False,
         'Settings still has no work-area connection')
    record('Settings has a usable compact first frame with its work-area connection withheld')
    hold.unlink()
    wait(lambda: view().get('model', {}).get('ready'), 'the original Settings socket connects')
    desk.control_click('display-settings.json', APP_ID, 'appearance')
    wait(lambda: view()['ui']['section'] == 'appearance', 'Appearance opens in the same compact Settings window')
    assert desk.window(APP_ID)['id'] == fallback['id']
    close(fallback)
    record('the compact window reconnects and Appearance and Close remain reachable')

    fitted = shown('observed', area['width'], area['height'])
    wait(lambda: view().get('model', {}).get('ready'), 'fresh Settings reports the actual output')
    close(fitted)
    record('the normal Settings launch presents the actual work-area dimensions and closes normally')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    report = Path(tempfile.mkdtemp(prefix='settings-initial-layout-', dir=ROOT/'.local/verification'))
    print(report, flush=True)
    run = report/'live'
    home = report/'home'
    home.mkdir()
    paths = ('settings/main.py', 'settings/Displays.qml', 'scripts/output_observer.py',
             'scripts/verify-settings-initial-layout.py')
    result = dict(passed=False, remote=args.remote_input, checks=[],
                  sources={path:hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in paths})

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        flags = ('--profile','release') if args.remote_input else ('--profile','release','--max-output-size','3200x2400')
        with SESSION['launch'](run, home, None, remote=args.remote_input, demo=False, extra_args=flags) as (process, session):
            result['core'] = session['compositor_build']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(SESSION['Desktop'](run, session, control, remote), remote, result, record)
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
