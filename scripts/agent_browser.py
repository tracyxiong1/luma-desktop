"""Opt-in Playwright service for Luma-owned Chromium contexts. No listening socket."""
import asyncio
from dataclasses import dataclass
import json
import os
import secrets
import signal
import socket
import sys
from urllib.parse import urlsplit

from agent_resources import Grants, OWNER, WORKER, validate, navigation_url
from collaboration_wait import Unavailable


# Fixed projection of rendered text nodes, never form values, raw HTML, browser
# storage or executable code supplied by the caller. Page content is untrusted.
VISIBLE = r"""() => {
    const displayed = element => element.checkVisibility({visibilityProperty:true, opacityProperty:true});
    if (Array.from(document.querySelectorAll('input[type=password i],input[autocomplete~="one-time-code" i]')).some(displayed))
        return {sensitive:true};
    if (!document.body) return {text:'', truncated:false, elements:[]};
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    let text = '', node, scanned = 0;
    const elements = [];
    const omit = 'input,textarea,select,option,script,style,noscript,template,[contenteditable],[hidden],[aria-hidden=true]';
    while (text.length < 6000 && scanned < 12000 && (node = walker.nextNode())) {
        scanned++;
        const el = node.parentElement;
        if (!el || el.closest(omit) || !displayed(el)) continue;
        const value = node.textContent.replace(/\s+/g, ' ').trim();
        if (!value) continue;
        if (text) text += ' ';
        text += value.slice(0, 6001);
        const item = el.closest('a,button,h1,h2,h3,[role=button],[role=link]');
        if (item && elements.length < 32)
            elements.push({tag:item.tagName.toLowerCase(), text:value.slice(0, 100)});
    }
    return {text:text.slice(0,6000), truncated:text.length>=6000 || scanned>=12000, elements};
}"""


def public_url(value):
    try:
        url = urlsplit(navigation_url(value))
        if value == 'about:blank':
            return value
        # Do not copy URL parameters or fragment credentials into observations.
        return f'{url.scheme}://{url.netloc}{url.path}'[:480]
    except Unavailable:
        return None


@dataclass
class Tab:
    id: str
    ref: str
    context: str
    page: object

    def advance(self, frame):
        if frame == self.page.main_frame:
            self.ref = secrets.token_hex(12)

    def row(self):
        return dict(tab=self.id, ref=self.ref, context=self.context, url=public_url(self.page.url))


