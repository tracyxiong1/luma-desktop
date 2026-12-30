#!/usr/bin/env python3
"""Verify fixed-directory file exchange using Chromium and the actual Files app."""
import argparse
from contextlib import contextmanager
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import runpy
import shlex
import shutil
import signal
import socket
import tempfile
import unicodedata
from urllib.parse import parse_qs, quote, urlsplit
import uuid
from zipfile import ZipFile

from playwright.sync_api import expect, sync_playwright

from browser_fixture import (
    BrowserFixture, file_archive_selection_on_refresh, file_transfer_keyboard_focus, upload_long_folder_in_short_preview,
)
from control_client import ControlClient
from remote_files import (CAPABILITY, MAX_BATCH_FILES, MAX_DIRECTORY_DEPTH, MAX_DIRECTORY_ENTRIES,
                          MAX_FILE_BYTES, MAX_INBOX_BYTES, MAX_ITEMS, MAX_MEMBER_BYTES)
from validation import wait
from validation_files import invoke_file_action

ROOT = Path(__file__).resolve().parents[1]
LOCK = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))
DESKTOP = runpy.run_path(str(ROOT/'scripts/verify-remote-dual-output.py'))['Viewer']
LAUNCH = LOCK['HELPERS']['launch']
READ = LOCK['HELPERS']['read']
APP = 'org.luma.Files'
FILENAME = '远程 文件.bin'
PAYLOAD = bytes(range(256)) * 400


class Viewer(DESKTOP):
    def __init__(self, run, session, control, page, *, viewer_url=None):
        super().__init__(run, session, control, page)
        self.base = session['remote']['url'].rstrip('/')
        self.leases = []
        self.errors = []
        self.button = page.locator('#files-open')
        self.panel = page.locator('#files-panel')
        self.status = page.locator('#files-status')
        page.on('websocket', self.socket_opened)
        page.on('pageerror', lambda error: self.errors.append(str(error)))
        page.goto(viewer_url or (run/'remote-url').read_text().strip())
        self.ready()

    def socket_opened(self, socket):
        lease = parse_qs(urlsplit(socket.url).query).get('lease')
        if lease:
            self.leases.append(lease[0])

    def owner(self):
        return self.control.request('remote_input_status')['remote_input']

    def ready(self):
        self.page.wait_for_selector('body[data-state=connected] canvas', timeout=15000)
        assert self.leases
        wait(lambda: self.owner()['phase']=='active' and self.owner()['browser_lease']==self.leases[-1],
             'actual authenticated browser lease')

    def post(self, path, fields=None, *, lease=None, client=None, origin=None):
        response = (client or self.page.request).post(self.base+path,
            data={'lease':lease or self.leases[-1], **(fields or {})},
            headers={'Origin':origin or self.base}, timeout=10000)
        return response.status, response.json()

    @contextmanager
    def raw(self, receive_buffer=None):
        url = urlsplit(self.base)
        connection = HTTPConnection(url.hostname, url.port, timeout=12)
        connection.connect()
        if receive_buffer:
            connection.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, receive_buffer)
        cookies = self.page.context.cookies(self.base)
        cookie = '; '.join(f"{entry['name']}={entry['value']}" for entry in cookies)
        headers = {'Origin':self.base,'Cookie':cookie,'Content-Type':'application/octet-stream',
                   'X-Luma-Lease':self.leases[-1]}
        try:
            yield connection, headers
        finally:
            connection.close()

    @staticmethod
    def response(connection):
        response = connection.getresponse()
        return response.status, json.loads(response.read())

    def upload_bytes(self, name, payload):
        with self.raw() as (connection, headers):
            connection.request('POST', '/files/upload', body=payload,
                               headers=dict(headers, **{'X-Luma-Name':quote(name, safe='')}))
            return self.response(connection)

    @staticmethod
    def upload_begin(connection, headers, name, total, prefix=b''):
        connection.putrequest('POST','/files/upload')
        for key,value in dict(headers, **{'X-Luma-Name':quote(name,safe=''),
                                          'Content-Length':str(total)}).items():
            connection.putheader(key,value)
        connection.endheaders(prefix)

    def close_panel(self):
        self.panel.get_by_role('button', name='关闭').click()
        expect(self.panel).to_be_hidden()

    def files_ui(self):
        return READ(self.run/'files-state.json')

    def place(self, path):
        location = wait(lambda:next((item for item in self.files_ui().get('ui',{}).get('visiblePlaces',[])
                                    if item['path']==str(path)),None), 'actual Files sidebar destination')
        self.click(self.window(APP),location['geometry'])
        try:
            wait(lambda:self.files_ui().get('path')==str(path) and
                 not self.files_ui()['ui'].get('busy'),'Files navigates the selected sidebar destination')
        except AssertionError:
            self.page.screenshot(path=str(self.run/'files-navigation-failure.png'))
            print('Files navigation',path.name,self.files_ui().get('path'),location,flush=True)
            raise

    def file_action(self, name):
        invoke_file_action(name, lambda: self.files_ui()['ui'],
                           lambda box: self.click(self.window(APP), box),
                           lambda key: self.page.keyboard.press({'Down': 'ArrowDown', 'Return': 'Enter'}[key]))


def default_session(root, playwright, record, profile, *, launch=LAUNCH):
    home, run = root/'home', root/'session'
    home.mkdir(parents=True)
    with launch(run, home, None, remote=True, extra_args=('--profile', profile)) as (_, session), \
            ControlClient(session['runtime']) as control:
        browser = BrowserFixture(run, playwright)
        try:
            desk = Viewer(run, session, control, browser.page)
            expect(desk.button).to_be_disabled()
            assert desk.page.request.get(desk.base+'/session').json()['files'] is None
            assert desk.post('/files/list') == (403, {'error':'files_disabled'})
            assert not (run/'remote-files').exists()
            assert not desk.errors
            record('default viewer disables file exchange and creates no exchange directories')
        finally:
            browser.close()


def exercise_batch(desk, inbox, outbox, downloads, record):
    page = desk.page
    picker = page.locator('#files-input')
    upload = page.locator('#files-upload')
    conflict, next_name = 'batch-conflict.bin', '批量 新文件.bin'
    marker = b'existing file'
    (inbox/conflict).write_bytes(marker)

    def entry(name, data):
        return {'name':name, 'mimeType':'application/octet-stream', 'buffer':data}

    desk.button.click()
    expect(page.locator('#files-refresh')).to_be_enabled()
    picker.set_input_files([entry(f'item-{i}.bin',b'') for i in range(MAX_BATCH_FILES+1)])
    expect(upload).to_be_disabled()
    expect(page.locator('#files-limit')).to_contain_text('请选择限额内')
    picker.set_input_files([entry(conflict,b'upload'),entry(next_name,PAYLOAD)])
    upload.click()
    expect(desk.status).to_contain_text('已上传 1 个，剩余 1 个')
    results = page.locator('#files-results')
    expect(results).to_contain_text('已有同名文件')
    expect(results).to_contain_text(next_name)
    assert (inbox/conflict).read_bytes()==marker and (inbox/next_name).read_bytes()==PAYLOAD
    expect(upload).to_be_disabled()
    name = results.get_by_role('textbox')
    expect(name).to_have_value('batch-conflict (2).bin')
    name.fill('renamed.bin')
    results.get_by_role('button', name='改名上传').click()
    expect(desk.status).to_contain_text('已存入远端收件箱')
    assert (inbox/conflict).read_bytes()==marker and (inbox/next_name).read_bytes()==PAYLOAD
    assert (inbox/'renamed.bin').read_bytes() == b'upload'
    expect(results.locator('li')).to_have_count(2)
    desk.close_panel()
    record('a batch can rename only the conflicted upload and retain both original files')

    empty = outbox/'空文件.txt'
    empty.touch()
    desk.button.click()
    archive = page.locator('#files-archive')
    def select_files():
        expect(page.locator('#files-refresh')).to_be_enabled()
        for name in (FILENAME, empty.name):
            page.get_by_role('checkbox',name='选择 '+name,exact=True).check()
        expect(archive).to_be_enabled()
    select_files()
    empty.write_bytes(b'new')
    archive.click()
    expect(desk.status).to_contain_text('远端文件已变化')
    assert not (downloads/'Luma Outbox.zip').exists()
    empty.write_bytes(b'')
    page.locator('#files-refresh').click()
    expect(archive).to_be_disabled()
    select_files()
    page.screenshot(path=str(desk.run/'remote-files-batch.png'))
    archive.click()
    bundle = downloads/'Luma Outbox.zip'
    wait(bundle.is_file,'actual browser saves ZIP to its isolated profile')
    with ZipFile(bundle) as zipped:
        assert set(zipped.namelist())=={FILENAME,empty.name}
        assert zipped.testzip() is None and zipped.read(FILENAME)==PAYLOAD and zipped.read(empty.name)==b''
    desk.close_panel()
    record('stale archive revisions are rejected, then Chromium downloads a valid ZIP with original Unicode names and bytes')

    collision = outbox/'混合 Case.txt'
    collision.write_bytes(b'one')
    other = outbox/'混合 case.txt'
    other.write_bytes(b'two')
    oversized = []
    for i in range(5):
        path = outbox/f'batch-limit-{i}.bin'
        with path.open('wb') as stream:
            stream.truncate(MAX_MEMBER_BYTES)
        oversized.append(path)
    _, listing = desk.post('/files/list')
    offers = {row['name']:row for row in listing['files']}
    def post(selected):
        return desk.post('/files/archive',{'files':[offers[path.name] for path in selected]})
    assert post([empty]*2)==(400,{'error':'archive_names'})
    assert post([collision,other])==(400,{'error':'archive_names'})
    assert post([empty]*(MAX_BATCH_FILES+1))==(400,{'error':'archive_limits'})
    assert post(oversized)==(413,{'error':'archive_limits'})
    for path in [empty,collision,other,*oversized]:
        path.unlink()
    record('archive validates selected count, total bytes and potentially colliding ZIP entry names on the server')


def exercise_panel_reopen(desk, inbox, outbox, record):
    page = desk.page
    fresh = outbox/'new-opening.txt'
    draft = inbox/'new-draft.txt'
    original_lease = desk.leases[-1]
    page.evaluate("""() => {
        const realFetch = window.fetch;
        let release;
        const held = new Promise(resolve => { release = resolve; });
        const panel = document.querySelector('#files-panel');
        const recordClose = () => { test.closed = true; };
        const test = {
            waiting: false, delivered: false, closed: false, release,
            restore() {
                window.fetch = realFetch;
                panel.removeEventListener('close', recordClose);
            },
        };
        window.filePanelTest = test;
        panel.addEventListener('close', recordClose);
        window.fetch = async (path, options) => {
            const defer = path === '/files/list' && !test.firstList;
            if (defer) test.firstList = true;
            const response = await realFetch(path, options);
            if (!defer) return response;
            const body = await response.json();
            return {
                ok: response.ok,
                async json() {
                    test.originalCount = body.files.length;
                    test.waiting = true;
                    await held;
                    test.delivered = true;
                    return body;
                },
            };
        };
    }""")
    try:
        desk.button.click()
        wait(lambda: page.evaluate('() => window.filePanelTest.waiting && window.filePanelTest.originalCount === 0'),
             'old real list response is held')
        fresh.write_text('new listing')
        page.evaluate("""() => {
            document.querySelector('#files-panel form button').click();
            document.querySelector('#files-open').click();
            const input = document.querySelector('#files-input');
            const files = new DataTransfer();
            files.items.add(new File(['new draft'], 'new-draft.txt'));
            input.files = files.files;
            input.dispatchEvent(new Event('change', { bubbles: true }));
        }""")
        wait(lambda: page.evaluate('() => window.filePanelTest.closed'), 'queued old close event')
        page.evaluate('() => window.filePanelTest.release()')
        wait(lambda: page.evaluate('() => window.filePanelTest.delivered'), 'old list response is released')
        expect(page.locator('#files-outbox button')).to_have_text(['new-opening.txt'])
        assert page.locator('#files-input').evaluate('(input) => input.files[0]?.name') == draft.name
        expect(page.locator('#files-upload')).to_be_enabled()
        page.locator('#files-upload').click()
        expect(desk.status).to_contain_text('已存入远端收件箱')
        assert draft.read_text() == 'new draft'
        assert desk.leases[-1] == original_lease and desk.owner()['browser_lease'] == original_lease
        desk.close_panel()
        record('reopening the file panel keeps its fresh listing and draft after the previous close event and list reply')
    finally:
        page.evaluate('() => window.filePanelTest.restore()')
        fresh.unlink(missing_ok=True)
        draft.unlink(missing_ok=True)


