#!/usr/bin/env python3
"""Check the direct browser desktop on first login, relogin and a fresh preview."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright
from profile_record import read_private_json, write_private_json
from validation import owned_process, wait

ROOT = Path(__file__).resolve().parents[1]
session = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def native_drag(page, env, paths, enabled):
    compat = ROOT/'.local/compat/usr/lib'
    lib = compat/'x86_64-linux-gnu'
    source = ROOT/'tests/clients/gtk_file_source.py'
    gtk = dict(env, PYTHONPATH=str(compat/'python3/dist-packages'),
               GI_TYPELIB_PATH=str(lib/'girepository-1.0'), LD_LIBRARY_PATH=str(lib))
    with owned_process(['/usr/bin/python3', '-B', source, *paths], env=gtk) as process:
        def visible():
            if process.poll() is not None:
                raise RuntimeError('GTK drag source exited')
            return subprocess.run(['xdotool', 'search', '--onlyvisible', '--pid', str(process.pid)],
                                  env=env, capture_output=True).stdout.strip()
        window = wait(visible, 'GTK drag source').splitlines()[0].decode()
        page.evaluate("""type => {
            window.testDrop = false;
            document.addEventListener(type, event => {
                window.testDrop = event.isTrusted && !!event.target.closest('#desktop') &&
                    event.dataTransfer.types.includes('Files');
            }, { capture: true, once: true });
        }""", 'drop' if enabled else 'dragover')
        subprocess.run(['xdotool', 'windowraise', window, 'mousemove', '--window', window, '40', '40',
                        'mousedown', '1', 'sleep', '0.1', 'mousemove', '86', '64', 'sleep', '0.1',
                        'mousemove', '320', '360', 'sleep', '0.2', 'mousemove', '350', '390',
                        'sleep', '0.2', 'mouseup', '1'], check=True, env=env)
        page.wait_for_function('() => window.testDrop', timeout=5000)


def check_drop(page, run, enabled, env):
    first, second = run/'本机文件.txt', run/'second.bin'
    first.write_text('Luma 测试')
    second.write_bytes(bytes(range(256)))
    folder = run/'mixed'
    folder.mkdir()
    inbox = run/'remote-files/Inbox'
    panel = page.locator('#files-panel')
    upload = page.locator('#files-upload')
    results = page.locator('#files-results')
    cdp = None if env else page.context.new_cdp_session(page)

    def drop(paths):
        if env:
            return native_drag(page, env, paths, enabled)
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
        if cdp:
            cdp.detach()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--firefox-executable', type=Path, help='use a Playwright Firefox build instead of Chromium')
    parser.add_argument('--store', type=Path)
    parser.add_argument('--bundle')
    parser.add_argument('--expect-precompiled', action='store_true',
                        help='require mapped Shell bytecode and no redundant Files cache process')
    parser.add_argument('--with-tools', action='store_true', help='also check optional audio and IME controls')
    parser.add_argument('--low-bandwidth', action='store_true')
    parser.add_argument('--hidpi', action='store_true', help='exercise both canvas scales on a DPR 2 display')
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

    hidpi = args.hidpi or args.low_bandwidth
    if args.low_bandwidth:
        flags += ('--low-bandwidth',)
    base = Path(tempfile.mkdtemp(prefix='direct-desktop-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home = base/'home'
    home.mkdir(mode=0o700)
    profile = base/'profile'
    pins = profile/'config/luma/dock-pins.json'
    report = {'commit': manifest['commit']} if args.bundle else {}
    with sync_playwright() as driver, ExitStack() as stack:
        env = None
        if args.firefox_executable:
            from browser_fixture import BrowserFixture

            fixture = BrowserFixture(base, driver, firefox=True,
                                     firefox_executable=args.firefox_executable.resolve(strict=True))
            stack.callback(fixture.close)
            browser, env = fixture.browser, fixture.env
            fixture.page.close()
        else:
            browser = driver.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
        report.update(browser=browser.browser_type.name, version=browser.version, passed=False)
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
                page = browser.new_page(locale='zh-CN', viewport=dict(width=1024, height=768),
                                        device_scale_factor=2 if hidpi else 1)
                page.goto(url)
                page.locator('body[data-state=connected]').wait_for(timeout=25000)
                hd = page.locator('#preview-hd')
                assert hd.is_checked() == (not args.low_bandwidth)
                if hidpi:
                    def canvas_width(scale):
                        return page.wait_for_function("""scale => {
                            const desktop = document.querySelector('#desktop');
                            const width = desktop.querySelector('canvas')?.width;
                            return document.body.dataset.state === 'connected' &&
                                width === Math.floor(desktop.getBoundingClientRect().width / 4) * 4 * scale && width;
                        }""", arg=scale, timeout=15000).json_value()

                    initial_hd = not args.low_bandwidth
                    widths = [canvas_width(2 if initial_hd else 1)]
                    for high in (not initial_hd, initial_hd):
                        hd.set_checked(high, timeout=5000)
                        assert urlsplit(page.url).query == f'lite=1&hd={int(high)}'
                        widths.append(canvas_width(2 if high else 1))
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
                if not args.bundle:
                    # First-run policy must not override a saved opt-in on restart.
                    magnified = session['read'](run/'shell-state.json')['switcher_ui']['dock_magnification']
                    report[name + '_magnification'] = magnified
                    assert magnified is (name == 'return'), (name, magnified)
                if args.file_drop and name != 'return':
                    check_drop(page, run, bool(transfer), env)
                    report[name + '_drop'] = 'confirmed' if transfer else 'disabled'
                page.close()
            if name == 'first':
                doc = read_private_json(pins, 4096)
                doc['entries'].reverse()
                write_private_json(pins, doc)
                if not args.bundle:
                    appearance = pins.with_name('appearance.json')
                    prefs = read_private_json(appearance, 65536)
                    prefs['dock_magnification'] = True
                    write_private_json(appearance, prefs)
            else:
                assert read_private_json(pins, 4096) == doc
            (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')
        browser.close()
    if args.bundle:
        from releasectl import Releases

        report['sealed_after_run'] = Releases(args.store).validate(args.bundle) == (product, manifest)
        assert report['sealed_after_run']
    report['passed'] = True
    (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')


if __name__ == '__main__':
    main()
