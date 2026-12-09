#!/usr/bin/env python3
"""Verify the browser desktop against one sealed release and measure its shaped-link latency."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile

from releasectl import CHROMIUM_RUNTIME, Releases
from validation import run_bundle_cases


ROOT = Path(__file__).resolve().parents[1]
LATENCY_SAMPLES = 100
LATENCY_BUDGET_MS = 120


def case_lanes(firefox, native_firefox, chromium, orca):
    dual = ('--secondary-scale', '1.25', '--churn-cycles', '20', '--hotplug', '--hotplug-cycles', '3',
            '--keep-hotplug-lease')
    display = (
        ('chromium-display', 'verify-remote.py', ('--display', '--bundled-viewer', '--encoding-preferences-reload')),
        ('firefox-display', 'verify-remote-firefox.py', (*firefox, '--encoding-preferences-reload')),
        ('chromium-dual-output', 'verify-remote-dual-output.py', (*dual, *chromium)),
        ('firefox-dual-output', 'verify-remote-dual-output.py', (*dual, *firefox)),
    )
    recovery = (
        ('chromium-network', 'verify-remote.py', ('--network', '--bundled-viewer', '--renderer-task-stall')),
        ('chromium-preedit-loss', 'verify-remote-connect-cancel.py', ('--preedit-loss',)),
        ('firefox-preedit-loss', 'verify-remote-connect-cancel.py', ('--preedit-loss', *firefox)),
        ('chromium-offline-resize', 'verify-remote-connect-cancel.py', ('--offline-resize',)),
        ('firefox-offline-resize', 'verify-remote-connect-cancel.py', ('--offline-resize', *firefox)),
    )
    clipboard = (
        ('chromium-clipboard-text', 'verify-remote-clipboard.py', ('--check-one-shot',)),
        ('firefox-clipboard-text', 'verify-remote-clipboard.py', firefox),
        ('chromium-clipboard-png', 'verify-remote-clipboard-png.py', ()),
        ('firefox-clipboard-png', 'verify-remote-clipboard-png.py', firefox),
    )
    files = (
        ('chromium-files', 'verify-remote-files.py', ()),
        ('firefox-download-resume', 'verify-remote-files.py', ('--resume-downloads', *firefox)),
        ('chromium-file-focus', 'verify-remote-files.py', ('--keyboard-focus',)),
        ('firefox-file-focus', 'verify-remote-files.py', ('--keyboard-focus', *firefox)),
    )
    sound = (
        ('chromium-audio', 'verify-remote-audio.py', ()),
        ('firefox-audio', 'verify-remote-audio.py', (*orca, *firefox, '--graphics-fault')),
        ('chromium-microphone', 'verify-remote-microphone.py', (
            '--shape-desktop', '--shared-link', '--bits-per-second', '2000000', '--expect-bandwidth')),
        ('firefox-microphone', 'verify-remote-microphone.py', (*native_firefox, '--native-tab-visibility')),
    )
    return display, recovery, clipboard, files, sound


def measure_links(report, bundle, firefox):
    # Run measurements serially after the functional exercises have stopped.
    common = ('--input-kind', 'pointer', '--samples', str(LATENCY_SAMPLES), '--scales', '2',
              '--spacing-ms', '350', '650', '--background-load', '--host-timing', '--window-pixels-only',
              '--links', 'rtt20-50mbps', 'rtt80-5mbps', '--expect-framebuffer-updates', 'pull')
    measurements = []
    for browser, options in (('chromium', ('--bundled-viewer',)), ('firefox', firefox)):
        label = f'{browser}-latency'
        directory = report/label
        case = (label, 'measure-latency.py', (*options, *common, '--report-dir', str(directory)))
        run, = run_bundle_cases(report, bundle, (case,))
        run['observations'] = []
        if run['exit_code'] == 0:
            evidence = directory/'result.json'
            observed = json.loads(evidence.read_bytes())
            for case in observed['cases']:
                measurement = case['summary']
                run['observations'].append(dict(link=case['name'], samples=measurement['count'],
                                                p95_ms=measurement['p95_ms']))
            links = {case['link']: case for case in run['observations']}
            run['valid'] = (observed['passed'] and observed['installed_bundle']['sealed_after_run']
                            and len(run['observations']) == 2 and set(links) == {'rtt20-50mbps', 'rtt80-5mbps'}
                            and all(case['samples'] == LATENCY_SAMPLES and math.isfinite(case['p95_ms'])
                                    for case in links.values()))
            if run['valid']:
                run['devbox_budget_met'] = links['rtt20-50mbps']['p95_ms'] <= LATENCY_BUDGET_MS
            run['report'] = str(evidence.relative_to(report))
            run['report_sha256'] = hashlib.sha256(evidence.read_bytes()).hexdigest()
        measurements.append(run)
    return measurements


def main():
    names = tuple(case[0] for lane in case_lanes((), (), (), ()) for case in lane)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'), required=True)
    parser.add_argument('--firefox-executable', type=Path, help='Playwright-compatible Firefox binary')
    parser.add_argument('--firefox-native-executable', type=Path,
                        help='Playwright-compatible Firefox with focus emulation disabled for native tab switching')
    parser.add_argument('--orca-runtime', type=Path, help='isolated Orca runtime for Firefox audio playback')
    parser.add_argument('--report', type=Path, help='new directory for the summary, logs and latency samples')
    parser.add_argument('--case', action='append', choices=(*names, 'latency'), help='select specific checks')
    args = parser.parse_args()

    selected = set(args.case or (*names, 'latency'))
    full = selected == {*names, 'latency'}
    if ('latency' in selected or any(name.startswith('firefox-') for name in selected - {'firefox-microphone'})) \
            and not args.firefox_executable:
        parser.error('Firefox checks require --firefox-executable')
    if 'firefox-microphone' in selected and not args.firefox_native_executable:
        parser.error('native Firefox tab switching requires --firefox-native-executable')
    if 'firefox-audio' in selected and not args.orca_runtime:
        parser.error('Firefox audio requires --orca-runtime')

    inputs = {}
    def firefox_options(path, label):
        if path is None:
            return ()
        binary = path.resolve()
        if not binary.is_file() or not os.access(binary, os.X_OK):
            parser.error(f'{path} must identify an executable Firefox file')
        inputs[label] = dict(path=str(binary), sha256=hashlib.sha256(binary.read_bytes()).hexdigest())
        for name in ('omni.ja', 'playwright.cfg'):
            fixture = binary.parent/name
            if fixture.is_file():
                inputs[label][name] = hashlib.sha256(fixture.read_bytes()).hexdigest()
        return ('--firefox-executable', str(binary))

    firefox = firefox_options(args.firefox_executable, 'firefox')
    native_firefox = firefox_options(args.firefox_native_executable, 'firefox_native')
    orca = ()
    if args.orca_runtime:
        runtime = args.orca_runtime.resolve()
        if not (runtime/'usr/bin/orca').is_file():
            parser.error('--orca-runtime must contain usr/bin/orca')
        inputs['orca'] = dict(path=str(runtime), entry_sha256=hashlib.sha256((runtime/'usr/bin/orca').read_bytes()).hexdigest())
        orca = ('--orca-runtime', str(runtime))

    verification = ROOT/'.local/verification'
    verification.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.report:
        report = args.report.resolve()
        report.mkdir(mode=0o700, parents=True)
    else:
        report = Path(tempfile.mkdtemp(prefix='m4-software-', dir=verification))
    print(report, flush=True)

    store, name = args.installed_bundle
    releases = Releases(Path(store))
    bundle = ('--installed-bundle', str(releases.store), name)
    with releases.use_bundle(name) as (_, product, manifest, _):
        if not {'chromium', 'remote'} <= manifest.keys():
            parser.error('the software matrix requires the bundled Chromium and RFB runtime')
        chromium = ('--chromium-executable', str(product/CHROMIUM_RUNTIME/'chrome'))
        lanes = [[case for case in lane if case[0] in selected]
                 for lane in case_lanes(firefox, native_firefox, chromium, orca)]
        with ThreadPoolExecutor(max_workers=len(lanes)) as pool:
            jobs = [pool.submit(run_bundle_cases, report, bundle, lane) for lane in lanes if lane]
            cases = [case for job in jobs for case in job.result()]
        latency = measure_links(report, bundle, firefox) if 'latency' in selected else []
        seal_error = None
        try:
            sealed = releases.validate(name) == (product, manifest)
        except (OSError, ValueError) as error:
            sealed = False
            seal_error = str(error)

    passed = sealed and all(case['exit_code'] == 0 for case in cases) and all(run.get('valid') for run in latency)
    result = dict(passed=passed, scope='M4 browser software regression and X11 window-pixel observations',
                  complete_software_matrix=full, bundle=manifest, inputs=inputs, cases=cases,
                  matrix_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                  latency=latency, devbox_budget_ms=LATENCY_BUDGET_MS, sealed_after_run=sealed)
    if seal_error:
        result['seal_error'] = seal_error
    (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if passed else 1


if __name__ == '__main__':
    raise SystemExit(main())