def hold_download_prefix(page, endpoint, limit=64 * 1024, *, minimum=1):
    page.evaluate("""([endpoint, limit, minimum]) => {
        const fetchFile = window.fetch;
        const probe = {requests: [], interrupt: false, waiting: false, prefix: 0,
                       restore: () => { window.fetch = fetchFile; }};
        window.downloadProbe = probe;
        // Observe the existing read promise, without an extra read or a body clone.
        const counted = (reader, attempt) => !attempt ? reader : ({
            read() {
                const result = reader.read();
                result.then(chunk => {
                    if (chunk.done) attempt.complete = true;
                    else attempt.bytes += chunk.value.byteLength;
                }, () => { attempt.read_failed = true; });
                return result;
            },
            releaseLock() { reader.releaseLock(); },
        });
        window.fetch = async (path, options) => {
            if (path !== endpoint) return fetchFile(path, options);
            probe.requests.push(JSON.parse(options.body));
            const resizing = () => document.body.dataset.state === 'resizing';
            const attempt = probe.attempts && {bytes: 0, complete: false, status: null,
                resizing: resizing(), aborted: false, abort_resizing: false, busy: false};
            if (attempt) {
                probe.attempts.push(attempt);
                options.signal.addEventListener('abort', () => {
                    attempt.aborted = true;
                    attempt.abort_resizing = resizing();
                }, {once: true});
            }
            const response = await fetchFile(path, options);
            if (attempt) {
                attempt.status = response.status;
                if (!response.ok) return {ok: false, async json() {
                    const error = await response.json();
                    attempt.busy = response.status === 409 && error.error === 'files_busy';
                    return error;
                }};
                const header = key => {
                    const text = response.headers.get(key);
                    const value = Number(text);
                    return Number.isSafeInteger(value) && String(value) === text ? value : null;
                };
                attempt.start = header('X-Luma-Download-Offset');
                attempt.length = header('Content-Length');
                if (!probe.interrupt) return {ok: true, headers: response.headers, body: {
                    getReader: () => counted(response.body.getReader(), attempt),
                }};
            }
            if (!probe.interrupt || !response.ok) return response;
            probe.interrupt = false;
            const body = response.body.getReader();
            let delivered = 0;
            let held = false;
            let remainder;
            return {ok: true, headers: response.headers, body: {getReader: () => counted({
                async read() {
                    if (delivered < minimum) {
                        const chunk = await body.read();
                        if (chunk.done) return chunk;
                        // The browser can deliver the entire file in its first read.
                        if (chunk.value.byteLength > limit - delivered) {
                            remainder = chunk.value.subarray(limit - delivered);
                            chunk.value = chunk.value.subarray(0, limit - delivered);
                        }
                        delivered += chunk.value.byteLength;
                        probe.prefix = delivered;
                        return chunk;
                    }
                    if (!held) {
                        held = true;
                        await new Promise((resolve, reject) => {
                            const interrupt = () => {
                                options.signal.removeEventListener('abort', interrupt);
                                reject(new TypeError('interrupted download'));
                            };
                            probe.breakRead = interrupt;
                            probe.releaseRead = () => {
                                options.signal.removeEventListener('abort', interrupt);
                                resolve();
                            };
                            if (options.signal.aborted) interrupt();
                            else options.signal.addEventListener('abort', interrupt, {once: true});
                            probe.waiting = true;
                        });
                    }
                    if (remainder) {
                        const value = remainder;
                        remainder = undefined;
                        return {done: false, value};
                    }
                    return body.read();
                },
                releaseLock() {
                    void body.cancel().catch(() => {});
                    body.releaseLock();
                },
            }, attempt)}};
        };
    }""", [endpoint, limit, minimum])


def pause_download_attempts(page, lease, name):
    # Only numeric counters and equality flags leave the page.
    return page.evaluate("""([lease, name]) => {
        const {attempts, requests} = window.downloadProbe;
        if (attempts.length !== requests.length) throw new Error('Incomplete pause probe');
        return attempts.map((attempt, i) => {
            const part = requests[i];
            return {...attempt, offset: Number.isSafeInteger(part.offset) ? part.offset : null,
                same_lease: part.lease === lease, same_file: part.name === name,
                same_revision: typeof part.revision === 'string' && part.revision === requests[0].revision};
        });
    }""", [lease, name])


def check_paused_download(attempts, prefix, size):
    # Count all attempts, including rejected and aborted fetches.
    assert [part['offset'] for part in attempts] == [0, prefix]
    assert all(part['same_lease'] and part['same_file'] and part['same_revision'] for part in attempts)
    assert all(part['status'] == 200 and part['start'] == part['offset'] and
               part['length'] == size - part['offset'] for part in attempts)
    assert [part['bytes'] for part in attempts] == [prefix, size - prefix]
    assert not attempts[0]['complete'] and attempts[1]['complete']


def exercise_background_transfer(desk, inbox, outbox, downloads, record):
    page = desk.page
    name = 'background-transfer.bin'
    source, saved, received = outbox/name, downloads/name, inbox/name
    payload = hashlib.shake_256(b'background transfer').digest(768 * 1024)
    source.write_bytes(payload)
    note = wait(lambda: desk.window('org.luma.Probe'), 'original Notes is mapped')
    note_report = desk.run/'qt-ime.json'
    lease = desk.leases[-1]
    background = page.locator('#files-background')
    label = page.locator('#files-background-label')
    progress = page.locator('#files-progress')
    status = page.locator('#files-background-status')

    def use_notes(text):
        desk.click(note, dict(x=90, y=160, width=30, height=20))
        wait(lambda: READ(note_report).get('focused'), 'actual Notes keyboard focus')
        page.keyboard.press('Control+a')
        page.keyboard.type(text)
        wait(lambda: READ(note_report).get('text') == text, 'the original Notes accepts browser keystrokes')
        expect(desk.canvas).to_be_focused()

    try:
        hold_download_prefix(page, '/files/download')
        try:
            desk.button.click()
            action = desk.panel.get_by_role('button', name=name, exact=True)
            expect(action).to_be_enabled()
            expect(background).to_be_hidden()
            page.evaluate('() => { window.downloadProbe.interrupt = true; }')
            action.click()
            wait(lambda: page.evaluate('() => window.downloadProbe.waiting'), 'the download holds after real bytes')
            prefix = page.evaluate('() => window.downloadProbe.prefix')
            assert 0 < prefix < len(payload)
            expect(progress).to_have_attribute('value', str(prefix))
            background.press('Enter')
            expect(desk.panel).to_be_hidden()
            expect(desk.button).to_be_focused()
            expect(label).to_have_text('传输中')
            use_notes('editing during download')
            desk.button.click()
            expect(progress).to_have_attribute('value', str(prefix))
            expect(action).to_be_disabled()
            assert page.evaluate('() => window.downloadProbe.requests.length') == 1
            background.click()
            use_notes('download can finish in the background')
            page.evaluate('() => window.downloadProbe.releaseRead()')
            expect(label).to_have_text('查看结果')
            expect(status).to_have_text('文件已交给浏览器保存。')
            expect(desk.canvas).to_be_focused()
            wait(lambda: saved.is_file() and saved.read_bytes() == payload, 'background download saves the original bytes')
            desk.button.click()
            expect(desk.status).to_have_text('文件已交给浏览器保存。')
            expect(progress).to_be_hidden()
            desk.close_panel()
        finally:
            page.evaluate('() => window.downloadProbe.restore()')
        record('background download permits real Notes editing, reopens the same partial and saves without taking focus')

        page.evaluate("""() => {
            const fetchNetwork = window.fetch;
            const probe = window.backgroundUpload = {restore: () => { window.fetch = fetchNetwork; }};
            window.fetch = async (path, options) => {
                const reply = await fetchNetwork(path, options);
                if (path === '/files/upload/resume') await new Promise(resolve => { probe.release = resolve; });
                return reply;
            };
        }""")
        try:
            desk.button.click()
            page.locator('#files-input').set_input_files({
                'name':name,'mimeType':'application/octet-stream','buffer':payload})
            page.locator('#files-upload').click()
            wait(lambda: page.evaluate('() => Boolean(window.backgroundUpload.release)'), 'gateway upload reply arrives')
            background.click()
            expect(label).to_have_text('传输中')
            use_notes('editing during upload confirmation')
            page.evaluate('() => window.backgroundUpload.release()')
            expect(label).to_have_text('查看结果')
            expect(status).to_contain_text('已存入远端收件箱')
            expect(desk.canvas).to_be_focused()
            assert received.read_bytes() == payload
            desk.button.click()
            expect(desk.status).to_contain_text('已存入远端收件箱')
            expect(page.locator('#files-results')).to_contain_text(name)
            desk.close_panel()
        finally:
            page.evaluate('() => window.backgroundUpload.restore()')
        assert desk.leases[-1] == lease and desk.owner()['browser_lease'] == lease
        current_note = desk.window('org.luma.Probe')
        assert current_note['id'] == note['id'] and current_note['pid'] == note['pid']
        record('background upload keeps the original desktop and shows the server-confirmed result on reopening')
        (desk.run/'file-transfer-background.json').write_text(json.dumps(dict(
            payload_sha256=hashlib.sha256(payload).hexdigest(), actual_partial_bytes=prefix,
            same_lease=True, same_notes=True, background_results=['download', 'upload']), indent=2)+'\n')
    finally:
        for path in (source, saved, received):
            path.unlink(missing_ok=True)


