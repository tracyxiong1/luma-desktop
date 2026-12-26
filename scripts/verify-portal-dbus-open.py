#!/usr/bin/env python3
"""Drive real portal URI and file calls to D-Bus-activatable applications."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import runpy
import shlex
import subprocess
import tempfile
import time
from uuid import uuid4

from capture import capture
from control_client import ControlClient
from document_portal_validation import SandboxValidation, enter_namespace, reap_adopted
from portal_runtime import load_lock, verify
from session_profile import SessionProfile
from validation import path_identity, record_bundle_seal, verification_root, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
PORTAL = runpy.run_path(str(ROOT/'scripts/verify-screenshot-portal.py'))
HELPERS = PORTAL['HELPERS']
FRONTEND, OBJECT = PORTAL['FRONTEND'], PORTAL['OBJECT']
INTERFACE = 'org.freedesktop.portal.OpenURI'
DOCUMENTS = 'org.freedesktop.portal.Documents'
DOC_PATH = '/org/freedesktop/portal/documents'
PRIMARY, ALTERNATE, DELAYED = ('org.luma.PortalBus'+name for name in ('Primary', 'Alternate', 'Delayed'))
CLOSED, DISCONNECTED = ('org.luma.PortalBus'+name for name in ('Closed', 'Disconnected'))
MIME = 'application/x-luma-bus-file'
CANCEL_MIME = 'application/x-luma-bus-cancel'
REVOKED = 'org.luma.PortalBusRevoked'
REVOKE_MIME = 'application/x-luma-bus-revoke'
PROBE = ROOT/'tests/clients/dbus_launcher_probe.py'


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def install(profile, base, product):
    SessionProfile(profile).close()
    data = profile/'data'
    apps = data/'applications'
    services = data/'dbus-1/services'
    packages = data/'mime/packages'
    for path in (apps, services, packages):
        path.mkdir(parents=True)
    (packages/'luma-bus-file.xml').write_text(f'''<?xml version="1.0" encoding="UTF-8"?>
<mime-info xmlns="http://www.freedesktop.org/standards/shared-mime-info">
  <mime-type type="{MIME}"><glob pattern="*.luma-bus"/></mime-type>
  <mime-type type="{CANCEL_MIME}"><glob pattern="*.luma-cancel"/></mime-type>
  <mime-type type="{REVOKE_MIME}"><glob pattern="*.luma-revoke"/></mime-type>
</mime-info>
''')
    subprocess.run(['/usr/bin/update-mime-database', str(data/'mime')], check=True,
                   capture_output=True, timeout=10, env=dict(os.environ, XDG_DATA_HOME=str(data)))
    entries = ((PRIMARY, f'x-scheme-handler/https;{MIME};'),
               (ALTERNATE, 'x-scheme-handler/https;'), (DELAYED, 'x-scheme-handler/mailto;'),
               (CLOSED, CANCEL_MIME+';'), (REVOKED, REVOKE_MIME+';'), (DISCONNECTED, 'x-scheme-handler/webcal;'))
    for app_id, content_types in entries:
        (apps/(app_id+'.desktop')).write_text(
            f'[Desktop Entry]\nType=Application\nName={app_id}\nDBusActivatable=true\nMimeType={content_types}\n')
        mode = 'portal-delayed' if app_id in (DELAYED, CLOSED, REVOKED, DISCONNECTED) else 'portal'
        program = ' '.join('"'+str(arg)+'"' for arg in (product/'.local/venv/bin/python', PROBE,
                                                       app_id, base/(app_id+'.json'), mode))
        (services/(app_id+'.service')).write_text(f'[D-BUS Service]\nName={app_id}\nExec={program}\n')
    associations = (f'x-scheme-handler/https={PRIMARY}.desktop;{ALTERNATE}.desktop;\n'
                    f'x-scheme-handler/mailto={DELAYED}.desktop;\n{MIME}={PRIMARY}.desktop;\n'
                    f'{REVOKE_MIME}={REVOKED}.desktop;\n'
                    f'{CANCEL_MIME}={CLOSED}.desktop;\nx-scheme-handler/webcal={DISCONNECTED}.desktop;\n')
    (apps/'mimeinfo.cache').write_text('[MIME Cache]\n'+associations)
    (profile/'config/mimeapps.list').write_text('[Default Applications]\n'+associations)


async def exercise(desk, base, sandbox, result, record):
    Message, Kind, Variant = (PORTAL[name] for name in ('Message', 'MessageType', 'Variant'))
    bus = await PORTAL['MessageBus'](bus_address=desk.session['dbus_address'], negotiate_unix_fd=True).connect()
    caller = PORTAL['PortalClient'](bus)
    await caller.init()

    async def request(uri, *, ask=False, owner=None):
        if sandbox:
            client = owner or sandbox.a
            seq = client.send('open-uri', uri=uri, ask=ask)
            return sandbox.event(client, 'request', seq)['handle']
        handle, = await (owner or caller).call(FRONTEND, OBJECT, INTERFACE, 'OpenURI', 'ssa{sv}',
                                    ['', uri, {'handle_token': Variant('s', 'uri_'+uuid4().hex),
                                               'ask': Variant('b', ask)}])
        return handle

    async def response(handle, code=0):
        if sandbox:
            event = sandbox.event(sandbox.a, 'response', handle=handle)
            actual = [event['response'], event['results']]
        else:
            actual = await caller.response(handle)
        assert actual == [code, {}], (handle, actual)

    exports = {}

    async def request_file(path, *, ask=False):
        if sandbox:
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            try:
                added = await bus.call(Message(destination=DOCUMENTS, path=DOC_PATH, interface=DOCUMENTS,
                    member='Add', signature='hbb', unix_fds=[fd], body=[0, False, False]))
                assert added.message_type == Kind.METHOD_RETURN, added.body
                document, = added.body
            finally:
                os.close(fd)
            await caller.call(DOCUMENTS, DOC_PATH, DOCUMENTS, 'GrantPermissions', 'ssas',
                              [document, sandbox.a.app_id, ['read']])
            runtime = Path(desk.session.get('xdg_runtime_dir', desk.session['runtime']))
            alias = runtime/'doc'/document/path.name
            authorised = runtime/'doc/by-app'/sandbox.a.app_id/document/path.name
            assert not sandbox.access(sandbox.a, 'digest', str(path))['allowed']
            assert sandbox.access(sandbox.a, 'digest', str(alias))['sha256'] == sha(path)
            assert not sandbox.access(sandbox.b, 'digest', str(alias))['allowed']
            seq = sandbox.a.send('open-file', path=str(alias), ask=ask)
            exports[path] = document, alias
            return sandbox.event(sandbox.a, 'request', seq)['handle'], authorised.as_uri()
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
        try:
            reply = await bus.call(Message(destination=FRONTEND, path=OBJECT, interface=INTERFACE,
                member='OpenFile', signature='sha{sv}', unix_fds=[fd], body=[
                    '', 0, {'handle_token': Variant('s', 'file_'+uuid4().hex), 'ask': Variant('b', ask)}]))
            assert reply.message_type == Kind.METHOD_RETURN, reply.body
            return reply.body[0], path.as_uri()
        finally:
            os.close(fd)

    def probe(app_id):
        return HELPERS['read'](base/(app_id+'.json'))

    def wait_for_start(app_id):
        wait((base/(app_id+'.starting')).exists, 'cold service has begun without taking its bus name')

    def permit_name(app_id):
        (base/(app_id+'.ready')).touch()

    def cancelled_count():
        audit = desk.run/'application-authority.jsonl'
        return sum('The original portal request closed before delivery' in line
                   for line in audit.read_text().splitlines())

    def verify_cancelled(before, app_id):
        wait(lambda: cancelled_count() > before, 'worker observes the original request writer closing', 2.5)
        assert not probe(app_id) and not (base/(app_id+'.ready')).exists()

    def arrived(app_id, values):
        row = wait(lambda: v if (v := probe(app_id)).get('opens') == [[value] for value in values] else None,
                   'original D-Bus Open receives every exact URI')
        window = wait(lambda: w if (w := desk.window(app_id)) and w['pid'] == row['pid'] else None,
                      'original bus process maps a Wayland window')
        app = wait(lambda: next((app for app in desk.state()['applications']
            if app['desktop_id'] == app_id+'.desktop' and window['id'] in app['mapped_window_ids']
            and app['identity_source'] == 'session_launch'), None), 'original D-Bus window is associated')
        assert not row['tokens'] and not row['startup_ids']
        return (row['pid'], window['id'], app['instance'])

    def select(handle, name, title):
        chooser = wait(lambda: desk.window('org.luma.OpenLink'), 'original link chooser')
        namespace = sandbox.a if sandbox and sandbox.flatpak_fixture else None
        client = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
        access = client(desk.session, desk.run, namespace=namespace)
        try:
            pid = wait(lambda: next((row['pid'] for row in HELPERS['read'](desk.run/'portal-state.json').get('requests', [])
                                     if row['handle'] == handle and row['pid']), None), 'original chooser process')
            access.request('retarget', pid=pid)
            for label in (name, 'Open'):
                bx, by, _, _ = access.node(title)['rect']
                x, y, width, height = access.node(label)['rect']
                current = wait(lambda: w if (w := desk.window('org.luma.OpenLink')) and
                               w['id'] == chooser['id'] and w['active'] else None, 'original chooser active')
                desk.click(current, dict(x=x-bx, y=y-by, width=width, height=height))
                if label == name:
                    access.node(name, selected=True)
                    shot = desk.run/(title.lower().replace(' ', '-')+'.png')
                    capture(desk.session['display'], desk.session['xauthority'], shot, desk.session['host_window'])
                    result.setdefault('chooser_sha256', {})[shot.name] = sha(shot)
        finally:
            access.close()

    try:
        first = 'https://example.invalid/cold%20start?q=%26#fragment'
        assert not probe(PRIMARY)
        await response(await request(first))
        identity = arrived(PRIMARY, [first])
        assert not desk.window('org.luma.OpenLink')
        record('the configured D-Bus default cold-starts without Exec and receives the exact URI in its real Wayland window')

        second = 'https://example.invalid/warm'
        await response(await request(second))
        assert arrived(PRIMARY, [first, second]) == identity
        record('a second default request reaches the same bus process, application instance and window')

        third = 'https://example.invalid/chosen'
        handle = await request(third, ask=True)
        select(handle, ALTERNATE, 'Open Link With')
        await response(handle)
        arrived(ALTERNATE, [third])
        assert probe(PRIMARY)['opens'] == [[first], [second]]
        record('the authenticated chooser can select an alternative D-Bus application with no Exec field')

        document = base/'home'/'原文档.luma-bus'
        document.write_bytes(b'exact OpenFile bytes\n')
        handle, uri = await request_file(document)
        if sandbox and result['upstream_portal']:
            # Luma cannot bind the untrusted caller's FUSE descriptor to a
            # host path. The stock frontend prompts for the D-Bus handler.
            select(handle, PRIMARY, 'Open File With')
        await response(handle)
        assert arrived(PRIMARY, [first, second, uri]) == identity
        assert probe(PRIMARY)['files'] == [dict(uri=uri, sha256=sha(document))]
        record('OpenFile delivers the original file via D-Bus Open and the receiver reads its exact bytes')

        stale = base/'home'/'stale.luma-bus'
        stale.write_bytes(b'original contents\n')
        handle, _ = await request_file(stale, ask=True)
        wait(lambda: desk.window('org.luma.OpenLink'), 'waiting file chooser')
        stale.write_bytes(b'new contents at the same path\n')
        select(handle, PRIMARY, 'Open File With')
        await response(handle, 2)
        assert arrived(PRIMARY, [first, second, uri]) == identity
        record('changing the selected file while its chooser is open prevents D-Bus delivery')

        await response(await request('https://example.invalid/refuse.txt'), 2)
        assert arrived(PRIMARY, [first, second, uri]) == identity
        record('a real D-Bus method rejection returns portal failure and preserves the running receiver')

        handle = await request('mailto:pending@example.invalid')
        marker = base/(DELAYED+'.starting')
        wait(marker.exists, 'the real D-Bus service waits before owning its name')
        desk.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
        metrics = lambda: desk.control.request('metrics')['session_lock']
        wait(lambda: metrics() == 'locked', 'actual session lock')
        wait(lambda: (base/'commands/painted').is_file(), 'locker surface painted')
        wait(lambda: (base/'commands/keyboard').is_file(), 'locker received keyboard focus')
        desk.send('key', 'a', 'Return')
        wait(lambda: metrics() == 'unlocked', 'actual lock surface performed unlock')
        (base/(DELAYED+'.ready')).touch()
        await response(handle, 2)
        assert not probe(DELAYED) and not desk.window(DELAYED)
        audit = (desk.run/'application-authority.jsonl').read_text().splitlines()
        rejected = [event for line in audit if (event := json.loads(line))['command'] == 'worker_portal_lock_generation'
                    and event['reply'].get('reason') == 'session_locked']
        assert len(rejected) == 1, rejected
        assert metrics() == 'unlocked' and rejected[0]['request'].get('lock_generation')
        record('the pending D-Bus handoff is retired across a real lock and unlock before the receiver obtains its owner')

        fresh = 'mailto:fresh@example.invalid'
        await response(await request(fresh))
        arrived(DELAYED, [fresh])
        record('a fresh request after unlock can use the original live service')

        opened_by_portal = probe(PRIMARY)
        desk.open_app(PRIMARY, PRIMARY)
        start = wait(lambda: v if (v := probe(PRIMARY))['calls'] == 1 else None,
                     'Launcher Activate reaches the existing portal instance')
        assert start['pid'] == opened_by_portal['pid'] == identity[0] and start['opens'] == opened_by_portal['opens']
        assert desk.window(PRIMARY)['id'] == identity[1]
        record('a subsequent ordinary Launcher Activate reuses the existing portal-owned application')

        closed = base/'home'/'closed.luma-cancel'
        closed.write_bytes(b'Must not be delivered\n')
        before = cancelled_count()
        handle, _ = await request_file(closed, ask=True)
        select(handle, CLOSED, 'Open File With')
        wait_for_start(CLOSED)
        start = time.monotonic()
        if sandbox:
            seq = sandbox.a.send('close', handle=handle)
            assert not sandbox.event(sandbox.a, 'closed', seq)['error']
        else:
            await asyncio.wait_for(caller.call(FRONTEND, handle, PORTAL['REQUEST'], 'Close'), 2.5)
        assert time.monotonic()-start < 2.5
        verify_cancelled(before, CLOSED)
        permit_name(CLOSED)
        fresh_file = base/'home'/'fresh.luma-cancel'
        fresh_file.write_bytes(b'Fresh request can be delivered\n')
        fresh_handle, fresh_uri = await request_file(fresh_file)
        if sandbox and result['upstream_portal']:
            select(fresh_handle, CLOSED, 'Open File With')
        await response(fresh_handle)
        arrived(CLOSED, [fresh_uri])
        if sandbox:
            assert not any(e.get('event') == 'response' and e.get('handle') == handle
                           for e in sandbox.a.events())
        else:
            assert handle not in caller.replies
        record('Request.Close after confirmation returns before the cold handler is ready and suppresses delivery and Response')

        if sandbox:
            revoked = base/'home'/'revoked.luma-revoke'
            revoked.write_bytes(b'revoke this exact document while the receiver is starting\n')
            handle, _ = await request_file(revoked, ask=True)
            select(handle, REVOKED, 'Open File With')
            wait_for_start(REVOKED)
            assert not any(e.get('event') == 'response' and e.get('handle') == handle for e in sandbox.a.events())
            document_id, alias = exports[revoked]
            await caller.call(DOCUMENTS, DOC_PATH, DOCUMENTS, 'RevokePermissions', 'ssas',
                              [document_id, sandbox.a.app_id, ['read']])
            assert not sandbox.access(sandbox.a, 'digest', str(alias))['allowed']
            permit_name(REVOKED)
            await response(handle, 2)
            assert not probe(REVOKED) and not desk.window(REVOKED)
            replacement = base/'home'/'replacement.luma-revoke'
            replacement.write_bytes(b'a different explicitly selected document\n')
            handle, expected = await request_file(replacement, ask=True)
            select(handle, REVOKED, 'Open File With')
            await response(handle)
            arrived(REVOKED, [expected])
            assert probe(REVOKED)['files'] == [dict(uri=expected, sha256=sha(replacement))]
            record('revoking the document during cold start suppresses Open and a new grant delivers only the new file')

        before = cancelled_count()
        if sandbox:
            await request('webcal://example.invalid/disconnected', owner=sandbox.b)
            wait_for_start(DISCONNECTED)
            sandbox.b.close()
        else:
            peer = await PORTAL['MessageBus'](bus_address=desk.session['dbus_address']).connect()
            try:
                await request('webcal://example.invalid/disconnected', owner=PORTAL['PortalClient'](peer))
                wait_for_start(DISCONNECTED)
            finally:
                peer.disconnect()
                await peer.wait_for_disconnect()
        verify_cancelled(before, DISCONNECTED)
        permit_name(DISCONNECTED)
        fresh = 'webcal://example.invalid/fresh'
        await response(await request(fresh))
        arrived(DISCONNECTED, [fresh])
        record('the original caller disconnects during cold start and only a fresh request reaches the receiver')

        result['receivers'] = {app_id: probe(app_id)['opens'] for app_id in (PRIMARY, ALTERNATE, DELAYED)}
    finally:
        bus.disconnect()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sandbox', action='store_true')
    parser.add_argument('--flatpak-fixture', type=Path, metavar='DIR')
    parser.add_argument('--remote-input', action='store_true')
    runtime = parser.add_mutually_exclusive_group()
    runtime.add_argument('--profile', choices=('debug', 'release'))
    runtime.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.flatpak_fixture:
        args.flatpak_fixture = args.flatpak_fixture.resolve(strict=True)
        args.sandbox = True
    if args.sandbox:
        enter_namespace(Path(__file__).resolve())
    product, bundle, launch = ROOT, None, HELPERS['launch']
    if args.installed_bundle:
        store, bundle_name = args.installed_bundle
        product, bundle, launch = HELPERS['installed_launch'](store, bundle_name)
        proof = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
        upstream = bool(bundle.get('portal', {}).get('version'))
    else:
        from portal_frontend import default_version
        upstream = bool(default_version())
    base = Path(tempfile.mkdtemp(prefix='portal-dbus-open-', dir=verification_root(ROOT)))
    print(base, flush=True)
    home, profile, run, commands = (base/name for name in ('home', 'profile', 'desktop', 'commands'))
    home.mkdir(mode=0o700)
    commands.mkdir(mode=0o700)
    (commands/'draw').touch()
    install(profile, base, product)
    locker, _ = PORTAL['LOCK']['build_fixture'](base)
    wrapper = base/'locker'
    wrapper.write_text('#!/bin/sh\nexec '+shlex.join([str(locker), str(commands)])+'\n')
    wrapper.chmod(0o700)
    sources = {str(path.relative_to(ROOT)): sha(path) for path in (Path(__file__), PROBE,
               ROOT/'scripts/document_portal_validation.py', ROOT/'scripts/validation.py')}
    sources.update({name: sha(product/name) for name in (
        'scripts/application_service.py', 'scripts/application_dbus.py', 'scripts/portal_open_uri.py',
        'scripts/application_content.py', 'scripts/portal_backend.py', 'scripts/portal_chooser_hints.py',
        'scripts/run-session.py',
        'scripts/portal_launch_lifetime.py', 'scripts/application_exec_gate.py',
        'dependencies/portal/frontend-source.json', 'dependencies/portal/0005-cancel-pending-open-uri-launch.patch',
        'crates/luma-compositor/src/control.rs', 'crates/luma-compositor/src/launch_intents.rs',
        'crates/luma-compositor/src/session_lock.rs', 'crates/luma-compositor/src/screenshot.rs',
        'scripts/portal_screenshot.py')})
    result = dict(passed=False, sandbox=args.sandbox, remote_input=args.remote_input, checks=[],
                  upstream_portal=upstream, sources=sources)
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in refs]

    def record(note):
        result['checks'].append(note)
        print(note, flush=True)

    try:
        extra = ['--session-locker', str(wrapper)]
        if args.flatpak_fixture:
            from flatpak_document_client import fixture_digests
            result['flatpak_fixture'] = fixture_digests(args.flatpak_fixture)
            extra.append('--with-flatpak-document-portal')
        else:
            extra.append('--with-document-portal' if args.sandbox else '--with-portal')
        if bundle:
            result['installed_bundle'] = bundle
        else:
            extra.extend(['--profile', args.profile or 'debug'])
        dbus_runtime = verify(product/'.local/portal-runtimes'/load_lock()['sha256'])
        environment = dict(QT_LINUX_ACCESSIBILITY_ALWAYS_ON='1', PYTHONPATH=str(dbus_runtime))
        with launch(run, home, profile, demo=False, remote=args.remote_input, extra_args=extra,
                    extra_env=environment) as (_, session):
            result['core'] = session['compositor_build']
            backing = Path(session['runtime'])/'bus'
            assert session['dbus_address'] == 'unix:path='+str(backing) and backing.is_socket()
            if args.flatpak_fixture:
                inside = Path(session['xdg_runtime_dir'])/'bus'
                proc = Path('/proc', str(session['portal_backend_pid']))
                assert inside != backing and (proc/'root'/inside.relative_to('/')).samefile(backing)
                env = (proc/'environ').read_bytes().split(b'\0')
                assert b'DBUS_SESSION_BUS_ADDRESS=unix:path='+os.fsencode(inside) in env
                record('the backend uses its own XDG runtime bus and the outer caller reaches the same socket')
            if bundle:
                proof['verify_compositor'](session, product, bundle)
                result['frontend_sha256'] = proof['verify_portal_frontend'](session, product)
            else:
                result['frontend_sha256'] = sha(Path('/proc', str(session['portal_frontend_pid']), 'exe'))
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    sandbox = SandboxValidation(session=session, run=base, result=result,
                                                flatpak_fixture=args.flatpak_fixture) if args.sandbox else None
                    try:
                        if sandbox:
                            sandbox.check_identities()
                            record('two callers use their original filtered bus and private document views')
                        desk = HELPERS['Desktop'](run, session, control, remote)
                        if remote:
                            remote.configure_output(640, 480, 1.5)
                            wait(lambda: any(o['width'] == 640 and o['scale'] == 1.5
                                             for o in desk.state()['outputs']), 'actual scaled RFB output')
                        asyncio.run(exercise(desk, base, sandbox, result, record))
                    finally:
                        if sandbox:
                            sandbox.close()
                finally:
                    if remote:
                        remote.close(control)
        if args.sandbox:
            result['adopted_children_reaped'] = reap_adopted()
        assert before == [path_identity(path) for path in refs]
        record('the isolated desktop exits without changing the reference display')
        result['passed'] = True
    finally:
        if bundle:
            record_bundle_seal(result, store, bundle_name, product, bundle)
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    if not result['passed']:
        raise SystemExit('Portal D-Bus Open acceptance failed. See result.json.')


if __name__ == '__main__':
    main()
