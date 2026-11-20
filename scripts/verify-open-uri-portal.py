#!/usr/bin/env python3
"""Drive real OpenURI callers, the chooser and a Wayland URI handler."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import tempfile
from uuid import uuid4

from application_model import install_fixture_entry
from control_client import ControlClient
from document_portal_validation import SandboxValidation, enter_namespace, reap_adopted
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
PORTAL = runpy.run_path(str(ROOT/'scripts/verify-screenshot-portal.py'))
HELPERS = PORTAL['HELPERS']
APP_A, APP_B = 'org.luma.PortalUriA', 'org.luma.PortalUriB'
PROBE = ROOT/'tests/clients/portal_uri_probe.py'
INTERFACE = 'org.freedesktop.portal.OpenURI'
CHOOSER = 'org.luma.OpenLink'


def install(profile, base):
    SessionProfile(profile).close()
    data = profile/'data'
    for app_id in (APP_A, APP_B):
        entry = install_fixture_entry(data, app_id+'.desktop', 'URI Handler '+app_id[-1],
            [ROOT/'.local/venv/bin/python', PROBE, app_id, base/'opened.jsonl'],
            visible=True, app_ids=(app_id,), mime_types=('x-scheme-handler/https',))
        lines = entry.read_text().splitlines()
        entry.write_text('\n'.join(line+' %U' if line.startswith('Exec=') else line for line in lines)+'\n')
    broken = base/'broken-handler'
    broken.write_text('#!/no-such-interpreter\n')
    broken.chmod(0o700)
    failed = install_fixture_entry(data, 'org.luma.PortalUriFail.desktop', 'Broken URI Handler',
        [broken], mime_types=('x-scheme-handler/luma-fail',))
    lines = failed.read_text().splitlines()
    failed.write_text('\n'.join(line+' %U' if line.startswith('Exec=') else line for line in lines)+'\n')
    (data/'applications/mimeinfo.cache').write_text(
        f'[MIME Cache]\nx-scheme-handler/https={APP_A}.desktop;{APP_B}.desktop;\n'
        'x-scheme-handler/luma-fail=org.luma.PortalUriFail.desktop;\n')
    (profile/'config/mimeapps.list').write_text(
        f'[Default Applications]\nx-scheme-handler/https={APP_A}.desktop;\n'
        f'[Added Associations]\nx-scheme-handler/https={APP_A}.desktop;{APP_B}.desktop;\n'
        'x-scheme-handler/luma-fail=org.luma.PortalUriFail.desktop;\n')


async def exercise(desk, base, record, sandbox):
    frontend, object_path, backend = (PORTAL[key] for key in ('FRONTEND', 'OBJECT', 'BACKEND'))
    bus = await PORTAL['MessageBus'](bus_address=desk.session['dbus_address'], negotiate_unix_fd=True).connect()
    caller = PORTAL['PortalClient'](bus)
    Variant = PORTAL['Variant']
    await caller.init()

    async def open_uri(uri, ask=False):
        if sandbox:
            sequence = sandbox.a.send('open-uri', uri=uri, ask=ask)
            return sandbox.event(sandbox.a, 'request', sequence)['handle']
        handle, = await caller.call(frontend, object_path, INTERFACE, 'OpenURI', 'ssa{sv}', [
            '', uri, {'handle_token': Variant('s', 'open_'+uuid4().hex), 'ask': Variant('b', ask)}])
        return handle

    async def response(handle):
        if sandbox:
            event = sandbox.event(sandbox.a, 'response', handle=handle)
            return [event['response'], event['results']]
        return await caller.response(handle)

    async def close(handle):
        if sandbox:
            sequence = sandbox.a.send('close', handle=handle)
            assert not sandbox.event(sandbox.a, 'closed', sequence)['error']
        else:
            await caller.call(frontend, handle, PORTAL['REQUEST'], 'Close')

    def opened():
        log = base/'opened.jsonl'
        return [json.loads(line) for line in log.read_text().splitlines(keepends=True)
                if line.endswith('\n')] if log.exists() else []

    def recipient(app_id, uri):
        value = wait(lambda: next((row for row in opened() if row['uri'] == uri), None),
                     'real URI handler argv')
        assert value['app_id'] == app_id
        window = wait(lambda: next((item for item in desk.state()['windows']
            if item['app_id'] == app_id and item['pid'] == value['pid'] and item['mapped']
            and item['visible'] and item['buffer']), None), 'actual Wayland handler window')
        assert wait(lambda: any(app['desktop_id'] == app_id+'.desktop' and window['id'] in app['mapped_window_ids']
                                for app in desk.state()['applications']), 'worker-owned application window')

    def choose(handle, window, application):
        access = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility'](desk.session, desk.run)
        try:
            pid = wait(lambda: next((row['pid'] for row in HELPERS['read'](desk.run/'portal-state.json').get('requests', [])
                                     if row['handle'] == handle and row['pid']), None), 'original chooser process')
            access.request('retarget', pid=pid)
            bounds = access.node('Open Link With')['rect']
            if sandbox:
                access.node('Requested by '+sandbox.a.app_id)
            for name in (application, 'Open'):
                rect = access.node(name)['rect']
                desk.click(window, dict(x=rect[0]-bounds[0], y=rect[1]-bounds[1],
                                        width=rect[2], height=rect[3]))
        finally:
            access.close()

    try:
        version, = await caller.call(frontend, object_path, 'org.freedesktop.DBus.Properties', 'Get',
                                     'ss', [INTERFACE, 'version'])
        assert version.value >= 1
        await caller.call(backend, object_path, 'org.luma.impl.portal.OpenURI', 'Launch',
                          'ossba(ttutxtxt)h', [object_path+'/request/test/forged', APP_A+'.desktop',
                                              'https://example.invalid/', False, [], 0],
                          error='org.freedesktop.DBus.Error.AccessDenied')
        denied = desk.control.request('worker_register_portal_instance', worker_generation='1',
            portal_sequence='1', desktop_id=APP_A+'.desktop', pid=os.getpid(), start_ticks='1',
            process_handle_generation='1')
        assert denied['status'] == 'rejected', denied
        assert not opened()
        record('standard OpenURI is exported and a direct client cannot invoke the private launch method')

        first = 'https://example.invalid/first%20link?one=1&two=%26#keep'
        assert await response(await open_uri(first)) == [0, {}]
        recipient(APP_A, first)
        assert not desk.window(CHOOSER)
        record('the configured HTTPS default receives the exact URI in its real Wayland window')

        second = 'https://example.invalid/chosen'
        handle = await open_uri(second, ask=True)
        chooser = wait(lambda: desk.window(CHOOSER), 'actual AppChooser window')
        assert len(opened()) == 1
        choose(handle, chooser, 'URI Handler B')
        assert await response(handle) == [0, {}]
        recipient(APP_B, second)
        record('ask mode launches only the alternative actually selected in the native chooser')

        handle = await open_uri('https://example.invalid/closed', ask=True)
        wait(lambda: desk.window(CHOOSER), 'second native chooser')
        await close(handle)
        wait(lambda: not desk.window(CHOOSER), 'closed original chooser retires')
        assert len(opened()) == 2
        record('closing the original request before confirmation does not launch a handler')

        handle = await open_uri('https://example.invalid/cancelled', ask=True)
        chooser = wait(lambda: desk.window(CHOOSER), 'chooser for cancellation')
        desk.click(chooser, dict(x=15, y=100, width=4, height=4))
        desk.send('key', 'Escape')
        assert await response(handle) == [1, {}]
        assert len(opened()) == 2
        record('explicit user cancellation leaves the original URI unopened')

        assert await response(await open_uri('luma-fail:broken')) == [2, {}]
        assert len(opened()) == 2
        record('an executable whose real exec fails returns a standard unsuccessful response')

        supervisor = desk.session['session_pid']
        pidfd = os.pidfd_open(supervisor)
        try:
            signal.pidfd_send_signal(pidfd, signal.SIGSTOP)
            try:
                stat = Path('/proc', str(supervisor), 'stat')
                wait(lambda: stat.read_text().rsplit(') ', 1)[1][0] == 'T', 'original worker has stopped')
                assert await response(await open_uri('https://example.invalid/expired')) == [2, {}]
            finally:
                signal.pidfd_send_signal(pidfd, signal.SIGCONT)
        finally:
            os.close(pidfd)
        log = desk.run/'application-authority.jsonl'
        wait(lambda: 'Invalid or expired portal launch' in log.read_text(), 'resumed worker rejects the expired request')
        assert len(opened()) == 2
        recovered = 'https://example.invalid/after-timeout'
        assert await response(await open_uri(recovered)) == [0, {}]
        recipient(APP_A, recovered)
        assert len(opened()) == 3
        record('the real stalled worker rejects the expired original and a subsequent request launches normally')
    finally:
        bus.disconnect()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--sandbox', action='store_true')
    args = parser.parse_args()
    if args.sandbox:
        enter_namespace(Path(__file__).resolve())
    base = Path(tempfile.mkdtemp(prefix='open-uri-portal-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, profile, run = (base/name for name in ('home', 'profile', 'desktop'))
    home.mkdir(mode=0o700)
    install(profile, base)
    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in reference]
    names = ('scripts/portal_backend.py', 'scripts/portal_open_uri.py', 'scripts/portal_uri_chooser.py',
             'scripts/application_service.py', 'scripts/run-session.py', 'portal/luma.portal', 'portal/OpenLink.qml',
             'scripts/document_portal_probe.py', 'scripts/document_portal_validation.py', 'scripts/portal_sandbox.py',
             'crates/luma-compositor/src/launch_intents.rs', 'crates/luma-compositor/src/control.rs',
             'crates/luma-compositor/src/launch_intents/capacity.rs', 'scripts/application_exec_gate.py',
             'dependencies/portal/frontend-source.json', 'dependencies/portal/0002-openuri-through-luma-worker.patch')
    inputs = [Path(__file__), PROBE, *(ROOT/name for name in names)]
    result = dict(passed=False, remote_input=args.remote_input, sandbox=args.sandbox, checks=[],
                  sources={str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in inputs})
    def record(note):
        result['checks'].append(note)
        print(note, flush=True)
    try:
        with HELPERS['launch'](run, home, profile, demo=False, remote=args.remote_input,
                               extra_args=['--with-document-portal' if args.sandbox else '--with-portal'],
                               extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (_, session):
            result['core'] = session['compositor_build']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    sandbox = SandboxValidation(session=session, run=base, result=result) if args.sandbox else None
                    try:
                        if sandbox:
                            sandbox.check_identities()
                            record('the real filtered caller and its read-only application identity were verified')
                        asyncio.run(exercise(HELPERS['Desktop'](run, session, control, remote), base, record, sandbox))
                    finally:
                        if sandbox:
                            sandbox.close()
                finally:
                    if remote:
                        remote.close(control)
        if args.sandbox:
            result['adopted_children_reaped'] = reap_adopted()
        assert before == [path_identity(path) for path in reference]
        record('the private application runtime retired without changing the reference display')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
