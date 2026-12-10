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

from orca_runtime import ORCA_RUNTIME
from releasectl import CHROMIUM_RUNTIME, Releases
from validation import run_bundle_cases


ROOT = Path(__file__).resolve().parents[1]
LATENCY_SAMPLES = 100
LATENCY_BUDGET_MS = 120
LATENCY_LINKS = {'rtt20-50mbps': (20, 50_000_000), 'rtt80-5mbps': (80, 5_000_000)}


def case_lanes(firefox, native_firefox, chromium, orca):
    dual = ('--secondary-scale', '1.25', '--churn-cycles', '20', '--hotplug', '--hotplug-cycles', '3',
            '--keep-hotplug-lease')
    viewer = ('--bundled-viewer',) if chromium else ()
    display = (
        ('chromium-display', 'verify-remote.py', ('--display', *viewer, '--encoding-preferences-reload')),
        ('firefox-display', 'verify-remote-firefox.py', (*firefox, '--encoding-preferences-reload')),
        ('chromium-dual-output', 'verify-remote-dual-output.py', (*dual, *chromium)),
        ('firefox-dual-output', 'verify-remote-dual-output.py', (*dual, *firefox)),
    )
    recovery = (
        ('chromium-network', 'verify-remote.py', ('--network', *viewer, '--renderer-task-stall')),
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
        ('chromium-outbox-search', 'verify-remote-files.py', ('--outbox-search',)),
        ('firefox-outbox-search', 'verify-remote-files.py', ('--outbox-search', *firefox)),
    )
    sound = (
        ('chromium-audio', 'verify-remote-audio.py', ()),
        ('chromium-microphone', 'verify-remote-microphone.py', (
            '--shape-desktop', '--shared-link', '--bits-per-second', '2000000', '--expect-bandwidth')),
        ('firefox-microphone', 'verify-remote-microphone.py', native_firefox),
    )
    screen_reader = (('firefox-audio', 'verify-remote-audio.py', (*orca, *firefox, '--graphics-fault')),)
    return display, recovery, clipboard, files, sound, screen_reader


def latency_result(observed, manifest, loss):
    expected_bundle = {key: manifest[key] for key in ('name', 'commit', 'profile', 'payload')}
    expected_bundle['sealed_after_run'] = True
    cases = observed['cases']
    observations = []
    valid = (observed['passed'] and observed['installed_bundle'] == expected_bundle
             and observed['window_pixels_only'] and observed['background_load']
             and observed.get('tcp_loss_percent') == loss
             and (loss is None or bool(observed.get('network_namespace')))
             and len(cases) == len(LATENCY_LINKS) and {case['name'] for case in cases} == set(LATENCY_LINKS))
    for case in cases:
        link = case['name']
        summary = case['summary']
        observation = dict(link=link, samples=summary['count'], p95_ms=summary['p95_ms'], p99_ms=summary['p99_ms'])
        valid &= (case['scale'] == 2 and case['framebuffer_updates'] == 'pull'
                  and (case['propagation_rtt_ms'], case['bits_per_second_each_direction']) == LATENCY_LINKS.get(link)
                  and len(case['samples']) == summary['count'] == LATENCY_SAMPLES
                  and 0 <= summary['p95_ms'] <= summary['p99_ms'] < math.inf)
        if loss is not None:
            measured = case['tcp_packet_loss']
            counts = measured['during_samples']
            valid &= (measured['requested_percent'] == loss and counts['packets'] > 0
                      and counts['overlimits'] == 0 and (counts['drops'] > 0 if loss else counts['drops'] == 0))
            observation['netem'] = dict(packets=counts['packets'], drops=counts['drops'])
        observations.append(observation)
    return valid, observations


def measure_links(report, bundle, firefox, manifest, loss=None):
    # Run measurements serially after the functional exercises have stopped.
    common = ('--input-kind', 'pointer', '--samples', str(LATENCY_SAMPLES), '--scales', '2',
              '--spacing-ms', '350', '650', '--background-load', '--host-timing', '--window-pixels-only',
              '--links', *LATENCY_LINKS, '--expect-framebuffer-updates', 'pull')
    measurements = []
    chromium = ('--bundled-viewer',) if 'chromium' in manifest else ()
    for browser, options in (('chromium', chromium), ('firefox', firefox)):
        label = f'{browser}-latency'
        if loss is not None:
            label += f'-loss-{loss}'
            options += ('--tcp-loss-percent', str(loss))
        directory = report/label
        case = (label, 'measure-latency.py', (*options, *common, '--report-dir', str(directory)))
        run, = run_bundle_cases(report, bundle, (case,))
        run.update(observations=[], tcp_loss_percent=loss, valid=False)
        evidence = directory/'result.json'
        try:
            raw = evidence.read_bytes()
            run['report'] = str(evidence.relative_to(report))
            run['report_sha256'] = hashlib.sha256(raw).hexdigest()
            observed = json.loads(raw)
            if run['exit_code'] == 0:
                run['valid'], run['observations'] = latency_result(observed, manifest, loss)
            else:
                for key in ('error', 'source_changes'):
                    if key in observed:
                        run[key] = observed[key]
        except (OSError, ValueError, KeyError, TypeError) as error:
            run['report_error'] = str(error)
        if run['valid'] and not loss:
            baseline = next(case for case in run['observations'] if case['link'] == 'rtt20-50mbps')
            run['devbox_budget_met'] = baseline['p95_ms'] <= LATENCY_BUDGET_MS
        measurements.append(run)
    return measurements