def exercise_resumable_download(desk, outbox, downloads, record, *, download_event=False):
    page = desk.page
    path = outbox/'resume-download.bin'
    payload = hashlib.shake_256(b'first version').digest(2 * 1024 * 1024)
    replacement = hashlib.shake_256(b'second version').digest(len(payload))
    path.write_bytes(payload)

    def offer():
        _, listing = desk.post('/files/list')
        return next(file for file in listing['files'] if file['name'] == path.name)

    original = offer()
    request = dict(name=path.name, revision=original['revision'])
    for offset in (-1, True, '1', 1.5, len(payload), len(payload)+1):
        assert desk.post('/files/download', dict(request, offset=offset)) == (400, {'error':'file_offset'})
    offset = 1234
    tail = page.request.post(desk.base+'/files/download', data=dict(request, offset=offset, lease=desk.leases[-1]),
                             headers={'Origin':desk.base})
    assert tail.status == 200 and tail.headers['x-luma-download-offset'] == str(offset)
    assert tail.headers['content-length'] == str(len(payload)-offset) and tail.body() == payload[offset:]
    record('download offsets are validated and the authorized response contains exactly the requested tail')

    hold_download_prefix(page, '/files/download')
    file = page.locator('#files-outbox').get_by_role('button', name=path.name, exact=True)
    resume_button = desk.panel.get_by_role('button', name='继续下载', exact=True)
    saved = downloads/path.name

    def save(action=file):
        if download_event:
            with page.expect_download() as pending:
                action.click()
            pending.value.save_as(saved)
        else:
            action.click()

    def interrupt():
        page.evaluate('() => { window.downloadProbe.interrupt = true; window.downloadProbe.waiting = false; }')
        file.click()
        wait(lambda: page.evaluate('() => window.downloadProbe.waiting'), 'browser holds further real download bytes')
        size = page.evaluate('() => window.downloadProbe.prefix')
        assert 0 < size < len(payload) and not saved.exists()
        progress = desk.panel.get_by_role('progressbar', name='文件传输进度')
        expect(progress).to_be_in_viewport()
        expect(progress).to_have_attribute('max', str(len(payload)))
        expect(progress).to_have_attribute('value', str(size))
        return size

    try:
        desk.button.click()
        retained = interrupt()
        page.locator('#files-background').click()
        expect(desk.panel).to_be_hidden()
        expect(page.locator('#files-background-label')).to_have_text('传输中')
        old_lease = desk.leases[-1]
        status = page.evaluate("""async lease => (await fetch('/disconnect', {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({lease})
        })).status""", old_lease)
        assert status == 202
        page.locator('body[data-state="disconnected"], body[data-state="lost"]').wait_for()
        expect(desk.panel).to_be_hidden()
        expect(page.locator('#files-background-label')).to_be_hidden()
        wait(lambda: desk.owner()['phase']=='fenced', 'real old RFB lease retires')
        page.locator('#reconnect').click()
        desk.ready()
        fresh_lease = desk.leases[-1]
        assert old_lease != fresh_lease
        assert desk.post('/files/download', dict(request, offset=retained), lease=old_lease) == (409, {'error':'stale_connection'})
        desk.button.click()
        expect(desk.status).to_contain_text('继续下载')
        expect(resume_button).to_be_enabled()
        expect(resume_button).to_have_attribute('title', path.name)
        save(resume_button)
        wait(lambda: saved.is_file() and saved.read_bytes() == payload, 'the browser saves the assembled original bytes')
        expect(page.locator('#files-progress')).to_be_hidden()
        expect(resume_button).to_be_hidden()
        requested = page.evaluate('() => window.downloadProbe.requests')
        assert requested == [dict(request, offset=0, lease=old_lease), dict(request, offset=retained, lease=fresh_lease)]
        record('disconnect clears the background notice and a fresh authenticated lease resumes the exact partial')

        saved.unlink()
        retained_again = interrupt()
        path.write_bytes(replacement)
        page.evaluate('() => window.downloadProbe.breakRead()')
        expect(desk.status).to_contain_text('继续下载')
        assert desk.post('/files/download', dict(request, offset=retained_again)) == (409, {'error':'file_changed'})
        page.locator('#files-refresh').click()
        expect(file).to_be_enabled()
        expect(desk.status).to_be_empty()
        expect(resume_button).to_be_hidden()
        save()
        wait(lambda: saved.is_file() and saved.read_bytes() == replacement, 'changed revision starts a complete new download')
        latest = page.evaluate('() => window.downloadProbe.requests.at(-1)')
        assert latest == dict(name=path.name, revision=offer()['revision'], offset=0, lease=fresh_lease)
        assert latest['revision'] != original['revision']
        record('a replacement with the same name and size discards the partial version before a fresh download')
        saved.unlink()
        path.write_bytes(b'')
        page.locator('#files-refresh').click()
        expect(file).to_be_enabled()
        save()
        wait(lambda: saved.is_file() and saved.stat().st_size == 0, 'normal download still accepts an empty file')
        record('an empty file still downloads through the normal browser save')
        (desk.run/'file-download-resume.json').write_text(json.dumps(dict(
            file_bytes=len(payload), resume_offset=retained, resumed_response_bytes=len(payload)-retained,
            original_sha256=hashlib.sha256(payload).hexdigest(), replaced_sha256=hashlib.sha256(replacement).hexdigest(),
            replacement_offset=latest['offset']), indent=2)+'\n')
        desk.close_panel()
    finally:
        page.evaluate('() => window.downloadProbe.restore()')
        path.unlink(missing_ok=True)


def exercise_resumable_archive(desk, outbox, downloads, record, *, download_event=False):
    page = desk.page
    first, second = outbox/'归档续传.bin', outbox/'archive-resume.txt'
    payload = hashlib.shake_256(b'zip member').digest(2 * 1024 * 1024)
    replacement = hashlib.shake_256(b'updated zip member').digest(len(payload))
    first.write_bytes(payload)
    second.write_bytes(b'other member')
    saved = downloads/'Luma Outbox.zip'
    assert not saved.exists()

    def offers():
        _, listing = desk.post('/files/list')
        listed = {row['name']:row['revision'] for row in listing['files']}
        return [dict(name=p.name, revision=listed[p.name]) for p in (first,second)]

    selected = offers()
    original_lease = desk.leases[-1]
    base = page.request.post(desk.base+'/files/archive', data=dict(lease=original_lease, files=selected),
                             headers={'Origin':desk.base})
    assert base.status == 200, (base.status, base.json().get('error') if
                                'application/json' in base.headers.get('content-type', '') else None)
    expected = base.body()
    revision = base.headers['x-luma-archive-revision']
    assert hashlib.sha256(expected).hexdigest()==revision and base.headers['x-luma-download-offset']=='0'
    assert desk.post('/files/archive',dict(files=selected, offset=1)) == (409, {'error':'archive_changed'})
    assert desk.post('/files/archive',dict(files=selected, offset=1, archive_revision='0'*64)) == (
        409, {'error':'archive_changed'})

    hold_download_prefix(page,'/files/archive',65536)
    button = page.locator('#files-archive')
    resume_button = desk.panel.get_by_role('button', name='继续下载', exact=True)
    choices = [page.get_by_role('checkbox',name='选择 '+path.name,exact=True) for path in (first,second)]

    def select():
        expect(page.locator('#files-refresh')).to_be_enabled()
        for choice in choices:
            choice.check()
        expect(button).to_be_enabled()

    def interrupt():
        page.evaluate('() => { window.downloadProbe.interrupt = true; window.downloadProbe.waiting = false; }')
        button.click()
        wait(lambda: page.evaluate('() => window.downloadProbe.waiting'), 'viewer retains the first archive bytes')
        prefix = page.evaluate('() => window.downloadProbe.prefix')
        assert 0 < prefix < len(expected) and not saved.exists()
        return prefix

    def save(action=button):
        if download_event:
            with page.expect_download() as pending:
                action.click()
            pending.value.save_as(saved)
        else:
            action.click()

    try:
        desk.button.click()
        select()
        retained = interrupt()
        status = page.evaluate("""async lease => (await fetch('/disconnect', {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({lease})
        })).status""", original_lease)
        assert status==202
        page.locator('body[data-state="disconnected"], body[data-state="lost"]').wait_for()
        expect(desk.panel).to_be_hidden()
        wait(lambda: desk.owner()['phase']=='fenced', 'original archive lease retires')
        page.locator('#reconnect').click()
        desk.ready()
        new_lease = desk.leases[-1]
        assert new_lease != original_lease
        resume = dict(files=selected, offset=retained, archive_revision=revision)
        assert desk.post('/files/archive', resume, lease=original_lease) == (409, {'error':'stale_connection'})
        desk.button.click()
        expect(desk.status).to_contain_text('继续下载')
        for choice in choices:
            expect(choice).to_be_checked()
        expect(resume_button).to_be_enabled()
        save(resume_button)
        wait(lambda: saved.is_file() and saved.read_bytes()==expected, 'the resumed browser save is byte-identical')
        assert page.evaluate('() => window.downloadProbe.requests') == [
            dict(lease=original_lease, files=selected, offset=0), dict(lease=new_lease, **resume)]
        with ZipFile(saved) as archive:
            assert archive.testzip() is None
            assert archive.read(first.name)==payload and archive.read(second.name)==b'other member'
        record('ZIP resumes on a new lease with restored selections and a byte-identical valid archive')

        saved.unlink()
        second_offset = interrupt()
        first.write_bytes(replacement)
        page.evaluate('() => window.downloadProbe.breakRead()')
        expect(desk.status).to_contain_text('继续下载')
        assert desk.post('/files/archive', dict(resume, offset=second_offset)) == (409, {'error':'file_changed'})
        page.locator('#files-refresh').click()
        expect(desk.status).to_contain_text('归档内容已变化')
        expect(choices[0]).not_to_be_checked()
        expect(choices[1]).to_be_checked()
        expect(button).to_be_disabled()
        expect(resume_button).to_be_hidden()
        select()
        save()
        wait(saved.is_file,'changed members are downloaded from zero')
        latest = page.evaluate('() => window.downloadProbe.requests.at(-1)')
        assert latest == dict(lease=new_lease, files=list(reversed(offers())), offset=0)
        with ZipFile(saved) as archive:
            assert archive.testzip() is None
            assert archive.read(first.name)==replacement and archive.read(second.name)==b'other member'
        record('a changed archive member invalidates its old revision and a fresh selection starts at zero')
        (desk.run/'file-zip-resume.json').write_text(json.dumps(dict(
            archive_bytes=len(expected), offset=retained, original_sha256=revision,
            replacement_sha256=hashlib.sha256(saved.read_bytes()).hexdigest(), replacement_offset=latest['offset']),
            indent=2)+'\n')
        desk.close_panel()
    finally:
        page.evaluate('() => window.downloadProbe.restore()')
        first.unlink(missing_ok=True)
        second.unlink(missing_ok=True)
        saved.unlink(missing_ok=True)


