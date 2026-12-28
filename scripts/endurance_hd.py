"""Mixed, browser-driven Headless workload for verify-endurance."""
from contextlib import closing, ExitStack
import json
import math
import os
from pathlib import Path
import select
import time

from control_client import ControlClient
from network_fault import FaultProxy
from remote_measurement import ViewerMeasurement, check_capture, check_viewer, link_mode
from validation import wait
from validation_remote import wait_for_frame_encoding


DESKTOP = ('session', 'compositor', 'shell', 'demo', 'dbus', 'gateway', 'exporter')
VIEWER = ('viewer_browser', 'viewer_display')
STATES = ('connected', 'disconnected')
REMOTE_COUNTS = ('sent_up', 'sent_down', 'exported_frames', 'readback_bytes')


def validate_interval(row, name, period):
    phase = row[name]
    active = name == 'connected'
    cycle = row['cycle']
    expected = dict(connections=int(active), phase='active' if active else 'fenced',
                    lease_generation=cycle, terminal_count=cycle-int(active))
    if phase['connection'] != expected:
        raise ValueError(f'Unexpected {name} lease in cycle {cycle}')
    if not math.isfinite(phase['seconds']) or phase['seconds'] < period/2-.01:
        raise ValueError(f'Incomplete {name} interval in cycle {cycle}')
    remote = phase['remote']
    if any(type(remote[k]) is not int or remote[k] < int(active) for k in REMOTE_COUNTS):
        raise ValueError('Missing or invalid frame and transfer evidence')
    components = phase['components']
    if set(components) != set(DESKTOP + VIEWER):
        raise ValueError('Incomplete desktop or viewer group')
    for endpoint in ('initial', 'final'):
        field = f'pss_{endpoint}_kib'
        anon = f'pss_anon_{endpoint}_kib'
        for item in components.values():
            if type(item[field]) is not int or item[field] <= 0:
                raise ValueError('Incomplete PSS record')
            # Older reports and kernels without Pss_Anon have no split.
            if item.get(anon) is not None and (type(item[anon]) is not int or not 0 <= item[anon] <= item[field]):
                raise ValueError('Invalid anonymous PSS record')
        if sum(components[key][field] for key in DESKTOP) != phase['desktop_totals'][field]:
            raise ValueError('Inconsistent desktop PSS total')
        values = [components[key].get(anon) for key in DESKTOP]
        total = phase['desktop_totals'].get(anon)
        if (total is not None and type(total) is not int) or total != (None if None in values else sum(values)):
            raise ValueError('Inconsistent desktop anonymous PSS total')
    return dict(elapsed_seconds=row['elapsed_seconds'], pss_kib=phase['desktop_totals']['pss_final_kib'],
                pss_anon_kib=phase['desktop_totals'].get('pss_anon_final_kib'),
                remote={k: remote[k] for k in REMOTE_COUNTS},
                roots={key: dict(pss_kib=value['pss_final_kib'], pss_anon_kib=value.get('pss_anon_final_kib'),
                                 pss_anon_initial_kib=value.get('pss_anon_initial_kib'))
                       for key, value in components.items()})


def anonymous_phase_growth(phases):
    """Split consecutive disconnected endpoints, independent of the budget's median windows."""
    connected, disconnected = phases['connected'], phases['disconnected']
    if len(disconnected) < 2:
        return None

    def growth(role):
        first = last = disconnected[0]['roots'][role]['pss_anon_kib']
        reconnect = online = retirement = offline = 0
        for active, idle in zip(connected[1:], disconnected[1:], strict=True):
            live, quiet = active['roots'][role], idle['roots'][role]
            opened, closing = live['pss_anon_initial_kib'], live['pss_anon_kib']
            retired, end = quiet['pss_anon_initial_kib'], quiet['pss_anon_kib']
            if None in (last, opened, closing, retired, end):
                return None
            reconnect += opened - last
            online += closing - opened
            retirement += retired - closing
            offline += end - retired
            last = end
        return dict(first_disconnected_kib=first, last_disconnected_kib=last, endpoint_delta_kib=last-first,
                    reconnect_kib=reconnect, connected_kib=online, retirement_kib=retirement, disconnected_kib=offline)

    components = {role: growth(role) for role in DESKTOP + VIEWER}
    desktop = None
    if all(components[role] is not None for role in DESKTOP):
        desktop = {key: sum(components[role][key] for role in DESKTOP) for key in components[DESKTOP[0]]}
    return dict(steady_pairs=len(disconnected)-1, components=components, desktop=desktop)


