#!/usr/bin/env python3
"""Use Files in the same HD desktop before and after a browser reconnect."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import runpy
import tempfile
import traceback
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from measurement_window import browser_window_pid
from remote_measurement import ViewerMeasurement, check_capture, link_mode
from validation import DesktopTarget, verification_root, wait
from validation_remote import wait_for_frame_encoding

ROOT = Path(__file__).resolve().parents[1]
DIRECT = runpy.run_path(str(ROOT/'scripts/verify-direct-recovery.py'))
FILES = runpy.run_path(str(ROOT/'scripts/verify-remote-files.py'))
APP, FILENAME, PAYLOAD = (FILES[k] for k in ('APP', 'FILENAME', 'PAYLOAD'))


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def files_identity(state):
    windows = [w for w in state['windows'] if w['app_id'] == APP and w['mapped']]
    if len(windows) != 1:
        return None
    window, = windows
    if not window['visible'] or not window['buffer'] or window['layout_pending']:
        return None
    if any(a['id'] == window['application'] and a['desktop_id'] == APP+'.desktop'
           and a['identity_source'] == 'session_launch' for a in state['applications']):
        return {k: window[k] for k in ('pid', 'id', 'client_generation', 'window_generation', 'application')}


def hd(desk, viewer, count):
    assert len(desk.leases) == count
    return viewer.hd_connection(desk.session, desk.control, desk.owner(), desk.leases[-1], scale=2)


def reconnect(desk, viewer, result, *, count=1):
    previous = desk.owner()
    assert hd(desk, viewer, count) == result['initial']
    desk.page.locator('#disconnect').click()
    wait(lambda: desk.owner()['phase'] == 'fenced', 'the previous browser lease reaches its fence')
    assert len(viewer.handshakes) == 1
    viewer.handshakes.clear()
    log = desk.run/'remote-exporter-1.log'
    offset = log.stat().st_size
    desk.page.locator('#reconnect').click()
    desk.ready()
    current = desk.owner()
    result['lease'] = DIRECT['check_lease'](previous, current)
    result['reconnected'] = hd(desk, viewer, count+1)
    wait(lambda: DIRECT['clean_seat'](desk.control.request('metrics')), 'no stuck input after reconnect')
    wait_for_frame_encoding(log, 'tight', offset)
    assert desk.post('/files/list', lease=previous['browser_lease']) == (409, {'error':'stale_connection'})
    result['stale_lease_denied'] = True


def exercise(desk, viewer, target, base, result):
    inbox, outbox, staging = (desk.run/'remote-files'/name for name in ('Inbox', 'Outbox', '.staging'))
    assert all(not any(path.iterdir()) for path in (inbox, outbox, staging))
    result['initial'] = hd(desk, viewer, 1)
    wait_for_frame_encoding(desk.run/'remote-exporter-1.log', 'tight')
    source = base/FILENAME
    source.write_bytes(PAYLOAD)
    desk.button.click()
    expect(desk.status).to_contain_text('没有可下载')
    desk.panel.locator('#files-input').set_input_files(source)
    assert not any(inbox.iterdir())
    desk.panel.locator('#files-upload').click()
    expect(desk.status).to_contain_text('已存入远端收件箱')
    desk.close_panel()
    assert (inbox/FILENAME).read_bytes() == PAYLOAD and not any(staging.iterdir())
    assert not desk.window(APP)
    desk.open_app('Files', APP)
    original = wait(lambda: files_identity(desk.state()), 'an identified Files window from Launcher')
    assert os.fsencode(target.root/'files/main.py') in Path('/proc', str(original['pid']), 'cmdline').read_bytes().split(b'\0')
    result['window'] = original
    wait(lambda: desk.files_ui().get('places'), 'Files publishes its locations')
    assert {(p['label'], p['path']) for p in desk.files_ui()['places']} >= {
        ('Remote Inbox', str(inbox)), ('Remote Outbox', str(outbox))}
    desk.place(inbox)

    def row():
        model = desk.files_ui()
        if model.get('path') == str(inbox) and not model.get('busy'):
            return next((r for r in model['ui']['visibleRows']
                         if model['rows'][r['index']]['name'] == FILENAME), None)

    wait(row, 'Files lists the uploaded file before disconnect')
    reconnect(desk, viewer, result)
    wait(lambda: files_identity(desk.state()) == original and
         original['id'] in desk.control.request('metrics')['presented_windows'],
         'the same Files window is presented again')
    desk.click(desk.window(APP), wait(row, 'same Files location after reconnect')['geometry'])
    desk.file_action('copyFiles')
    wait(lambda: desk.files_ui().get('task_message') == 'Copied 1 item.'
         and desk.files_ui()['ui']['pasteFiles']['enabled'], 'Files copied one selection')
    desk.place(outbox)
    assert not any(outbox.iterdir())
    desk.file_action('pasteFiles')
    copied = outbox/FILENAME
    wait(lambda: copied.is_file() and copied.read_bytes() == PAYLOAD, 'Files publishes the copy in Outbox')
    assert not copied.is_symlink() and not copied.samefile(inbox/FILENAME)
    desk.button.click()
    button = desk.panel.locator('#files-outbox').get_by_role('button', name=FILENAME, exact=True)
    expect(button).to_be_enabled()
    with desk.page.expect_download(timeout=15000) as pending:
        button.click()
    download = pending.value
    assert download.suggested_filename == FILENAME
    saved = base/'browser-home'/'Downloads'/FILENAME
    download.save_as(saved)
    assert saved.read_bytes() == PAYLOAD == (inbox/FILENAME).read_bytes()
    desk.close_panel()
    assert hd(desk, viewer, 2) == result['reconnected'] and not desk.errors
    assert files_identity(desk.state()) == original and not any(staging.iterdir())
    result.update(bytes=len(PAYLOAD), sha256=digest(saved), encoding='tight', same_window=True)


def exercise_batch_reconnect(desk, viewer, result):
    """Lose the second file's two replies while an earlier conflict stays queued."""
    page = desk.page
    inbox, staging = (desk.run/'remote-files'/name for name in ('Inbox', '.staging'))
    conflict, target, last = (inbox/name for name in ('batch-conflict', 'batch-resumed', 'batch-last'))
    conflict.write_bytes(b'original')
    original = conflict.stat().st_ino
    prefix = 0x10003
    upload = desk.panel.locator('#files-upload')
    endpoint = desk.base + '/files/upload/resume'
    attempts, probes = [], []
    trace = result['batch_reconnect'] = dict(replies=[], reconnects=[])

    def progress(request):
        if request.url == desk.base + '/files/upload/progress':
            offer = request.post_data_json
            if offer['name'] == target.name and not offer.get('live') and not offer.get('pause'):
                probes.append((offer['lease'], offer['ticket']))

    def interrupt(route):
        request = route.request
        headers = request.headers
        if headers.get('x-luma-name') != target.name:
            route.continue_()
            return
        offset = int(headers['x-luma-upload-offset'])
        attempts.append((headers['x-luma-lease'], headers['x-luma-upload'], offset))
        if len(attempts) > 2:
            route.continue_()
            return
        # Only forward bytes supplied by the actual browser. A driver which
        # omits the Blob is insufficient evidence of the requested offset.
        body = request.post_data_buffer
        try:
            assert body == PAYLOAD[offset:]
            if len(attempts) == 1:
                body = body[:prefix]
            reply = route.fetch(headers={k:v for k,v in headers.items() if k != 'content-length'},
                                post_data=body, max_redirects=0)
            trace['replies'].append(dict(offset=offset, bytes=len(body), intercepted_body=True,
                                         status=reply.status, progress=reply.json()))
        finally:
            # The actual gateway has answered. Only this viewer misses its reply.
            route.abort()

    page.on('request', progress)
    page.route(endpoint, interrupt)
    try:
        desk.button.click()
        picker = desk.panel.locator('#files-input')
        expect(picker).to_be_enabled()
        picker.set_input_files([dict(name=file.name, mimeType='application/octet-stream', buffer=data)
                                for file, data in ((conflict, b'replacement'), (target, PAYLOAD), (last, b'last'))])
        for index, (offset, stop) in enumerate(((0, prefix), (prefix, len(PAYLOAD)))):
            upload.press('Enter')
            expect(desk.status).to_have_text('已上传 0 个，剩余 3 个。')
            assert len(attempts) == len(trace['replies']) == index+1
            ticket = attempts[0][1]
            assert attempts[index] == (desk.leases[-1], ticket, offset)
            reply = trace['replies'][index]
            assert reply['bytes'] == stop-offset and reply['status'] == (201 if index else 202)
            assert reply['progress'] == dict(offset=stop, complete=bool(index))
            assert conflict.read_bytes() == b'original' and not last.exists()
            if not index:
                part, = staging.glob('upload-*')
                assert part.read_bytes() == PAYLOAD[:prefix] and not target.exists()
            else:
                assert target.read_bytes() == PAYLOAD and not any(staging.iterdir())
                published = target.stat().st_ino
            desk.close_panel()
            old = desk.leases[-1]
            check = dict(initial=hd(desk, viewer, index+2))
            reconnect(desk, viewer, check, count=index+2)
            trace['reconnects'].append(check['lease'])
            offer = dict(ticket=ticket, name=target.name, size=len(PAYLOAD))
            assert desk.post('/files/upload/progress', offer, lease=old) == (409, {'error':'stale_connection'})
            desk.button.click()
            expect(upload).to_be_enabled()
            expect(upload).to_have_text('重试剩余 2 个文件')

        upload.press('Enter')
        expect(desk.status).to_have_text('已上传 2 个，剩余 1 个。')
        expect(upload).to_be_disabled()
        expect(desk.panel.locator('#files-results input')).to_be_enabled()
        expect(desk.panel.locator('#files-results')).to_contain_text(target.name+' · 已上传')
        assert len(attempts) == 2 and probes == [(lease, ticket) for lease in desk.leases[-2:]]
        assert target.stat().st_ino == published and target.read_bytes() == PAYLOAD
        assert conflict.stat().st_ino == original and conflict.read_bytes() == b'original'
        assert last.read_bytes() == b'last' and not any(staging.iterdir())
        desk.close_panel()
        assert hd(desk, viewer, 4) == check['reconnected'] and not desk.errors
        assert files_identity(desk.state()) == result['window']
        trace.update(progress_checks=len(probes), single_publication=True, conflict_preserved=True)
    finally:
        page.unroute(endpoint, interrupt)
        page.remove_listener('request', progress)


