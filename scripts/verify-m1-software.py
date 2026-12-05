#!/usr/bin/env python3
"""Run the M1 software matrix on one installed desktop bundle."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from releasectl import Releases


ROOT = Path(__file__).resolve().parents[1]


def input_lane(mode, electron):
    remote = ('--remote-input',) if mode == 'rfb' else ()
    return [
        (f'{mode}-recovery', 'verify-recovery.py',
         ('--profile', 'release', '--toolkits', '--large-snapshot', '--cycles', '100', '--startup-trace',
          '--expect-deferred-workspace-menus', '--expect-deferred-application-menu', *remote,
          *(('--idle-at-clock-rollover',) if remote else ()))),
        (f'{mode}-dock-recovery', 'verify-recovery.py',
         ('--profile', 'release', '--toolkits', '--pointer-menu-held-key', '--unfocused', '--cycles', '8', *remote)),
        (f'{mode}-window-state', 'verify-window-state-toolkits.py',
         ('--extended-toolkits', str(electron), '--escape-on-layout', *remote)),
        (f'{mode}-window-withdrawal', 'verify-window-state-withdrawal.py', remote),
        (f'{mode}-staged-layout', 'verify-staged-layout-recovery.py', remote),
        (f'{mode}-keyboard-settings', 'verify-keyboard-settings.py', ('--live', *remote)),
        (f'{mode}-browser-paste', 'verify-chromium-paste-menu.py',
         ('--bundled-browser', '--sensitive-menu-control', '--require-sensitive-menu-preservation',
          '--sensitive-menu-live-empty', '--sensitive-menu-boundaries', '--sensitive-menu-source-exit', *remote)),
    ]


def display_regressions():
    return (
        [
            ('native-display-preview', 'verify-display-settings.py', ('--preview-recovery',)),
            ('native-display-faults', 'verify-display-settings-faults.py', ()),
        ],
        [('rfb-display-settings', 'verify-display-settings.py', ('--remote-input',))],
        [('mixed-output-profile', 'verify-display-profile.py', ('--virtual-primary-scale',))],
    )


def browser_lane(chromium, firefox, gesture_host):
    dual = ('--profile', 'release', '--secondary-scale', '1.25', '--churn-cycles', '20',
            '--hotplug', '--hotplug-cycles', '6', '--keep-hotplug-lease')
    return [
        ('browser-launcher', 'verify-chromium-launcher.py', (str(chromium), '--bundled-browser')),
        ('rfb-ime-reconnect', 'verify-ime-focus.py', ('--profile', 'release', '--cycles', '32', '--reconnect-preedit')),
        ('chromium-dual-output', 'verify-remote-dual-output.py', (*dual, '--chromium-executable', str(chromium))),
        ('firefox-dual-output', 'verify-remote-dual-output.py', (*dual, '--firefox-executable', str(firefox))),
        ('nested-gestures', 'verify-pointer-gestures.py',
         ('--host', str(gesture_host), '--scroll', '--workspace-swipe-overlays', '--scroll-work-rail')),
    ]


def interaction_regressions(firefox, xwayland_drag):
    rfb = [
        ('rfb-dock-scroll', 'verify-dock-scroll.py', ('--profile', 'release', '--remote-input')),
        ('rfb-files-folder-drop', 'verify-file-drag.py',
         ('--folder-row', '--remote-input', '--xwayland-source',
          *(('--assert-x11-drag-icon',) if xwayland_drag else ()))),
    ]
    if xwayland_drag:
        rfb.append(('rfb-dock-file-drop', 'verify-dock-file-drop.py',
                    ('--profile', 'release', '--remote-input', '--xwayland-source')))
    return (
        [
            ('native-dock-scroll', 'verify-dock-scroll.py', ('--profile', 'release')),
            ('native-files-breadcrumb-drop', 'verify-file-drag.py', ('--breadcrumb-drop',)),
        ],
        rfb,
        [
            ('browser-touch', 'verify-remote-touch.py', ()),
            ('firefox-input', 'verify-remote-firefox.py', ('--profile', 'release', '--firefox-executable', str(firefox))),
        ],
    )


def run_lane(report, bundle, cases):
    results = []
    for key, verifier, options in cases:
        script = ROOT/'scripts'/verifier
        argv = [sys.executable, '-B', str(script), *options, *bundle]
        verifier_sha256 = hashlib.sha256(script.read_bytes()).hexdigest()
        log = report/f'{key}.log'
        started = time.monotonic()
        with log.open('xb') as out:
            process = subprocess.run(argv, cwd=ROOT, stdout=out, stderr=subprocess.STDOUT, check=False)
        results.append(dict(case=key, command=argv, exit_code=process.returncode, log=log.name,
                            verifier_sha256=verifier_sha256,
                            seconds=round(time.monotonic()-started, 3)))
        print(f'{key} {"passed" if process.returncode == 0 else "failed"}', flush=True)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'), required=True)
    parser.add_argument('--electron-executable', type=Path, required=True)
    parser.add_argument('--firefox-executable', type=Path, required=True)
    parser.add_argument('--gesture-host', type=Path, required=True)
    parser.add_argument('--interaction-regressions', action='store_true',
                        help='also verify Dock overflow, browser pointer and keyboard input, and Files drops')
    parser.add_argument('--xwayland-drag-regressions', action='store_true',
                        help='assert the X11 drag icon input shape and verify drops onto the Dock after reconnect')
    parser.add_argument('--report', type=Path, help='new directory for the summary and individual verifier logs')
    args = parser.parse_args()
    if args.xwayland_drag_regressions and not args.interaction_regressions:
        parser.error('--xwayland-drag-regressions requires --interaction-regressions')
    electron = args.electron_executable.resolve(strict=True)
    firefox = args.firefox_executable.resolve(strict=True)
    gesture_host = args.gesture_host.resolve(strict=True)
    inputs = {}
    for name, executable in (('electron', electron), ('firefox', firefox), ('gesture_host', gesture_host)):
        if not executable.is_file() or not os.access(executable, os.X_OK):
            parser.error(f'{name} executable is unavailable: {executable}')
        with executable.open('rb') as file:
            inputs[name] = dict(path=str(executable), sha256=hashlib.file_digest(file, 'sha256').hexdigest())

    store, name = args.installed_bundle
    releases = Releases(Path(store))
    with releases.use_bundle(name) as (_, product, manifest, _):
        if 'chromium' not in manifest:
            raise ValueError('The M1 software matrix requires a bundle with locked Chromium')
        if args.report:
            report = args.report.absolute()
            report.mkdir(mode=0o700)
        else:
            report = Path(tempfile.mkdtemp(prefix='m1-software-', dir=ROOT/'.local/verification'))
        print(report, flush=True)
        chromium = product/'.local/chromium/chrome'
        bundle = ('--installed-bundle', str(releases.store), name)
        lanes = (input_lane('native', electron), input_lane('rfb', electron),
                 browser_lane(chromium, firefox, gesture_host))
        for lane, cases in zip(lanes, display_regressions(), strict=True):
            lane.extend(cases)
        if args.interaction_regressions:
            for lane, cases in zip(lanes, interaction_regressions(firefox, args.xwayland_drag_regressions), strict=True):
                lane.extend(cases)
        with ThreadPoolExecutor(max_workers=len(lanes)) as pool:
            jobs = [pool.submit(run_lane, report, bundle, lane) for lane in lanes]
            cases = [result for job in jobs for result in job.result()]
        seal_error = None
        try:
            sealed = releases.validate(name) == (product, manifest)
        except (OSError, ValueError) as error:
            sealed = False
            seal_error = str(error)
    passed = sealed and all(case['exit_code'] == 0 for case in cases)
    result = dict(passed=passed, scope='M1 software matrix', bundle=manifest, inputs=inputs, cases=cases,
                  sealed_after_run=sealed,
                  interaction_regressions=args.interaction_regressions,
                  xwayland_drag_regressions=args.xwayland_drag_regressions)
    if seal_error:
        result['seal_error'] = seal_error
    (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if passed else 1


if __name__ == '__main__':
    raise SystemExit(main())
