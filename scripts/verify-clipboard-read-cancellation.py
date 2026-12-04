#!/usr/bin/env python3
"""Check sensitive clipboard pipe lifetime across cancellation and shared reads."""
import argparse
from array import array
import fcntl
import hashlib
import json
import os
from pathlib import Path
import runpy
import tempfile
import termios
import time

from control_client import ControlClient
from selection_fixture import SelectionFixture, build_client
from validation import wait
from validation_dock import activate_window
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))
MIME = 'text/plain;charset=utf-8'
ALTERNATE = 'text/plain'
CANCELLED_READS = 12


def pipe_ids(pid):
    pipes = set()
    for descriptor in Path('/proc', str(pid), 'fd').iterdir():
        try:
            target = os.readlink(descriptor)
        except FileNotFoundError:
            continue
        if target.startswith('pipe:['):
            pipes.add(target)
    return pipes


def exercise(desk, source, receiver, result, *, menu_retry, protected_retry, protected_shared, alternate_lifetime,
             shared_pressure):
    def activate(client):
        window = wait(lambda: next((item for item in desk.state()['windows']
                                    if item['pid'] == client.process.pid and item['mapped']
                                    and item['visible'] and item['buffer']), None),
                      'the selection client has a visible window')
        activate_window(desk.control, desk.run, window['id'], desk.send)
        client.wait(lambda state: state['keyboard_focus'], 'selection client has input focus')

    def generation():
        return desk.control.request('metrics')['clipboard_generation']

    if alternate_lifetime:
        exercise_alternate_lifetime(desk, source, receiver, result, activate, generation)
        return

    payload = desk.run / 'payload.txt'
    protected = protected_retry or protected_shared or shared_pressure is not None
    pattern = b'Sensitive transfer still works after cancellation. '
    if shared_pressure in ('full-at-eof', 'reader-blocks-source'):
        size = 4 * 1024 * 1024 + 4096
        if shared_pressure == 'reader-blocks-source':
            size += 65536
        text = (pattern * ((size + len(pattern) - 1) // len(pattern)))[:size]
    else:
        text = pattern * (26_000 if protected else 2_600)
    payload.write_bytes(text)
    activate(source)
    desk.send('key', 'Tab')
    source.wait(lambda state: state['input_serial'], 'the source receives a trusted key')
    previous = generation()
    source.command('hold-send', MIME)
    source.command('offer', MIME, payload, 'application/x-luma-sensitive', payload)
    if protected or menu_retry:
        source.command('send-once')
    selected = wait(lambda: current if (current := generation()) > previous else None,
                    'the sensitive offer becomes current')
    activate(receiver)
    receiver.wait(lambda state: MIME in state['mimes'], 'the Chromium clipboard offer reaches the receiver')
    source.command('sync')

    if menu_retry:
        exercise_menu_retry(desk, source, receiver, text, result)
        assert generation() == selected
        return
    if protected_retry:
        exercise_protected_retry(desk, source, receiver, text, result)
        assert generation() == selected
        return
    if protected_shared or shared_pressure:
        exercise_protected_shared(desk, source, receiver, text, result, pressure=shared_pressure)
        assert generation() == selected
        return

    core_pid = desk.session['compositor_pid']
    source_pid = source.process.pid
    destination = desk.run / 'received.txt'
    cancelled_sends = set()

    def receive(paused):
        previous_sends = source.state()['send']['transfers']
        previous_id = max((row['id'] for row in previous_sends), default=0)
        source_before = pipe_ids(source_pid)
        receiver.command('receive', MIME, destination, paused)
        send = source.wait(lambda state: next((row for row in state['send']['transfers']
                                               if row['id'] > previous_id and row['active']), None),
                           'the source is holding the requested send')
        (pipe,) = pipe_ids(source_pid) - source_before
        assert pipe in pipe_ids(core_pid), 'the receiving path must use a compositor relay'
        return pipe, send['id']

    for index in range(CANCELLED_READS):
        pipe, send_id = receive('1')
        cancelled_sends.add(send_id)
        started = time.monotonic()
        receiver.command('cancel')
        try:
            wait(lambda: pipe not in pipe_ids(core_pid), 'cancelling the receive releases the upstream pipe', 1)
        finally:
            result['cancellations'].append({
                'round': index + 1,
                'relay_closed': pipe not in pipe_ids(core_pid),
                'producer_still_holds_writer': pipe in pipe_ids(source_pid),
                'elapsed_ms': round(1000 * (time.monotonic() - started)),
            })
        assert result['cancellations'][-1]['producer_still_holds_writer']
        assert receiver.state()['keyboard_focus'] and generation() == selected

    _, fresh_id = receive('0')
    source.command('resume-send')
    receiver.wait(lambda state: state['receive']['eof'], 'the new clipboard transfer reaches EOF')
    assert destination.read_bytes() == text
    transfers = source.wait(
        lambda state: ({row['id']: row for row in state['send']['transfers']}
                       if not state['send']['active'] else None),
        'the producer completes the new send and observes the cancelled readers',
    )
    assert all(transfers[send_id]['bytes'] == 0 for send_id in cancelled_sends)
    assert transfers[fresh_id]['bytes'] == len(text)
    assert generation() == selected
    result['delivered_bytes'] = len(text)
    print(f'{CANCELLED_READS} cancelled reads closed; the next paste delivered {len(text)} bytes', flush=True)


def exercise_menu_retry(desk, source, receiver, text, result):
    core_pid = desk.session['compositor_pid']
    source_pid, receiver_pid = source.process.pid, receiver.process.pid
    source_before, receiver_before = pipe_ids(source_pid), pipe_ids(receiver_pid)
    receiver.command('receive', MIME, desk.run / 'cancelled.txt', '1')
    first = source.wait(lambda state: next((row for row in state['send']['transfers'] if row['active']), None),
                        'the one-shot source is waiting to write to the original receiver')
    assert first['bytes'] == 0
    (upstream,) = pipe_ids(source_pid) - source_before
    (downstream,) = pipe_ids(receiver_pid) - receiver_before
    assert {upstream, downstream} <= pipe_ids(core_pid)

    receiver.command('cancel')
    wait(lambda: downstream not in pipe_ids(core_pid), 'cancelling closes the recipient pipe', 0.5)
    result['upstream_retained_after_cancel'] = upstream in pipe_ids(core_pid)
    destination = desk.run / 'received.txt'
    receiver.command('receive', MIME, destination, '0')
    source.command('resume-send')
    receiver.wait(lambda state: state['receive']['eof'], 'the retried menu receive reaches EOF')
    transfers = source.wait(lambda state: not state['send']['active'] and state['send']['transfers'],
                            'the one-shot producer finishes its sends')
    received = destination.read_bytes()
    result.update(expected_bytes=len(text), expected_sha256=hashlib.sha256(text).hexdigest(),
                  delivered_bytes=len(received), delivered_sha256=hashlib.sha256(received).hexdigest(),
                  sends=transfers)
    assert received == text, result
    assert result['upstream_retained_after_cancel']
    assert len(transfers) == 1 and transfers[0]['id'] == first['id'] and transfers[0]['done']
    print(f'One source send delivered all {len(received)} bytes after a pre-write menu retry', flush=True)


def begin_protected_capture(desk, source, receiver):
    sender_pipes = pipe_ids(source.process.pid)
    assert not source.state()['send']['transfers']

    before = receiver.state()['input_serial']
    desk.send('keydown', 'Control_L')
    try:
        control_serial = receiver.wait(lambda state: state['input_serial'] != before and state['input_serial'],
                                       'the recipient receives the modifier press')
        desk.send('key', 'v')
    finally:
        desk.send('keyup', 'Control_L')
    source.wait(lambda state: state['send']['active'], 'the protected shortcut requests the held transfer')
    assert receiver.state()['input_serial'] == control_serial
    (upstream,) = pipe_ids(source.process.pid) - sender_pipes
    source.command('resume-send')
    receiver.wait(lambda state: state['input_serial'] != control_serial, 'the compositor replays the paste key')
    return upstream


def exercise_protected_retry(desk, source, receiver, text, result):
    core_pid = desk.session['compositor_pid']
    recipient_pipes = pipe_ids(receiver.process.pid)
    upstream = begin_protected_capture(desk, source, receiver)

    receiver.command('receive', MIME, desk.run / 'cancelled.txt', '1')
    (downstream,) = pipe_ids(receiver.process.pid) - recipient_pipes
    wait(lambda: downstream in pipe_ids(core_pid), 'the compositor starts forwarding the capture', 0.5)
    assert source.state()['send']['transfers'][0]['active'], 'the source must still be streaming'
    receiver.command('cancel')
    wait(lambda: downstream not in pipe_ids(core_pid), 'the cancelled destination closes', 0.5)
    result['upstream_retained_after_cancel'] = upstream in pipe_ids(core_pid)

    destination = desk.run / 'received.txt'
    receiver.command('receive', MIME, destination, '0')
    receiver.wait(lambda state: state['receive']['eof'], 'the retried clipboard read reaches EOF')
    transfers = source.wait(lambda state: not state['send']['active'] and state['send']['transfers'],
                            'the producer closes its send descriptors')
    received = destination.read_bytes()
    result.update(expected_bytes=len(text), expected_sha256=hashlib.sha256(text).hexdigest(),
                  delivered_bytes=len(received), delivered_sha256=hashlib.sha256(received).hexdigest(),
                  sends=transfers)
    assert received == text, f'the retry received {len(received)} of {len(text)} bytes'
    assert result['upstream_retained_after_cancel']
    assert len(transfers) == 1 and transfers[0]['done'] and transfers[0]['bytes'] == len(text)
    assert desk.control.request('metrics')['clipboard_snapshot_formats'] == 0
    print(f'One source send delivered {len(received)} bytes after the original reader cancelled', flush=True)


def exercise_protected_shared(desk, source, receiver, text, result, *, pressure):
    core_pid = desk.session['compositor_pid']
    before = pipe_ids(receiver.process.pid)
    begin_protected_capture(desk, source, receiver)
    slow = desk.run / 'parked.txt'
    receiver.command('receive', MIME, slow, '1', 'page')
    (paused_pipe,) = pipe_ids(receiver.process.pid) - before
    wait(lambda: paused_pipe in pipe_ids(core_pid), 'the compositor opens the paused one-page destination', 0.5)
    receiver.command('park-receive')

    fast = desk.run / 'active.txt'
    started = time.monotonic()
    both_paused = pressure == 'both-paused'
    before_fast = pipe_ids(receiver.process.pid)
    receiver.command('receive', MIME, fast, '1' if both_paused else '0')
    if both_paused:
        (fast_pipe,) = pipe_ids(receiver.process.pid) - before_fast
        wait(lambda: all(pending_pipe_bytes(receiver.process.pid, pipe) > 0 for pipe in (paused_pipe, fast_pipe)),
             'both destinations have buffered data before the pause')
        time.sleep(1.2)
        result['pipes_after_pause'] = [pipe in pipe_ids(core_pid) for pipe in (paused_pipe, fast_pipe)]
        receiver.command('read')
    receiver.wait(lambda state: state['receive']['eof'], 'the active reader reaches EOF')
    result['active_elapsed_ms'] = round(1000 * (time.monotonic() - started))
    result['parked_pipe_still_open'] = paused_pipe in pipe_ids(core_pid)
    assert paused_pipe in pipe_ids(receiver.process.pid) and slow.stat().st_size == 0

    receiver.command('resume-parked-receive')
    receiver.wait(lambda state: state['receive']['eof'], 'the resumed reader reaches EOF')
    transfers = source.wait(lambda state: not state['send']['active'] and state['send']['transfers'],
                            'the producer finishes its single send')
    received = {label: path.read_bytes() for label, path in (('active', fast), ('parked', slow))}
    result.update(expected_bytes=len(text), expected_sha256=hashlib.sha256(text).hexdigest(),
                  readers={label: dict(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
                           for label, data in received.items()}, sends=transfers)
    assert received['active'] == text
    assert len(transfers) == 1 and transfers[0]['done'] and transfers[0]['bytes'] == len(text)
    assert desk.control.request('metrics')['clipboard_snapshot_formats'] == 0
    if pressure == 'reader-blocks-source':
        assert not result['parked_pipe_still_open'] and received['parked'] == text[:4096], result
        print(f'The active reader received all {len(text)} bytes after the blocked reader was released', flush=True)
    else:
        assert result['parked_pipe_still_open'] and received['parked'] == text, result
        if both_paused:
            assert all(result['pipes_after_pause']), result
        print(f'Both readers received the same {len(text)} bytes from one captured source', flush=True)


def pending_pipe_bytes(pid, pipe):
    for path in Path('/proc', str(pid), 'fd').iterdir():
        try:
            if os.readlink(path) != pipe:
                continue
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        except FileNotFoundError:
            continue
        try:
            count = array('i', [0])
            fcntl.ioctl(fd, termios.FIONREAD, count, True)
            return count[0]
        finally:
            os.close(fd)
    return 0


def exercise_alternate_lifetime(desk, source, receiver, result, activate, generation):
    core_pid = desk.session['compositor_pid']
    source_pid, receiver_pid = source.process.pid, receiver.process.pid
    payload, empty = desk.run / 'fallback.txt', desk.run / 'empty.txt'
    text = b'Alternate text from the original source. ' * 3600
    payload.write_bytes(text)
    empty.touch()
    cases = result['alternate_lifetime'] = []

    for boundary, committed in (('focus', False), ('generation', False), ('focus', True), ('generation', True)):
        activate(source)
        before = source.state()['input_serial']
        desk.send('key', 'Tab')
        source.wait(lambda s: s['input_serial'] != before, 'source receives its selection serial')
        old_generation = generation()
        source.command('hold-send', ALTERNATE)
        publication = source.command('offer', MIME, empty, ALTERNATE, payload,
                                     'application/x-luma-sensitive', payload)['source']['generation']
        selected = wait(lambda: current if (current := generation()) > old_generation else None,
                        'both sensitive representations become current')
        activate(receiver)
        receiver.wait(lambda s: MIME in s['mimes'] and ALTERNATE in s['mimes'],
                      'receiver sees the original formats')

        def sends(state):
            return [row for row in state['send']['transfers'] if row['source_generation'] == publication]

        before_source, before_receiver = pipe_ids(source_pid), pipe_ids(receiver_pid)
        receipt = desk.run / f'alternate-{boundary}-{committed}.txt'
        receiver.command('receive', MIME, receipt, '1' if committed else '0', 'page')
        source.wait(lambda s: any(row['mime'] == ALTERNATE and row['active'] for row in sends(s)),
                    'the empty primary has advanced to the held alternate')
        (upstream,) = pipe_ids(source_pid) - before_source
        assert upstream in pipe_ids(core_pid)

        if committed:
            (downstream,) = pipe_ids(receiver_pid) - before_receiver
            source.command('resume-send')
            wait(lambda: pending_pipe_bytes(receiver_pid, downstream) > 0,
                 'the paused receiver has already been sent bytes')
            assert source.state()['send']['active']

        if boundary == 'focus':
            activate(source)
            receiver.wait(lambda s: not s['keyboard_focus'], 'receiver lost keyboard focus')
            assert generation() == selected
        else:
            before = receiver.state()['input_serial']
            desk.send('key', 'Tab')
            receiver.wait(lambda s: s['input_serial'] != before, 'focused receiver gets a new copy serial')
            receiver.command('offer', MIME, payload, 'application/x-luma-sensitive', payload)
            wait(lambda: generation() > selected, 'a replacement selection supersedes the old source')
            assert receiver.state()['keyboard_focus']

        if not committed:
            try:
                wait(lambda: upstream not in pipe_ids(core_pid), 'obsolete alternate closes before it can write', 1)
            except AssertionError:
                pass
        closed_at_boundary = upstream not in pipe_ids(core_pid)
        if committed:
            receiver.command('read')
        else:
            source.command('resume-send')
        receiver.wait(lambda s: s['receive']['eof'], 'the alternate destination reaches EOF')
        producer = source.wait(lambda s: rows if (rows := sends(s)) and all(not row['active'] for row in rows)
                               else None, 'both upstream jobs finish')
        observed = receipt.read_bytes()
        expected = text if committed else b''
        source_bytes = sorted((row['mime'], row['bytes']) for row in producer)
        passed = (closed_at_boundary != committed and observed == expected
                  and source_bytes == sorted([(MIME, 0), (ALTERNATE, len(expected))]))
        cases.append(dict(boundary=boundary, committed=committed, closed_at_boundary=closed_at_boundary,
                          expected_bytes=len(expected), received_bytes=len(observed),
                          sha256=hashlib.sha256(observed).hexdigest(), passed=passed))
        if passed:
            print(f'Alternate lifetime verified at {boundary}, already delivering={committed}', flush=True)

    assert all(case['passed'] for case in cases), cases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--remote-input', action='store_true')
    scenarios = parser.add_mutually_exclusive_group()
    scenarios.add_argument('--menu-retry', action='store_true')
    scenarios.add_argument('--protected-retry', action='store_true')
    scenarios.add_argument('--protected-shared', action='store_true')
    scenarios.add_argument('--alternate-lifetime', action='store_true')
    scenarios.add_argument('--shared-pressure', choices=('both-paused', 'full-at-eof', 'reader-blocks-source'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='clipboard-read-cancellation-', dir=ROOT / '.local/verification'))
    print(base, flush=True)
    run, home = base / 'session', base / 'home'
    home.mkdir()
    launch = SESSION['launch']
    result = {'passed': False, 'remote_input': args.remote_input, 'menu_retry': args.menu_retry,
              'protected_retry': args.protected_retry,
              'protected_shared': args.protected_shared, 'shared_pressure': args.shared_pressure, 'cancellations': []}
    if args.installed_bundle:
        _, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'payload')}
    try:
        binary = build_client(base / 'build')
        with launch(run, home, None, remote=args.remote_input, demo=False,
                    extra_args=('--profile', 'release')) as (process, session):
            with (ControlClient(session['runtime']) as control,
                  SelectionFixture(binary, session, run) as source,
                  SelectionFixture(binary, session, run, name='recipient', app_id='chromium') as receiver):
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(SESSION['Desktop'](run, session, control, remote), source, receiver, result,
                             menu_retry=args.menu_retry, protected_retry=args.protected_retry,
                             protected_shared=args.protected_shared,
                             alternate_lifetime=args.alternate_lifetime, shared_pressure=args.shared_pressure)
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0
        result['passed'] = True
    finally:
        (base / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
