#!/usr/bin/env python3
"""Verify the browser desktop against one sealed release and measure its shaped-link latency."""

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import random
import tempfile

from measurement_clock import CLOCK_ANCHOR_BATCH, CLOCK_ANCHOR_BATCHES, CLOCK_GUARD_NS, CLOCK_MAX_WIDTH_NS, clock_bounds
from orca_runtime import ORCA_RUNTIME
from releasectl import CHROMIUM_RUNTIME, Releases
from remote_measurement import LOAD_TITLES, MODES, check_viewer
from software_matrix import run_parallel_lanes
from validation import run_bundle_cases


ROOT = Path(__file__).resolve().parents[1]
LATENCY_SAMPLES = 100
LATENCY_BUDGET_MS = 120
LATENCY_SPACING = (350, 650)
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


def latency_path(mode):
    return ('x11', 'rfb') if mode == 'x11-rfb' else ('headless', mode)


def pointer_clock(case):
    anchors = case['clock_anchors']
    before, after = case['clock_anchors_before'], case['clock_anchors_after']
    batches = {n * CLOCK_ANCHOR_BATCH for n in range(1, CLOCK_ANCHOR_BATCHES + 1)}
    if (any(type(n) is not int or n not in batches for n in (before, after))
            or len(anchors) != before + after):
        raise ValueError('Missing pointer clock anchors')
    last = last_browser = 0
    for anchor in anchors:
        if (not all(type(anchor[k]) is int for k in ('before_ns', 'browser_ns', 'after_ns'))
                or not last <= anchor['before_ns'] <= anchor['after_ns'] or anchor['browser_ns'] < last_browser):
            raise ValueError('Out-of-order pointer clock anchors')
        last, last_browser = anchor['after_ns'], anchor['browser_ns']
    try:
        lower, upper = clock_bounds(anchors)
    except AssertionError as error:
        raise ValueError('Disjoint pointer clock anchors') from error
    if not 0 < upper - lower < CLOCK_MAX_WIDTH_NS or [lower, upper] != case['clock_offset_bounds_ns']:
        raise ValueError('Pointer clock calibration mismatch')
    return lower, upper


def check_pointer_timing(observed, *, hold_ms=None):
    """Replay the original calibration and intervals, including excluded warmups."""
    release = hold_ms is not None
    if (observed['input_kind'] != ('pointer-release' if release else 'pointer')
            or observed.get('requested_hold_ms') != hold_ms or observed['warmup_count'] != 10
            or observed['spacing_seed'] != 20261106 or observed['spacing_range_ms'] != list(LATENCY_SPACING)
            or observed['clock_guard_ns'] != CLOCK_GUARD_NS or observed['clock_max_width_ns'] != CLOCK_MAX_WIDTH_NS):
        raise ValueError('Unexpected pointer measurement settings')
    # The generator and sequence continue across links. Each link has its own
    # calibration and ten warmups, excluded from that link's percentiles.
    rng = random.Random(observed['spacing_seed'])
    sequence = 0
    for case in observed['cases']:
        lower, upper = pointer_clock(case)
        if len(case['warmup']) != observed['warmup_count'] or len(case['samples']) != LATENCY_SAMPLES:
            raise ValueError('Unexpected pointer sample count')
        anchors, split = case['clock_anchors'], case['clock_anchors_before']
        previous = anchors[split - 1]['after_ns']
        previous_start = anchors[split - 1]['browser_ns']
        for sample in [*case['warmup'], *case['samples']]:
            sequence += 1
            start = sample['start_ms']
            if (type(sample['sequence']) is not int or sample['sequence'] != sequence or sample['trusted'] is not True
                    or type(start) not in (int, float) or not math.isfinite(start)
                    or sample['requested_idle_before_pointer_ms'] != rng.uniform(*LATENCY_SPACING)):
                raise ValueError(f'Unexpected pointer sample {sequence}')
            start_ns = round(start * 1_000_000)
            if not previous_start < start_ns <= anchors[split]['browser_ns']:
                raise ValueError(f'Out-of-order browser input at {sequence}')
            marks = sample['qt_marks']
            pointer, swap = marks['pointer_ns'], marks['frame_swapped_ns']
            pixel = sample['browser_window_observed_ns']
            if (not all(type(t) is int for t in (pointer, swap, pixel))
                    or not previous < pointer <= pixel <= anchors[split]['before_ns'] or swap < pointer
                    or sample['qt_pointer_to_swap_ms'] != (swap - pointer) / 1_000_000):
                raise ValueError(f'Inconsistent pointer or pixel time at {sequence}')
            for key, ts in [('dom_to_browser_window_ms', pixel), ('dom_to_qt_pointer_ms', pointer)]:
                bounds = [(ts - start_ns - offset) / 1_000_000 for offset in (upper, lower)]
                if bounds[1] < 0 or sample[key] != bounds:
                    raise ValueError(f'Inconsistent {key} at {sequence}')
            if release:
                held = sample['browser_hold_ms']
                if (type(held) not in (int, float) or not math.isfinite(held) or held < 0
                        or type(marks['pressed_ns']) is not int or not previous < marks['pressed_ns'] <= pointer
                        or sample['qt_hold_ms'] != (pointer - marks['pressed_ns']) / 1_000_000):
                    raise ValueError(f'Inconsistent release timing at {sequence}')
            elif 'pressed_ns' in marks or 'browser_hold_ms' in sample or 'qt_hold_ms' in sample:
                raise ValueError('Release timing on a pointer press')
            previous, previous_start = pixel, start_ns


