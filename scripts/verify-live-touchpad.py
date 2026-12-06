#!/usr/bin/env python3
"""Observe touchpad gestures through an existing Wayland host and an isolated Luma session."""
import argparse
from contextlib import ExitStack
import hashlib
import os
from pathlib import Path
import re
import runpy
import subprocess
import tempfile
import time

from control_client import ControlClient
from profile_record import write_private_json
from session_profile import SessionProfile
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
VERIFICATION = ROOT/'.local/verification'
HOST_SWIPE = re.compile(r'zwp_pointer_gesture_swipe_v1[#@]\d+\.(begin|update|end)\(([^\n]+)\)')
HOST_PINCH = re.compile(r'zwp_pointer_gesture_pinch_v1[#@]\d+\.(begin|update|end)\(([^\n]+)\)')
HOST_AXIS = re.compile(r'wl_pointer[#@]\d+\.(axis_source|axis|axis_stop|frame)\(([^\n]*)\)')


def touchpads():
    devices = []
    for entry in sorted(Path('/sys/class/input').glob('event*')):
        try:
            properties = subprocess.run(['udevadm', 'info', '--query=property', '-p', str(entry)],
                                        capture_output=True, text=True, timeout=3, check=True).stdout
            if 'ID_INPUT_TOUCHPAD=1' in properties.splitlines():
                devices.append(dict(event=entry.name, name=(entry/'device/name').read_text().strip()))
        except (OSError, subprocess.SubprocessError):
            continue
    return devices


def host_socket(path):
    name = path or os.environ.get('WAYLAND_DISPLAY')
    if not name:
        raise ValueError('请从 Wayland 桌面终端运行，或通过 --host-wayland 指定宿主套接字。')
    socket = Path(name).expanduser()
    if not socket.is_absolute():
        runtime = os.environ.get('XDG_RUNTIME_DIR')
        if not runtime:
            raise ValueError('相对 Wayland 名称需要 XDG_RUNTIME_DIR。')
        socket = Path(runtime)/socket
    if not socket.is_socket():
        raise ValueError(f'Wayland 套接字不可用 {socket}')
    return socket.resolve()


def diagonal_scroll(lines):
    axes = {'0', '1'}
    active = set()
    simultaneous = False
    frame = []
    for line in lines:
        if line == 'axis frame':
            if 'axis source 1' in frame:
                moving = set()
                for event in frame:
                    if event.startswith('axis value '):
                        _, _, axis, value = event.split()
                        if float(value):
                            moving.add(axis)
                active.update(moving)
                active.difference_update(event.split()[-1] for event in frame if event.startswith('axis stop '))
                # A stop and the other axis starting can share one frame
                # without overlapping. Two real deltas still count in a final frame.
                simultaneous |= moving == axes or active == axes
                if simultaneous and not active:
                    return True
            frame.clear()
        elif line.startswith('axis '):
            frame.append(line)
    return False


def host_axis_events(trace):
    events = []
    for event, fields in HOST_AXIS.findall(trace):
        if event == 'frame':
            events.append('axis frame')
        elif event == 'axis_source':
            events.append(f'axis source {fields}')
        elif event == 'axis_stop':
            events.append(f'axis stop {fields.split(", ")[-1]}')
        else:
            axis, value = fields.split(', ')[-2:]
            events.append(f'axis value {axis} {value}')
    return events


def host_pinch_events(trace):
    events = []
    for event, fields in HOST_PINCH.findall(trace):
        values = fields.split(', ')
        payload = values[-4:] if event == 'update' else values[-1:]
        events.append(' '.join(('pinch', event, *payload)))
    return events


def read_since(path, offset):
    with path.open('rb') as stream:
        stream.seek(offset)
        return stream.read().decode(errors='replace')


def gestures(lines, kind, fingers, cancelled):
    updates = None
    for line in lines:
        fields = line.split()
        if len(fields) < 3 or fields[0] != kind:
            continue
        if fields[1] == 'begin':
            updates = [] if fields[2] == str(fingers) else None
        elif updates is not None and fields[1] == 'update':
            updates.append(tuple(map(float, fields[2:])))
        elif updates is not None and fields[1] == 'end':
            if updates and fields[2] == str(int(cancelled)):
                yield updates
            updates = None


