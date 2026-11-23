#!/usr/bin/env python3
"""Verify legacy X11 STRING conversion in private Wayland/XWayland sessions."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import runpy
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
SELECTION = runpy.run_path(str(ROOT/'scripts/verify-selection-requestor-close.py'))
REFERENCE = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
UTF8 = 'text/plain;charset=utf-8'


def exercise(desk, fixture, raw, record, evidence, baseline):
    x11_pid = desk.session['x11_pid']

    def mapped(pid):
        return next((w for w in desk.state()['windows'] if w['pid'] == pid
                     and w['mapped'] and w['visible'] and w['buffer']), None)

    def activate(pid):
        window = wait(lambda: mapped(pid), f'mapped source window {pid}')
        if not window['active']:
            activate_window_menu(desk.control, desk.run, window['id'], desk.send)

    fixture.wait(lambda status: status.get('ready'), 'native source is configured')
    fixture.command('sync')
    wait(lambda: mapped(fixture.process.pid), 'both clients map before changing focus')
    activate(x11_pid)
    owner = raw.create('Legacy X11 clipboard owner')

    def announce(targets):
        raw.own(owner)
        request = wait(lambda: raw.take(30, lambda event: event.owner == owner
                                        and event.target == raw.atom('TARGETS')), 'selection discovery')
        generation = desk.control.request('metrics')['clipboard_generation']
        raw.targets(request, targets)
        wait(lambda: desk.control.request('metrics')['clipboard_generation'] > generation, 'X11 targets publish')
        activate(fixture.process.pid)
        fixture.command('sync')

    def receive(mime, target, name, value, *, incr=False, sent_type=None):
        # Close toolkit probes already issued for this offer before the
        # byte fixture asks for its own independent X11 request window.
        raw.sync()
        while probe := raw.take(30, lambda event: event.owner == owner):
            raw.notify(probe, success=False)
        path = desk.run/name
        fixture.command('receive', mime, path, '0')
        request = wait(lambda: raw.take(30, lambda event: event.owner == owner), f'request for {target}')
        assert request.target == raw.atom(target)
        property_type = raw.atom(sent_type or target)
        if incr:
            raw.start_incr(request, len(value))
            for chunk in (value[:65531], value[65531:]):
                wait(lambda: raw.deleted(request), 'legacy reader acknowledges previous property')
                raw.change(request.requestor, request.property, property_type, chunk)
            wait(lambda: raw.deleted(request), 'legacy reader acknowledges final data chunk')
            raw.change(request.requestor, request.property, property_type, b'')
        else:
            raw.change(request.requestor, request.property, property_type, value)
            raw.notify(request)
        fixture.wait(lambda status: status['receive']['eof'], 'native clipboard read reaches EOF')
        return path.read_bytes()

    announce(['STRING'])
    if baseline:
        assert UTF8 not in fixture.state()['mimes']
        evidence['legacy_offer'] = fixture.state()['mimes']
        record('a STRING-only X11 owner publishes no native text format')
    else:
        fixture.wait(lambda status: UTF8 in status['mimes'], 'STRING offers native UTF-8')
        short = 'Café £ Ø\tline\n'.encode('latin-1')
        assert receive(UTF8, 'STRING', 'small.txt', short) == short.decode('latin-1').encode()
        long = short*6500
        utf8 = receive('text/plain', 'STRING', 'long.txt', long, incr=True)
        assert utf8 == long.decode('latin-1').encode()
        assert receive(UTF8, 'STRING', 'incorrect-type.txt', b'inconsistent', sent_type='UTF8_STRING') == b''
        evidence['incoming'] = {'bytes': len(utf8), 'sha256': hashlib.sha256(utf8).hexdigest()}
        record('STRING-only X11 text reaches native clients through both direct and incremental reads')

        activate(x11_pid)
        announce(['STRING','UTF8_STRING','TEXT'])
        unicode = 'Café 中文 🙂\n'.encode()
        assert receive(UTF8, 'UTF8_STRING', 'preferred.txt', unicode) == unicode
        assert receive('text/plain', 'TEXT', 'typed.txt', short, sent_type='STRING') == short.decode('latin-1').encode()
        record('native UTF-8 prefers UTF8_STRING and a TEXT reply typed STRING is decoded')

    value = ('Café £ Ø 中文 🙂\n'*24000).encode()
    _, generation = SELECTION['offer_formats'](desk, fixture, raw, {UTF8: value}, 'PRIMARY')
    requestor = raw.create('Legacy X11 primary requestor')
    raw.convert(requestor, 'TARGETS', 'PRIMARY')
    notify = wait(lambda: SELECTION['notice_for'](raw, requestor, 'PRIMARY', 'TARGETS'), 'X11 targets reply')
    assert notify.property
    kind, bits, advertised = raw.property_value(requestor, notify.property)
    assert (kind, bits) == (raw.atom('ATOM'), 32)
    raw.delete(requestor, notify.property)
    if baseline:
        assert raw.atom('STRING') not in advertised
        raw.convert(requestor, 'STRING', 'PRIMARY')
        reply = wait(lambda: SELECTION['notice_for'](raw, requestor, 'PRIMARY', 'STRING'), 'legacy reply')
        assert reply.property == 0
        record('the Wayland offer rejects conversion for a legacy X11 recipient')
        return

    assert {raw.atom('STRING'), raw.atom('UTF8_STRING')} <= set(advertised)
    expected = value.decode().encode('latin-1', errors='replace')
    for target, payload in (('STRING', expected), ('UTF8_STRING', value)):
        prop, _ = SELECTION['start_transfer'](raw, fixture, requestor, 'PRIMARY', target, generation,
                                              '_LUMA_LEGACY_' + target)
        evidence[target] = SELECTION['finish_transfer'](raw, requestor, target, prop, payload)
    assert not raw.errors
    record('legacy recipients get Latin-1 and modern recipients get exact original UTF-8')

    plain = 'Café £\t中文\n'
    SELECTION['offer_formats'](desk, fixture, raw, {'text/plain': plain.encode()})
    raw.convert(requestor, 'STRING')
    reply = wait(lambda: SELECTION['notice_for'](raw, requestor, 'CLIPBOARD', 'STRING'), 'legacy plain text reply')
    assert reply.property
    assert raw.property_value(requestor, reply.property) == (raw.atom('STRING'), 8, plain.encode('latin-1', errors='replace'))
    assert not raw.errors
    record('a plain-text-only Wayland offer also supports a small legacy clipboard read')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--expect-legacy-unavailable', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    options = {}
    package = None
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, package = releases.validate(name)
        options = dict(session_root=product, launcher=['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'),
                                                       '--store', str(releases.store), 'launch', '--bundle', name, '--'])
    base = Path(tempfile.mkdtemp(prefix='selection-legacy-text-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run, home = base/'session', base/'home'
    home.mkdir(mode=0o700)
    before = tuple(map(path_identity, REFERENCE))
    result = dict(passed=False, remote=args.remote_input, baseline=args.expect_legacy_unavailable,
                  bundle_commit=package and package['commit'], checks=[], evidence={})

    def record(check):
        result['checks'].append(check)
        print(check, flush=True)

    try:
        binary = build_client(base/'build')
        with SESSION['launch'](run, home, None, remote=args.remote_input, demo=False,
                               extra_args=('--with-x11',), **options) as (_, session):
            result['compositor_build'] = session['compositor_build']
            with ControlClient(session['runtime']) as control, SelectionFixture(binary, session, run) as fixture, \
                    closing(X11Selection(session['xwayland_display'], session['xwayland_authority'])) as raw:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desktop = SESSION['Desktop'](run, session, control, remote)
                    exercise(desktop, fixture, raw, record, result['evidence'], args.expect_legacy_unavailable)
                finally:
                    if remote:
                        remote.close(control)
        assert before == tuple(map(path_identity, REFERENCE))
        if package:
            assert releases.validate(name)[1] == package
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
