#!/usr/bin/env python3
"""Verify XWayland clipboard and primary ownership when a Wayland source exits."""
import argparse
import json
import os
from pathlib import Path
import runpy
import signal
import tempfile

from control_client import ControlClient
from releasectl import Releases
from selection_fixture import SelectionFixture, build_client
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput
from x11_selection_client import X11Selection

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
REFERENCE = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
TARGETS = {'CLIPBOARD': 'clipboard_generation', 'PRIMARY': 'primary_generation'}
MIME = 'text/plain;charset=utf-8'


def kill(pid):
    descriptor = os.pidfd_open(pid)
    try:
        signal.pidfd_send_signal(descriptor, signal.SIGKILL)
    finally:
        os.close(descriptor)


def exercise(desk, raw, client, binary, record, evidence, *, retain_copied_text, prepare_ordinary_copy):
    session, control, run = desk.session, desk.control, desk.run

    def window(pid):
        return wait(lambda: next((w for w in desk.state()['windows'] if w['pid'] == pid
                                  and w['mapped'] and w['visible'] and w['buffer']), None),
                    f'visible window for {pid}')

    def activate(pid):
        activate_window_menu(control, run, window(pid)['id'], desk.send)

    def snapshot():
        metrics = control.request('metrics')
        return {target: dict(owner=raw.owner(target), generation=metrics[field])
                for target, field in TARGETS.items()}

    requester = raw.create('Selection lifetime recipient')

    def x11_read(selection, target='UTF8_STRING'):
        raw.convert(requester, target, selection)
        received = wait(lambda: raw.take(31, lambda event: event.requestor == requester
                                         and event.selection == raw.atom(selection)
                                         and event.target == raw.atom(target)),
                        f'XWayland {selection} conversion')
        if not received.property:
            return None
        _, encoding, value = raw.property_value(requester, received.property)
        raw.delete(requester, received.property)
        assert encoding == (32 if target == 'TARGETS' else 8)
        return value

    initial = snapshot()
    gtk = session['gtk_pid']
    activate(gtk)
    left, top, width, height = wait(lambda: SESSION['read'](run/'gtk-geometry.json').get('entry'), 'GTK entry')
    desk.click(window(gtk), dict(x=left, y=top, width=width, height=height))
    text = 'native-selection-lifetime'
    desk.send('type', '--clearmodifiers', '--', text)
    wait(lambda: SESSION['read'](run/'gtk-state.json').get('text') == text, 'GTK receives the source text')
    desk.send('key', 'ctrl+a', 'ctrl+c')

    def both_published():
        value = snapshot()
        if all(item['owner'] and item['generation'] > initial[target]['generation'] for target, item in value.items()):
            return value

    active = wait(both_published, 'GTK publishes both clipboard and primary')
    if retain_copied_text:
        wait(lambda: control.request('metrics')['clipboard_snapshot_formats'], 'GTK copy is fully captured')
    assert all(x11_read(target, 'TARGETS') is None for target in TARGETS)
    activate(session['x11_pid'])
    evidence['before_x11_focus'] = active

    def fresh_owners():
        focused = evidence['after_x11_focus'] = snapshot()
        assert all(focused[t]['generation'] == active[t]['generation'] for t in TARGETS)
        return all(item['owner'] and item['owner'] != active[t]['owner'] for t, item in focused.items())

    wait(fresh_owners, 'both native selections announce fresh X11 owners on focus', 3)
    assert all(raw.atom('UTF8_STRING') in x11_read(target, 'TARGETS') for target in TARGETS)
    record('the two denied offers gain fresh X11 owners and publish their real formats on focus')
    assert all(x11_read(target) == text.encode() for target in TARGETS)
    record('the live Wayland GTK clipboard and primary both deliver exact bytes to the real X11 peer')

    kill(gtk)
    wait(lambda: all(w['pid'] != gtk for w in desk.state()['windows']), 'GTK source window is gone')

    def retired_owners():
        current = snapshot()
        if current['PRIMARY']['owner']:
            return False
        owner = current['CLIPBOARD']['owner']
        return owner != active['CLIPBOARD']['owner'] and bool(owner) == retain_copied_text

    try:
        wait(retired_owners, 'XWayland updates both owners after the source exits', 3)
    finally:
        evidence.update(before_exit=active, after_exit=snapshot())
    assert all(evidence['after_exit'][target]['generation'] > active[target]['generation'] for target in TARGETS)
    assert x11_read('PRIMARY') is None
    assert x11_read('CLIPBOARD') == (text.encode() if retain_copied_text else None)
    if retain_copied_text:
        record('source exit retains the completed clipboard and clears PRIMARY in XWayland')
    else:
        record('source exit clears both X11 owners and invalidates both compositor selection generations')

    # A later native publisher must be usable through the same seat and XWayland.
    activate(client.process.pid)
    desk.send('key', 'a')
    client.wait(lambda state: state['input_serial'], 'a real focused input serial')
    payload = run/'new-offer.txt'
    payload.write_text('replacement-selection')
    generation = snapshot()['CLIPBOARD']['generation']
    client.command('transient-offer', MIME, payload)
    client.command('sync')
    wait(lambda: snapshot()['CLIPBOARD']['generation'] >= generation+2 and not raw.owner(),
         'publishing and destroying one source in the same Wayland batch leaves no X11 owner')
    record('a source destroyed with its publication cannot leave a pending X11 owner')

    client.command('offer', MIME, payload)
    wait(lambda: raw.owner(), 'new Wayland clipboard becomes available in XWayland')
    activate(session['x11_pid'])
    assert x11_read('CLIPBOARD') == payload.read_bytes()
    assert not raw.owner('PRIMARY')
    record('a fresh native source can offer clipboard data without resurrecting the old primary')

    if prepare_ordinary_copy:
        activate(client.process.pid)
        desk.send('key', 'a')
        client.wait(lambda state: state['input_serial'], 'a new focused input serial')
        client.command('hold-send', MIME)
        client.command('offer', MIME, payload)
        client.wait(lambda state: state['send']['active'], 'the next Wayland offer is being prepared')
        activate(session['x11_pid'])

    # Keep the new X11 owner's TARGETS reply pending until the previous native owner dies.
    external = raw.create('Replacement X11 selection owner')
    raw.own(external)
    request = wait(lambda: raw.take(30, lambda event: event.owner == external
                                    and event.target == raw.atom('TARGETS')), 'XWayland checks the new X11 owner')
    if prepare_ordinary_copy:
        client.command('resume-send')
        wait(lambda: control.request('metrics')['clipboard_snapshot_formats'], 'the previous native offer finishes reading')
        assert raw.owner() == external
        record('completing an older Wayland offer preserves the new X11 owner and pending TARGETS')
    kill(client.process.pid)
    wait(lambda: all(w['pid'] != client.process.pid for w in desk.state()['windows']), 'previous native client is gone')
    assert raw.owner() == external
    generation = snapshot()['CLIPBOARD']['generation']
    raw.targets(request, ['UTF8_STRING'])
    wait(lambda: snapshot()['CLIPBOARD']['generation'] > generation, 'late X11 TARGETS becomes the current offer')
    with SelectionFixture(binary, session, run, name='recipient') as receiver:
        activate(receiver.process.pid)
        receiver.wait(lambda state: MIME in state['mimes'], 'native receiver sees the replacement X11 offer')
        destination = run/'received.txt'
        receiver.command('receive', MIME, destination, '0')

        def serve_data():
            while request := raw.take(30, lambda event: event.owner == external
                                      and event.selection == raw.atom('CLIPBOARD')
                                      and event.target == raw.atom('UTF8_STRING')):
                raw.data(request, b'new X11 payload')
            return receiver.state()['receive']['eof']

        wait(serve_data, 'the new X11 owner provides the actual payload')
        assert destination.read_bytes() == b'new X11 payload'
    record('a previous native exit preserves the new X11 owner and its pending MIME negotiation')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--retain-copied-text', action=argparse.BooleanOptionalAction, default=True,
                        help='expect the completed Ctrl+C clipboard to survive the source exit')
    parser.add_argument('--prepare-ordinary-copy', action='store_true',
                        help='also complete a delayed ordinary copy during X11 owner negotiation')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='selection-source-lifetime-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run, home = base/'session', base/'home'
    home.mkdir(mode=0o700)
    options, package = {}, {}
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, package = releases.validate(name)
        options = dict(session_root=product, launcher=['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'),
                                                      '--store', str(releases.store), 'launch', '--bundle', name, '--'])
    before = tuple(map(path_identity, REFERENCE))
    result = dict(passed=False, remote=args.remote_input, bundle_commit=package.get('commit'), checks=[])

    def record(label):
        result['checks'].append(label)
        print(label, flush=True)

    try:
        binary = build_client(base/'build')
        extra = ('--with-gtk', '--with-x11')
        if not package:
            extra += ('--profile', args.profile)
        with SESSION['launch'](run, home, None, remote=args.remote_input,
                               extra_args=extra, **options) as (_, session):
            assert session['display'] not in (':0', ':1')
            result['compositor_build'] = session['compositor_build']
            with ControlClient(session['runtime']) as control, SelectionFixture(binary, session, run) as client:
                raw = X11Selection(session['xwayland_display'], session['xwayland_authority'])
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = SESSION['Desktop'](run, session, control, remote)
                    exercise(desk, raw, client, binary, record, result,
                             retain_copied_text=args.retain_copied_text,
                             prepare_ordinary_copy=args.prepare_ordinary_copy)
                finally:
                    raw.close()
                    if remote:
                        remote.close(control)
        assert before == tuple(map(path_identity, REFERENCE))
        if args.installed_bundle:
            assert releases.validate(name)[1] == package
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
