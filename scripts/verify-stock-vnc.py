#!/usr/bin/env python3
"""Check stock VNC capture and leased keyboard input through the real browser and gateway."""
import argparse
import json
import os
from pathlib import Path
import runpy
import signal
import sys
import tempfile
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from browser_fixture import BrowserFixture
from control_client import ControlClient
from releasectl import Releases
from validation import wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))


def verify(run, session, product, record, firefox):
    exporter = session['remote_exporter']
    package_lock = product/'dependencies/remote-exporter/source.json'
    binary, *libraries = json.loads(package_lock.read_text())['runtime_packages']
    runtime = product/'.local/remote'
    expected_binary = (runtime/binary['member'].removeprefix('./')).resolve(strict=True)
    assert Path('/proc', str(exporter['pid']), 'exe').resolve(strict=True) == expected_binary
    assert exporter['binary_sha256'] == binary['member_sha256'] and '-viewonly' in exporter['argv'], exporter
    assert exporter['loaded_libraries'] == {
        str((runtime/library['member'].removeprefix('./')).resolve(strict=True)): library['member_sha256']
        for library in libraries
    }
    record('the real session launches the pinned read-only capture process',
           sha256=exporter['binary_sha256'], libraries=exporter['loaded_libraries'])
    with sync_playwright() as playwright, ControlClient(session['runtime']) as control:

        def seat(phase):
            return wait(lambda: state if (state := control.request('remote_input_status')['remote_input'])['phase'] == phase
                        else None, 'control input lease ' + phase)

        def notes():
            return json.loads((run/'qt-ime.json').read_text())

        def editor_position():
            state = control.state()['state']
            w = next(w for w in state['windows'] if w['pid'] == session['demo_pid'] and w['visible'])
            output = state['outputs'][0]
            return (w['id'], (w['x'] + 100 - output['x']) * output['scale'],
                    (w['y'] + 180 - output['y']) * output['scale'])

        def click_editor(page):
            window_id, x, y = editor_position()
            canvas = page.locator('#desktop canvas')
            size = canvas.evaluate('(canvas) => [canvas.width, canvas.height]')
            box = canvas.bounding_box()
            page.mouse.click(box['x'] + x*box['width']/size[0], box['y'] + y*box['height']/size[1])
            wait(lambda: notes().get('focused'), 'browser pointer focuses the actual Notes editor')
            return window_id

        def connect(browser):
            page = browser.page
            page.goto((run/'remote-url').read_text().strip())
            page.locator('body[data-state="connected"]').wait_for(timeout=15000)
            assert not urlsplit(page.url).fragment and page.evaluate('document.cookie') == ''
            active = seat('active')
            assert active['delivery'] == 'control' and active['browser_lease']
            return page, active

        def browser_at(directory):
            directory.mkdir()
            return BrowserFixture(directory, playwright, firefox=firefox is not None,
                                  firefox_executable=firefox)

        def held():
            metrics = control.request('metrics')
            return metrics['keyboard_pressed_count'], metrics['pointer_buttons_pressed']

        raw = RemoteInput(session, run, control)
        try:
            _, x, y = editor_position()
            raw.input('mousemove', round(x), round(y), 'click', 1)
            wait(lambda: notes().get('focused'), 'RFB pointer focuses the actual Notes editor')
            raw.input('type', 'aB!2')
            raw.input('keydown', 'Shift_L')
            raw.input('type', 'cD')
            raw.input('keyup', 'Shift_L')
            wait(lambda: notes().get('text') == 'aB!2cD', 'RFB keysyms preserve case and punctuation')
            record('keysyms alone select shifted symbols and restore the explicitly held Shift', text=notes()['text'])
            raw.input('key', 'ctrl+a', 'BackSpace')
            wait(lambda: notes().get('text') == '', 'ordinary chords still select and clear the text')
            raw.input('keydown', 'B')
            wait(lambda: held() == (1, 0) and notes().get('text') == 'B',
                 'only the original key remains held after a translated key press')
        finally:
            raw.close(control)
        wait(lambda: held() == (0, 0), 'raw client disconnect clears the original held key')
        record('retiring a keysym-only RFB client clears the held key and all modifiers')

        browser = browser_at(run/'first-browser')
        try:
            page, first = connect(browser)
            window_id = click_editor(page)
            page.keyboard.press('Control+a')
            page.keyboard.press('Backspace')
            page.keyboard.press('KeyA')
            page.keyboard.down('Shift')
            page.keyboard.press('KeyB')
            page.keyboard.press('Digit1')
            page.keyboard.up('Shift')
            page.keyboard.press('Digit2')
            wait(lambda: notes().get('text') == 'aB!2', 'browser XKB key mapping and modifier releases')
            record('browser input reaches the real editor through the authenticated control lease',
                   version=browser.browser.version, text=notes()['text'])

            page.locator('#ime').click()
            page.keyboard.type('nihao', delay=60)
            wait(lambda: notes().get('preedit', '').replace(' ', '') == 'nihao', 'RFB input reaches the Fcitx candidate')
            page.keyboard.press('Space')
            wait(lambda: notes().get('text') == 'aB!2你好', 'Qt receives the Pinyin commit')
            page.locator('#ime').click()
            record('the same browser lease feeds Fcitx preedit and commits Chinese text', text=notes()['text'])

            page.locator('#fixed-size-open').click()
            page.locator('#fixed-width').fill('1024')
            page.locator('#fixed-height').fill('640')
            page.locator('#fixed-size-apply').click()
            page.wait_for_function('''() => {
                const c = document.querySelector('#desktop canvas');
                return c && c.width === 1024 && c.height === 640 &&
                    document.body.dataset.state === 'connected' &&
                    document.querySelector('#desktop-size').textContent === '桌面 1024×640';
            }''', timeout=16000)
            assert click_editor(page) == window_id
            page.keyboard.press('End')
            page.keyboard.press('KeyZ')
            wait(lambda: notes().get('text') == 'aB!2你好z', 'input follows the resized framebuffer')
            assert seat('active')['browser_lease'] == first['browser_lease']
            record('stock capture and pointer coordinates follow a real browser-driven desktop resize',
                   size=[1024, 640])

            page.keyboard.down('Control')
            page.mouse.down()
            wait(lambda: all(held()), 'browser holds a real modifier and pointer button')
            # Close the isolated page with the input held. No synthetic host
            # input or compositor retirement command is sent by the verifier.
            page.close()
            fence = seat('fenced')
            wait(lambda: held() == (0, 0), 'the compositor releases both input classes')
            assert fence['terminal_count'] == first['expected_terminal']
            record('closing the browser page clears held keys and buttons at the leased boundary')
        finally:
            browser.close()

        browser = browser_at(run/'next-browser')
        try:
            page, replacement = connect(browser)
            assert replacement['browser_lease'] != first['browser_lease']
            assert replacement['lease_generation'] > first['lease_generation']
            assert click_editor(page) == window_id
            page.keyboard.press('End')
            page.keyboard.press('KeyC')
            wait(lambda: notes().get('text') == 'aB!2你好zc', 'the same app receives fresh input on the new lease')
            record('a fresh browser takes over the same running application', text=notes()['text'])
            page.keyboard.down('Control')
            page.mouse.down()
            wait(lambda: all(held()), 'the replacement lease holds a modifier and pointer button')
            old_gateway = session['remote']['pid']
            fd = os.pidfd_open(old_gateway)
            try:
                command = Path(f'/proc/{old_gateway}/cmdline').read_bytes().split(b'\0')
                assert b'remote/gateway.py' in command and str(run).encode() in command
                signal.pidfd_send_signal(fd, signal.SIGKILL)
            finally:
                os.close(fd)
            fenced = seat('fenced')
            assert fenced['terminal_count'] == replacement['expected_terminal']
            wait(lambda: held() == (0, 0), 'gateway owner EOF clears both input classes')
            page.keyboard.up('Control')
            page.mouse.up()

            def new_gateway():
                path = run/'remote.json'
                if path.is_file():
                    current = json.loads(path.read_text())
                    if current['pid'] != old_gateway:
                        return current
                return None

            replacement_gateway = wait(new_gateway, 'the launcher replaces the failed gateway', 15)
            assert replacement_gateway['exporter_pid'] == exporter['pid']
            page, renewed = connect(browser)
            assert renewed['lease_generation'] > replacement['lease_generation']
            assert click_editor(page) == window_id
            page.keyboard.press('End')
            page.keyboard.press('KeyD')
            wait(lambda: notes().get('text') == 'aB!2你好zcd', 'input after gateway process replacement')
            record('gateway death releases input and reconnects without replacing the capture or app')
        finally:
            browser.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--firefox-executable', type=Path)
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='stock-vnc-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run, home = base/'desktop', base/'home'
    home.mkdir(mode=0o700)
    result = dict(passed=False, scope=__doc__, checks=[])
    product, bundle, launcher = ROOT, None, None
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, bundle = releases.validate(name)
        launcher = [sys.executable, '-B', str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                    'launch', '--bundle', name, '--']
        result['bundle'] = bundle

    def record(name, **details):
        result['checks'].append(dict(name=name, **details))
        print(name, flush=True)

    try:
        with SESSION['launch'](run, home, None, remote=True, launcher=launcher, session_root=product,
                               extra_args=['--remote-fixed-size', '--with-ime']) as (process, session):
            result['core_sha256'] = session['compositor_build']['sha256']
            verify(run, session, product, record, args.firefox_executable)
        result['cleanup'] = process.returncode == 0 and not Path(session['runtime']).exists()
        if bundle:
            assert releases.validate(name)[1] == bundle
        result['passed'] = result['cleanup']
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