def valid_clicks(case, mode):
    viewer = dict(case['viewer'])
    negotiation = viewer.pop('handshake')
    if viewer.pop('mode') != mode:
        return False
    check_viewer(mode, viewer, [negotiation])
    scale = 1 if mode == 'low-bandwidth' else 2
    output = case['output']
    width, height = 1280 * scale, 800 * scale
    if (viewer['bandwidth_mode'] != 'automatic' or viewer['dpr'] != 2
            or case['canvas'] != dict(width=width, height=height, dpr=2)
            or (viewer['width'], viewer['height']) != (width, height)
            or (output['scale'], output['physical_width'], output['physical_height']) != (scale, width, height)
            or case['server_transport']['browser_receipt_count'] <= 0
            or case['encoding'] not in (('tight', 'hextile', 'mixed') if mode == 'rfb' else ('tight',))):
        return False
    samples = case['samples']
    if len(samples) != LATENCY_SAMPLES or not all(s['trusted'] is True for s in samples):
        return False
    if any(b['sequence'] != a['sequence'] + 1 for a, b in zip(samples, samples[1:])):
        return False
    # Use the calibrated upper bound for the actual browser window, including on Firefox.
    bounds = [sample['dom_to_browser_window_ms'] for sample in samples]
    if not all(len(pair) == 2 and all(type(t) in (float, int) and math.isfinite(t) for t in pair)
               and 0 <= pair[0] <= pair[1] for pair in bounds):
        return False
    times = sorted(pair[1] for pair in bounds)
    summary = case['segments']['dom_to_browser_window_ms']['upper']
    return (case['summary'] == summary
            and summary['p95_ms'] == times[math.ceil(.95 * len(times)) - 1]
            and summary['p99_ms'] == times[math.ceil(.99 * len(times)) - 1])


def check_pointer_workload(observed):
    # Multiple panels run in one process. Check distinct window IDs, not PIDs.
    windows = observed['workload_windows']
    if set(windows) != set(LOAD_TITLES):
        raise ValueError('Unexpected pointer workload')
    seen = set()
    for name, (window, pid, generation, backend) in windows.items():
        if (type(window) is not int or window <= 0 or window in seen or type(pid) is not int or pid <= 0
                or not generation or backend != ('x11' if name == 'Luma X11 Probe' else 'wayland')):
            raise ValueError(f'Unexpected workload window identity for {name}')
        seen.add(window)
    palette = {'206,34,34', '31,158,65', '40,65,198', '202,129,32'}
    for case in observed['cases']:
        for phase in ('before', 'after'):
            animation = case['workload_animation'][phase]
            points, colors = animation['points'], animation['colors']
            if (len(points) != 2 or points[0] == points[1] or len(colors) != 2
                    or any(len(palette.intersection(row)) < 3 for row in colors)):
                raise ValueError(f'Incomplete motion evidence {phase} pointer samples')


def latency_result(observed, manifest, loss, browser, selected_mode):
    return pointer_result(observed, manifest, loss, browser, selected_mode, hold_ms=None)