def reversed_pinch(lines):
    for updates in gestures(lines, 'pinch', 2, False):
        peak = 1.0
        for _, _, scale, _ in updates:
            if peak > 1.03 and peak - scale > .03:
                return True
            peak = max(peak, scale)
    return False


def host_swipe_events(trace):
    events = []
    for phase, fields in HOST_SWIPE.findall(trace):
        values = fields.split(', ')
        payload = values[-2:] if phase == 'update' else values[-1:]
        events.append(' '.join(('swipe', phase, *payload)))
    return events


def horizontal_swipe(lines, direction=None):
    for updates in gestures(lines, 'swipe', 3, False):
        dx, dy = map(sum, zip(*updates))
        distance = abs(dx) if direction is None else direction * dx
        if distance > abs(dy):
            return True
    return False


def observe(control, window, app_log, host_log, checks, timeout):
    def target():
        return control.request('metrics')['pointer_window']

    def workspaces():
        model = control.state()['state']['workspaces']
        return model['active'], int(model['revision'])

    def probe_visible():
        return any(row['id'] == window and row['visible'] for row in control.state()['state']['windows'])

    def show_result(result):
        status = '通过' if result['passed'] else f"未通过（{result['error']}）"
        print(f"{result['name']} {status}", flush=True)

    def app_phase(name, instruction, verify, *, host_events=None):
        result = dict(name=name, passed=False)
        checks.append(result)
        print('把光标放到 Luma 内的 Gesture Probe 窗口。', flush=True)
        try:
            wait(lambda: target() == window, '指针进入测试窗口', timeout)
            offset = app_log.stat().st_size
            host_offset = host_log.stat().st_size
            print(f'[{name}] {instruction}', flush=True)

            def complete():
                if not verify(read_since(app_log, offset).splitlines()):
                    return False
                return host_events is None or verify(host_events[1](read_since(host_log, host_offset)))

            try:
                wait(complete, name, timeout)
                result['passed'] = True
            finally:
                result['events'] = read_since(app_log, offset).splitlines()
                if host_events is not None:
                    evidence_key, parse = host_events
                    result[evidence_key] = parse(read_since(host_log, host_offset))
        except AssertionError as error:
            result['error'] = str(error)
        show_result(result)

    app_phase('finger_scroll', '双指斜向滚动一次，让横向和纵向同时移动，再抬手。', diagonal_scroll,
              host_events=('host_axis', host_axis_events))
    app_phase('pinch_reverse', '双指向外捏合，同一次手势中反向收回一段，再抬手。', reversed_pinch,
              host_events=('host_pinch', host_pinch_events))
    app_phase('pinch_cancel', '双指开始捏合，保持接触并用鼠标把光标移出探针窗口，再抬手。也可用宿主的切窗键交出焦点。',
              lambda lines: any(gestures(lines, 'pinch', 2, True)))
    starting_workspace = workspaces()
    app_phase('app_swipe', '在探针窗口内三指横滑，再抬手。',
              lambda lines: horizontal_swipe(lines) and workspaces() == starting_workspace,
              host_events=('host_swipe', host_swipe_events))

    for name, before, after, direction, hint in (('desktop_next', '1', '2', -1, '向左'),
                                                 ('desktop_previous', '2', '1', 1, '向右')):
        result = dict(name=name, passed=False, before=workspaces())
        checks.append(result)
        print('把光标放到 Luma 内的空白桌面。', flush=True)
        try:
            wait(lambda: target() is None and workspaces()[0] == before, f'空白桌面和工作区 {before}', timeout)
            _, revision = workspaces()
            offset = host_log.stat().st_size
            print(f'[{name}] 在空白桌面三指{hint}横滑，抬手后观察工作区。', flush=True)

            def host_events():
                return host_swipe_events(read_since(host_log, offset))

            try:
                wait(lambda: workspaces() == (after, revision+1) and probe_visible() == (after == '1')
                     and horizontal_swipe(host_events(), direction), name, timeout)
                result['passed'] = True
            finally:
                result['host_swipe'] = host_events()
        except AssertionError as error:
            result['error'] = str(error)
        result['after'] = workspaces()
        result['probe_visible'] = probe_visible()
        show_result(result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host-wayland', type=Path)
    parser.add_argument('--installed-bundle', nargs=2, required=True, metavar=('STORE', 'NAME'))
    parser.add_argument('--protocol-only', action='store_true', help='record a Wayland-path rehearsal without a physical result')
    parser.add_argument('--timeout', type=int, default=40, help='seconds to allow for each operator action')
    parser.add_argument('--report', type=Path, help='where to save the JSON report')
    args = parser.parse_args()
    if args.timeout < 1:
        parser.error('--timeout must be positive')
    report = args.report or VERIFICATION/('touchpad-protocol.json' if args.protocol_only else 'touchpad-physical.json')
    result = dict(passed=False, physical_passed=None if args.protocol_only else False,
                  mode='protocol' if args.protocol_only else 'operator_confirmed_touchpad',
                  verifier_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                  host_desktop=os.environ.get('XDG_CURRENT_DESKTOP'), touchpads=touchpads(),
                  operator_confirmed=False, checks=[])
    try:
        if not args.protocol_only:
            if not result['touchpads']:
                raise ValueError('当前系统未枚举到触控板。可在有触控板的 Wayland 工作站上执行实体检查。')
            print('检测到的触控板 ' + '、'.join(device['name'] for device in result['touchpads']), flush=True)
            input('请确认以下动作使用实体触控板，按 Enter 启动独立会话。')
            result['operator_confirmed'] = True
        socket = host_socket(args.host_wayland)
        session_helpers = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
        probe_helpers = runpy.run_path(str(ROOT/'scripts/verify-pointer-gestures.py'))
        _, manifest, launch_session = session_helpers['installed_launch'](*args.installed_bundle)
        result['bundle'] = {key: manifest[key] for key in ('name', 'commit', 'payload')}
        with tempfile.TemporaryDirectory(prefix='luma-live-touchpad-') as temporary:
            base = Path(temporary)
            home = base/'home'
            home.mkdir()
            profile = base/'profile'
            lease = SessionProfile(profile)
            try:
                write_private_json(profile/'state/workspaces.json', dict(version=1, active=1, ids=[1, 2], next=3))
            finally:
                lease.close()
            probe = probe_helpers['build_probe'](base)
            result['probe_sha256'] = probe_helpers['digest'](probe)
            run, app_log = base/'session', base/'probe.log'
            with (launch_session(run, home, profile, demo=False, extra_env={'WAYLAND_DEBUG': 'client'},
                                 extra_args=('--host-wayland', socket)) as (process, session),
                  ControlClient(session['runtime']) as control, ExitStack() as stack):
                assert session['host_backend'] == 'wayland' and session['remote'] is None
                result['core'] = session['compositor_build']
                env = dict(os.environ, XDG_RUNTIME_DIR=session['runtime'], WAYLAND_DISPLAY=session['wayland_display'],
                           WAYLAND_DEBUG='0')
                env.pop('WAYLAND_SOCKET', None)
                child = probe_helpers['launch'](stack, app_log, [probe, '--scroll'], env)
                window = wait(lambda: next((w['id'] for w in control.state()['state']['windows']
                                            if w['pid'] == child.pid and w['visible'] and w['buffer']), None),
                              'the live Wayland probe maps')
                observe(control, window, app_log, run/'compositor.log', result['checks'], args.timeout)
            assert process.returncode == 0
        result['passed'] = all(check['passed'] for check in result['checks'])
        if not args.protocol_only:
            result['physical_passed'] = result['passed']
        passed = sum(check['passed'] for check in result['checks'])
        mode = '宿主协议演练' if args.protocol_only else '实体触控板验收'
        print(f"{mode} {passed}/{len(result['checks'])} 项通过。", flush=True)
    except (AssertionError, EOFError, OSError, RuntimeError, ValueError) as error:
        result['error'] = str(error)
        print(error, flush=True)
    finally:
        report.parent.mkdir(parents=True, exist_ok=True)
        write_private_json(report, result)
        print(report.resolve(), flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