def exercise_folder_download(desk, outbox, downloads, record, *, download_event=False):
    page = desk.page
    endpoint = '/files/archive-directory'
    folder = outbox/'项目资料'
    nested = folder/'子目录'
    nested.mkdir(parents=True)
    (folder/'空文件夹').mkdir()
    (folder/'readme.txt').write_bytes(b'root file')
    payload = hashlib.shake_256(b'folder member').digest(1024*1024)
    revised = hashlib.shake_256(b'updated folder member').digest(len(payload))
    member = nested/'附件.bin'
    member.write_bytes(payload)
    (nested/'.hidden').write_bytes(b'hidden marker')
    outside = desk.run/'outside-folder.txt'
    outside.write_bytes(b'outside marker')
    (nested/'link').symlink_to(outside)
    (nested/'hardlink').hardlink_to(outside)
    os.mkfifo(nested/'pipe')

    def folder_offer(path):
        _, listing = desk.post('/files/list')
        return next(row for row in listing['directories'] if row['name']==path.name)

    offer = folder_offer(folder)
    assert desk.post('/files/download',offer) == (409, {'error':'file_changed'})
    assert desk.post(endpoint,dict(offer,name='../项目资料')) == (400, {'error':'file_name'})
    formats = outbox/'folder-collision'
    formats.mkdir()
    for name in ('item','ITEM'):
        (formats/name).touch()
    assert desk.post(endpoint,folder_offer(formats)) == (400, {'error':'archive_names'})
    too_many = outbox/'folder-entry-cap'
    too_many.mkdir()
    for index in range(MAX_DIRECTORY_ENTRIES):
        (too_many/str(index)).touch()
    assert desk.post(endpoint,folder_offer(too_many)) == (413, {'error':'archive_limits'})
    too_deep = outbox/'folder-depth-cap'
    too_deep.joinpath(*(['child']*MAX_DIRECTORY_DEPTH)).mkdir(parents=True)
    assert desk.post(endpoint,folder_offer(too_deep)) == (413, {'error':'archive_limits'})
    for fixture in (formats,too_many,too_deep):
        shutil.rmtree(fixture)
    record('directory ZIP rejects invalid paths, naming collisions, entry overflow and excessive depth')

    original_lease = desk.leases[-1]
    baseline = page.request.post(desk.base+endpoint,data=dict(offer,lease=original_lease),
                                 headers={'Origin':desk.base})
    expected = baseline.body()
    digest = hashlib.sha256(expected).hexdigest()
    assert baseline.status==200 and baseline.headers['x-luma-archive-revision']==digest
    saved = downloads/(folder.name+'.zip')
    button = page.locator('#files-outbox').get_by_role('button',name='下载文件夹 '+folder.name,exact=True)
    resume_button = desk.panel.get_by_role('button', name='继续下载', exact=True)
    hold_download_prefix(page,endpoint,65536)

    def interrupt():
        page.evaluate('() => { window.downloadProbe.interrupt = true; window.downloadProbe.waiting = false; }')
        button.click()
        wait(lambda: page.evaluate('() => window.downloadProbe.waiting'), 'viewer saves the first directory bytes')
        prefix = page.evaluate('() => window.downloadProbe.prefix')
        assert 0 < prefix < len(expected) and not saved.exists()
        return prefix

    def save(action=button):
        if download_event:
            with page.expect_download() as pending:
                action.click()
            assert pending.value.suggested_filename==saved.name
            pending.value.save_as(saved)
        else:
            action.click()
        wait(saved.is_file,'browser saves the named directory ZIP')

    def contents(expected_member):
        with ZipFile(saved) as archive:
            names = {folder.name+'/', folder.name+'/readme.txt', folder.name+'/'+nested.name+'/',
                     folder.name+'/'+nested.name+'/'+member.name, folder.name+'/空文件夹/'}
            assert set(archive.namelist())==names
            assert archive.testzip() is None and archive.read(folder.name+'/readme.txt')==b'root file'
            assert archive.read(folder.name+'/'+nested.name+'/'+member.name)==expected_member

    try:
        desk.button.click()
        offset = interrupt()
        status = page.evaluate("""async lease => (await fetch('/disconnect', {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({lease})
        })).status""",original_lease)
        assert status==202
        expect(desk.panel).to_be_hidden()
        wait(lambda: desk.owner()['phase']=='fenced','old directory download lease reaches its fence')
        page.locator('#reconnect').click()
        desk.ready()
        resume = dict(offer,offset=offset,archive_revision=digest)
        assert desk.post(endpoint,resume,lease=original_lease) == (409, {'error':'stale_connection'})
        desk.button.click()
        expect(desk.status).to_contain_text('继续下载')
        expect(resume_button).to_be_enabled()
        expect(resume_button).to_have_attribute('title', saved.name)
        save(resume_button)
        assert saved.read_bytes()==expected
        contents(payload)
        assert page.evaluate('() => window.downloadProbe.requests')==[
            dict(offer, offset=0, lease=original_lease), dict(resume, lease=desk.leases[-1])]
        record('the browser resumes a directory archive and preserves nested UTF-8 names and empty folders')

        saved.unlink()
        interrupt()
        member.write_bytes(revised)
        page.evaluate('() => window.downloadProbe.breakRead()')
        expect(desk.status).to_contain_text('继续下载')
        assert folder_offer(folder)==offer
        resume_button.click()
        expect(desk.status).to_contain_text('归档内容已变化')
        expect(resume_button).to_be_hidden()
        assert not saved.exists()
        save()
        latest = page.evaluate('() => window.downloadProbe.requests.at(-1)')
        assert latest==dict(offer,offset=0,lease=desk.leases[-1])
        contents(revised)
        assert outside.read_bytes()==b'outside marker'
        record('nested content changes invalidate the archive even when the root folder revision stays the same')
        (desk.run/'directory-zip-resume.json').write_text(json.dumps(dict(
            data_bytes=len(expected), resumed_offset=offset, original_sha256=digest,
            replacement_sha256=hashlib.sha256(saved.read_bytes()).hexdigest(), replacement_offset=latest['offset']),
            indent=2)+'\n')
        desk.close_panel()
    finally:
        page.evaluate('() => window.downloadProbe.restore()')
        shutil.rmtree(folder)
        outside.unlink(missing_ok=True)
        saved.unlink(missing_ok=True)


def exercise_folder_upload(desk, inbox, staging, record, *, native_drop=True):
    page = desk.page
    panel = desk.panel
    picker = page.locator('#files-folder-input')
    send = page.locator('#files-folder-upload')
    source = desk.run/'待上传资料'
    (source/'子目录').mkdir(parents=True)
    (source/'子目录'/'字节.bin').write_bytes(PAYLOAD)
    (source/'empty.txt').touch()
    target = inbox/source.name

    desk.button.click()
    expect(picker).to_be_enabled()
    picker.set_input_files(str(source))
    expect(send).to_be_enabled()
    send.click()
    expect(desk.status).to_contain_text('文件夹已存入')
    assert (target/'子目录'/'字节.bin').read_bytes()==PAYLOAD
    assert (target/'empty.txt').is_file() and (target/'empty.txt').stat().st_size==0
    assert not list(staging.iterdir())
    picker.set_input_files(str(source))
    send.click()
    expect(desk.status).to_contain_text('已有同名')
    assert (target/'子目录'/'字节.bin').read_bytes()==PAYLOAD
    expect(send).to_be_disabled()
    page.locator('#files-folder-result input').press('Enter')
    expect(desk.status).to_contain_text('文件夹已存入')
    assert (inbox/(source.name+' (2)')/'子目录'/'字节.bin').read_bytes()==PAYLOAD
    record('renaming a folder preserves UTF-8 paths and both copies')

    dropped = desk.run/'拖放目录'
    (dropped/'空目录').mkdir(parents=True)
    (dropped/'内容.txt').write_text('dragged content')
    zone = page.locator('#files-folder-drop')
    if native_drop:
        box = zone.bounding_box()
        assert box
        cdp = page.context.new_cdp_session(page)
        try:
            for step in ('dragEnter','dragOver','drop'):
                cdp.send('Input.dispatchDragEvent',dict(type=step,x=box['x']+10,y=box['y']+10,
                    data=dict(items=[],files=[str(dropped)],dragOperationsMask=1)))
        finally:
            cdp.detach()
    else:
        zone.evaluate("""zone => {
            const directory = (name, entries) => ({name, isDirectory: true, createReader() {
                let children = entries;
                return {readEntries(ready) { const batch = children; children = []; ready(batch); }};
            }});
            const leaf = {name: '内容.txt', isFile: true,
                file(ready) { ready(new File(['dragged content'], '内容.txt')); }};
            const root = directory('拖放目录', [directory('空目录', []), leaf]);
            const transfer = new DataTransfer();
            const item = transfer.items.add(new File([''], 'fixture'));
            item.webkitGetAsEntry = () => root;
            zone.dispatchEvent(new DragEvent('drop', {bubbles:true, cancelable:true, dataTransfer:transfer}));
        }""")
    expect(send).to_have_text('上传文件夹「拖放目录」')
    send.click()
    expect(desk.status).to_contain_text('文件夹已存入')
    assert list((inbox/dropped.name/'空目录').iterdir())==[]
    assert (inbox/dropped.name/'内容.txt').read_text()=='dragged content'
    record('folder drop preserves the empty directory through atomic publication')
    desk.close_panel()

    def manifest(rows, name='atomic-folder'):
        return json.dumps(dict(name=name,entries=rows)).encode()

    def params(original, length):
        return {'Content-Type':'application/octet-stream','X-Luma-Manifest-Bytes':str(len(original)),
                'Content-Length':str(len(original)+length)}

    def request(rows, expected, name='atomic-folder', body=b''):
        spec = manifest(rows,name)
        with desk.raw() as (connection, headers):
            connection.request('POST','/files/upload-directory',body=spec+body,headers=dict(headers, **params(spec,len(body))))
            assert desk.response(connection)==expected
        assert not list(staging.iterdir())

    request([dict(path=['..'],size=0)],(400,{'error':'file_name'}))
    request([dict(path=['nested','missing.txt'],size=0)],(400,{'error':'directory_structure'}))
    request([dict(path=['A'],size=None),dict(path=['a'],size=0)],(400,{'error':'archive_names'}))
    request([dict(path=['truncated.txt'],size=1)],(400,{'error':'file_request'}))
    assert not (inbox/'atomic-folder').exists()
    with (target/'子目录'/'quota.bin').open('wb') as capacity:
        capacity.truncate(MAX_INBOX_BYTES)
    request([dict(path=['new.txt'],size=1)],(409,{'error':'inbox_full'}),body=b'x')
    (target/'子目录'/'quota.bin').unlink()
    record('directory upload validates the complete manifest and counts nested files against the Inbox quota')

    spec = manifest([dict(path=['pending.bin'],size=len(PAYLOAD))])
    prefix = 16 * 1024
    with desk.raw() as (connection,headers):
        connection.putrequest('POST','/files/upload-directory')
        for key,value in dict(headers, **params(spec,len(PAYLOAD))).items():
            connection.putheader(key,value)
        connection.endheaders(spec + PAYLOAD[:prefix])
        observed = wait(lambda:next((size for p in staging.glob('directory-*/pending.bin')
                                     if (size := p.stat().st_size) > 0),None),
                        'first bytes have reached the private stage')
        assert observed <= prefix
        assert not (inbox/'atomic-folder').exists() and not panel.is_visible()
        page.locator('#disconnect').click()
        wait(lambda:desk.owner()['phase']=='fenced','the incomplete directory upload owner is retired')
        connection.send(PAYLOAD[prefix:])
        assert desk.response(connection)==(409,{'error':'stale_connection'})
    assert not (inbox/'atomic-folder').exists() and not list(staging.iterdir())
    page.locator('#reconnect').click()
    desk.ready()
    request([dict(path=['pending.bin'],size=len(PAYLOAD))],(201,{'name':'atomic-folder'}),body=PAYLOAD)
    assert (inbox/'atomic-folder'/'pending.bin').read_bytes()==PAYLOAD
    record('a dropped upload lease discards private directory bytes and a fresh request publishes the whole tree')
    raw = dict(native_picker=True, drop='native Chromium event' if native_drop else 'directory-entry fixture',
               file_sha256=hashlib.sha256(PAYLOAD).hexdigest(), interrupted_private_bytes=observed)
    (desk.run/'directory-upload.json').write_text(json.dumps(raw,indent=2)+'\n')


def hold_upload_replies(page, prefix, held_replies=2):
    page.evaluate("""([prefix, heldReplies]) => {
        const send = window.fetch;
        const probe = {requests: [], responses: [], startingOffsets: [], restore: () => { window.fetch = send; }};
        window.uploadProbe = probe;
        window.fetch = async (path, options) => {
            if (path !== '/files/upload/resume') return send(path, options);
            const index = probe.requests.length;
            const body = index === 0 ? options.body.slice(0, prefix) : options.body;
            const request = {ticket: options.headers['X-Luma-Upload'],
                lease: options.headers['X-Luma-Lease'], offset: Number(options.headers['X-Luma-Upload-Offset']),
                length: body.size};
            if (options.headers['X-Luma-Manifest-Bytes']) {
                request.manifest_bytes = Number(options.headers['X-Luma-Manifest-Bytes']);
                request.manifest_revision = options.headers['X-Luma-Manifest-Revision'];
                request.total = Number(options.headers['X-Luma-Upload-Size']);
            }
            probe.startingOffsets.push(document.querySelector('#files-progress').value);
            probe.requests.push(request);
            const response = await send(path, {...options, body});
            probe.responses.push({status: response.status, progress: await response.clone().json()});
            if (index >= heldReplies) return response;
            // The request is real. Suppress the reply until the browser aborts.
            return new Promise((resolve, reject) => {
                const abort = () => reject(options.signal.reason);
                if (options.signal.aborted) abort();
                else options.signal.addEventListener('abort', abort, {once: true});
            });
        };
    }""", [prefix, held_replies])