def main():
    names = tuple(case[0] for lane in case_lanes((), (), (), ()) for case in lane)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'), required=True)
    parser.add_argument('--firefox-executable', type=Path, help='Playwright-compatible Firefox binary')
    firefox_visibility = parser.add_mutually_exclusive_group()
    firefox_visibility.add_argument('--firefox-native-executable', type=Path,
                                    help='Playwright-compatible Firefox with native tab visibility')
    firefox_visibility.add_argument('--system-firefox-executable', type=Path,
                                    help='use the system Firefox and WebDriver BiDi for native tab switching')
    parser.add_argument('--orca-runtime', type=Path, help='override the bundled Orca runtime for Firefox audio playback')
    parser.add_argument('--report', type=Path, help='new directory for the summary, logs and latency samples')
    latency_choices = ('latency', 'packet-loss')
    parser.add_argument('--case', action='append', choices=(*names, *latency_choices),
                        help='select specific checks (packet-loss compares isolated 0%% and 1%% TCP loss)')
    args = parser.parse_args()

    selected = set(args.case or (*names, *latency_choices))
    full = selected == {*names, *latency_choices}
    losses = (0, 1) if 'packet-loss' in selected else (None,) if 'latency' in selected else ()
    if (losses or any(name.startswith('firefox-') for name in selected - {'firefox-microphone'})) \
            and not args.firefox_executable:
        parser.error('Firefox checks require --firefox-executable')
    if 'firefox-microphone' in selected:
        if not (args.firefox_native_executable or args.system_firefox_executable):
            parser.error('native tab switching requires a system or Playwright-compatible Firefox executable')
        if args.system_firefox_executable and not args.firefox_executable:
            parser.error('--system-firefox-executable also requires --firefox-executable for the microphone suite')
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
    if args.system_firefox_executable:
        _, binary = firefox_options(args.system_firefox_executable, 'firefox_system')
        native_firefox = (*firefox, '--system-firefox-executable', binary)
    else:
        native_firefox = (*firefox_options(args.firefox_native_executable, 'firefox_native'),
                          '--native-tab-visibility')
    store, name = args.installed_bundle
    releases = Releases(Path(store))
    bundle = ('--installed-bundle', str(releases.store), name)
    with releases.use_bundle(name) as (_, product, manifest, _):
        if 'remote' not in manifest:
            parser.error('the software matrix requires the bundled RFB runtime')
        orca = ()
        if args.orca_runtime or 'firefox-audio' in selected:
            bundled_orca = args.orca_runtime is None
            if bundled_orca and 'orca' not in manifest:
                parser.error('Firefox audio requires a bundled Orca runtime or --orca-runtime')
            runtime = product/ORCA_RUNTIME if bundled_orca else args.orca_runtime.resolve()
            entry = runtime/'usr/bin/orca'
            if not entry.is_file():
                parser.error('the Orca runtime must contain usr/bin/orca')
            inputs['orca'] = dict(source='bundle' if bundled_orca else 'external', path=str(runtime),
                                  entry_sha256=hashlib.sha256(entry.read_bytes()).hexdigest())
            orca = ('--bundled-orca',) if bundled_orca else ('--orca-runtime', str(runtime))

        verification = ROOT/'.local/verification'
        verification.mkdir(mode=0o700, parents=True, exist_ok=True)
        if args.report:
            report = args.report.resolve()
            report.mkdir(mode=0o700, parents=True)
        else:
            report = Path(tempfile.mkdtemp(prefix='m4-software-', dir=verification))
        print(report, flush=True)
        chromium = ('--chromium-executable', str(product/CHROMIUM_RUNTIME/'chrome')) if 'chromium' in manifest else ()
        *parallel, screen_reader = case_lanes(firefox, native_firefox, chromium, orca)
        lanes = [[case for case in lane if case[0] in selected] for lane in parallel]
        with ThreadPoolExecutor(max_workers=len(lanes)) as pool:
            jobs = [pool.submit(run_bundle_cases, report, bundle, lane) for lane in lanes if lane]
            cases = [case for job in jobs for case in job.result()]
        # Keep the speech and waveform checks clear of concurrent functional cases.
        cases.extend(run_bundle_cases(report, bundle, [case for case in screen_reader if case[0] in selected]))
        latency = [measurement for loss in losses for measurement in measure_links(report, bundle, firefox, manifest, loss)]
        seal_error = None
        try:
            sealed = releases.validate(name) == (product, manifest)
        except (OSError, ValueError) as error:
            sealed = False
            seal_error = str(error)

    passed = sealed and all(case['exit_code'] == 0 for case in cases) and all(run.get('valid') for run in latency)
    # null means the budget could not be assessed for both browsers in this run.
    baseline_budgets = [run.get('devbox_budget_met') for run in latency if not run['tcp_loss_percent']]
    budget_met = (all(baseline_budgets)
                  if len(baseline_budgets) == 2 and None not in baseline_budgets else None)
    result = dict(passed=passed, scope='M4 browser software regression and X11 window-pixel observations',
                  complete_software_matrix=full, bundle=manifest, inputs=inputs, cases=cases,
                  matrix_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                  latency=latency, devbox_budget_ms=LATENCY_BUDGET_MS, devbox_budget_met=budget_met,
                  sealed_after_run=sealed)
    if seal_error:
        result['seal_error'] = seal_error
    (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if passed else 1


if __name__ == '__main__':
    raise SystemExit(main())
