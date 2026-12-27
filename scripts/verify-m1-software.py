#!/usr/bin/env python3
"""Run the M1 software matrix on one installed desktop bundle."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import tempfile

from releasectl import Releases
from software_matrix import run_parallel_lanes
from validation import run_bundle_cases


ROOT = Path(__file__).resolve().parents[1]


def input_lane(mode, electron, paste_browser, *, stock_terminal, stock_ime):
    remote = ('--remote-input',) if mode == 'rfb' else ()
    cases = [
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
         (*paste_browser, '--sensitive-menu-control', '--require-sensitive-menu-preservation',
          '--sensitive-menu-live-empty', '--sensitive-menu-boundaries', '--sensitive-menu-source-exit', *remote)),
    ]
    if stock_terminal:
        cases.append((f'{mode}-terminal-ime', 'verify-terminal.py', ('--ime-cursor-stress', '32', *remote)))
    if remote and stock_ime:
        for version in ('3', '4'):
            cases.append((f'{mode}-gtk{version}-ime-retirement', 'verify-ime-launchers.py',
                          (*remote, '--check-reconnect-composition', '--toolkit', f'{version}.0')))
    return cases


def display_regressions(*, direct=False):
    profile = ('--virtual-primary-scale',) + (('--direct-desktop',) if direct else ())
    return (
        [
            ('native-display-preview', 'verify-display-settings.py', ('--preview-recovery',)),
            ('native-display-faults', 'verify-display-settings-faults.py', ()),
        ],
        [('rfb-display-settings', 'verify-display-settings.py', ('--remote-input',))],
        [('mixed-output-profile', 'verify-display-profile.py', profile)],
    )


def browser_lane(chromium, firefox, gesture_host, *, bundled):
    dual = ('--profile', 'release', '--secondary-scale', '1.25', '--churn-cycles', '20',
            '--hotplug', '--hotplug-cycles', '6', '--keep-hotplug-lease')
    launcher = (str(chromium), '--bundled-browser') if bundled else (str(chromium),)
    return [
        ('browser-launcher', 'verify-chromium-launcher.py', launcher),
        ('rfb-ime-reconnect', 'verify-ime-focus.py', ('--profile', 'release', '--cycles', '32', '--reconnect-preedit')),
        ('chromium-dual-output', 'verify-remote-dual-output.py',
         (*dual, '--foreground-rotation', '--chromium-executable', str(chromium))),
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


def case_lanes(manifest, *, chromium, electron, firefox, gesture_host, interactions, xwayland_drag):
    bundled = 'chromium' in manifest
    paste = ('--bundled-browser',) if bundled else ('--desktop-browser', 'chromium.desktop', str(chromium))
    inputs = dict(stock_terminal='terminal' in manifest, stock_ime='ime' in manifest)
    lanes = (input_lane('native', electron, paste, **inputs),
             input_lane('rfb', electron, paste, **inputs),
             browser_lane(chromium, firefox, gesture_host, bundled=bundled))
    direct = 'headless_capture_sha256' in manifest.get('remote', {})
    for lane, cases in zip(lanes, display_regressions(direct=direct), strict=True):
        lane.extend(cases)
    if interactions:
        for lane, cases in zip(lanes, interaction_regressions(firefox, xwayland_drag), strict=True):
            lane.extend(cases)
    return lanes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'), required=True)
    parser.add_argument('--chromium-executable', type=Path, metavar='PATH',
                        help='path to the system Chromium executable for a bundle without a browser')
    parser.add_argument('--electron-executable', type=Path, required=True)
    parser.add_argument('--firefox-executable', type=Path, required=True)
    parser.add_argument('--gesture-host', type=Path, required=True)
    parser.add_argument('--interaction-regressions', action='store_true',
                        help='also verify Dock overflow, browser pointer and keyboard input, and Files drops')
    parser.add_argument('--xwayland-drag-regressions', action='store_true',
                        help='assert the X11 drag icon input shape and verify drops onto the Dock after reconnect')
    parser.add_argument('--case', action='append', metavar='NAME',
                        help='run a named check from the enabled matrix; repeat to select multiple checks')
    parser.add_argument('--report', type=Path, help='new directory for the summary and individual verifier logs')
    parser.add_argument('--jobs', type=int, help='limit concurrent lanes before the serial recovery checks')
    args = parser.parse_args()
    if args.jobs is not None and args.jobs < 1:
        parser.error('--jobs must be positive')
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
        if 'chromium' in manifest:
            chromium = product/'.local/chromium/chrome'
        else:
            if args.chromium_executable is None:
                parser.error('a bundle without a browser requires --chromium-executable')
            chromium = args.chromium_executable.resolve()
            if not chromium.is_file() or not os.access(chromium, os.X_OK):
                parser.error(f'system Chromium executable is unavailable: {chromium}')
            with chromium.open('rb') as file:
                inputs['chromium'] = dict(path=str(chromium), sha256=hashlib.file_digest(file, 'sha256').hexdigest())
        lanes = case_lanes(manifest, chromium=chromium, electron=electron, firefox=firefox, gesture_host=gesture_host,
                           interactions=args.interaction_regressions, xwayland_drag=args.xwayland_drag_regressions)
        names = {case[0] for lane in lanes for case in lane}
        selected = set(args.case) if args.case else names
        if unknown := sorted(selected - names):
            parser.error('checks are unavailable in the enabled matrix: ' + ', '.join(unknown))
        complete_matrix = selected == names
        # Both input modes measure a strict two-second recovery budget.
        # Keep fault injection out of concurrent browser and toolkit loads.
        recovery = [case for lane in lanes for case in lane
                    if case[0] in selected and case[1] == 'verify-recovery.py']
        selected_lanes = [[case for case in lane if case[0] in selected
                           and case[1] != 'verify-recovery.py'] for lane in lanes]
        if args.report:
            report = args.report.absolute()
            report.mkdir(mode=0o700)
        else:
            report = Path(tempfile.mkdtemp(prefix='m1-software-', dir=ROOT/'.local/verification'))
        print(report, flush=True)
        bundle = ('--installed-bundle', str(releases.store), name)
        cases, jobs_limit = run_parallel_lanes(report, bundle, selected_lanes, args.jobs)
        if recovery:
            cases.extend(run_bundle_cases(report, bundle, recovery))
        assert sorted(case['case'] for case in cases) == sorted(selected)
        seal_error = None
        try:
            sealed = releases.validate(name) == (product, manifest)
        except (OSError, ValueError) as error:
            sealed = False
            seal_error = str(error)
    passed = sealed and all(case['exit_code'] == 0 for case in cases)
    scope = 'M1 software matrix' if complete_matrix else 'M1 selected software checks'
    result = dict(passed=passed, scope=scope, complete_matrix=complete_matrix, bundle=manifest, inputs=inputs, cases=cases,
                  sealed_after_run=sealed, parallel_lanes=jobs_limit,
                  interaction_regressions=args.interaction_regressions,
                  xwayland_drag_regressions=args.xwayland_drag_regressions)
    if seal_error:
        result['seal_error'] = seal_error
    (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if passed else 1


if __name__ == '__main__':
    raise SystemExit(main())
