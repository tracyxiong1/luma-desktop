#!/usr/bin/env python3
"""Exercise two fresh managed desktops through the distributed Skill and real viewers."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT/'luma'


def run(*args, error=None):
    process = subprocess.run([CLI, *args], cwd=ROOT, capture_output=True, timeout=95)
    reply = json.loads(process.stdout)
    if error:
        assert reply == dict(error=error) and process.returncode != 0
    else:
        assert process.returncode == 0 and 'error' not in reply
    return reply


@contextmanager
def managed(root, name, *options):
    args = ('agent', '--root', root)
    result = run(*args, 'start', name, *options)
    generation = result['generation']
    try:
        run(*args, 'start', name, error='already_running')
        run(*args, 'stop', name, '--generation', 'old', error='session_changed')
        assert run(*args, 'status', name, '--generation', generation)['state'] == 'idle'
        yield Path(result['directory'])
    finally:
        assert run(*args, 'stop', name, '--generation', generation)['state'] == 'stopped'


@contextmanager
def deep_client(Client, directory):
    # The viewer's temporary Chromium sockets must also work in deeply nested workspaces.
    temporary = directory.parent/('tmp-' + 'x'*120)
    temporary.mkdir()
    with ExitStack() as stack:
        with patch.dict(os.environ, TMPDIR=str(temporary)):
            client = stack.enter_context(Client(directory, luma=CLI))
        yield client


def connect(client):
    status = client.call('status')
    assert not status['input'] and status['state'] == 'available' and 'connect' in status['actions']
    assert client.call('connect')['input']


def note(client, key, hosted):
    seen = client.call('inspect')
    assert not seen['windows']
    note = client.act(seen, 'app.launch', desktop_id='org.luma.Notes.desktop', wait=dict(app='notes', focus='editor'))
    assert 'notes.read' in client.call('capabilities')['capabilities']
    if hosted:
        edited = client.act(note, 'key', key=key, wait=dict(dirty=True))
    else:
        edited = client.act(note, 'notes.type', text=key, wait=dict(dirty=True))
    assert client.act(edited, 'notes.read')['text'] == key
    assert client.send('window.close', scene=seen['scene'], window=note['window']['id'])['error'] == 'inspect_again'
    return edited['window']['id']


def save_note(client, home, text):
    search = client.act(client.call('inspect'), 'notes.find')
    assert 'notes.read' not in client.call('capabilities')['capabilities']
    client.act(search, 'notes.query', text=text)
    editor = client.act(client.call('inspect'), 'notes.dismiss')
    dialog = client.act(editor, 'notes.save')
    assert dialog['app']['modal'] == 'save' and dialog['app']['focus'] == 'name'
    file = home/'review.txt'
    assert not file.exists()
    client.act(dialog, 'key', key='Control+a', focus='name')
    client.act(dialog, 'type', text=file.name, focus='name')
    saved = client.act(dialog, 'key', key='Enter', focus='name',
                       wait=dict(result='new', dirty=False, document=file.name))
    assert saved['outcome'] == 'success' and file.read_text() == text
    client.act(saved, 'key', key='Control+End')
    changed = client.act(client.call('inspect'), 'notes.type', text='追加', wait=dict(dirty=True))
    final = client.act(changed, 'notes.save')
    assert final['outcome'] == 'success' and not final['app']['dirty']
    assert saved['app']['result']['id'] != final['app']['result']['id']
    read = client.act(client.call('inspect'), 'notes.read')
    assert not read['truncated'] and read['text'] == file.read_text() == text + '追加'


def open_folder(client, home):
    folder = home/'AA-open'
    folder.mkdir()
    listing = client.act(client.call('inspect'), 'app.launch', desktop_id='org.luma.Files.desktop',
                         wait=dict(app='files', focus='listing', busy=False))
    selected = client.act(listing, 'files.first', wait=dict(selected_name=folder.name))
    opened = client.act(selected, 'files.open', wait=dict(path=str(folder), busy=False))
    assert opened['app']['modal'] is None and opened['app']['path'] == str(folder)
    client.act(opened, 'files.parent', wait=dict(path=str(home), busy=False, focus='listing'))


def preserve_existing_note(client, home):
    existing = home/'q.txt'
    with existing.open('x') as stream:
        stream.write('keep')
    dialog = client.act(client.call('inspect'), 'notes.save')
    assert dialog['app']['modal'] == 'save' and dialog['app']['focus'] == 'name'
    client.act(dialog, 'key', key='Control+a', focus='name')
    client.act(dialog, 'key', key='q', focus='name')
    prompt = client.send('key', key='Enter', target=dialog['target'], focus='name', wait=dict(result='new'))
    assert prompt['outcome'] == 'needs_decision' and prompt['app']['focus'] == 'replace'
    assert 'type' not in client.call('capabilities')['capabilities']
    assert client.send('key', key='Enter', target=dialog['target'])['error'] == 'inspect_again'
    dismissed = client.act(prompt, 'key', key='Escape', wait=dict(modal='save', focus='name'))
    client.act(dismissed, 'key', key='Escape', wait=dict(focus='editor', dirty=True))
    assert existing.read_text() == 'keep'


def files(client, home):
    seen = client.act(client.call('inspect'), 'app.launch', desktop_id='org.luma.Files.desktop',
                      wait=dict(app='files', focus='listing', busy=False))
    assert Path(seen['app']['path']) == home
    draft = client.act(client.act(seen, 'files.mkdir'), 'files.name', text='测试')
    done = client.act(draft, 'files.confirm')
    folder = home/'测试'
    assert done['outcome'] == 'success' and folder.is_dir()
    (folder/'source.txt').write_text('test')
    location = client.act(done, 'files.location')
    address = client.act(location, 'files.address', text=str(folder))
    listing = client.act(address, 'files.visit', wait=dict(path=str(folder), busy=False))
    assert client.act(listing, 'files.list')['entries'] == [dict(name='source.txt', directory=False)]
    selected = client.act(listing, 'files.first', wait=dict(selected_name='source.txt'))
    client.act(selected, 'files.preview')
    preview = client.wait(modal='preview', busy=False, preview='text')
    listing = client.act(preview, 'files.dismiss')
    rename = client.act(listing, 'files.rename')
    changed = client.act(rename, 'files.name', text='确认.txt')
    assert client.act(changed, 'files.confirm')['outcome'] == 'success'
    assert list(folder.iterdir()) == [folder/'确认.txt'] and (folder/'确认.txt').read_text() == 'test'


def windows(client, window, text):
    seen = client.call('windows.list')
    active = client.act(seen, 'window.activate', window=window)
    for action, args in [('position', dict(x=100, y=88)), ('minimize', {}), ('activate', {}),
                         ('maximize', {}), ('unmaximize', {})]:
        active = client.act(active, 'window.' + action, window=window, **args)
        assert active['outcome'] == 'observed'
    created = client.act(active, 'workspace.create')
    assert created['workspace'] != seen['workspace']
    moved = client.act(created, 'window.move', window=window, workspace=created['workspace'])
    previous = client.act(moved, 'workspace.activate', workspace=seen['workspace'])
    assert previous['workspace'] == seen['workspace']
    active = client.act(previous, 'window.activate', window=window)
    assert active['workspace'] == created['workspace']
    assert client.act(active, 'notes.read')['text'] == text
    prompt = client.send('window.close', scene=active['scene'], window=window)
    assert prompt['outcome'] == 'needs_decision' and prompt['app']['modal'] == 'discard'
    assert not any(k.startswith('window.') for k in client.call('capabilities')['capabilities'])
    client.act(prompt, 'key', key='Escape', wait=dict(app='notes', focus='editor', dirty=True))


@contextmanager
def dashboard(root):
    rows = run('agent', '--root', root, 'list')['desktops']
    # The explicit selection of an already managed run must not duplicate its card.
    server = subprocess.Popen([CLI, 'agent', '--root', root, 'dashboard', '--session', rows[0]['directory']],
                              stdout=subprocess.PIPE, text=True)
    try:
        summary = json.loads(server.stdout.readline())
        assert set(summary['forward_ports']) == {summary['port'], *(row['port'] for row in rows)}
        yield Path(summary['entry_file']).read_text().strip()
    finally:
        server.send_signal(signal.SIGINT)
        server.wait(timeout=5)
        server.stdout.close()


def assist(root, client, other, chromium, text):
    seen = client.call('inspect')
    event = client.act(seen, 'needs_human', reason='decision', task='Confirm the test note')['event']
    assert client.send('resume', event='old')['error'] == 'assistance_changed'
    with dashboard(root) as url, sync_playwright() as driver:
        with driver.chromium.launch(executable_path=chromium, chromium_sandbox=True) as browser:
            context = browser.new_context(viewport=dict(width=390, height=816), device_scale_factor=2)
            page = context.new_page()
            page.goto(url)
            expect(page.locator('#desk-one .attention')).to_be_visible()
            assert page.locator('article').count() == 2 and not page.evaluate('location.hash')
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            with context.expect_page() as popup:
                page.locator('#desk-one button').click()
            human = popup.value
            body = human.locator('body')
            expect(human.locator('#assist-request')).to_be_visible(timeout=15000)
            assert not human.evaluate('location.hash')
            human.locator('#assist-request').click()
            expect(body).to_have_attribute('data-state', 'available', timeout=14000)
            human.locator('#reconnect').click()
            expect(body).to_have_attribute('data-state', 'connected', timeout=14000)
            expect(human.locator('#finish-help')).to_be_visible()
            assert human.locator('#finish-help').evaluate('e=>e.getBoundingClientRect().right<=innerWidth')
            for action in ('capture', 'annotate', 'inspect', 'key', 'connect', 'notes.read'):
                assert client.send(action, target=seen['target'])['error'] == 'human_in_control'
            assert not client.call('resume', event=event)['input']
            search = other.act(other.call('inspect'), 'launcher.open')
            assert search['app']['focus'] == ('search' if search['text_input'] else 'popup')
            assert ('launcher.search' in search['commands']) == search['text_input']
            other.act(search, 'launcher.dismiss')
            human.locator('#finish-help').click()
            deadline = time.monotonic() + 16
            while True:
                result = client.call('resume', event=event)
                if result.get('resumed'):
                    break
                assert time.monotonic() < deadline
                time.sleep(.25)
            assert result['input'] and result['target'] != seen['target']
            assert client.send('key', target=seen['target'], key='Enter')['error'] == 'inspect_again'
            assert client.act(result, 'notes.read')['text'] == text
            expect(human.locator('#reclaim-control')).to_be_visible(timeout=8000)
            expect(human.locator('#shared-view .ink-layer')).to_be_visible(timeout=10000)
            assert client.act(result, 'annotate', tool='point', control='launcher')['annotated']
            expect(human.locator('#shared-view .peer .ink-spot')).to_be_visible()
            assert client.act(result, 'notes.read')['text'] == text
            human.locator('#reclaim-control').click()
            expect(body).to_have_attribute('data-state', 'available', timeout=14000)
            expect(human.locator('.ink-layer')).to_have_count(0)
            assert client.send('inspect')['error'] == 'no_control'


class Site(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        path = self.path.partition('?')[0]
        if path.startswith('/together'):
            self.server.barrier.wait(timeout=6)
        if path == '/login':
            body = b'<input type=password value="hidden-value">'
        else:
            body = (f'<h1>{path}</h1><p hidden>hidden-value</p><input value="hidden-value">'
                    '<button>Next</button><textarea>hidden-value</textarea>').encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/html')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def ref(tab):
    return dict(tab=tab['tab'], ref=tab['ref'])


def browser_tasks(owner, first, second):
    with ThreadingHTTPServer(('127.0.0.1', 0), Site) as site:
        site.barrier = threading.Barrier(2)
        thread = threading.Thread(target=site.serve_forever, daemon=True)
        thread.start()
        try:
            url = f'http://127.0.0.1:{site.server_port}'
            a = owner.call('browser.open', url=url + '/one?private-param')
            b = owner.call('browser.open', url=url + '/two')
            sibling = owner.call('browser.open', url=url + '/sibling', **ref(a))
            assert a['context'] == sibling['context'] != b['context']
            read = owner.call('browser.read', **ref(a))
            assert 'hidden-value' not in str(read) and 'private-param' not in str(read)
            assert owner.call('browser.find', text='Next', **ref(a))['content']['count'] == 1
            owner.call('browser.activate', **ref(a))
            assert owner.send('browser.forward', **ref(a))['error'] == 'no_history'
            extra = owner.call('browser.navigate', url=url + '/history', **ref(a))
            a = owner.call('browser.back', **ref(extra))
            assert a['url'] == url + '/one'
            forward = owner.call('browser.forward', **ref(a))
            assert forward['url'] == url + '/history'
            a = owner.call('browser.reload', **ref(forward))
            assert a['ref'] != forward['ref']
            first_id = first.call('worker.request', label='first')['request']
            second_id = second.call('worker.request', label='second')['request']
            assert {w['request'] for w in owner.call('workers.list')['workers']} == {first_id, second_id}
            owner.call('worker.allow', request=first_id, access='write', ttl=60, **ref(a))
            for competing in (a, sibling):
                conflict = owner.send('worker.allow', request=second_id, access='write', ttl=60, **ref(competing))
                assert conflict['error'] == 'resource_busy'
            owner.call('worker.allow', request=second_id, access='write', ttl=60, **ref(b))
            seat = owner.call('inspect')
            assert seat['input_reserved'] and not seat['commands']
            caps = owner.call('capabilities')['capabilities']
            assert 'key' not in caps and 'window.close' not in caps and 'worker.revoke' in caps
            assert owner.send('key', key='Escape', target=seat['target'])['error'] == 'resource_busy'
            assert owner.send('window.close', window=seat['window']['id'], scene=seat['scene'])['error'] == 'resource_busy'
            granted = first.call('capabilities')['capabilities']
            assert 'browser.navigate' in granted and 'browser.close' not in granted and 'capture' not in granted
            assert 'annotate' not in granted
            assert first.send('annotate', target=seat['target'], tool='undo')['error'] == 'scope_denied'
            assert first.send('browser.read', **ref(sibling))['error'] == 'scope_denied'
            assert first.send('inspect')['error'] == 'scope_denied'
            assert [t['tab'] for t in first.call('browser.tabs')['tabs']] == [a['tab']]
            assert owner.send('browser.navigate', url=url + '/new', **ref(a))['error'] == 'resource_busy'
            with ThreadPoolExecutor(max_workers=2) as pool:
                actions = [pool.submit(client.call, 'browser.navigate', url=url + '/together-' + name, **ref(page))
                           for client, page, name in ((first, a, 'left'), (second, b, 'right'))]
                left, right = [job.result(timeout=18) for job in actions]
            assert first.send('browser.read', **ref(a))['error'] == 'stale_tab'
            assert 'together-left' in first.call('browser.read', **ref(left))['content']['text']
            first.call('worker.pause', reason='decision')
            assert 'together-right' in second.call('browser.read', **ref(right))['content']['text']
            assert first.send('browser.read', **ref(left))['error'] == 'scope_denied'
            owner.call('worker.continue', request=first_id)
            assert 'together-left' in first.call('browser.read', **ref(left))['content']['text']
            owner.call('worker.revoke', request=first_id)
            assert first.send('browser.read', **ref(left))['error'] == 'grant_unavailable'
            second.call('worker.release')
            pending = second.call('worker.request', label='reader')
            owner.call('worker.allow', request=pending['request'], access='read', ttl=2, **ref(right))
            assert second.send('browser.navigate', url=url, **ref(right))['error'] == 'scope_denied'
            assert second.call('browser.read', **ref(right))['content']
            time.sleep(2.1)
            assert second.send('browser.read', **ref(right))['error'] == 'grant_unavailable'
            assert 'key' in owner.call('capabilities')['capabilities']
            login = owner.call('browser.navigate', url=url + '/login', **ref(right))
            assert owner.send('browser.read', **ref(login))['error'] == 'sensitive_page'
            for tab in (sibling, left, login):
                assert owner.call('browser.close', **ref(tab))['closed'] == tab['tab']
        finally:
            site.shutdown()
            thread.join(timeout=3)


def withdraw_assistance(owner, worker):
    # A paused controller cannot keep a second viewer reading its old page.
    tab = owner.call('browser.open', url='about:blank')
    pending = worker.call('worker.request', label='temporary')
    owner.call('worker.allow', request=pending['request'], access='read', ttl=30, **ref(tab))
    assert worker.call('browser.read', **ref(tab))['content']['text'] == ''
    active = owner.wait(mode='normal')
    pause = owner.act(active, 'needs_human', reason='decision', task='Temporary test')
    assert set(owner.call('capabilities')['capabilities']) == {'resume', 'cancel_help', 'disconnect', 'status', 'capabilities'}
    assert worker.send('browser.read', **ref(tab))['error'] == 'stale_connection'
    assert owner.call('cancel_help', event=pause['event'])['cancelled']
    assert not worker.send('browser.read', **ref(tab)).get('content')


def default_permissions(root, Client, previous):
    with managed(root, 'one', '--minimal') as session:
        generation = session.parent.name
        assert generation != previous
        status = run('agent', '--root', root, 'status', 'one', '--generation', generation)
        assert not status['documents'] and not status['browser']
        with Client(name='one', generation=previous, root=root, luma=CLI) as stale:
            assert stale.send('status') == dict(error='session_changed')
        with Client(name='one', generation=generation, root=root, luma=CLI) as desk:
            connect(desk)
            for app, command in (('Notes', 'notes.read'), ('Files', 'files.list')):
                seen = desk.act(desk.call('inspect'), 'app.launch', desktop_id=f'org.luma.{app}.desktop',
                                wait=dict(app=app.lower(), focus='editor' if app == 'Notes' else 'listing'))
                assert command not in desk.call('capabilities')['capabilities']
                assert desk.send(command, target=seen['target'])['error'] == 'action_unavailable'
                assert 'text' not in seen['app'] and 'entries' not in seen['app']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--hosted', action='store_true', help='use plain keys in a minimal Wayland desktop')
    args = parser.parse_args()
    if not __debug__:
        parser.error('this verifier requires Python assertions')
    os.umask(0o077)
    chromium = os.getenv('LUMA_TEST_CHROMIUM') or shutil.which('chromium') or shutil.which('google-chrome')
    assert chromium
    path = ROOT/'.local/verification'
    path.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='agent-', dir=path))
    root = base/'desks'
    installed = run('skill', 'install', '--dest', base/'skills')
    assert installed['state'] == 'installed'
    Client = runpy.run_path(str(Path(installed['path'])/'scripts/client.py'))['Client']
    flags = ['--documents', '--minimal'] if args.hosted else ['--documents']
    with (managed(root, 'one', *flags) as a, managed(root, 'two', *flags, '--browser', chromium) as b,
          Client(b, luma=CLI) as two, deep_client(Client, a) as one):
        connect(one)
        connect(two)
        left, right = ('a', 'b') if args.hosted else ('第一桌面', '第二桌面')
        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [pool.submit(note, client, text, args.hosted) for client, text in ((one, left), (two, right))]
            window, second_window = [t.result(timeout=35) for t in tasks]
        assert one.act(one.call('inspect'), 'notes.read')['text'] == left
        assert two.act(two.call('inspect'), 'notes.read')['text'] == right
        assert 'browser.open' not in one.call('capabilities')['capabilities']
        assert one.send('browser.tabs')['error'] == 'browser_disabled'
        open_folder(one, a.parent/'home')
        if not args.hosted:
            save_note(two, b.parent/'home', right)
            files(one, a.parent/'home')
        windows(one, window, left)
        preserve_existing_note(one, a.parent/'home')
        assist(root, one, two, chromium, left)
        with Client(b, luma=CLI) as first, Client(b, luma=CLI) as second:
            browser_tasks(two, first, second)
        if not args.hosted:
            active = two.act(two.call('inspect'), 'window.activate', window=second_window)
            closed = two.act(active, 'window.close', window=second_window)
            assert closed['outcome'] == 'observed' and not closed['windows']
        with Client(b, luma=CLI) as worker:
            withdraw_assistance(two, worker)
    default_permissions(root, Client, a.parent.name)
    print('CI_AGENT_DESKTOP sessions windows handoff browser grants ' + ('hosted' if args.hosted else 'documents'))


if __name__ == '__main__':
    main()
