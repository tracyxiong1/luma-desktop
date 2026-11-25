#!/usr/bin/env python3
"""Exercise Files startup and navigation when the work-area snapshot is delayed."""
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
APPLICATION = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
SESSION = APPLICATION['helpers']
APP_ID, DESKTOP_ID = APPLICATION['FILES'], APPLICATION['FILES_ID']


def delay_files_connection(run, hold):
    wrapper = run/'files-layout-fixture.py'
    wrapper.write_text(f"""
from pathlib import Path
import sys

sys.path.insert(0, {str(ROOT/'files')!r})
from main import OutputObserver, main

hold = Path({str(hold)!r})
original_connect = OutputObserver.connect
original_update = OutputObserver.update_areas

def connect(self):
    if hold.exists():
        hold.with_suffix('.observed').touch()
        self.retry.start(10)
        return
    self.retry.setInterval(1000)
    original_connect(self)

def update_areas(self, outputs):
    original_update(self, outputs)
    if self.workAreas:
        hold.with_suffix('.ready').touch()

OutputObserver.connect = connect
OutputObserver.update_areas = update_areas
raise SystemExit(main())
""")
    data = run/'data'
    argv = read_entry(DESKTOP_ID, data/'applications'/DESKTOP_ID, {}).argv({})
    argv[argv.index(str(ROOT/'files/main.py'))] = str(wrapper)
    install_fixture_entry(data, DESKTOP_ID, 'Files', argv, visible=True, app_ids=[APP_ID])


def exercise(desk, remote, folder, result):
    reply = (remote.configure_output(640, 480, 1.5) if remote else
             desk.control.request('configure_output', width=640, height=480, scale=1.5))
    assert reply['status'] == 'accepted', reply
    output = wait(lambda: output if (output := desk.state()['outputs'][0])['presented_configuration_id']
                  == reply['configuration_id'] else None, 'the narrow output is presented')
    area = result['work_area'] = output['work_area']
    hold = desk.run/'files-layout.hold'
    delay_files_connection(desk.run, hold)

    def shown(label, width, height):
        window = desk.open_app('Files', APP_ID)
        wait(lambda: window['id'] in desk.control.request('metrics')['presented_windows'],
             'the Files buffer is presented')
        window = desk.window(APP_ID)
        result[label] = {key: window[key] for key in ('id', 'pid', 'x', 'y', 'width', 'height', 'buffer')}
        assert (window['width'], window['height']) == (width, height), result[label]
        assert area['x'] <= window['x'] <= area['x'] + area['width'] - width
        assert area['y'] <= window['y'] <= area['y'] + area['height'] - height
        result['checks'].append(label)
        return window

    def close(window):
        button = wait(lambda: APPLICATION['files_state'](desk.run).get('ui', {}).get('chrome', {}).get('close'),
                      'Files title-bar Close')
        desk.click(window, button)
        wait(lambda: not desk.window(APP_ID), 'real Close withdraws Files')
        wait(lambda: any(row.get('pid') == window['pid'] and row.get('exit_code') == 0
                         for row in APPLICATION['service'](desk.run).get('launches', [])),
             'the Files worker exits normally')

    hold.touch()
    fallback = shown('compact_without_work_area', 540, 300)
    assert hold.with_suffix('.observed').exists()
    assert not hold.with_suffix('.ready').exists()
    hold.unlink()
    wait(hold.with_suffix('.ready').exists, 'the original Files observer receives the work area')
    APPLICATION['navigate'](desk, folder)
    APPLICATION['expect_tabs'](desk.run, [folder], 0)
    assert desk.window(APP_ID)['id'] == fallback['id']
    close(fallback)
    result['checks'].append('navigation_and_close_in_compact_window')

    close(shown('fitted_with_work_area', area['width'], area['height']))
    result['checks'].append('close_in_fitted_window')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    report = Path(tempfile.mkdtemp(prefix='files-initial-layout-', dir=ROOT/'.local/verification'))
    print(report, flush=True)
    run, home = report/'live', report/'home'
    folder = home/'Documents'
    folder.mkdir(parents=True)
    paths = ('files/main.py', 'files/Files.qml', 'scripts/output_observer.py',
             'scripts/verify-files-initial-layout.py')
    result = dict(passed=False, remote=args.remote_input, checks=[],
                  sources={path: hashlib.sha256((ROOT/path).read_bytes()).hexdigest() for path in paths})
    flags = ('--profile', 'release')
    if not args.remote_input:
        flags += ('--max-output-size', '3200x2400')
    try:
        with SESSION.launch(run, home, None, remote=args.remote_input, demo=False,
                            extra_args=flags) as (process, session):
            result['core'] = session['compositor_build']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(SESSION.Desktop(run, session, control, remote), remote, folder, result)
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
