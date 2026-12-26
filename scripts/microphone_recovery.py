"""Measure a live HD link upgrade without reopening the desktop or the microphone."""
from contextlib import contextmanager
import json
from statistics import median
import time

from remote_audio import MICROPHONE_FORMAT
from validation import wait


def _sample(page, desktop, audio):
    sample = page.evaluate('''() => {
        const canvas = document.querySelector('#desktop canvas');
        return {...micMeasure(), size: [canvas.width, canvas.height], replies: micAckRounds.length,
                browser_ms: performance.now()};
    }''')
    sample.update(at_us=time.monotonic_ns() // 1000, down=desktop['sent_down'], wire=audio['sent_up'])
    return sample


def _interval(before, after, frame_bytes):
    captured = after['captured'] - before['captured']
    sent = after['sent'] - before['sent']
    wire = after['wire'] - before['wire']
    assert captured > 0 and 0 <= sent <= captured and wire >= 0
    return dict(ms=round((after['at_us'] - before['at_us']) / 1000, 1),
                audio_clock_ms=round((after['time'] - before['time']) * 1000, 1),
                captured=captured, browser_sent=sent, wire_bytes=wire, desktop_bytes=after['down']-before['down'],
                meets_delivery=sent >= .95 * captured and wire >= .9 * captured * (frame_bytes + 8))


def _resize(desk, proxy, channel, display_session, frame_bytes, report):
    page = desk.page
    with proxy.lock:
        desktop, = [c for c in proxy.connections if c['channel'] == '/websocket' and not c['closed']]
    samples = report['samples'] = [_sample(page, desktop, channel)]
    report.update(bits_per_second=50_000_000, one_way_delay_ms=40,
                  changed_us=proxy.set_shared_rate(50_000_000, delay=.04))
    for width, height in ((1260, 920), (1024, 768), (1488, 984), (1024, 768)):
        if display_session is None:
            page.set_viewport_size(dict(width=width, height=height))
        else:
            display_session.send('Emulation.setDeviceMetricsOverride',
                                 dict(width=width, height=height, deviceScaleFactor=2, mobile=False))

        def resized():
            return page.evaluate('''width => {
                const desktop = document.querySelector('#desktop');
                const canvas = desktop.querySelector('canvas');
                if (document.body.dataset.state !== 'connected' || desktop.inert ||
                        !canvas || devicePixelRatio !== 2 || canvas.width !== 2 * width ||
                        canvas.height !== Math.floor(desktop.getBoundingClientRect().height / 4) * 8) return false;
                return canvas.getContext('2d').getImageData(canvas.width-2, canvas.height-2, 1, 1).data[3] === 255;
            }''', width)

        wait(resized, f'visible recovered HD canvas at {width}', 10)
        snapshot = _sample(page, desktop, channel)
        samples.append(snapshot)
        output, = desk.control.state()['state']['outputs']
        assert output['scale'] == 2
        assert snapshot['size'] == [output['physical_width'], output['physical_height']]
        assert output['presented_configuration_id'] == output['configuration_id']
        assert page.locator('#microphone').get_attribute('aria-pressed') == 'true'
        assert not desktop['closed'] and proxy.latest() is channel
    assert samples[-1]['size'] == samples[0]['size']
    report['resizing'] = _interval(samples[0], samples[-1], frame_bytes)
    return desktop


def _clock_offset_us():
    return (time.time_ns() - time.monotonic_ns()) // 1000


@contextmanager
def _trace_resize(control, report):
    previous = control.request('metrics')['frame_trace']
    generation = previous['generation'] + int(not previous['enabled'])
    baseline = previous['total'] if previous['enabled'] else 0
    if not previous['enabled']:
        assert control.request('trace_frames', enabled=True)['status'] == 'accepted'
    before = _clock_offset_us()
    try:
        yield
    finally:
        # Read the bounded ring once, outside both measured intervals. Never
        # reset a trace started by another observer or reuse its old samples.
        trace = control.request('metrics')['frame_trace']
        after = _clock_offset_us()
        if trace['enabled'] and trace['generation'] == generation:
            if not previous['enabled']:
                assert control.request('trace_frames', enabled=False)['status'] == 'accepted'
            frames = [row for row in trace['samples'] if row['index'] > baseline]
            complete = (bool(frames) and len(frames) == trace['total'] - baseline and
                        all(row['index'] == i for i, row in enumerate(frames, baseline + 1)))
            report['frame_trace'] = dict(trace, samples=frames, complete=complete,
                                         clock_offsets_us=[before, after],
                                         session_monotonic_us=trace['session_epoch_us']-after)
        else:
            report['frame_trace'] = dict(complete=False, samples=[], reason='trace_generation_changed')


def restore_shared_link(desk, proxy, channel, display_session, frame_bytes, window, report):
    page = desk.page
    with _trace_resize(desk.control, report):
        desktop = _resize(desk, proxy, channel, display_session, frame_bytes, report)
    stable = _sample(page, desktop, channel)
    wait(lambda: page.evaluate('micMeasure().captured') >= stable['captured'] + 60,
         'sixty post-resize microphone frames', 6)
    end = _sample(page, desktop, channel)
    report['steady'] = _interval(stable, end, frame_bytes)
    report.update(steady_start_us=stable['at_us'], steady_end_us=end['at_us'], peak_in_flight=end['peak'])
    assert end['peak'] <= window and end['replies'] > stable['replies']
    assert report['steady']['meets_delivery']


def check_windows(trace, peak, changed_us):
    """The original slow link must still meet its 256 KiB bound before the upgrade."""
    assert not trace['truncated']
    sent = [event[1] for event in trace['events'] if event[0] == 'sent']
    pending = trace['unconfirmed']
    assert len(sent) == len(pending) and sent == sorted(sent)
    assert pending and min(pending) > 0 and max(pending) == peak
    split = sum(at < changed_us for at in sent)
    assert 0 < split < len(sent)
    low, restored = max(pending[:split]), max(pending[split:])
    assert low <= 256 * 1024 and restored <= 512 * 1024
    return dict(impaired=low, restored=restored)


def _gateway_interval(audio, start, stop):
    # The browser and gateway count different events at the interval boundaries.
    marks = audio.get('authorization_us')
    if 'authorization_us' in audio:
        assert isinstance(marks, list) and len(marks) == len(audio['rows'])
    frame_us = MICROPHONE_FORMAT['frame_samples'] * 1_000_000 // MICROPHONE_FORMAT['rate']
    auth = []
    full = 0
    slow = dict(count=0, total_us=0)
    if marks is not None:
        slow.update(owner_wait_us=0, request_us=0, reply_us=0)
    for i, (received, authorized, pipe, dropped, ack) in enumerate(audio['rows']):
        if not start <= received < stop:
            continue
        assert received <= authorized <= pipe <= ack and type(dropped) is bool
        if marks is not None:
            locked, written = marks[i]
            assert received <= locked <= written <= authorized
        elapsed = authorized - received
        auth.append(elapsed / 1000)
        full += dropped
        if elapsed > frame_us:
            slow['count'] += 1
            slow['total_us'] += elapsed
            if marks is not None:
                slow['owner_wait_us'] += locked - received
                slow['request_us'] += written - locked
                slow['reply_us'] += authorized - written
    assert auth
    return dict(received=len(auth), pipe_full=full, median_auth_ms=round(median(auth), 3),
                max_auth_ms=round(max(auth), 3), slow_auth=slow)


def check_trace(run, report, peak):
    delivery = json.loads((run/'remote-delivery.json').read_text())
    report['peak_unconfirmed_bytes'] = check_windows(delivery, peak, report['changed_us'])
    path, = run.glob('remote-microphone-delivery-*.json')
    audio = json.loads(path.read_text())
    assert not audio['truncated'] and len(audio['rows']) == audio['frames']
    assert audio['fields'] == ['received_us', 'authorized_us', 'pipe_us', 'dropped', 'ack_us']
    assert sum(row[3] for row in audio['rows']) == audio['dropped']
    for key, start, stop in (('resizing', report['changed_us'], report['samples'][-1]['at_us']),
                             ('steady', report['steady_start_us'], report['steady_end_us'])):
        report[key]['gateway'] = _gateway_interval(audio, start, stop)