class Browser:
    def __init__(self, driver, executable):
        self.driver = driver
        self.executable = executable
        self.browser = None
        self.launch = asyncio.Lock()
        self.scope = None
        self.tabs = {}
        self.grants = Grants()
        self.retiring = set()

    async def start(self, guard):
        async with self.launch:
            if self.browser is None or not self.browser.is_connected():
                await guard()
                self.browser = await self.driver.chromium.launch(
                    executable_path=self.executable, headless=False, chromium_sandbox=True, timeout=8000,
                    args=['--ozone-platform=wayland', '--disable-gpu', '--enable-wayland-ime',
                          '--wayland-text-input-version=3', '--window-size=1000,680'])
            return self.browser

    def register(self, page, context):
        for tab in self.tabs.values():
            if tab.page == page:
                return tab
        tab = Tab(secrets.token_hex(12), secrets.token_hex(12), context, page)
        self.tabs[tab.id] = tab
        page.on('framenavigated', tab.advance)
        page.on('close', lambda _: self.closed(tab))
        page.on('crash', lambda _: self.closed(tab))
        return tab

    def closed(self, tab):
        if not self.tabs.pop(tab.id, None):
            return
        self.grants.forget(tab.id)
        if not any(t.context == tab.context for t in self.tabs.values()):
            # Each independent tab owns a private context. Chrome retains its
            # storage and processes even after the last page has been closed.
            task = asyncio.create_task(self.retire(tab.context, tab.page.context))
            self.retiring.add(task)
            task.add_done_callback(self.retiring.discard)

    async def retire(self, context, group):
        if not any(t.context == context for t in self.tabs.values()):
            try:
                await group.close()
            except Exception:
                # A browser crash can close the pages and their context together.
                pass

    def resolve(self, request):
        tab = self.tabs.get(request['tab'])
        if not tab or tab.ref != request['ref'] or tab.page.is_closed():
            raise Unavailable('stale_tab')
        return tab

    async def open(self, url, related, context, guard):
        browser = await self.start(guard)
        await guard()
        group = related.page.context if related else await browser.new_context(
            accept_downloads=False, no_viewport=True, service_workers='block')
        if not related:
            group.on('page', lambda page: self.register(page, context))
        try:
            await guard()
            page = await group.new_page()
        except BaseException:
            if not related:
                await group.close()
            raise
        tab = self.register(page, context)
        if url != 'about:blank':
            await guard()
            await page.goto(url, wait_until='domcontentloaded', timeout=8000)
        return tab

    async def perform(self, action, request, tab, context, guard):
        if action == 'browser.open':
            tab = await self.open(request['url'], tab, context, guard)
        elif action in ('browser.read', 'browser.find'):
            if not public_url(tab.page.url):
                raise Unavailable('unsupported_page')
            visible = await tab.page.evaluate(VISIBLE)
            if not isinstance(visible, dict) or visible.get('sensitive'):
                raise Unavailable('sensitive_page')
            if action == 'browser.find':
                text, needle = visible['text'], request['text']
                index = text.find(needle)
                visible = dict(count=text.count(needle), truncated=visible['truncated'],
                               match=text[max(0, index-80):index+len(needle)+80] if index >= 0 else None)
            self.resolve(request)
            return dict(**tab.row(), content=visible, untrusted=True)
        else:
            page = tab.page
            if action == 'browser.close':
                await page.close(run_before_unload=True)
                for _ in range(20):
                    if page.is_closed():
                        return dict(closed=tab.id, outcome='observed')
                    await asyncio.sleep(.05)
                return dict(outcome='needs_decision', tab=tab.id)
            if action == 'browser.activate':
                await page.bring_to_front()
                await page.wait_for_function("document.visibilityState === 'visible'", timeout=2000)
                self.resolve(request)
            elif action == 'browser.navigate':
                await page.goto(request['url'], wait_until='domcontentloaded', timeout=8000)
            else:
                method = {'browser.back': page.go_back, 'browser.forward': page.go_forward,
                          'browser.reload': page.reload}[action]
                response = await method(wait_until='domcontentloaded', timeout=8000)
                if action != 'browser.reload' and response is None and tab.ref == request['ref']:
                    raise Unavailable('no_history')
        if tab.id not in self.tabs:
            raise Unavailable('stale_tab')
        return dict(**tab.row(), outcome='observed')

    async def execute(self, scope, worker, request, check):
        action = validate(request, worker)
        await check()
        if scope != self.scope:
            # In-flight operations retain their busy markers until their own
            # completion. All reader/writer grants and document references expire.
            self.scope = scope
            self.grants.items.clear()
            for old in self.tabs.values():
                old.ref = secrets.token_hex(12)
        if action in WORKER:
            return self.grants.worker_action(worker, action, request)
        if worker:
            grant = self.grants.require(worker)
            if not grant.tab or grant.paused or request.get('tab', grant.tab) != grant.tab:
                raise Unavailable('scope_denied')
        if action == 'browser.tabs':
            tabs = [tab.row() for tab in self.tabs.values() if not worker or tab.id == grant.tab]
            return dict(tabs=tabs)
        tab = self.resolve(request) if 'tab' in request else None
        if action in OWNER:
            return self.grants.owner_action(action, request, tab.context if tab else None)
        context = tab.context if tab else secrets.token_hex(12)
        key = tab.id if tab else None

        async def guard():
            await check()
            if self.scope != scope:
                raise Unavailable('stale_connection')
            if tab:
                self.resolve(request)
            self.grants.authorize(worker, action, key, context)

        with self.grants.use(worker, action, key, context):
            await guard()
            result = await self.perform(action, request, tab, context, guard)
            if scope != self.scope:
                raise Unavailable('stale_connection')
            if worker:
                self.grants.authorize(worker, action, key, context)
            return result


async def respond(service, channel, message):
    loop = asyncio.get_running_loop()

    async def check():
        await loop.sock_sendall(channel, b'check')
        if await loop.sock_recv(channel, 16) != b'ok':
            raise Unavailable('stale_connection')

    with channel:
        channel.setblocking(False)
        try:
            result = await asyncio.wait_for(service.execute(**message, check=check), timeout=13)
            wire = json.dumps(result, ensure_ascii=False).encode()
            if len(wire) >= 65536:
                raise Unavailable('result_too_large')
        except Unavailable as error:
            wire = json.dumps(dict(error=str(error))).encode()
        except Exception:
            # Never include browser exceptions, request URLs, page text or profile paths.
            wire = b'{"error":"check_result","outcome":"unknown"}'
        try:
            await loop.sock_sendall(channel, wire)
        except OSError:
            pass


async def serve(service, channel):
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    tasks = set()

    def receive():
        try:
            packet, fds, flags, _ = socket.recv_fds(channel, 16384, 1)
        except BlockingIOError:
            return
        if not packet:
            stop.set()
        if not packet or flags & (socket.MSG_CTRUNC | socket.MSG_TRUNC) or len(fds) != 1:
            for fd in fds:
                os.close(fd)
            return
        peer = socket.socket(fileno=fds[0])
        task = asyncio.create_task(respond(service, peer, json.loads(packet)))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    channel.setblocking(False)
    loop.add_reader(channel, receive)
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    await loop.sock_sendall(channel, b'ready')
    try:
        await stop.wait()
    finally:
        loop.remove_reader(channel)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if service.browser:
            await service.browser.close()
        await asyncio.gather(*service.retiring, return_exceptions=True)


async def main():
    from playwright.async_api import async_playwright
    with socket.socket(fileno=int(sys.argv[2])) as channel:
        async with async_playwright() as driver:
            await serve(Browser(driver, sys.argv[1]), channel)


if __name__ == '__main__':
    asyncio.run(main())
