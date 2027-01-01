#!/usr/bin/env python3
"""Exercise the browser timer and queued decoder after a main-thread stall."""
import json
from pathlib import Path
import shutil

from playwright.sync_api import sync_playwright


def main():
    source = (Path(__file__).resolve().parents[1] / 'remote/connection-health.js').read_text()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=shutil.which('chromium'))
        page = browser.new_page()
        # Use a secure localhost origin for crypto.randomUUID without a server.
        page.route('https://localhost/', lambda route: route.fulfill(body='<html></html>', content_type='text/html'))
        page.goto('https://localhost/')
        page.route('https://localhost/connection-health.js',
                   lambda route: route.fulfill(body=source, content_type='text/javascript'))
        for decode in (True, False):
            result = page.evaluate("""async decode => {
                const {ConnectionHealth} = await import('/connection-health.js');
                const socket = Object.assign(new EventTarget(), {
                    readyState:WebSocket.OPEN, bufferedAmount:0,
                    send(data) {
                        if (typeof data === 'string' && (data.startsWith('luma-health:') || data.startsWith('h:')))
                            setTimeout(() => socket.dispatchEvent(new MessageEvent('message', {data})), 5);
                    }
                });
                const events = [];
                const start = performance.now();
                const record = name => events.push([name, Math.round(performance.now()-start)]);
                const health = new ConnectionHealth(socket, {
                    connect_timeout_s:8, send_bytes:65536, send_age_s:1,
                    receipt_window_bytes:65536, probe_interval_s:5, probe_timeout_s:3,
                    graphics_timeout_s:1, graphics_progress_limit_s:6
                }, reason => record(reason));
                const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
                try {
                    health.start(() => record('requested'));
                    await wait(650);
                    socket.dispatchEvent(new MessageEvent('message', {data:new ArrayBuffer(32)}));
                    health.frameFragment();
                    record('fragment');
                    await wait(600);
                    if (decode) setTimeout(() => {
                        record('decoded');
                        health.frameDecoded();
                    }, 450);
                    // The watchdog interval becomes due before the decoder.
                    const until = performance.now()+600;
                    while (performance.now() < until) {}
                    record('resumed');
                    await wait(300);
                    return events;
                } finally {
                    health.stop();
                }
            }""", decode)
            print(json.dumps(result), flush=True)
            expected = ['requested', 'fragment', 'resumed', 'decoded' if decode else 'graphics_timeout']
            assert [event for event, _ in result] == expected, result
        browser.close()


if __name__ == '__main__':
    main()
