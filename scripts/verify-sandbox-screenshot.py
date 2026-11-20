#!/usr/bin/env python3
"""Verify actual screenshot grants through two filtered sandbox connections."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import tempfile
from urllib.parse import unquote, urlsplit

from PIL import Image, ImageDraw

from capture import capture
from control_client import ControlClient
from document_portal_validation import SandboxValidation, enter_namespace, reap_adopted
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]


class ScreenshotValidation(SandboxValidation):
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
        wait(lambda: json.loads((self.desktop.run/'session.json').read_text())['portal_documents'] == 'failed',
             'supervisor reports the original document service failure')
        handle = self.request(self.a)
        assert not self.response(self.a, handle, 2)
        assert not self.access(self.a, 'digest', full_uri)['allowed']
        assert set(self.images.iterdir()) == images
        assert self.desktop.state()['shell_connected']
        self.record('original document service loss fails pending and later requests and fresh opens, with Shell still live')


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--without-document-portal', action='store_true')
    args = parser.parse_args()
    enter_namespace(Path(__file__).resolve())
    base = Path(tempfile.mkdtemp(prefix='sandbox-screenshot-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, run = base/'home', base/'desktop'
    home.mkdir(mode=0o700)
    helpers = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
    sources = [Path(__file__), *[ROOT/name for name in (
        'scripts/document_portal_validation.py', 'scripts/document_portal_probe.py',
        'scripts/document_portal_control.py', 'scripts/portal_sandbox.py', 'scripts/portal_documents.py',
        'scripts/portal_backend.py', 'scripts/portal_screenshot.py', 'scripts/portal_screenshot_ui.py',
        'scripts/run-session.py', 'scripts/run-session.sh', 'scripts/verify-session-profile.py',
        'scripts/capture.py', 'scripts/validation.py', 'scripts/validation_remote.py', 'scripts/wallpaper.py',
        'scripts/verify-remote-input-integration.py', 'scripts/display_lease.py', 'scripts/portal_frontend.py',
        'scripts/portal_frontend_build.py', 'scripts/build.sh',
        'crates/luma-compositor/src/screenshot.rs', 'portal/ScreenshotConsent.qml', 'portal/SelectRegion.qml',
        'dependencies/portal/frontend.json', 'dependencies/portal/frontend-source.json', 'dependencies/portal/sandbox.json',
        'dependencies/portal/0001-screenshot-return-export-failure.patch')]]
    references = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    before = [path_identity(path) for path in references]
    documents_enabled = not args.without_document_portal
    result = dict(passed=False, remote_input=args.remote_input, documents_enabled=documents_enabled, checks=[],
                  sources={str(path.relative_to(ROOT)): sha(path) for path in sources})

    def record(note):
        result['checks'].append(note)
        print(note, flush=True)

    try:
        with helpers['launch'](run, home, None, demo=False, remote=args.remote_input,
                               extra_args=['--with-document-portal' if documents_enabled else '--with-portal']) as (_, session):
            result['compositor'] = session['compositor_build']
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
                        if documents_enabled:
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
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
