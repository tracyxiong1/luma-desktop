#!/usr/bin/env python3
"""Measure browser audio while a native Qt window redraws over the same link."""

import argparse
from contextlib import ExitStack
import hashlib
from itertools import groupby
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import time
from urllib.parse import urlsplit

from playwright.sync_api import TimeoutError as BrowserTimeout, sync_playwright

from control_client import ControlClient
from network_fault import FaultProxy
from qt_runtime import prepare
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
AUDIO = runpy.run_path(str(ROOT/'scripts/verify-remote-audio.py'))
MOTION_SECONDS = 20
READ_MOTION = """(canvas, [x, y]) => {
    const row = canvas.getContext('2d').getImageData(x, y, 852, 1).data;
    for (let i = 0; i < row.length; i += 4) {
        if (row[i] === 169 && row[i + 1] === 72 && row[i + 2] === 38) return i / 4;
    }
    return null;
}"""


def downstream(relay):
    with relay.lock:
        counters = {kind: sum(row['sent_down'] for row in relay.connections if row['websocket'] == websocket)
                    for kind, websocket in (('rfb', True), ('http', False))}
        counters['audio'] = sum(row['stream_sent_down'] for row in relay.connections
                                if row.get('stream_path') == '/audio')
        return counters


def render_fixture(scope, product, session, control, home, log):
    environment, _ = prepare(dict(os.environ, HOME=str(home), XDG_RUNTIME_DIR=session['runtime'],
        WAYLAND_DISPLAY=session['wayland_display'], DBUS_SESSION_BUS_ADDRESS=session['dbus_address'],
        QT_QPA_PLATFORM='wayland', QT_QUICK_BACKEND='software', QT_WAYLAND_DISABLE_WINDOWDECORATION='1',
        QT_IM_MODULE='none', LUMA_QT_RUNTIME_PREFIX=str(product/'.local/qt-wayland')), 'luma')
    fixture = scope.enter_context(AUDIO['owned_process'](
        [str(product/'.local/venv/bin/python'), str(ROOT/'tests/clients/render_probe.py'), '--continuous-motion'],
        env=environment, stdout=log, stderr=log))
    geometry = wait(lambda: next((window for window in control.state()['state']['windows']
                                  if window['pid'] == fixture.pid and window['visible'] and window['buffer']), None),
                    'native animated window')
    scale = control.state()['state']['outputs'][0]['scale']
    assert scale == 1, 'the fixture runs on one unscaled output'
    offset = geometry['geometry_offset']
    return [geometry['x'] - offset['x'] + 24, geometry['y'] - offset['y'] + 488]


