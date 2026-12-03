#!/usr/bin/env python3
"""Check that cancelled sensitive reads release their clipboard pipes."""
import argparse
import json
import os
from pathlib import Path
import runpy
import tempfile
import time

from control_client import ControlClient
from selection_fixture import SelectionFixture, build_client
from validation import wait
from validation_dock import activate_window
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))
MIME = 'text/plain;charset=utf-8'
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


def exercise(desk, source, receiver, result):
    def activate(client):
        window = wait(lambda: next((item for item in desk.state()['windows']
                                    if item['pid'] == client.process.pid and item['mapped']
                                    and item['visible'] and item['buffer']), None),
                      'the selection client has a visible window')
        activate_window(desk.control, desk.run, window['id'], desk.send)
        client.wait(lambda state: state['keyboard_focus'], 'selection client has input focus')

    def generation():
        return desk.control.request('metrics')['clipboard_generation']

    payload = desk.run / 'payload.txt'
    text = b'Sensitive transfer still works after cancellation. ' * 2600
    payload.write_bytes(text)
    activate(source)
    desk.send('key', 'Tab')
    source.wait(lambda state: state['input_serial'], 'the source receives a trusted key')
    previous = generation()
    source.command('hold-send', MIME)
    source.command('offer', MIME, payload, 'application/x-luma-sensitive', payload)
    selected = wait(lambda: current if (current := generation()) > previous else None,
                    'the sensitive offer becomes current')
    activate(receiver)
    receiver.wait(lambda state: MIME in state['mimes'], 'the Chromium clipboard offer reaches the receiver')
    source.command('sync')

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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='clipboard-read-cancellation-', dir=ROOT / '.local/verification'))
    print(base, flush=True)
    run, home = base / 'session', base / 'home'
    home.mkdir()
    launch = SESSION['launch']
    result = {'passed': False, 'remote_input': args.remote_input, 'cancellations': []}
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
                    exercise(SESSION['Desktop'](run, session, control, remote), source, receiver, result)
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0
        result['passed'] = True
    finally:
        (base / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