def audit_direct(data, result, memory_summary, memory_trends):
    """Rebuild phase-matched totals from the log, including on a separate machine."""
    running = result['status'] == 'running'
    partial = bool(data) and not data.endswith(b'\n')
    if partial:
        if not running:
            raise ValueError('The terminal sample log ends with an incomplete record')
        data = data[:data.rfind(b'\n')+1]
    warmup, period = result['warmup_cycles'], result['period_seconds']
    if type(period) is not int or period <= 0:
        raise ValueError('Invalid idle period')
    phases = {name: [] for name in STATES}
    original = result.get('roots')
    scene = result.get('scene')
    times = []
    generation = 0
    for cycle, line in enumerate(data.splitlines(), 1):
        row = json.loads(line)
        expected = 'warmup' if cycle <= warmup else 'steady'
        if (row['input'] != 'hd' or row['cycle'] != cycle or row['phase'] != expected
                or row['encoding'] != 'tight' or not math.isfinite(row['scroll_offset'])
                or row['scroll_offset'] <= 0 or not 0 < row['first_frame_ms'] < row['workload_ms']):
            raise ValueError(f'Missing HD operation or unexpected sequence at cycle {cycle}')
        if original is None:
            original, scene = row['roots'], row['scene']
        if (set(original) != set(DESKTOP + VIEWER) or row['roots'] != original or row['scene'] != scene
                or any(len(pair) != 2 or any(type(x) is not int or x < 1 for x in pair)
                       for pair in original.values())
                or len({pair[0] for pair in original.values()}) != len(original)
                or scene['notes'][0] != original['demo'][0]):
            raise ValueError(f'Unexpected root or window change in cycle {cycle}')
        viewer = row['viewer']
        state = {k: v for k, v in viewer.items() if k not in ('mode', 'handshake')}
        check_viewer('hd', state, [viewer['handshake']])
        if viewer['mode'] != 'hd' or [viewer['width'], viewer['height']] != scene['size']:
            raise ValueError('Viewer differs from desktop output')
        for name in STATES:
            observation = validate_interval(row, name, period)
            if 'resource_driver_sha256' in result:
                interval = row[name]
                trace = interval['frame_trace']
                if (any(type(trace[k]) is not int for k in ('generation', 'start', 'end', 'overwritten'))
                        or trace['generation'] <= generation or not 0 <= trace['overwritten'] <= trace['end']
                        or not 0 <= trace['start'] <= trace['end'] - interval['remote']['exported_frames']):
                    raise ValueError(f'Inconsistent {name} frame counts at cycle {cycle}')
                generation = trace['generation']
            if expected == 'steady':
                phases[name].append(observation)
        if expected == 'steady':
            stamp = row['elapsed_seconds']
            if (type(stamp) not in (int, float) or not math.isfinite(stamp) or stamp <= 0
                    or (times and stamp <= times[-1])):
                raise ValueError('Invalid HD sample time')
            times.append(stamp)
    summaries = {}
    for name, rows in phases.items():
        memory = memory_summary(rows)
        anonymous = memory_summary(rows, field='pss_anon_kib')
        trends = memory_trends(rows)
        medians = [window['total_median_kib'] for window in trends['windows']]
        complete = bool(times) and len(medians) == int(times[-1] // trends['window_seconds'])
        # Apply the existing strict six-hour median test to the desktop total.
        # Component increases are diagnostic, including the separate viewer.
        rising = (all(a < b for a, b in zip(medians, medians[1:]))
                  if complete and len(medians) >= 3 else None)
        groups = {role: memory_summary([dict(elapsed_seconds=s['elapsed_seconds'],
                                             pss_kib=s['roots'][role]['pss_kib']) for s in rows])
                  for role in DESKTOP + VIEWER}
        # Count affected intervals separately. A single in-flight export on
        # retirement and recurring exports with no viewer differ materially.
        remote_totals = {k: sum(s['remote'][k] for s in rows) for k in REMOTE_COUNTS}
        active_intervals = {k: sum(s['remote'][k] > 0 for s in rows) for k in REMOTE_COUNTS}
        summaries[name] = dict(memory=memory, anonymous_memory=anonymous, memory_trends=trends,
                               rising_desktop_pss=rising, component_pss=groups,
                               remote_totals=remote_totals, intervals_with_activity=active_intervals)
    incomplete = partial or (not running and result.get('steady_cycles', len(times)) != len(times))
    return dict(anon_phase_growth=None if incomplete else anonymous_phase_growth(phases),
                phases=summaries, steady_cycles=len(times), first_sampled_seconds=times[0] if times else None,
                sampled_seconds=times[-1] if times else None,
                max_sample_interval_seconds=max((round(b-a, 3) for a, b in zip(times, times[1:])), default=None),
                trailing_partial_record=partial)


def direct_checks(result, audit, endurance_seconds):
    phases = audit['phases'].values()
    capture = result.get('capture', {})
    viewer = result.get('viewer', {})
    full_run = result['requested_seconds'] >= endurance_seconds
    return dict(
        headless=result.get('host_backend') == capture.get('backend') == 'headless'
        and capture.get('kind') == 'headless-capture' and len(capture.get('sha256', '')) == 64,
        hd_viewer=viewer.get('mode') == 'hd' and bool(viewer.get('version')) and len(viewer.get('sha256', '')) == 64,
        steady_samples=audit['steady_cycles'] >= 2,
        growth_budget=all(item['memory']['budget_status'] == 'within_budget' for item in phases),
        trend_complete=not full_run or all(item['rising_desktop_pss'] is False for item in phases),
    )


def read(path):
    return json.loads(path.read_bytes())


def identity(roots, process_stat):
    return {role: [pid, process_stat(pid)['start_ticks']] for role, pid in roots.items()}


def scene(control, demo):
    state = control.state()['state']
    output, = state['outputs']
    window, = [w for w in state['windows'] if w['pid'] == demo and w['app_id'] == 'org.luma.Probe'
               and w['visible'] and w['mapped'] and w['buffer']]
    assert output['scale'] == 1 and output['presented_configuration_id'] == output['configuration_id']
    return dict(notes=[demo, window['id'], window['window_generation']],
                size=[output['physical_width'], output['physical_height']])


def exercise_editor(page, control, run, session, cycle):
    state = control.state()['state']
    output, = state['outputs']
    canvas = page.locator('#desktop canvas').bounding_box()
    scale = canvas['width']/output['physical_width']

    def point(x, y):
        return canvas['x'] + x*scale, canvas['y'] + y*scale

    notes = next(w for w in state['windows'] if w['pid'] == session['demo_pid'])
    page.mouse.click(*point(notes['x']+140, notes['y']+180))
    page.keyboard.press('Control+a')
    token = f'cycle-{cycle}'
    page.keyboard.type(token)
    path = run/'input.txt'
    wait(lambda: path.is_file() and path.read_text() == token, 'Notes receives the new cycle text')

    def ui():
        return read(run/'shell-state.json')['switcher_ui']

    dock = next(w for w in state['windows'] if w.get('shell_panel') == 'dock')
    button = ui()['buttons']['launcher']
    page.mouse.click(*point(*(dock[k] - dock['geometry_offset'][k] + button[k] + button[size]/2
                              for k, size in [('x', 'width'), ('y', 'height')])))
    grid = wait(lambda: view['catalog_actions'] if (view := ui())['catalog_popup_native_focused']
                and view['catalog_actions'].get('result_scroll_limit', 0) > 0 else None, 'scrollable Launcher')
    # The initial model precedes the popup entrance animation. Use its
    # settled geometry, then give the new pointer focus one event roundtrip.
    page.wait_for_timeout(800)
    grid = ui()['catalog_actions']
    popup = control.request('metrics')['shell_popup_geometry']
    tile = grid['result_popup_geometry']
    page.mouse.move(*point(popup['x']+tile['x']+tile['width']*1.5,
                           popup['y']+tile['y']+tile['height']*1.5))
    page.wait_for_timeout(250)
    page.mouse.wheel(0, 120)
    offset = wait(lambda: ui()['catalog_actions']['result_offset'], 'Launcher scrolled down')
    page.wait_for_timeout(350)
    page.mouse.wheel(0, -180)
    wait(lambda: ui()['catalog_actions']['result_offset'] == 0, 'Launcher returned to the top')
    page.keyboard.press('Escape')
    wait(lambda: not ui()['catalog_popup_native_focused'], 'Launcher closed')
    return offset


def start_viewer(stack, resources, directory, executable):
    from browser_fixture import chromium_profile

    # The Xvfb viewer is a sibling of the desktop. It does not inherit the
    # desktop's private HOME. Close it before retiring this second directory.
    home = stack.enter_context(chromium_profile(directory/'browser-home'))
    environment = dict(HOME=str(home), XDG_CONFIG_HOME=str(home/'config'), XDG_CACHE_HOME=str(home/'cache'),
                       XDG_DATA_HOME=str(home/'data'), XDG_STATE_HOME=str(home/'state'), XDG_RUNTIME_DIR=str(home),
                       DBUS_SESSION_BUS_ADDRESS='', DBUS_STARTER_ADDRESS='', DBUS_STARTER_BUS_TYPE='',
                       AT_SPI_BUS_ADDRESS='', SESSION_MANAGER='', WAYLAND_DISPLAY='', WAYLAND_SOCKET='')
    return resources['start_browser'](stack, directory, {}, executable, environment=environment)


def run_direct(args, run, home, result, product, launch_options, bundle, session_api, resources, log_sample):
    flags = ['--direct-desktop', '--remote-fixed-size']
    if not bundle:
        flags.extend(['--profile', args.profile])
    with session_api['launch'](run, home, None, extra_args=flags, **launch_options) as (process, session), ExitStack() as stack:
        control = stack.enter_context(ControlClient(session['runtime']))
        assert session['session_pid'] == process.pid and not (run/'backend-display.json').exists()
        assert control.request('metrics')['render_backend']['kind'] == 'headless'
        capture = check_capture(session, 'headless', product, bundle)
        binary = Path(f"/proc/{session['compositor_pid']}/exe")
        assert binary.resolve() == product/'target'/args.profile/'luma-compositor'
        assert resources['digest'](binary) == session['compositor_build']['sha256']
        roots = {role: session[role+'_pid'] for role in DESKTOP if role not in ('gateway', 'exporter')}
        roots.update(gateway=session['remote']['pid'], exporter=session['remote_exporter']['pid'])
        assert {roots['gateway'], roots['exporter']} == set(session['remote_pids'])
        browser = start_viewer(stack, resources, run.parent, args.chromium_executable)
        roots.update(viewer_browser=browser.children[-1].pid, viewer_display=browser.children[0].pid)
        assert len(set(roots.values())) == len(roots)
        original = identity(roots, resources['process_stat'])
        initial = scene(control, roots['demo'])
        viewer_binary = Path(f"/proc/{roots['viewer_browser']}/exe")
        result.update(host_backend='headless', capture=capture, compositor_build=session['compositor_build'],
                      qt_build=session['qt_build'], roots=original, scene=initial,
                      viewer=dict(mode='hd', version=browser.browser.version, binary=str(viewer_binary.resolve()),
                                  sha256=resources['digest'](viewer_binary)), gpu_validation=False)
        link = (run/'remote-url').read_text().strip()
        assert link_mode(link) == 'hd'
        poll = select.poll()
        descriptors = {}
        for role, pid in roots.items():
            fd = os.pidfd_open(pid)
            stack.callback(os.close, fd)
            descriptors[fd] = role
            poll.register(fd, select.POLLIN)

        def alive():
            if events := poll.poll(0):
                result['first_process_exit_observation'] = [descriptors[fd] for fd, _ in events]
                raise AssertionError('an original root exited')
            live = read(run/'session.json')
            assert live['session_status'] == live['remote_status'] == live['shell_status'] == 'running'
            assert live['remote_restarts'] == live['shell_restarts'] == 0
            assert live['remote_input_source'] == session['remote_input_source']
            assert live['remote']['pid'] == roots['gateway'] and live['remote_exporter']['pid'] == roots['exporter']
            assert identity(roots, resources['process_stat']) == original
            assert scene(control, roots['demo']) == initial

        def remote():
            return control.request('remote_input_status')['remote_input']

        def interval(page, proxy, lease, seconds, action=None):
            assert control.request('trace_frames', enabled=True)['status'] == 'accepted'
            try:
                def counters(metrics):
                    return resources['remote_counters'](metrics, proxy, lease)

                def observed():
                    alive()
                    row = resources['sample'](control, roots, with_wakeups=True, observe=counters)
                    # A retiring browser renderer can briefly have no smaps.
                    # Take a fresh, coherent snapshot or fail the cycle.
                    if all(item['pss_kib'] is not None for group in row['components'].values()
                           for item in group.values()):
                        return row

                before = wait(observed, 'complete PSS at interval start', 5)
                if action:
                    action()
                page.wait_for_timeout(seconds*1000)
                after = wait(observed, 'complete PSS at interval end', 5)
                report = resources['summarize']([before, after])
                report['frame_trace'] = dict(generation=after['remote']['trace_generation'],
                                             start=before['remote']['trace_total'], end=after['remote']['trace_total'],
                                             overwritten=after['remote']['trace_overwritten'])
                report['connection'] = {k: after['remote'][k] for k in
                                        ('connections', 'phase', 'lease_generation', 'terminal_count')}
                return report
            finally:
                control.request('trace_frames', enabled=False)

        def one_cycle(number, phase, start):
            result['last_attempt'] = dict(cycle=number, phase=phase)
            row = dict(cycle=number, phase=phase, input='hd', roots=original, scene=initial)
            with closing(FaultProxy(session['remote']['port'], path='/websocket')) as proxy:
                assert remote()['phase'] == 'fenced'
                # Close the real tab instead of accumulating back/forward
                # history and old origins in a single long-lived renderer.
                page = browser.page.context.new_page()
                viewer = ViewerMeasurement(page)
                log = run/'remote-exporter-1.log'
                offset = log.stat().st_size
                began = time.monotonic()
                page.goto(proxy.url(link))
                page.locator('body[data-state=connected] #desktop canvas').wait_for(timeout=20000)
                row['first_frame_ms'] = round((time.monotonic()-began)*1000, 2)
                browser.focus()
                wait_for_frame_encoding(log, 'tight', offset)
                row['encoding'] = 'tight'
                lease = remote()
                assert lease['owner_pid'] == roots['gateway'] and lease['delivery'] == 'control'
                assert lease['phase'] == 'active' and lease['browser_lease']
                assert lease['lease_generation'] == number and lease['terminal_count'] == number - 1

                def action():
                    row['scroll_offset'] = exercise_editor(page, control, run, session, number)
                    row['workload_ms'] = round((time.monotonic()-began)*1000, 2)

                row['connected'] = interval(page, proxy, lease['browser_lease'], args.period/2, action)
                row['viewer'] = viewer.read('hd')
                viewer.close()
                stream = proxy.latest()
                page.close()
                wait(lambda: (s := remote())['phase'] == 'fenced' and s['terminal_count'] == number
                     and not s['allows_input'] and stream['closed'], 'connection retired')
                row['disconnected'] = interval(browser.page, proxy, None, args.period/2)
            row['elapsed_seconds'] = round(time.monotonic()-start, 3)
            log_sample(run.parent/'samples.jsonl', row)
            return row

        start = time.monotonic()
        for cycle in range(1, args.warmup+1):
            one_cycle(cycle, 'warmup', start)
        start = time.monotonic()
        cycle = 0
        while True:
            cycle += 1
            row = one_cycle(cycle+args.warmup, 'steady', start)
            result.update(steady_cycles=cycle, elapsed_seconds=round(time.monotonic()-start, 3))
            if row['elapsed_seconds'] >= args.seconds:
                break
        alive()
    assert process.returncode == 0