def monitor(desk, relay, pcm, position, result):
    page = desk.page
    canvas = page.locator('#desktop canvas')
    initial_lease = desk.leases[-1]
    time.sleep(2)
    pcm_start = pcm.stat().st_size // 4 * 4
    sent = downstream(relay)
    start = time.monotonic()
    samples = []
    while time.monotonic() - start < MOTION_SECONDS and desk.status_snapshot()['state'] == 'connected':
        try:
            pixel = canvas.evaluate(READ_MOTION, position, timeout=1000)
        except BrowserTimeout:
            if desk.status_snapshot()['state'] == 'connected':
                raise
            break
        samples.append([round(time.monotonic() - start, 3), pixel])
        time.sleep(.2)
    pcm_end = pcm.stat().st_size // 4 * 4
    owner = desk.owner()
    result.update(observed_seconds=round(time.monotonic() - start, 3), motion_samples=samples,
                  downstream_bytes={kind: count - sent[kind] for kind, count in downstream(relay).items()},
                  final_browser=desk.status_snapshot(), final_owner_phase=owner['phase'],
                  same_lease=owner.get('browser_lease') == initial_lease,
                  browser_connection_events=list(desk.connection_events))
    with pcm.open('rb') as stream:
        stream.seek(pcm_start)
        raw = stream.read(pcm_end - pcm_start)
    block = AUDIO['FRAME_BYTES'] * 5
    powers = [AUDIO['tone_powers'](raw[i:i + block]) for i in range(0, len(raw) - block + 1, block)]
    if result['profile'] == 'voice':
        matches = [all(min(channel) > 1500 for channel in row) for row in powers]
    else:
        matches = [AUDIO['stereo_present'](row) for row in powers]
    result.update(windows_100ms=len(matches), matching_windows_100ms=sum(matches),
                  silent_seconds=[i // 10 for i in range(0, len(matches) - 9, 10) if not any(matches[i:i + 10])])


def change_rate(args, desk, relay, speaker, result):
    assert result['profile'] == 'stereo'
    result['starting_stereo_amplitudes'] = AUDIO['wait_for_stereo'](speaker, AUDIO['stereo_present'])
    events = result['audio_events_after_drop'] = []
    start = time.monotonic()

    def record_event(kind, request, status=None):
        if urlsplit(request.url).path != '/audio':
            return
        now = time.monotonic()
        with relay.lock:
            reserved = max(0, relay.shared_clock['down'] - now)
        events.append(dict(event=kind, profile=request.post_data_json.get('profile', 'stereo'),
                           seconds=round(now - start, 3), reserved_down_ms=round(reserved * 1000),
                           status=status))

    desk.page.on('request', lambda request: record_event('request', request))
    desk.page.on('requestfailed', lambda request: record_event('aborted', request))
    desk.page.on('requestfinished', lambda request: record_event('finished', request))
    desk.page.on('response', lambda response: record_event('response', response.request, response.status))
    relay.set_shared_rate(args.drop_to_kbps * 1000)
    if args.restore_after is not None:
        desk.page.wait_for_timeout(args.restore_after * 1000)
        relay.set_shared_rate(args.link_kbps * 1000)
        result['rate_restored_after_seconds'] = round(time.monotonic() - start, 3)
    else:
        def settled():
            if desk.status_snapshot()['state'] != 'connected':
                return 'disconnected'
            if any(reply == [200, 'voice'] for reply in result['audio_responses']):
                return 'voice'

        result['transition'] = wait(settled, 'voice response after rate reduction or connection loss', 11)
        result['transition_seconds'] = round(time.monotonic() - start, 3)


def longest_audio_gap(pcm):
    raw = pcm.read_bytes()
    block = AUDIO['FRAME_BYTES'] * 5
    matched = []
    for i in range(0, len(raw) - block + 1, block):
        power = AUDIO['tone_powers'](raw[i:i + block])
        matched.append(AUDIO['stereo_present'](power) or all(min(channel) > 1500 for channel in power))
    first = matched.index(True)
    after_last = len(matched) - matched[::-1].index(True)
    return max((sum(1 for _ in group) * 100 for value, group in groupby(matched[first:after_last])
                if not value), default=0)


def exercise(base, args, result):
    releases = AUDIO['Releases'](args.bundle_store.resolve(strict=True))
    product, manifest = releases.validate(args.bundle)
    result['commit'] = manifest['commit']
    result['payload_sha256'] = manifest['payload']['sha256']
    launcher = [sys.executable, str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                'launch', '--bundle', args.bundle, '--']
    home, run, tone, pcm = (base/name for name in ('home', 'session', 'tone.pcm', 'browser.pcm'))
    home.mkdir(mode=0o700)
    AUDIO['generate_tone'](tone)
    with sync_playwright() as playwright, ExitStack() as scope:
        _, session = scope.enter_context(AUDIO['LAUNCH'](
            run, home, None, demo=False, remote=True, extra_args=['--with-remote-audio'],
            session_root=product, launcher=launcher))
        control = scope.enter_context(ControlClient(session['runtime']))
        browser, speaker, log = scope.enter_context(AUDIO['audio_browser'](base, run, playwright, args.firefox_executable))
        source = runpy.run_path(str(product/'scripts/remote_audio.py'))['AudioRuntime'](session['runtime'])
        relay = FaultProxy(urlsplit(session['remote']['url']).port, delay=.075,
                           bits_per_second=args.link_kbps * 1000, shared_rate=True, watch_stream='/audio')
        scope.callback(relay.close)
        link = relay.url((run/'remote-url').read_text().strip())
        desk = AUDIO['Viewer'](browser.page, run, session, control, link=link,
                               ready_timeout_ms=AUDIO['SHARED_LINK_READY_TIMEOUT_MS'])
        original_lease = desk.leases[-1]
        browser.focus()
        position = render_fixture(scope, product, session, control, home, log)
        canvas = browser.page.locator('#desktop canvas')
        wait(lambda: canvas.evaluate(READ_MOTION, position) is not None, 'animated pixels reach the browser', 10)
        startup_rate = browser.page.locator('#bandwidth-saving').get_attribute('data-startup-bits-per-second')
        if args.manual_stereo:
            desk.voice.check()
            desk.voice.uncheck()
            assert desk.voice.get_attribute('data-mode') == 'manual'
        result.update(browser_version=browser.browser.version,
                      profile='voice' if desk.voice.is_checked() else 'stereo',
                      startup_bits_per_second=int(startup_rate) if startup_rate else None,
                      audio_status_codes=[], audio_responses=[])

        def audio_response(response):
            if urlsplit(response.url).path == '/audio':
                result['audio_status_codes'].append(response.status)
                result['audio_responses'].append([response.status, response.request.post_data_json.get('profile', 'stereo')])

        browser.page.on('response', audio_response)
        with AUDIO['capture_speech'](speaker, pcm), AUDIO['playing_tone'](source, tone, log):
            desk.start()
            capture = wait(lambda: AUDIO['remote_capture'](source), 'remote monitor capture')
            result['starting_sample_specification'] = capture['sample_specification']
            if args.drop_to_kbps:
                assert capture['sample_specification'] == 's16le 2ch 48000Hz'
                change_rate(args, desk, relay, speaker, result)
            result['profile'] = 'voice' if desk.voice.is_checked() else 'stereo'
            capture = AUDIO['remote_capture'](source)
            result['capture_sample_specification'] = capture['sample_specification'] if capture else None
            monitor(desk, relay, pcm, position, result)
            assert desk.leases == [original_lease], 'the browser may use only its original connection'
        if args.drop_to_kbps:
            result['longest_unmatched_interval_ms'] = longest_audio_gap(pcm)
        if result['final_browser']['state'] == 'connected':
            browser.page.screenshot(path=str(base/'motion-and-audio.png'))
    assert releases.validate(args.bundle) == (product, manifest)
    result['sealed_after_run'] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle-store', type=Path, required=True)
    parser.add_argument('--bundle', required=True)
    parser.add_argument('--link-kbps', type=int, default=1000)
    parser.add_argument('--drop-to-kbps', type=int, help='reduce the link rate during stereo playback')
    parser.add_argument('--restore-after', type=float, help='restore the original rate after this many seconds')
    parser.add_argument('--manual-stereo', action='store_true', help='explicitly choose stereo before playback')
    parser.add_argument('--max-switch-gap-ms', type=int, help='fail if the tone gap during a profile switch exceeds this')
    parser.add_argument('--firefox-executable', type=Path, help='use a Playwright-patched Firefox')
    parser.add_argument('--expect', choices=['voice', 'stereo'], required=True)
    args = parser.parse_args()
    if args.link_kbps <= 0:
        parser.error('--link-kbps must be positive')
    if args.drop_to_kbps is not None and not 0 < args.drop_to_kbps < args.link_kbps:
        parser.error('--drop-to-kbps must be positive and less than --link-kbps')
    if args.restore_after is not None and (not args.drop_to_kbps or not 0 < args.restore_after <= 10):
        parser.error('--restore-after requires --drop-to-kbps and must be between 0 and 10 seconds')
    if args.max_switch_gap_ms is not None and (args.max_switch_gap_ms < 0 or not args.drop_to_kbps
                                              or args.restore_after is not None or args.expect != 'voice'):
        parser.error('--max-switch-gap-ms requires a permanent rate drop with --expect voice')
    base = Path(tempfile.mkdtemp(prefix='remote-audio-motion-', dir=ROOT/'.local'))
    print(base, flush=True)
    result = dict(passed=False, bundle=args.bundle, shared_link_kbps=args.link_kbps, one_way_delay_ms=75,
                  drop_to_kbps=args.drop_to_kbps, manual_stereo=args.manual_stereo,
                  source_sha256={name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in (
                      'scripts/verify-remote-audio-motion.py', 'scripts/verify-remote-audio.py',
                      'scripts/network_fault.py', 'tests/clients/render_probe.py', 'tests/clients/RenderProbe.qml')})
    try:
        exercise(base, args, result)
        assert result['same_lease'] and result['final_owner_phase'] == 'active'
        assert result['final_browser']['state'] == 'connected', result['final_browser']
        assert result['profile'] == args.expect, result['profile']
        specification = 's16le 1ch 24000Hz' if args.expect == 'voice' else 's16le 2ch 48000Hz'
        assert result['capture_sample_specification'] == specification
        if args.drop_to_kbps and args.restore_after is None:
            assert result['transition'] == args.expect and result['transition_seconds'] <= 5
        if args.restore_after is not None and args.expect == 'stereo':
            assert result['audio_responses'] == [[200, 'stereo']], result['audio_responses']
        if args.max_switch_gap_ms is not None:
            assert result['longest_unmatched_interval_ms'] <= args.max_switch_gap_ms, result['audio_events_after_drop']
        assert len({pixel for _, pixel in result['motion_samples'] if pixel is not None}) > 1
        assert 200 in result['audio_status_codes'] and all(result['downstream_bytes'].values())
        assert result['windows_100ms'] >= (MOTION_SECONDS - 1) * 10 and not result['silent_seconds'], result
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error) or repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')


if __name__ == '__main__':
    main()
