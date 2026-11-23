#!/usr/bin/env python3
"""Verify actual screenshot grants through two filtered sandbox connections."""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import sys
import tempfile
from urllib.parse import unquote, urlsplit

from PIL import Image, ImageDraw

from capture import capture
from control_client import ControlClient
from document_portal_control import request, sender_pid
from document_portal_validation import SandboxValidation, enter_namespace, reap_adopted
from portal_documents import mount_at
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
PERMISSION_STORE = 'org.freedesktop.impl.portal.PermissionStore'
PERMISSION_STORE_PATH = '/org/freedesktop/impl/portal/PermissionStore'


class ScreenshotValidation(SandboxValidation):
    def permission_recovery(self, product):
        runtime = Path(self.session['runtime'])
        self.images = runtime/'screenshots'
        database = self.desktop.run/'data/flatpak/db/documents'
        manifest_path = self.desktop.run/'session.json'
        mount = mount_at(runtime/'doc')
        assert mount and mount['filesystem'] == 'fuse.portal'
        self.check_identities()

        def lookup(document):
            permissions, _ = asyncio.run(request(self.session['dbus_address'], PERMISSION_STORE,
                PERMISSION_STORE_PATH, PERMISSION_STORE, 'Lookup', 'ss', ['documents', document]))
            return permissions

        def recorded(document, predicate):
            try:
                return database.is_file() and predicate(lookup(document))
            except RuntimeError as error:
                if error.args[0][0] == 'org.freedesktop.portal.Error.NotFound':
                    return False
                raise

        def restart_store():
            before = json.loads(manifest_path.read_text())
            pid = sender_pid(self.session, PERMISSION_STORE)
            assert before['portal_status'] == 'running' and before['portal_permission_pid'] == pid
            proc = Path('/proc', str(pid))
            assert proc.joinpath('cwd').resolve(strict=True) == product
            exe = proc.joinpath('exe').resolve(strict=True)
            assert exe.name == 'xdg-permission-store' and exe.is_relative_to(product/'.local/portal-builds')
            assert int(proc.joinpath('stat').read_text().rsplit(') ', 1)[1].split()[1]) == self.session['session_pid']
            fd = os.pidfd_open(pid)
            try:
                signal.pidfd_send_signal(fd, signal.SIGKILL)
            finally:
                os.close(fd)

            def replacement():
                current = json.loads(manifest_path.read_text())
                return current if (current.get('portal_status') == 'running'
                                   and current['portal_permission_pid'] != pid) else None

            current = wait(replacement, 'the session resumes with a replacement permission store')
            new = sender_pid(self.session, PERMISSION_STORE)
            assert new == current['portal_permission_pid']
            assert Path('/proc', str(new), 'exe').resolve(strict=True) == exe
            assert current['portal_last_permission_exit'] == -signal.SIGKILL
            assert current['portal_permission_restarts'] == before['portal_permission_restarts']+1
            for field in ('portal_backend_pid', 'portal_frontend_pid', 'portal_documents_pid', 'compositor_pid', 'shell_pid'):
                assert current[field] == self.session[field]
            assert mount_at(runtime/'doc') == mount
            if self.desktop.remote:
                lease = self.desktop.control.request('remote_input_status')['remote_input']
                assert lease['phase'] == 'active' and lease['browser_lease'] == self.desktop.remote.lease

        def only_requester_can_read(permissions):
            return set(permissions) == {self.a.app_id} and 'read' in permissions[self.a.app_id]

        uri, png, document = self.approve()
        assert recorded(document, only_requester_can_read)
        self.record('the original screenshot grant is persisted in the private permission database')

        restart_store()
        assert only_requester_can_read(lookup(document))
        assert self.access(self.a, 'digest', uri)['sha256'] == sha(png)
        assert not self.access(self.b, 'digest', uri)['allowed']
        self.record('the replacement reloads the grant and does not remount the original FUSE filesystem')

        before = sha(database)
        self.call('RevokePermissions', 'ssas', [document, self.a.app_id, ['read']])
        assert not self.access(self.a, 'digest', uri)['allowed']
        wait(lambda: recorded(document, lambda p: 'read' not in p.get(self.a.app_id, ())) and sha(database) != before,
             'a real revocation reaches the permission database')
        restart_store()
        assert 'read' not in lookup(document).get(self.a.app_id, ())
        assert not self.access(self.a, 'digest', uri)['allowed']
        self.record('a second store replacement keeps the revocation in force')

        _, _, fresh_document = self.approve(interactive=True)
        assert fresh_document != document
        wait(lambda: recorded(fresh_document, only_requester_can_read),
             'the new interactive screenshot grant reaches the live replacement')
        self.record('the original frontend and FUSE portal persist a new sandbox grant through the replacement')

    def request(self, client, *, interactive=False):
        sequence = client.send('screenshot', interactive=interactive)
        return self.event(client, 'request', sequence)['handle']

    def response(self, client, handle, expected):
        event = self.event(client, 'response', handle=handle)
        assert event['response'] == expected, event
        return event['results']

    def prompt(self, title):
        def visible():
            window = self.desktop.window('org.luma.ScreenshotConsent')
            return window if window and window['active'] and window['title'] == title else None

        return wait(visible, title)

    def no_prompt(self):
        wait(lambda: not self.desktop.window('org.luma.ScreenshotConsent'), 'original screenshot UI retired')

    def documents_unavailable(self):
        runtime = Path(self.session['runtime'])
        assert self.session['portal_documents_pid'] is None and not (runtime/'doc').exists()
        self.check_identities()
        self.record('two filtered sandbox callers connect to a session without a document mount')
        images = runtime/'screenshots'
        log = self.desktop.run/'portal-frontend.log'
        error = 'Failed to register screenshot: GDBus.Error:org.freedesktop.DBus.Error.ServiceUnknown:'
        for request_number, interactive in enumerate((False, True), start=1):
            before = set(images.iterdir())
            handle = self.request(self.a, interactive=interactive)
            self.prompt('Screenshot Request')
            self.desktop.send('key', 'Tab', 'space')
            if interactive:
                self.prompt('Select Screenshot Area')
                self.desktop.send('key', 'Return')
            assert not self.response(self.a, handle, 2)
            self.no_prompt()
            original, = set(images.iterdir()) - before
            assert not self.access(self.a, 'digest', str(original))['allowed']
            assert log.read_text().count(error) == request_number
            assert self.desktop.state()['shell_connected']
            self.record(f'approved {"region" if interactive else "desktop"} capture reports failure without a document URI')

    def approve(self, *, interactive=False):
        before = set(self.images.iterdir())
        handle = self.request(self.a, interactive=interactive)
        self.prompt('Screenshot Request')
        assert set(self.images.iterdir()) == before
        self.desktop.send('key', 'Tab', 'space')
        if interactive:
            self.prompt('Select Screenshot Area')
            assert set(self.images.iterdir()) == before
            self.desktop.send('key', 'Return')
        results = self.response(self.a, handle, 0)
        self.no_prompt()
        assert set(results) == {'uri'}, results
        uri = results['uri']
        parsed = urlsplit(uri)
        assert parsed.scheme == 'file' and not parsed.netloc, uri
        original, = set(self.images.iterdir()) - before
        assert Path(unquote(parsed.path)).name == original.name, results
        document = self.doc_id(uri)
        source, permissions = self.call('Info', 's', [document])
        assert bytes(source).rstrip(b'\0') == os.fsencode(original), (source, original)
        assert set(permissions) == {self.a.app_id}, permissions
        assert {'read', 'delete'} <= set(permissions[self.a.app_id]), permissions
        assert 'write' not in permissions[self.a.app_id], permissions
        digest = self.access(self.a, 'digest', uri)
        assert digest['allowed'] and digest['sha256'] == sha(original), digest
        assert not self.access(self.a, 'writable', uri)['allowed']
        assert not self.access(self.b, 'digest', uri)['allowed']
        assert not self.access(self.a, 'digest', str(original))['allowed']
        return uri, original, document

    def checks(self):
        self.images = Path(self.session['runtime'])/'screenshots'
        self.check_identities()
        assert self.call('List', 's', [self.a.app_id]) == [{}]
        assert self.call('List', 's', [self.b.app_id]) == [{}]
        self.record('two original filtered sandbox callers start without grants')

        wallpaper = self.desktop.run/'config/wallpaper.png'
        pattern = Image.new('RGB', (1280, 800), '#306497')
        draw = ImageDraw.Draw(pattern)
        draw.rectangle((640, 0, 1279, 799), fill='#da9072')
        draw.rectangle((0, 375, 1279, 429), fill='#256a52')
        staged = wallpaper.with_suffix('.tmp')
        pattern.save(staged, format='PNG')
        staged.chmod(0o600)
        staged.replace(wallpaper)

        def painted():
            frame = capture(self.session['display'], self.session['xauthority'],
                            self.run/'reference.png', self.session['host_window'])
            return frame if frame.getpixel((20, 60)) == (48, 100, 151) else None

        reference = wait(painted, 'test wallpaper on the isolated output')
        width, height = reference.size
        full_uri, full, _ = self.approve()
        with Image.open(full) as image:
            area = (20, 60, width-20, height-105)
            assert image.size == reference.size and image.crop(area).tobytes() == reference.crop(area).tobytes()
        self.record('desktop PNG matches the real output and only the requesting app can read its document URI')

        uri, region, document = self.approve(interactive=True)
        with Image.open(region) as image:
            area = (width//4, height//4, 3*width//4, 3*height//4)
            expected = reference.crop(area)
            assert image.size == expected.size and image.tobytes() == expected.tobytes()
        self.record('interactive region returns the real snapshot crop through the original application FUSE view')

        self.call('RevokePermissions', 'ssas', [document, self.a.app_id, ['read']])
        assert not self.access(self.a, 'digest', uri)['allowed']
        self.record('revoking the granted read permission denies a new open of that screenshot')

        grants = self.call('List', 's', [self.a.app_id])
        images = set(self.images.iterdir())
        handle = self.request(self.a, interactive=True)
        self.prompt('Screenshot Request')
        self.desktop.send('key', 'Tab', 'space')
        self.prompt('Select Screenshot Area')
        self.desktop.send('key', 'Escape')
        assert not self.response(self.a, handle, 1)
        self.no_prompt()
        assert self.call('List', 's', [self.a.app_id]) == grants
        assert set(self.images.iterdir()) == images
        self.record('canceling the actual region selector publishes neither a screenshot file nor a document grant')

        handle = self.request(self.b, interactive=True)
        self.prompt('Screenshot Request')
        self.desktop.send('key', 'Tab', 'space')
        self.prompt('Select Screenshot Area')
        sequence = self.b.send('close', handle=handle)
        assert not self.event(self.b, 'closed', sequence)['error']
        self.no_prompt()
        assert self.call('List', 's', [self.b.app_id]) == [{}]
        assert set(self.images.iterdir()) == images
        self.record('the original caller closes its live region request without acquiring an export')

        handle = self.request(self.a)
        self.prompt('Screenshot Request')
        process = os.pidfd_open(self.session['portal_documents_pid'])
        try:
            signal.pidfd_send_signal(process, signal.SIGKILL)
        finally:
            os.close(process)
        assert not self.response(self.a, handle, 2)
        self.no_prompt()
        assert not self.access(self.a, 'digest', full_uri)['allowed']
        assert set(self.images.iterdir()) == images
        assert self.desktop.state()['shell_connected']
        self.record('document service loss cancels the pending screenshot without publishing a file')

        replacement = self.replacement(self.desktop.run)
        if self.desktop.remote:
            lease = self.desktop.control.request('remote_input_status')['remote_input']
            assert lease['phase'] == 'active' and lease['browser_lease'] == self.desktop.remote.lease
        fresh_run = self.run/'replacement'
        fresh_run.mkdir(mode=0o700)
        fresh = ScreenshotValidation(session=replacement, run=fresh_run, result={},
                                     desktop=self.desktop, record=self.record)
        try:
            fresh.images = self.images
            fresh.check_identities()
            assert fresh.access(fresh.a, 'digest', full_uri)['sha256'] == sha(full)
            assert not fresh.access(fresh.b, 'digest', full_uri)['allowed']
            assert not fresh.access(fresh.a, 'digest', uri)['allowed']
            assert not self.access(self.a, 'digest', full_uri)['allowed']
            fresh.approve()
        finally:
            fresh.close()
        self.record('a new scoped sandbox can read its durable grant and capture a new screenshot after remount')


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--without-document-portal', action='store_true')
    modes.add_argument('--permission-recovery', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    enter_namespace(Path(__file__).resolve())
    product, launcher, package = ROOT, None, None
    if args.installed_bundle:
        from releasectl import Releases
        releases = Releases(Path(args.installed_bundle[0]))
        name = args.installed_bundle[1]
        product, package = releases.validate(name)
        launcher = [sys.executable, str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', name, '--']
        verify_core = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))['verify_compositor']
    base = Path(tempfile.mkdtemp(prefix='sandbox-screenshot-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'desktop'
    home.mkdir(mode=0o700)
    helpers = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
    sources = [Path(__file__), *[ROOT/name for name in (
        'scripts/document_portal_validation.py', 'scripts/document_portal_probe.py',
        'scripts/document_portal_control.py', 'scripts/portal_sandbox.py', 'scripts/portal_documents.py',
        'scripts/portal_backend.py', 'scripts/portal_screenshot.py', 'scripts/portal_screenshot_ui.py',
        'scripts/run-session.py', 'scripts/run-session.sh', 'scripts/verify-session-profile.py', 'scripts/portal_supervision.py',
        'scripts/capture.py', 'scripts/validation.py', 'scripts/validation_remote.py', 'scripts/wallpaper.py',
        'scripts/verify-remote-input-integration.py', 'scripts/display_lease.py', 'scripts/portal_frontend.py',
        'scripts/portal_frontend_build.py', 'scripts/build.sh',
        'crates/luma-compositor/src/screenshot.rs', 'portal/ScreenshotConsent.qml', 'portal/SelectRegion.qml',
        'dependencies/portal/frontend.json', 'dependencies/portal/frontend-source.json', 'dependencies/portal/sandbox.json',
        'dependencies/portal/0001-screenshot-return-export-failure.patch',
        'dependencies/portal/0006-persist-document-permissions-in-document-portal.patch')]]
    references = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    before = [path_identity(path) for path in references]
    documents_enabled = not args.without_document_portal
    relative_sources = [path.relative_to(ROOT) for path in sources]
    result = dict(passed=False, remote_input=args.remote_input, documents_enabled=documents_enabled,
                  permission_recovery=args.permission_recovery, checks=[],
                  sources={str(path): sha(product/path) for path in relative_sources})

    def record(note):
        result['checks'].append(note)
        print(note, flush=True)

    try:
        with helpers['launch'](run, home, None, demo=False, remote=args.remote_input,
                               extra_args=['--with-document-portal' if documents_enabled else '--with-portal'],
                               session_root=product, launcher=launcher) as (_, session):
            result['compositor'] = session['compositor_build']
            if package:
                verify_core(session, product, package)
            with Path('/proc', str(session['portal_frontend_pid']), 'exe').open('rb') as binary:
                result['frontend_sha256'] = hashlib.file_digest(binary, 'sha256').hexdigest()
            if documents_enabled:
                document_state = json.loads((run/'document-state.json').read_text())
                assert document_state['mount']['filesystem'] == 'fuse.portal'
                assert document_state['pid'] == session['portal_documents_pid']
                result['document_filesystem'] = document_state['mount']['filesystem']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desktop = helpers['Desktop'](run, session, control, remote)
                    suite = ScreenshotValidation(session=session, run=base, result=result, desktop=desktop, record=record)
                    try:
                        if args.permission_recovery:
                            suite.permission_recovery(product)
                        elif documents_enabled:
                            suite.checks()
                        else:
                            suite.documents_unavailable()
                    finally:
                        suite.close()
                finally:
                    if remote:
                        result['rfb_retired'] = remote.close(control)['phase'] == 'fenced'
        if documents_enabled:
            assert json.loads((run/'document-cleanup.json').read_text())['unmounted']
        result['adopted_children_reaped'] = reap_adopted()
        assert before == [path_identity(path) for path in references]
        record('the isolated runtime and sandbox processes retire without changing the reference display')
        if package:
            assert releases.validate(name)[1] == package
            result['installed_bundle'] = dict(commit=package['commit'], sealed_after_run=True)
            record('the installed package passed sealed verification before and after running')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