def upload_observation(page):
    return page.evaluate("""() => {
        const {requests, responses, startingOffsets} = window.uploadProbe;
        return {requests, responses, startingOffsets};
    }""")


def exercise_paused_transfers(desk, inbox, outbox, staging, downloads, record, *, download_event=False):
    page = desk.page
    pause = desk.panel.get_by_role('button', name='暂停传输')
    resume_button = desk.panel.get_by_role('button', name='继续下载', exact=True)
    lease = desk.leases[-1]
    name, next_name = 'paused-transfer.bin', 'queued-after-pause.txt'
    outgoing, saved = outbox/name, downloads/name
    incoming, next_file = inbox/name, inbox/next_name
    payload = hashlib.shake_256(b'user pauses an active browser transfer').digest(512 * 1024)
    outgoing.write_bytes(payload)
    try:
        hold_download_prefix(page, '/files/download')
        try:
            desk.button.click()
            action = desk.panel.get_by_role('button', name=name, exact=True)
            expect(action).to_be_enabled()
            expect(pause).to_be_hidden()
            page.evaluate('() => { window.downloadProbe.attempts = []; window.downloadProbe.interrupt = true; }')
            action.click()
            wait(lambda: page.evaluate('() => window.downloadProbe.waiting'), 'download retains delivered bytes')
            download_offset = page.evaluate('() => window.downloadProbe.prefix')
            assert 0 < download_offset < len(payload)
            pause.press('Enter')
            expect(desk.status).to_contain_text('传输已暂停')
            expect(desk.status).to_contain_text('继续下载')
            expect(action).to_be_focused()
            expect(pause).to_be_hidden()
            expect(desk.panel).to_be_visible()
            assert not saved.exists()
            viewport = page.viewport_size
            try:
                page.set_viewport_size({'width':320, 'height':150})
                expect(resume_button).to_be_in_viewport(ratio=1)
                if download_event:
                    with page.expect_download() as pending:
                        resume_button.press('Enter')
                    pending.value.save_as(saved)
                else:
                    resume_button.press('Enter')
                expect(resume_button).to_be_hidden()
                expect(page.locator('#files-refresh')).to_be_focused()
            finally:
                page.set_viewport_size(viewport)
            wait(lambda: saved.is_file() and saved.read_bytes() == payload, 'same-panel retry saves the exact file')
            attempts = pause_download_attempts(page, lease, name)
            (desk.run/'file-pause-attempts.json').write_text(json.dumps(dict(
                size=len(payload), prefix=download_offset, attempts=attempts), indent=2)+'\n')
            check_paused_download(attempts, download_offset, len(payload))
            desk.close_panel()
        finally:
            page.evaluate('() => window.downloadProbe.restore()')
        record('keyboard pause preserves the download checkpoint, dialog and original action under the same lease')

        upload_offset = 0x9003
        hold_upload_replies(page, upload_offset, held_replies=1)
        try:
            desk.button.click()
            page.locator('#files-input').set_input_files([
                {'name':name, 'mimeType':'application/octet-stream', 'buffer':payload},
                {'name':next_name, 'mimeType':'text/plain', 'buffer':b'kept in the upload queue'},
            ])
            upload = page.locator('#files-upload')
            upload.click()
            before = wait(lambda: value if (value := upload_observation(page))['responses'] else None,
                          'gateway received the first partial upload')
            assert before['responses'] == [dict(status=202, progress=dict(offset=upload_offset, complete=False))]
            pause.click()
            expect(desk.status).to_contain_text('传输已暂停')
            expect(upload).to_have_text('重试剩余 2 个文件')
            expect(upload).to_be_focused()
            expect(desk.panel).to_be_visible()
            partial, = staging.glob('upload-*')
            assert partial.read_bytes() == payload[:upload_offset]
            assert not incoming.exists() and not next_file.exists()
            upload.press('Enter')
            expect(desk.status).to_contain_text('已上传 2 个，剩余 0 个')
            after = upload_observation(page)
            assert after['startingOffsets'] == [0, upload_offset, 0]
            assert [request['offset'] for request in after['requests']] == [0, upload_offset, 0]
            assert after['requests'][0]['ticket'] == after['requests'][1]['ticket']
            assert all(request['lease'] == lease for request in after['requests'])
            assert incoming.read_bytes() == payload and next_file.read_bytes() == b'kept in the upload queue'
            assert not list(staging.glob('upload-*'))
            desk.close_panel()
        finally:
            page.evaluate('() => window.uploadProbe.restore()')
        assert desk.leases[-1] == lease and desk.owner()['browser_lease'] == lease
        record('pausing a batch upload keeps the checkpoint and remaining file, then resumes both on the original lease')
        (desk.run/'file-transfer-pause.json').write_text(json.dumps(dict(
            payload_sha256=hashlib.sha256(payload).hexdigest(), download_offset=download_offset,
            upload_offset=upload_offset, same_lease=True, queued_files_published=2), indent=2)+'\n')
    finally:
        for path in (outgoing, saved, incoming, next_file):
            path.unlink(missing_ok=True)


def reconnect_transfer(desk):
    page = desk.page
    old = desk.leases[-1]
    status = page.evaluate("""async lease => (await fetch('/disconnect', {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({lease})
    })).status""", old)
    assert status == 202
    page.locator('body[data-state="disconnected"], body[data-state="lost"]').wait_for()
    expect(desk.panel).to_be_hidden()
    wait(lambda: desk.owner()['phase']=='fenced', 'original file transfer lease retires')
    page.locator('#reconnect').click()
    desk.ready()
    assert desk.leases[-1] != old
    desk.button.click()
    return old


def exercise_resumable_upload(desk, inbox, staging, record):
    page = desk.page
    target = inbox/'续传 数据.bin'
    payload = hashlib.shake_256(b'resumable browser upload').digest(256 * 1024)
    prefix = 0x10003
    hold_upload_replies(page, prefix)

    def reconnect():
        old = reconnect_transfer(desk)
        expect(page.locator('#files-upload')).to_be_enabled()
        expect(page.locator('#files-results')).to_contain_text(target.name)
        return old

    try:
        desk.button.click()
        page.locator('#files-input').set_input_files({
            'name':target.name,'mimeType':'application/octet-stream','buffer':payload})
        page.locator('#files-upload').click()
        first = wait(lambda: value if len((value := upload_observation(page))['responses'])==1 else None,
                     'gateway stages the first real browser upload bytes')
        assert first['responses'] == [dict(status=202, progress=dict(offset=prefix, complete=False))]
        assert not target.exists()
        partial, = staging.glob('upload-*')
        assert partial.read_bytes() == payload[:prefix]
        ticket = first['requests'][0]['ticket']
        offer = dict(ticket=ticket, name=target.name, size=len(payload))
        assert desk.post('/files/upload/progress',dict(offer, size=len(payload)-1)) == (409, {'error':'file_upload_identity'})

        old = reconnect()
        assert desk.post('/files/upload/progress',offer,lease=old) == (409, {'error':'stale_connection'})
        page.locator('#files-upload').click()
        second = wait(lambda: value if len((value := upload_observation(page))['responses'])==2 else None,
                      'the fresh lease publishes only after it uploads the remainder')
        resumed = second['requests'][1]
        assert resumed == dict(ticket=ticket, lease=desk.leases[-1], offset=prefix, length=len(payload)-prefix)
        assert second['responses'][1] == dict(status=201, progress=dict(offset=len(payload), complete=True))
        assert target.read_bytes() == payload and not list(staging.glob('upload-*'))
        assert second['startingOffsets'] == [0, prefix]
        record('the new authenticated browser lease resumes the exact staged byte offset and publishes a complete file')

        published = target.stat().st_ino
        old = reconnect()
        assert desk.post('/files/upload/progress',offer,lease=old) == (409, {'error':'stale_connection'})
        page.locator('#files-upload').click()
        expect(desk.status).to_contain_text('已存入远端收件箱')
        expect(page.locator('#files-progress')).to_be_hidden()
        assert upload_observation(page) == second and target.stat().st_ino == published and target.read_bytes() == payload
        record('after a lost final reply the next lease confirms the original publication without uploading it twice')
        (desk.run/'file-upload-resume.json').write_text(json.dumps(dict(
            file_bytes=len(payload), confirmed_offset=prefix, resumed_body_bytes=len(payload)-prefix,
            payload_sha256=hashlib.sha256(payload).hexdigest(), single_published_inode=True), indent=2)+'\n')
        desk.close_panel()
    finally:
        page.evaluate('() => window.uploadProbe.restore()')