def pointer_result(observed, manifest, loss, browser, selected_mode, *, hold_ms):
    release = hold_ms is not None
    links = {'rtt20-50mbps'} if release else set(LATENCY_LINKS)
    backend, mode = latency_path(selected_mode)
    key = 'headless_capture_sha256' if backend == 'headless' else 'exporter_sha256'
    kind = 'headless-capture' if backend == 'headless' else (
        'stock-x11vnc' if manifest['remote'].get('capture') == 'stock' else 'x11vnc')
    expected_bundle = {key: manifest[key] for key in ('name', 'commit', 'profile', 'payload')}
    expected_bundle['sealed_after_run'] = True
    cases = observed['cases']
    observations = []
    valid = (observed['passed'] is True and observed['cleanup'] is True and observed['installed_bundle'] == expected_bundle
             and observed['window_pixels_only'] is True and observed['background_load'] is True
             and observed['input_kind'] == ('pointer-release' if release else 'pointer')
             and (not release or observed['official_m4'] is False) and observed['browser_family'] == browser
             and observed['backend'] == backend and observed['viewer_mode'] == mode
             and observed['bandwidth_mode'] == 'automatic' and observed['rfb_timing'] is False
             and observed['bounding_canvas_override'] is False and observed['sources_unchanged'] is True
             and observed['capture'] == dict(backend=backend, kind=kind, sha256=manifest['remote'][key])
             and observed['render_backend']['kind'] == ('headless' if backend == 'headless' else 'winit')
             and observed.get('tcp_loss_percent') == loss
             and (loss is None or bool(observed.get('network_namespace')))
             and len(cases) == len(links) and {case['name'] for case in cases} == links)
    if valid:
        check_pointer_workload(observed)
        check_pointer_timing(observed, hold_ms=hold_ms)
    for case in cases:
        link = case['name']
        summary = case['summary']
        observation = dict(link=link, samples=summary['count'], p95_ms=summary['p95_ms'], p99_ms=summary['p99_ms'])
        valid &= (valid_clicks(case, mode) and case['scale'] == 2 and case['framebuffer_updates'] == 'pull'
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


def click_budget(measurements):
    baseline = [run for run in measurements if not run['tcp_loss_percent']]
    if len(baseline) != 2 or {run['browser'] for run in baseline} != {'chromium', 'firefox'}:
        return None
    if any(run['latency_mode'] != 'hd' or run['valid'] is not True or
           type(run.get('devbox_budget_met')) is not bool for run in baseline):
        return None
    return all(run['devbox_budget_met'] for run in baseline)


def measure_links(report, bundle, firefox, manifest, selected_mode, loss=None):
    # Run measurements serially after the functional exercises have stopped.
    backend, mode = latency_path(selected_mode)
    common = ('--backend', backend, '--viewer-mode', mode,
              '--input-kind', 'pointer', '--samples', str(LATENCY_SAMPLES), '--scales', '2',
              '--spacing-ms', *map(str, LATENCY_SPACING), '--background-load', '--window-pixels-only',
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
        run.update(browser=browser, latency_mode=selected_mode, observations=[], tcp_loss_percent=loss, valid=False)
        evidence = directory/'result.json'
        try:
            raw = evidence.read_bytes()
            run['report'] = str(evidence.relative_to(report))
            run['report_sha256'] = hashlib.sha256(raw).hexdigest()
            observed = json.loads(raw)
            if run['exit_code'] == 0:
                run['valid'], run['observations'] = latency_result(observed, manifest, loss, browser, selected_mode)
            else:
                for key in ('error', 'source_changes'):
                    if key in observed:
                        run[key] = observed[key]
        except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
            run['report_error'] = str(error)
        if run['valid'] and selected_mode == 'hd' and not loss:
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
    parser.add_argument('--jobs', type=int, help='limit concurrent lanes before screen reader and latency checks')
    parser.add_argument('--latency-mode', choices=(*MODES, 'x11-rfb'),
                        help='default to headless HD when supported, otherwise X11 compatibility only')
    latency_choices = ('latency', 'packet-loss')
    parser.add_argument('--case', action='append', choices=(*names, *latency_choices),
                        help='select specific checks (packet-loss compares isolated 0%% and 1%% TCP loss)')
    args = parser.parse_args()
    if args.jobs is not None and args.jobs < 1:
        parser.error('--jobs must be positive')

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
        has_headless = bool(manifest['remote'].get('headless_capture_sha256'))
        selected_mode = args.latency_mode or ('hd' if has_headless else 'x11-rfb')
        if losses and not has_headless and selected_mode != 'x11-rfb':
            parser.error('the selected bundle has no headless capture runtime')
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
        cases, jobs_limit = run_parallel_lanes(report, bundle, lanes, args.jobs)
        # Keep the speech and waveform checks clear of concurrent functional cases.
        cases.extend(run_bundle_cases(report, bundle, [case for case in screen_reader if case[0] in selected]))
        latency = [measurement for loss in losses for measurement in measure_links(report, bundle, firefox, manifest, selected_mode, loss)]
        seal_error = None
        try:
            sealed = releases.validate(name) == (product, manifest)
        except (OSError, ValueError) as error:
            sealed = False
            seal_error = str(error)

    passed = sealed and all(case['exit_code'] == 0 for case in cases) and all(run.get('valid') for run in latency)
    # null means the budget could not be assessed for both browsers in this run.
    budget_met = click_budget(latency)
    result = dict(passed=passed, scope='M4 browser software regression and browser window-pixel observations',
                  latency_mode=selected_mode if latency else None,
                  complete_software_matrix=full, bundle=manifest, inputs=inputs, cases=cases,
                  matrix_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                  latency=latency, devbox_budget_ms=LATENCY_BUDGET_MS, devbox_budget_met=budget_met,
                  sealed_after_run=sealed, parallel_lanes=jobs_limit)
    if seal_error:
        result['seal_error'] = seal_error
    (report/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if passed else 1


if __name__ == '__main__':
    raise SystemExit(main())
