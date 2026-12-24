#!/usr/bin/env python3
"""Check the direct browser desktop on first login, relogin and a fresh preview."""
import argparse
import json
from pathlib import Path
import runpy
import tempfile
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright
from profile_record import read_private_json, write_private_json
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
session = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def check_drop(page, run, enabled):
    first, second = run/'本机文件.txt', run/'second.bin'
    first.write_text('Luma 测试')
    second.write_bytes(bytes(range(256)))
    folder = run/'mixed'
    folder.mkdir()
    inbox = run/'remote-files/Inbox'
    panel = page.locator('#files-panel')
    upload = page.locator('#files-upload')
    results = page.locator('#files-results')
    cdp = page.context.new_cdp_session(page)

    def drop(paths):
        box = page.locator('#desktop canvas').first.bounding_box()
        for step in ('dragEnter', 'dragOver', 'drop'):
            cdp.send('Input.dispatchDragEvent', dict(type=step, x=box['x'] + 100, y=box['y'] + 100,
                     data=dict(items=[], files=list(map(str, paths)), dragOperationsMask=1)))

    try:
        drop([first, second])
        if not enabled:
            assert not panel.is_visible() and not inbox.exists()
            assert page.locator('body[data-state=connected]').is_visible()
            return
        panel.wait_for(timeout=5000)
        for file in (first, second):
            assert file.name in results.inner_text()
        assert not list(inbox.iterdir())
        page.keyboard.press('Escape')
        panel.wait_for(state='hidden', timeout=5000)
        drop([folder, first])
        panel.wait_for(timeout=5000)
        assert '普通文件' in results.inner_text() and upload.is_disabled()
        assert not list(inbox.iterdir())
        page.keyboard.press('Escape')
        panel.wait_for(state='hidden', timeout=5000)
        drop([first, second])
        panel.wait_for(timeout=5000)
        assert not list(inbox.iterdir())
        upload.click(timeout=5000)
        wait(lambda: (inbox/second.name).exists(), 'confirmed desktop file drop')
        assert {f.name: f.read_bytes() for f in inbox.iterdir()} == {f.name: f.read_bytes() for f in (first, second)}
    finally:
        cdp.detach()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--store', type=Path)
    parser.add_argument('--bundle')
    parser.add_argument('--expect-precompiled', action='store_true',
                        help='require mapped Shell bytecode and no redundant Files cache process')
    parser.add_argument('--with-tools', action='store_true', help='also check optional audio and IME controls')
    parser.add_argument('--low-bandwidth', action='store_true')
    parser.add_argument('--file-drop', action='store_true', help='exercise native browser drops onto the canvas')
    args = parser.parse_args()
    if bool(args.store) != bool(args.bundle):
        parser.error('--store and --bundle must be supplied together')
    if args.expect_precompiled and not args.bundle:
        parser.error('--expect-precompiled needs an installed bundle')
    launch = session['launch']
    flags = ('--direct-desktop', '--profile', 'release')
    if args.bundle:
        product, manifest, launch = session['installed_launch'](args.store, args.bundle)
        flags = ('--direct-desktop',)

    if args.low_bandwidth:
        flags += ('--low-bandwidth',)
    base = Path(tempfile.mkdtemp(prefix='direct-desktop-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home = base/'home'
    home.mkdir(mode=0o700)
    profile = base/'profile'
    pins = profile/'config/luma/dock-pins.json'
    report = {'commit': manifest['commit']} if args.bundle else {}
    with sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
        for name in ('first', 'return', 'temporary'):
            run = base/name
            saved = profile if name != 'temporary' else None
            transfer = ('--with-remote-files', '--with-remote-clipboard') if name == 'temporary' else ()
            tools = ('--with-remote-audio', '--with-ime') if args.with_tools and name == 'return' else ()
            with launch(run, home, saved, demo=False, extra_args=flags + transfer + tools) as (_, state):
                assert state['session_profile'] == (str(saved) if saved else None)
                if args.expect_precompiled:
                    maps = Path(f"/proc/{state['shell_pid']}/maps").read_text()
                    assert str(product/'shell/Shell.qmlc') in maps
                    assert (product/'files/Files.qmlc').is_file()
                    assert not (run/'files-cache.log').exists()
                    report[name + '_precompiled'] = True
                url = (run/'remote-url').read_text().strip()
                assert urlsplit(url).query == f'lite=1&hd={int(not args.low_bandwidth)}'
                page = browser.new_page(viewport=dict(width=1024, height=768),
                                        device_scale_factor=2 if args.low_bandwidth else 1)
                page.goto(url)
                page.locator('body[data-state=connected]').wait_for(timeout=25000)
                hd = page.locator('#preview-hd')
                assert hd.is_checked() == (not args.low_bandwidth)
                if args.low_bandwidth:
                    def canvas_width(scale):
                        return page.wait_for_function("""scale => {
                            const desktop = document.querySelector('#desktop');
                            const width = desktop.querySelector('canvas')?.width;
                            return document.body.dataset.state === 'connected' &&
                                width === Math.floor(desktop.getBoundingClientRect().width / 4) * 4 * scale && width;
                        }""", arg=scale, timeout=15000).json_value()

                    widths = [canvas_width(1)]
                    hd.check(timeout=5000)
                    assert urlsplit(page.url).query == 'lite=1&hd=1'
                    widths.append(canvas_width(2))
                    hd.uncheck(timeout=5000)
                    assert urlsplit(page.url).query == 'lite=1&hd=0'
                    widths.append(canvas_width(1))
                    report[name + '_canvas_widths'] = widths
                caps = page.evaluate("async () => (await (await fetch('/session')).json()).transport.browser")
                assert caps['named_cursor'] and caps['recovery_quality'] == 6
                assert not page.locator('#reconnect').is_visible()
                for selector in ('#ime', '#audio'):
                    button = page.locator(selector)
                    assert button.is_visible() == bool(tools), selector
                    if tools:
                        assert button.is_enabled(), selector
                for tool in ('clipboard', 'files'):
                    button = page.locator(f'#{tool}-open')
                    assert button.is_visible() == bool(transfer), tool
                    if transfer:
                        button.click(timeout=5000)
                        panel = page.locator(f'#{tool}-panel')
                        panel.wait_for(timeout=5000)
                        page.keyboard.press('Escape')
                        panel.wait_for(state='hidden', timeout=5000)
                layout = page.locator('.actions').evaluate('''el => ({
                    width: el.clientWidth, content: el.scrollWidth,
                    header: el.closest('header').offsetHeight
                })''')
                report[name + '_toolbar'] = layout
                assert layout['width'] == layout['content'] and layout['header'] <= 64, layout
                expected = ['org.luma.'+app+'.desktop' for app in ('Files', 'Terminal', 'Notes', 'Settings')]
                if name == 'return':
                    expected = expected[::-1]
                def ready():
                    shell = session['read'](run/'shell-state.json')
                    buttons = shell.get('switcher_ui', {}).get('dock_buttons', [])
                    return [b['pin_id'] for b in buttons] == expected
                wait(ready, 'rendered Dock order')
                report[name] = expected
                if args.file_drop and name != 'return':
                    check_drop(page, run, bool(transfer))
                    report[name + '_drop'] = 'confirmed' if transfer else 'disabled'
                page.close()
            if name == 'first':
                doc = read_private_json(pins, 4096)
                doc['entries'].reverse()
                write_private_json(pins, doc)
            else:
                assert read_private_json(pins, 4096) == doc
            (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')
        browser.close()


if __name__ == '__main__':
    main()