def file_sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def exercise_large_files(desk, inbox, outbox, staging, downloads, record, *, download_event=False):
    page = desk.page
    name = 'large-round-trip.bin'
    source, incoming, outgoing, saved = (root/name for root in (desk.run, inbox, outbox, downloads))
    size, prefix = 128 * 1024 * 1024, 33 * 1024 * 1024 + 3
    assert MAX_FILE_BYTES >= size
    # Select an actual on-disk file. Neither Playwright nor Python should
    # have to buffer an entire upload or download to verify the round trip.
    with source.open('wb') as stream:
        for index in range(size // (1024 * 1024)):
            stream.write(hashlib.shake_256(f'large file block {index}'.encode()).digest(1024 * 1024))
    expected = file_sha256(source)
    desk.button.click()
    picker = page.locator('#files-input')
    upload = page.locator('#files-upload')
    expect(picker).to_be_enabled()
    oversized = desk.run/'over-limit.bin'
    with oversized.open('wb') as stream:
        stream.truncate(MAX_FILE_BYTES + 1)
    picker.set_input_files(str(oversized))
    expect(upload).to_be_disabled()
    picker.set_input_files(str(source))
    expect(upload).to_be_enabled()
    oversized.unlink()
    hold_upload_replies(page, prefix, held_replies=1)
    try:
        upload.click()
        first = wait(lambda: value if (value := upload_observation(page))['responses'] else None,
                     'gateway confirms a large partial upload', timeout=60)
        assert first['responses'] == [dict(status=202, progress=dict(offset=prefix, complete=False))]
        partial, = staging.glob('upload-*')
        assert partial.stat().st_size == prefix and not incoming.exists()
        reconnect_transfer(desk)
        upload.click()
        expect(desk.status).to_contain_text('已存入远端收件箱', timeout=90000)
        before, after = upload_observation(page)['requests']
        assert after == dict(ticket=before['ticket'], lease=desk.leases[-1], offset=prefix, length=size-prefix)
        assert file_sha256(incoming) == expected and not list(staging.glob('upload-*'))
        desk.close_panel()
    finally:
        page.evaluate('() => window.uploadProbe.restore()')
    source.unlink()
    incoming.rename(outgoing)
    record('a 128 MiB browser upload reconnects beyond 32 MiB and publishes the complete original file')

    hold_download_prefix(page, '/files/download', prefix, minimum=prefix)
    action = page.locator('#files-outbox').get_by_role('button', name=name, exact=True)
    resume = page.locator('#files-resume-download')

    def interrupt():
        page.evaluate('() => { window.downloadProbe.interrupt = true; window.downloadProbe.waiting = false; }')
        action.click()
        wait(lambda: page.evaluate('() => window.downloadProbe.waiting'), 'browser holds a large prefix', timeout=60)
        expect(page.locator('#files-progress')).to_have_attribute('value', str(prefix))
        assert not saved.exists()

    try:
        desk.button.click()
        interrupt()
        old = reconnect_transfer(desk)
        expect(resume).to_be_enabled()
        if download_event:
            with page.expect_download(timeout=90000) as pending:
                resume.click()
            pending.value.save_as(saved)
        else:
            resume.click()
        wait(lambda: saved.is_file() and saved.stat().st_size == size, 'browser saves 128 MiB', timeout=90)
        assert file_sha256(saved) == expected
        first, second = page.evaluate('() => window.downloadProbe.requests')
        assert first['lease'] == old and first['name'] == name and first['offset'] == 0
        assert second == dict(first, lease=desk.leases[-1], offset=prefix)
        record('the browser resumes a 128 MiB download past 32 MiB and the round-trip SHA-256 matches')
        saved.unlink()

        page.evaluate('() => { window.downloadProbe.requests = []; window.downloadProbe.attempts = []; }')
        interrupt()
        page.keyboard.press('Escape')
        expect(desk.panel).to_be_hidden()
        wait(lambda: page.evaluate('() => window.downloadProbe.attempts[0].aborted'), 'Escape aborts the fetch')
        wait(lambda: desk.post('/files/list')[0] == 200, 'cancelled download releases the gateway slot')
        assert not saved.exists()
        desk.button.click()
        expect(action).to_be_enabled()
        expect(resume).to_be_enabled()
        with outgoing.open('r+b') as stream:
            stream.write(b'changed')
        resume.click()
        expect(desk.status).to_contain_text('远端文件已变化')
        expect(resume).to_be_hidden()
        cancelled, rejected = pause_download_attempts(page, desk.leases[-1], name)
        assert cancelled['bytes'] == prefix and not cancelled['complete']
        assert rejected['status'] == 409 and rejected['offset'] == prefix and rejected['same_revision']
        assert not saved.exists()
        desk.close_panel()
        record('Escape cancels the large download without saving and a changed source invalidates its checkpoint')
    finally:
        page.evaluate('() => window.downloadProbe.restore()')
        outgoing.unlink()


def exercise_resumable_folder_upload(desk, inbox, staging, record):
    page = desk.page
    source = desk.run/'目录续传'
    (source/'子目录').mkdir(parents=True)
    payload = hashlib.shake_256(b'resumable directory fixture').digest(256 * 1024)
    (source/'子目录/资料.bin').write_bytes(payload)
    (source/'零字节.txt').touch()
    target = inbox/source.name
    prefix = 65539
    hold_upload_replies(page, prefix)
    picker = page.locator('#files-folder-input')
    send = page.locator('#files-folder-upload')

    def received(count):
        return wait(lambda: value if len((value := upload_observation(page))['responses'])==count else None,
                    'gateway receives the original directory upload fragment')

    def resume():
        old = reconnect_transfer(desk)
        expect(send).to_be_enabled()
        expect(send).to_have_text('继续上传文件夹「目录续传」')
        return old

    try:
        desk.button.click()
        expect(picker).to_be_enabled()
        picker.set_input_files(str(source))
        send.click()
        first = received(1)
        assert first['responses'] == [dict(status=202, progress=dict(offset=prefix, complete=False))]
        data = first['requests'][0]
        size = data['manifest_bytes']
        total = len(payload) + size
        assert 0 < size < prefix and data['total']==total and not target.exists()
        stage, = staging.glob('upload-*')
        partial = stage.read_bytes()
        assert len(partial)==prefix and hashlib.sha256(partial[:size]).hexdigest()==data['manifest_revision']
        assert partial[size:]==payload[:prefix-size]
        assert not list(staging.glob('directory-*'))
        offer = dict(name=source.name,size=total,ticket=data['ticket'],manifest_bytes=size,
                     manifest_revision=data['manifest_revision'])
        assert desk.post('/files/upload/progress',dict(offer,manifest_revision='0'*64)) == (
            409, {'error':'file_upload_identity'})
        old = resume()
        assert desk.post('/files/upload/progress',offer,lease=old)==(409,{'error':'stale_connection'})
        send.click()
        second = received(2)
        assert second['requests'][1] == dict(data,lease=desk.leases[-1],offset=prefix,length=total-prefix)
        assert second['responses'][1] == dict(status=201,progress=dict(offset=total,complete=True))
        assert second['startingOffsets'] == [0, prefix]
        assert (target/'子目录/资料.bin').read_bytes()==payload and (target/'零字节.txt').stat().st_size==0
        assert not list(staging.iterdir())
        record('directory upload resumes only the missing tail and atomically publishes the complete tree')

        inode = target.stat().st_ino
        old = resume()
        assert desk.post('/files/upload/progress',offer,lease=old)==(409,{'error':'stale_connection'})
        send.click()
        expect(desk.status).to_contain_text('文件夹已存入')
        assert upload_observation(page)==second and target.stat().st_ino==inode
        record('a lost directory publication reply is reconciled without a second directory or resend')
        (desk.run/'directory-upload-resume.json').write_text(json.dumps(dict(
            manifest_bytes=size, confirmed_bytes=prefix, remaining_bytes=total-prefix,
            payload_sha256=hashlib.sha256(payload).hexdigest(), same_inode=True),indent=2)+'\n')
        desk.close_panel()
    finally:
        page.evaluate('() => window.uploadProbe.restore()')


def exercise(desk, commands, downloads, playwright, record):
    page, run, control = desk.page, desk.run, desk.control
    directories = run/'remote-files'
    inbox, outbox, staging = (directories/name for name in ('Inbox','Outbox','.staging'))
    assert page.request.get(desk.base+'/session').json()['files'] == dict(CAPABILITY, upload=True, download=True)
    assert desk.post('/files/list',origin='http://localhost:1') == (403, {'error':'origin'})
    anonymous = playwright.request.new_context()
    try:
        assert desk.post('/files/list',client=anonymous) == (403, {'error':'authentication'})
    finally:
        anonymous.dispose()
    authorization = {k:desk.owner()[k] for k in ('source_epoch','owner_generation','lease_generation','browser_lease')}
    rejected = control.request('remote_files',**authorization)
    assert rejected['status']=='rejected' and rejected['reason']=='remote_owner_mismatch'
    for name in ('../outside','/absolute','nested/path','a\\b','.hidden','bad\nname','x'*241):
        assert desk.upload_bytes(name,b'x') == (400, {'error':'file_name'})
    assert not list(inbox.iterdir()) and not list(staging.iterdir())
    record('file exchange checks same-origin browser lease and rejects non-leaf or unsupported names')

    exercise_panel_reopen(desk, inbox, outbox, record)
    exercise_background_transfer(desk,inbox,outbox,downloads,record)
    exercise_paused_transfers(desk,inbox,outbox,staging,downloads,record)

    desk.button.click()
    expect(desk.status).to_contain_text('没有可下载')
    picker = page.locator('#files-input')
    picker.set_input_files({'name':FILENAME,'mimeType':'application/octet-stream','buffer':PAYLOAD})
    page.locator('#files-upload').click()
    expect(desk.status).to_contain_text('已存入远端收件箱')
    assert (inbox/FILENAME).read_bytes()==PAYLOAD
    picker.set_input_files({'name':FILENAME,'mimeType':'application/octet-stream','buffer':b'replacement'})
    page.locator('#files-upload').click()
    expect(desk.status).to_contain_text('已有同名文件')
    assert (inbox/FILENAME).read_bytes()==PAYLOAD and not list(staging.iterdir())
    desk.close_panel()

    desk.open_app('Files', APP)
    wait(lambda:desk.files_ui().get('places'),'Files publishes its real locations')
    assert {(entry['label'],entry['path']) for entry in desk.files_ui()['places']} >= {
        ('Remote Inbox',str(inbox)),('Remote Outbox',str(outbox))}
    desk.place(inbox)
    row = wait(lambda:next((item for item in desk.files_ui()['ui']['visibleRows']
                           if desk.files_ui()['rows'][item['index']]['name']==FILENAME),None),
               'Files lists the uploaded file')
    desk.click(desk.window(APP),row['geometry'])
    desk.file_action('copyFiles')
    wait(lambda:desk.files_ui().get('task_message')=='Copied 1 item.'
         and desk.files_ui()['ui']['pasteFiles']['enabled'],'ordinary Files clipboard is ready')
    desk.place(outbox)
    desk.file_action('pasteFiles')
    wait(lambda:(outbox/FILENAME).exists() and (outbox/FILENAME).read_bytes()==PAYLOAD,
         'Files copies the actual Inbox file into Outbox')
    record('Chromium uploads binary UTF-8 file without overwriting and Files exposes normal copy and paste between both locations')

    external = run/'outside.txt'
    external.write_bytes(b'private outside marker')
    (outbox/'linked.txt').symlink_to(external)
    (outbox/'hardlink.txt').hardlink_to(external)
    (outbox/'directory').mkdir()
    os.mkfifo(outbox/'fifo')
    (outbox/'.hidden').touch()
    with (outbox/'large.bin').open('wb') as large:
        large.truncate(MAX_FILE_BYTES+1)
    page.locator('#files-open').click()
    download = page.locator('#files-outbox').get_by_role('button',name=FILENAME)
    expect(download).to_be_enabled()
    assert page.locator('#files-outbox button').all_text_contents()==['directory',FILENAME]
    expect(page.locator('#files-outbox').get_by_role('button',name='下载文件夹 directory')).to_be_enabled()
    page.screenshot(path=str(run/'remote-files.png'))
    download.click()
    actual = downloads/FILENAME
    wait(lambda:actual.is_file() and actual.read_bytes()==PAYLOAD,
         'real Chromium saves the named binary file in its isolated download directory')
    desk.close_panel()
    assert external.read_bytes()==b'private outside marker'
    record('a single-file download preserves UTF-8 bytes, and Outbox exposes the folder separately while omitting links, FIFOs and oversized files')
    active_lease = desk.leases[-1]
    file_archive_selection_on_refresh(page, outbox, download_dir=downloads)
    assert desk.leases[-1] == active_lease
    record('refresh keeps unchanged Outbox selections and the real ZIP excludes changed or missing files')
    exercise_folder_download(desk,outbox,downloads,record)
    exercise_resumable_archive(desk,outbox,downloads,record)
    exercise_batch(desk,inbox,outbox,downloads,record)
    exercise_resumable_download(desk,outbox,downloads,record)
    exercise_resumable_upload(desk,inbox,staging,record)
    exercise_large_files(desk, inbox, outbox, staging, downloads, record)
    exercise_folder_upload(desk,inbox,staging,record)
    active_lease = desk.leases[-1]
    upload_long_folder_in_short_preview(page, desk.run, inbox)
    assert desk.leases[-1] == active_lease
    record('a long folder uploads in the short preview without horizontal scrolling or reconnecting')
    file_transfer_keyboard_focus(page, inbox, outbox, download_dir=downloads)
    assert desk.leases[-1] == active_lease
    record('file operations restore keyboard focus after a real reply and preserve a later focus choice')
    exercise_resumable_folder_upload(desk,inbox,staging,record)

    _,listing = desk.post('/files/list')
    offer = listing['files'][0]
    assert desk.post('/files/download',{'name':'linked.txt','revision':offer['revision']}) == (409,{'error':'file_changed'})
    (outbox/FILENAME).write_bytes(b'new version')
    assert desk.post('/files/download',{'name':FILENAME,'revision':offer['revision']}) == (409,{'error':'file_changed'})
    with desk.raw() as (connection, headers):
        desk.upload_begin(connection,headers,'limit.bin',MAX_FILE_BYTES+1)
        assert desk.response(connection)==(413,{'error':'file_size'})
    assert desk.upload_bytes('empty.bin',b'') == (201,{'name':'empty.bin'})
    assert (inbox/'empty.bin').stat().st_size==0
    block = bytes(range(256)) * 256
    digest = hashlib.sha256()
    with desk.raw() as (connection, headers):
        desk.upload_begin(connection, headers, 'limit.bin', MAX_FILE_BYTES)
        for _ in range(MAX_FILE_BYTES // len(block)):
            connection.send(block)
            digest.update(block)
        assert desk.response(connection) == (201, {'name':'limit.bin'})
    assert file_sha256(inbox/'limit.bin') == digest.hexdigest()
    record('stale download and over-limit upload are rejected, with byte-identical maximum and empty uploads')

    with (inbox/'usage.bin').open('wb') as large:
        large.truncate(MAX_INBOX_BYTES)
    assert desk.upload_bytes('retry.bin',b'try') == (409,{'error':'inbox_full'})
    (inbox/'usage.bin').unlink()
    extras = [inbox/f'quota-{number}' for number in range(MAX_ITEMS - len(list(inbox.iterdir())))]
    for path in extras:
        path.touch()
    assert desk.upload_bytes('retry.bin',b'try') == (409,{'error':'inbox_full'})
    for path in extras:
        path.unlink()
    assert desk.upload_bytes('retry.bin',b'try') == (201,{'name':'retry.bin'})
    record('byte and entry quotas reject extra files and allow retry after space is restored')

    changing = outbox/'changing.bin'
    (inbox/'limit.bin').rename(changing)
    _,listing = desk.post('/files/list')
    info = next(row for row in listing['files'] if row['name']==changing.name)
    with desk.raw(receive_buffer=256 * 1024) as (connection, headers):
        request = json.dumps({'lease':desk.leases[-1],'name':info['name'],'revision':info['revision']}).encode()
        connection.request('POST','/files/download',body=request,
                           headers=dict(headers,**{'Content-Type':'application/json'}))
        response = connection.getresponse()
        assert response.status==200
        assert response.read(4096)==block[:4096]
        with changing.open('r+b') as target:
            target.seek(-4,os.SEEK_END)
            target.write(b'diff')
        received = 4096
        while chunk := response.read(len(block)):
            received += len(chunk)
        assert received < MAX_FILE_BYTES, 'modified download completed with a stale identity'
    record('a file modified during real streaming closes the response before the advertised size')

    # Keep the source unchanged through the lock so only the lock generation
    # can invalidate the browser's download checkpoint on the next listing.
    resume = page.locator('#files-resume-download')
    action = page.locator('#files-outbox').get_by_role('button', name=changing.name, exact=True)
    hold_download_prefix(page, '/files/download')
    try:
        desk.button.click()
        page.evaluate('() => { window.downloadProbe.interrupt = true; }')
        action.click()
        wait(lambda: page.evaluate('() => window.downloadProbe.waiting'), 'browser retains a pre-lock prefix')
        page.locator('#files-pause').click()
        expect(resume).to_be_enabled()
        desk.close_panel()
    finally:
        page.evaluate('() => window.downloadProbe.restore()')
    wait(lambda: desk.post('/files/list')[0] == 200, 'paused download releases the file slot')
    desk.button.click()
    expect(resume).to_be_enabled()
    desk.close_panel()
    page.locator('canvas').focus()
    offer = dict(ticket=uuid.uuid4().hex, name='locked-resume.bin', size=MAX_FILE_BYTES)
    with desk.raw() as (connection, headers):
        connection.putrequest('POST','/files/upload/resume')
        upload_headers = dict(headers, **{
            'X-Luma-Name':offer['name'], 'X-Luma-Upload':offer['ticket'],
            'X-Luma-Upload-Size':str(offer['size']), 'X-Luma-Upload-Offset':'0',
            'Content-Length':str(offer['size'])})
        for key, value in upload_headers.items():
            connection.putheader(key,value)
        connection.endheaders(PAYLOAD[:4096])
        wait(lambda: any(p.stat().st_size == 4096 for p in staging.glob('upload-*')),
             'gateway records the actual bytes before the HTTP connection drops')
        assert desk.post('/files/upload/progress', dict(offer, live=True)) == (200, {'offset':4096})
        assert desk.post('/files/upload/progress', dict(offer, live=True, name='other.bin')) == (200, {'offset':None})
        assert desk.post('/files/upload/progress', dict(offer, live=True), lease='stale') == (
            409, {'error':'stale_connection'})
        assert desk.post('/files/upload/progress', offer) == (409, {'error':'files_busy'})
    wait(lambda: desk.post('/files/upload/progress',offer) == (200, {'offset':4096,'complete':False}),
         'premature socket closure preserves only the received bytes')
    assert desk.post('/files/upload/progress', dict(offer, live=True)) == (200, {'offset':None})
    assert not (inbox/offer['name']).exists()
    record('only the active authenticated offer can read the live staged bytes while the transfer owns the store')
    record('a real truncated HTTP request retains exactly what the gateway received')
    with desk.raw() as (connection, headers):
        connection.putrequest('POST','/files/upload/resume')
        for key, value in dict(upload_headers, **{
            'Content-Length':str(offer['size']-4096), 'X-Luma-Upload-Offset':'4096',
        }).items():
            connection.putheader(key,value)
        connection.endheaders(PAYLOAD[4096:8192])
        wait(lambda: desk.post('/files/upload/progress', dict(offer, live=True)) == (200, {'offset':8192}),
             'the resumed stream writes the next block')
        assert desk.post('/files/upload/progress', dict(offer, pause=True), lease='stale') == (
            409, {'error':'stale_connection'})
        assert desk.post('/files/upload/progress', dict(offer, pause=True, name='other.bin')) == (
            200, {'offset':None})
        assert desk.post('/files/upload/progress', offer) == (409, {'error':'files_busy'})
        assert desk.post('/files/upload/progress', dict(offer, pause=True)) == (200, {'offset':8192})
        wait(lambda: desk.post('/files/upload/progress', offer) == (200, {'offset':8192, 'complete':False}),
             'the approved pause releases the file slot before the original client closes')
        partial, = staging.glob('upload-*')
        assert partial.read_bytes()==PAYLOAD[:8192] and not (inbox/offer['name']).exists()
    record('an authenticated pause interrupts only the matching live upload and leaves its exact checkpoint')
    with desk.raw() as (connection, headers):
        desk.upload_begin(connection,headers,'locked.bin',len(PAYLOAD),PAYLOAD[:4096])
        wait(lambda:len(list(staging.iterdir()))==2,'legacy upload joins the private staging area')
        assert not (inbox/'locked.bin').exists()
        assert desk.post('/files/list')==(409,{'error':'files_busy'})
        page.keyboard.press('Meta+l')
        wait(lambda:(commands/'locked').exists(),'real session lock')
        (commands/'draw').touch()
        wait(lambda:(commands/'keyboard').exists(),'lockscreen owns the actual keyboard')
        connection.send(PAYLOAD[4096:])
        assert desk.response(connection)==(409,{'error':'files_locked'})
    assert not (inbox/'locked.bin').exists() and not (inbox/offer['name']).exists() and not list(staging.iterdir())
    assert desk.post('/files/list')==(409,{'error':'files_locked'})
    assert desk.post('/files/archive',{'files':[]})==(409,{'error':'files_locked'})
    page.locator('canvas').focus()
    page.keyboard.press('a')
    page.keyboard.press('Enter')
    wait(lambda:(commands/'unlocked').exists(),'real session unlock')
    assert desk.post('/files/upload/progress',offer) == (200, {'offset':0,'complete':False})
    desk.button.click()
    expect(action).to_be_enabled()
    expect(resume).to_be_hidden()
    assert not (downloads/changing.name).exists()
    desk.close_panel()
    changing.unlink()
    record('locking discards the large upload checkpoint and unlock invalidates the paused download')
    assert desk.upload_bytes('locked.bin',PAYLOAD)==(201,{'name':'locked.bin'})
    record('lock cancels an incomplete upload before publication and normal retry works after unlock')

    former = desk.leases[-1]
    with desk.raw() as (connection, headers):
        desk.upload_begin(connection,headers,'disconnected.bin',len(PAYLOAD),PAYLOAD[:4096])
        wait(lambda:list(staging.iterdir()),'old lease has a partial upload')
        page.locator('#disconnect').click()
        wait(lambda:desk.owner()['phase']=='fenced','old browser retired')
        connection.send(PAYLOAD[4096:])
        assert desk.response(connection)==(409,{'error':'stale_connection'})
    assert not (inbox/'disconnected.bin').exists() and not list(staging.iterdir())
    page.locator('#reconnect').click()
    desk.ready()
    assert desk.leases[-1]!=former and desk.post('/files/list',lease=former)==(409,{'error':'stale_connection'})
    record('disconnect discards pending bytes and a new lease cannot act under the old identity')

    old_gateway = READ(run/'remote.json')
    command = Path('/proc',str(old_gateway['pid']),'cmdline').read_bytes().split(b'\0')
    assert b'remote/gateway.py' in command and str(run).encode() in command
    old_progress = dict(ticket=uuid.uuid4().hex, name='gateway-resume.bin', size=len(PAYLOAD))
    with desk.raw() as (connection, headers):
        connection.request('POST','/files/upload/resume',body=PAYLOAD[:4096],headers=dict(headers, **{
            'X-Luma-Name':old_progress['name'], 'X-Luma-Upload':old_progress['ticket'],
            'X-Luma-Upload-Size':str(old_progress['size']), 'X-Luma-Upload-Offset':'0'}))
        assert desk.response(connection) == (202, {'offset':4096,'complete':False})
    with desk.raw() as (connection, headers):
        desk.upload_begin(connection,headers,'gateway-died.bin',len(PAYLOAD),PAYLOAD[:4096])
        wait(lambda:len(list(staging.iterdir()))==2,'gateway owns both private stages')
        os.kill(old_gateway['pid'],signal.SIGKILL)
    def replacement():
        current = READ(run/'remote.json')
        return current if current and current['pid']!=old_gateway['pid'] else None
    new_gateway = wait(replacement,'new supervised gateway URL')
    assert new_gateway['source_epoch']==old_gateway['source_epoch']
    assert not (inbox/'gateway-died.bin').exists() and not list(staging.iterdir())
    assert not (inbox/old_progress['name']).exists()
    assert (inbox/FILENAME).read_bytes()==PAYLOAD
    replacement_view = Viewer(run,dict(desk.session,remote=new_gateway),control,page)
    assert replacement_view.post('/files/upload/progress',old_progress) == (200, {'offset':0,'complete':False})
    record('a replacement gateway clears the interrupted checkpoint and starts a retry from zero')
    assert replacement_view.upload_bytes('gateway-died.bin',PAYLOAD)==(201,{'name':'gateway-died.bin'})
    assert not desk.errors and not replacement_view.errors
    record('gateway death cleans its staged upload, preserves complete Inbox files and allows reauthentication and retry')
    return replacement_view


def enabled_session(root, playwright, record, profile, *, launch=LAUNCH, product=ROOT):
    run, home, commands = root/'session',root/'home',root/'commands'
    home.mkdir(parents=True)
    commands.mkdir()
    binary, _ = LOCK['build_fixture'](root)
    locker = root/'locker'
    locker.write_text('#!/bin/sh\nexec '+shlex.join([str(binary),str(commands)])+'\n')
    locker.chmod(0o700)
    options = ['--with-remote-files','--session-locker',str(locker),'--profile',profile]
    browser_home = root/'browser-home'
    downloads = browser_home/'Downloads'
    browser_home.mkdir(mode=0o700)
    downloads.mkdir(mode=0o700)
    with launch(run,home,None,remote=True,extra_args=options) as (_,session), ControlClient(session['runtime']) as control:
        browser = BrowserFixture(run,playwright,environment={'HOME':str(browser_home)})
        try:
            desk = Viewer(run,session,control,browser.page)
            browser.focus()
            desk = exercise(desk,commands,downloads,playwright,record)
            executable = Path('/proc',str(session['compositor_pid']),'exe')
            if product != ROOT:
                assert executable.resolve() == product/'target'/profile/'luma-compositor'
            digest = hashlib.sha256(executable.read_bytes()).hexdigest()
            assert digest==session['compositor_build']['sha256']
            with desk.raw() as (connection,headers):
                desk.upload_begin(connection,headers,'session-stop.bin',len(PAYLOAD),PAYLOAD[:4096])
                inbox = run/'remote-files/Inbox'
                staging = run/'remote-files/.staging'
                wait(lambda:list(staging.iterdir()),'upload staged before full session stop')
                assert LOCK['HELPERS']['command'](run,'stop',session_root=product).returncode==0
                wait(lambda:READ(run/'session.json').get('session_status')=='stopped','entire session exits')
                assert not (inbox/'session-stop.bin').exists() and not list(staging.iterdir())
                assert (inbox/FILENAME).read_bytes()==PAYLOAD
            record('ending the entire session discards staging and keeps published Inbox files')
            return digest
        finally:
            browser.close()


def exercise_outbox_search(desk, outbox, downloads, record, firefox):
    names = [f'Cafe\u0301-sample-{index:03d}.txt' for index in range(MAX_ITEMS+32)]
    for name in names:
        (outbox/name).write_text(name)
    folder = outbox/'Search folder'
    folder.mkdir()
    (outbox/'Invisible link').symlink_to(outbox/names[0])
    code, initial = desk.post('/files/list')
    assert code==200 and initial['truncated']
    displayed = [row['name'] for row in initial['files']]
    first, replaced, unselected = displayed[:3]
    wanted = next(name for name in names if name not in displayed)
    term = unicodedata.normalize('NFC', wanted.upper())

    panel = desk.panel
    page = desk.page
    field = panel.locator('#files-search-input')
    refresh = panel.locator('#files-refresh')
    archive = panel.locator('#files-archive')
    list_rows = panel.locator('#files-outbox li')
    selection = panel.locator('#files-selection')
    summary = selection.locator('summary')

    def choice(name):
        return panel.get_by_role('checkbox', name=f'选择 {name}', exact=True)

    def remove_choice(name):
        return selection.get_by_role('button', name=f'取消选择 {name}', exact=True)

    def search(text):
        field.fill(text)
        with page.expect_response('**/files/list') as reply:
            field.press('Enter')
        assert reply.value.ok
        expect(field).to_be_enabled()

    desk.button.click()
    expect(choice(first)).to_be_enabled()
    choice(first).check()
    choice(replaced).check()
    choice(unselected).check()
    expect(panel.get_by_role('button', name=wanted, exact=True)).to_have_count(0)
    search(term)
    expect(field).to_be_focused()
    expect(list_rows).to_have_count(1)
    expect(archive).to_have_text('下载 ZIP（3）')
    choice(wanted).check()
    expect(archive).to_have_text('下载 ZIP（4）')
    record('search finds a file beyond the initial Outbox listing using a case-folded canonical query')

    viewport = page.viewport_size
    page.set_viewport_size({'width': 220, 'height': 125})
    expect(summary).to_have_text('已选 4 项')
    summary.press('Enter')
    expect(selection).to_have_js_property('open', True)
    expect(remove_choice(first)).to_be_enabled()
    expect(choice(unselected)).to_have_count(0)
    remove_choice(unselected).scroll_into_view_if_needed()
    expect(remove_choice(unselected)).to_be_in_viewport()
    remove_choice(unselected).press('Enter')
    expect(remove_choice(unselected)).to_have_count(0)
    expect(remove_choice(wanted)).to_be_focused()
    expect(summary).to_have_text('已选 3 项')
    expect(archive).to_have_text('下载 ZIP（3）')
    assert panel.locator('.dialog-body').evaluate('body => body.scrollWidth === body.clientWidth')
    page.set_viewport_size(viewport)
    record('the selection review removes a file hidden by search without losing keyboard focus at 220×125')

    (outbox/replaced).unlink()
    (outbox/replaced).write_text('replacement file')
    refresh.click()
    expect(archive).to_have_text('下载 ZIP（2）')
    expect(desk.status).to_contain_text('已取消选择 1 项')
    expect(remove_choice(replaced)).to_have_count(0)
    expect(summary).to_have_text('已选 2 项')
    expect(choice(wanted)).to_be_checked()
    path = downloads/'Luma Outbox.zip'
    if firefox:
        with page.expect_download() as pending:
            archive.click()
        pending.value.save_as(path)
    else:
        archive.click()
        wait(path.is_file, 'Chromium saves both selected files')
    with ZipFile(path) as package:
        assert set(package.namelist())=={first,wanted}
        assert all(package.read(name)==name.encode() for name in (first,wanted))
    record('search preserves valid off-screen selections, refresh drops a replaced file, and ZIP contains the two original selections')

    search('search folder')
    expect(panel.get_by_role('button', name=f'下载文件夹 {folder.name}')).to_be_enabled()
    search('Invisible link')
    expect(list_rows).to_have_count(0)
    expect(desk.status).to_contain_text('没有匹配')
    panel.locator('#files-search-clear').click()
    expect(field).to_have_value('')
    expect(choice(first)).to_be_checked()
    expect(choice(unselected)).not_to_be_checked()
    expect(archive).to_have_text('下载 ZIP（2）')
    record('folders appear in search, links stay hidden, and clearing restores the original list and selection')

    page.set_viewport_size({'width': 220, 'height': 125})
    panel.locator('#files-search-submit').scroll_into_view_if_needed()
    assert panel.locator('.dialog-body').evaluate('body => body.scrollWidth === body.clientWidth')
    expect(panel.locator('#files-search-submit')).to_be_in_viewport()
    search(term)
    expect(list_rows).to_have_count(1)
    page.set_viewport_size(viewport)
    record('the search field and submit action fit a 220×125 browser viewport and remain usable with the keyboard')

    remove_choice(first).press('Enter')
    expect(remove_choice(wanted)).to_be_focused()
    remove_choice(wanted).press('Enter')
    expect(summary).to_have_text('已选 0 项')
    expect(summary).to_be_focused()
    expect(choice(wanted)).not_to_be_checked()
    expect(archive).to_be_disabled()
    record('removing the final item from the selection review disables ZIP and returns focus to the summary')
    desk.close_panel()


def browser_files_session(root, playwright, record, profile, firefox, *, launch, scope):
    run, home, browser_home = root/'session', root/'home', root/'browser-home'
    downloads = browser_home/'Downloads'
    home.mkdir()
    downloads.mkdir(parents=True)
    options = ('--with-remote-files', '--profile', profile)
    with launch(run, home, None, remote=True, extra_args=options) as (_, session), ControlClient(session['runtime']) as control:
        browser = BrowserFixture(run, playwright, environment={'HOME':str(browser_home)},
                                 firefox=bool(firefox), firefox_executable=firefox)
        try:
            desk = Viewer(run, session, control, browser.page)
            browser.focus()
            inbox, outbox, staging = (run/'remote-files'/name for name in ('Inbox', 'Outbox', '.staging'))
            if scope == 'keyboard-focus':
                lease = desk.leases[-1]
                requests = file_transfer_keyboard_focus(browser.page, inbox, outbox,
                    download_dir=None if firefox else downloads, resize_during_download=True)
                assert desk.leases == [lease] and desk.owner()['browser_lease'] == lease
                (run/'focus-download-requests.json').write_text(json.dumps(requests, indent=2)+'\n')
                record('a real resize aborts the held download reply and the new reply saves the file with keyboard focus on the same lease')
                record('refresh and upload restore the original action after a real reply and preserve a later focus choice')
            elif scope == 'large-files':
                exercise_large_files(desk, inbox, outbox, staging, downloads, record, download_event=bool(firefox))
            elif scope == 'outbox-search':
                lease = desk.leases[-1]
                exercise_outbox_search(desk, outbox, downloads, record, firefox)
                assert desk.leases == [lease] and desk.owner()['browser_lease'] == lease
            else:
                exercise_paused_transfers(desk, inbox, outbox, staging, downloads, record, download_event=bool(firefox))
                exercise_resumable_download(desk, outbox, downloads, record, download_event=bool(firefox))
                exercise_resumable_archive(desk, outbox, downloads, record, download_event=bool(firefox))
                exercise_folder_download(desk, outbox, downloads, record, download_event=bool(firefox))
            assert not desk.errors, desk.errors
            return session['compositor_build']['sha256']
        finally:
            browser.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('debug', 'release'))
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--report-dir', type=Path, help='new directory for isolated sessions and results')
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument('--resume-downloads', dest='scope', action='store_const', const='resume-downloads',
                       help='run the pause and download resume scenarios')
    scope.add_argument('--large-files', dest='scope', action='store_const', const='large-files',
                       help='verify a 128 MiB round trip with reconnects and source changes')
    scope.add_argument('--keyboard-focus', dest='scope', action='store_const', const='keyboard-focus',
                       help='verify the file actions across a real display resize')
    scope.add_argument('--outbox-search', dest='scope', action='store_const', const='outbox-search',
                       help='verify lookup beyond the ordinary Outbox listing and preserve valid selections')
    parser.add_argument('--firefox-executable', type=Path, help='use a Playwright-patched Firefox for a focused scenario')
    args = parser.parse_args()
    if args.firefox_executable and args.scope is None:
        parser.error('--firefox-executable requires a focused scenario')
    if args.report_dir:
        base = args.report_dir.resolve()
        base.mkdir(mode=0o700, parents=True)
    else:
        # Files publishes the physical Inbox and Outbox under a shared .local.
        base = Path(tempfile.mkdtemp(dir=(ROOT/'.local').resolve(), prefix='remote-files-'))
    print(base,flush=True)
    result = {'passed':False,'checks':[]}
    launch, product, profile = LAUNCH, ROOT, args.profile or 'debug'
    if args.installed_bundle:
        product, manifest, launch = LOCK['HELPERS']['installed_launch'](*args.installed_bundle)
        if args.profile and args.profile != manifest['profile']:
            parser.error('--profile must match the installed bundle')
        profile = manifest['profile']
        result['installed_bundle'] = {key: manifest[key] for key in ('name', 'commit', 'profile', 'payload')}
    result['files_js_sha256'] = hashlib.sha256((product/'remote/files.js').read_bytes()).hexdigest()
    result['browser'] = 'firefox' if args.firefox_executable else 'chromium'
    result['browser_fixture_sha256'] = hashlib.sha256((ROOT/'scripts/browser_fixture.py').read_bytes()).hexdigest()

    def record(message):
        result['checks'].append(message)
        print(message,flush=True)

    try:
        with sync_playwright() as playwright:
            if args.scope is not None:
                result['running_core_sha256'] = browser_files_session(
                    base, playwright, record, profile, args.firefox_executable, launch=launch, scope=args.scope)
            else:
                default_session(base/'default',playwright,record,profile,launch=launch)
                result['running_core_sha256'] = enabled_session(base/'enabled',playwright,record,profile,
                                                                launch=launch,product=product)
        result['verifier_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')


if __name__=='__main__':
    main()