def verify(base, target, firefox, result, *, batch_reconnect=False):
    run, home, browser_home = base/'session', base/'home', base/'browser-home'
    home.mkdir(mode=0o700)
    (browser_home/'Downloads').mkdir(parents=True)
    flags = ['--direct-desktop', '--with-remote-files']
    with target.launch(run, home, None, demo=False, extra_args=flags) as (process, session), \
            ControlClient(session['runtime']) as control:
        assert process.pid == session['session_pid']
        result['core_sha256'] = session['compositor_build']['sha256']
        result['backend'] = DIRECT['HEADLESS']['check_backend'](run, session, control)
        result['capture'] = check_capture(session, 'headless', target.root, target.manifest)
        link = (run/'remote-url').read_text().strip()
        assert link_mode(link) == 'hd' and urlsplit(link).port == session['remote']['port']
        with sync_playwright() as driver, closing(BrowserFixture(
                run, driver, size=(1024, 768), device_scale_factor=2, environment={'HOME': str(browser_home)},
                firefox=bool(firefox), firefox_executable=firefox)) as browser:
            pid = browser_window_pid(browser)
            binary = Path('/proc', str(pid), 'exe').resolve(strict=True)
            if firefox:
                assert binary in (firefox, firefox.with_name('firefox-bin')) and digest(binary) == digest(firefox)
            else:
                assert pid == browser.children[-1].pid and binary == Path('/usr/lib/chromium/chromium')
            assert browser.browser.browser_type.name == ('firefox' if firefox else 'chromium')
            result['browser'] = dict(kind='firefox-fixture' if firefox else 'system-chromium',
                                     version=browser.browser.version, sha256=digest(binary))
            with closing(ViewerMeasurement(browser.page)) as viewer:
                desk = FILES['Viewer'](run, session, control, browser.page, viewer_url=link)
                browser.focus()
                exercise(desk, viewer, target, base, result)
                if batch_reconnect:
                    exercise_batch_reconnect(desk, viewer, result)
    assert process.returncode == 0 and not (run/'remote-url').exists()
    result['cleanup'] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, required=True, metavar=('STORE', 'NAME'))
    parser.add_argument('--firefox-executable', type=Path, help='exercise the Playwright Firefox fixture separately')
    parser.add_argument('--batch-reconnect', action='store_true',
                        help='also resume a conflicted batch after losing a partial and a final upload reply')
    args = parser.parse_args()
    if not __debug__:
        parser.error('assertions required')
    target = DesktopTarget(DIRECT['SESSION'], args.installed_bundle)
    firefox = args.firefox_executable.resolve(strict=True) if args.firefox_executable else None
    root = verification_root(ROOT)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='direct-files-', dir=root)).resolve(strict=True)
    print(base, flush=True)
    names = ['verify-direct-files.py', 'verify-direct-recovery.py', 'verify-remote-files.py',
             'verify-remote-dual-output.py', 'verify-session-profile.py', 'verify-headless.py',
             'browser_fixture.py', 'measurement_window.py', 'remote_measurement.py',
             'validation.py', 'validation_remote.py', 'validation_files.py']
    result = dict(passed=False, gpu_validation=False,
                  bundle={key: target.manifest[key] for key in ('name', 'commit', 'payload')},
                  driver_sha256={name: digest(ROOT/'scripts'/name) for name in names})
    try:
        try:
            verify(base, target, firefox, result, batch_reconnect=args.batch_reconnect)
        finally:
            target.check_seal(result)
            result['sources_unchanged'] = result['driver_sha256'] == {name: digest(ROOT/'scripts'/name) for name in names}
            assert result['sources_unchanged']
        result['passed'] = True
    except Exception as error:
        result['failure'] = dict(kind=type(error).__name__,
                                 frames=[f'{Path(f.filename).name}:{f.lineno}' for f in traceback.extract_tb(error.__traceback__)])
        print(result['failure'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
