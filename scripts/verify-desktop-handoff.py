#!/usr/bin/env python3
"""Two independent browser profiles share, exchange and resume a live Notes window."""
import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import runpy
import statistics
import tempfile
import time

from playwright.sync_api import expect, sync_playwright

from control_client import ControlClient
from validation import wait
from validation_remote import ViewerInput

ROOT = Path(__file__).resolve().parents[1]
NOTES = runpy.run_path(str(ROOT/'scripts/verify-notes-recovery.py'))
SESSION = NOTES['helpers']


def ready_after_disconnect(page, control):
    # An explicitly disconnected tab no longer polls for an offer. The seat
    # can be fenced while the gateway is still closing the other socket.
    if control.request('remote_input_status')['remote_input']['phase'] != 'fenced':
        return False
    session = page.evaluate("""async () => {
        const {busy, input_ready, input_state} = await (await fetch('/session')).json();
        return {busy, input_ready, input_state};
    }""")
    return not session['busy'] and session['input_ready'] and session['input_state'] == 'fenced'


def exercise(browser, partner, run, live, control, report, base, cycles, *, ime):
    errors = []
    pages = []

    def open_view(width, height, dpr, engine=browser):
        page = engine.new_page(locale='zh-CN', viewport=dict(width=width, height=height), device_scale_factor=dpr)
        pages.append(page)
        page.set_default_timeout(14000)
        page.on('pageerror', lambda e: errors.append(str(e)[:160]))
        page.goto((run/'remote-url').read_text().strip())
        return page

    def check(label):
        print(label, flush=True)
        report['checks'].append(label)
        assert not errors, errors

    def state(page, name):
        expect(page.locator('body')).to_have_attribute('data-state', name, timeout=18000)
        if name == 'connected':
            expect(page.locator('#desktop canvas')).to_be_visible()
            assert not page.locator('#desktop').evaluate('e => e.inert')
        else:
            assert page.locator('#desktop').evaluate('e => e.inert')
            expect(page.locator('#shortcut-open')).to_be_disabled()
            expect(page.locator('#shortcut-panel')).to_be_hidden()

    def keyboard_action(page, name, *, from_desktop=False):
        target = page.locator('#'+name)
        expect(target).to_be_visible()
        if from_desktop:
            expect(page.locator('#desktop canvas')).to_be_focused()
            page.keyboard.press('Control+Alt+Shift+P')
            expect(page.locator('#fit')).to_be_focused()
        for _ in range(32):
            if target.evaluate('button => button === document.activeElement'):
                break
            page.keyboard.press('Tab')
        expect(target).to_be_focused()
        expect(target).to_be_in_viewport(ratio=1)
        page.keyboard.press('Enter')

    def join(page, dpr, *, keyboard=False):
        if page.locator('body').get_attribute('data-state') == 'disconnected':
            wait(lambda: ready_after_disconnect(page, control),
                 'the gateway releases the previous connection and the input seat is fenced')
        else:
            state(page, 'available')
        before = time.monotonic()
        if keyboard:
            keyboard_action(page, 'reconnect')
        else:
            page.locator('#reconnect').click()
        state(page, 'connected')
        if keyboard:
            expect(page.locator('#desktop canvas')).to_be_focused()
        output, = control.state()['state']['outputs']
        assert output['scale'] == dpr
        report['first_attempts'].append(dict(size=[output['width'], output['height']], scale=dpr,
                                             seconds=round(time.monotonic() - before, 3)))

    def saw_frame(page):
        state(page, 'watching')
        page.wait_for_function("""() => {
            const frame = document.getElementById('shared-frame');
            return !frame.hidden && frame.complete && frame.naturalWidth > 200;
        }""")
        assert not page.locator('#desktop canvas').count()

    def click(page, name):
        target = page.locator('#'+name)
        if page.locator('#more-tools #'+name).count() and not target.is_visible():
            page.locator('#more-options').click()
        target.click()

    first = open_view(1440, 940, 2)
    try:
        state(first, 'connected')
        assert control.state()['state']['shell_connected']
        desk = SESSION.Desktop(run, live, control, ViewerInput(first))
        window = desk.open_app('Notes', NOTES['APP'], desktop_id=NOTES['DESKTOP'])
        note = lambda text: NOTES['note_state'](run, window, text, dirty=True)
        wait(lambda: NOTES['diagnostic'](run, window)[1].get('focused'), 'Notes gains focus')
        expected = 'human'
        first.keyboard.type(expected, delay=35)
        note(expected)
        second = open_view(790, 570, 1, partner)
        state(second, 'busy')
        expect(second.locator('#request-watch')).to_be_visible()
        second.screenshot(path=base/'busy.png', scale='css')
        click(second, 'request-watch')
        expect(second.locator('#status')).to_have_text('等待同意')
        expect(second.locator('#reconnect')).to_be_hidden()
        expect(first.locator('#allow-request')).to_be_visible()
        click(first, 'decline-request')
        expect(second.locator('#join-context')).to_contain_text('未获同意')
        expect(second.locator('#reconnect')).to_be_visible()
        assert second.locator('#shared-frame').get_attribute('src') is None
        check('A refused request never starts an image stream')
        click(second, 'request-watch')
        click(first, 'allow-request')
        saw_frame(second)
        expect(second.locator('#connection-detail')).to_contain_text('Notes #'+str(window['id']))
        click(second, 'request-control')
        expect(first.locator('#allow-request')).to_have_text('同意交接')
        click(second, 'withdraw-request')
        expect(first.locator('#allow-request')).to_be_hidden()
        saw_frame(second)
        second.keyboard.type('ignored')
        second.wait_for_timeout(250)
        note(expected)
        assert first.locator('#stop-sharing').is_visible()
        second.screenshot(path=base/'watching.png', scale='css')
        first.set_viewport_size(dict(width=390, height=844))
        expect(first.locator('#desktop-size')).to_have_text('桌面 640×800', timeout=12000)
        state(first, 'connected')
        second.wait_for_function("""() => {
            const frame = document.getElementById('shared-frame');
            return !frame.hidden && frame.naturalWidth > 0 && frame.naturalWidth * 5 === frame.naturalHeight * 4;
        }""", timeout=12000)
        assert first.locator('#stop-sharing').evaluate("""button => {
            const r = button.getBoundingClientRect(), bar = document.querySelector('.actions');
            return bar.scrollWidth === bar.clientWidth &&
                document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2) === button;
        }""")
        first.screenshot(path=base/'sharing-390.png', scale='css')
        click(first, 'stop-sharing')
        state(second, 'busy')
        assert second.locator('#shared-frame').get_attribute('src') is None
        first.set_viewport_size(dict(width=1440, height=940))
        expect(first.locator('#desktop-size')).to_have_text('桌面 1440×896', timeout=12000)
        state(first, 'connected')
        check('A read-only preview follows the new aspect ratio and Stop sharing clears it from a narrow window')
        click(second, 'request-control')
        expect(first.locator('#allow-request')).to_have_text('同意交接')
        first.screenshot(path=base/'request.png', scale='css')
        click(first, 'allow-request')
        state(second, 'available')
        expect(first.locator('#reclaim-control')).to_have_text('取消交接')
        expect(first.locator('#status')).to_have_text('交接中')
        expect(first.locator('#reconnect')).to_be_hidden()
        first.screenshot(path=base/'waiting.png', scale='css')
        click(first, 'reclaim-control')
        join(first, 2)
        state(second, 'busy')
        note(expected)
        check('The owner can cancel before the recipient connects and recover without a new request')
        click(second, 'request-control')
        click(first, 'allow-request')
        state(second, 'available')
        third = open_view(804, 988, 2)
        state(third, 'busy')
        third.close()
        join(second, 1)
        saw_frame(first)
        second.locator('#desktop canvas').focus()
        second.keyboard.type(' guest', delay=30)
        expected += ' guest'
        note(expected)
        check('An approved handoff reserves the next connection and the sender can watch')
        second.screenshot(path=base/'delegated.png', scale='css')
        expect(first.locator('#stop-watching')).to_be_hidden()
        click(first, 'reclaim-control')
        join(first, 2)
        state(second, 'busy')
        second.keyboard.type('ignored')
        first.locator('#desktop canvas').focus()
        first.keyboard.type(' back', delay=30)
        expected += ' back'
        note(expected)
        check('Reclaim fences the previous writer before enabling the original window')
        keyboard_action(second, 'request-control')
        keyboard_action(first, 'allow-request', from_desktop=True)
        join(second, 1, keyboard=True)
        saw_frame(first)
        keyboard_action(second, 'return-control', from_desktop=True)
        join(first, 2, keyboard=True)
        note(expected)
        check('Keyboard-only approval and voluntary return restore focus without typing into the note')
        for index in range(cycles):
            for sender, recipient, scale, suffix in ((first, second, 1, 'b'), (second, first, 2, 'a')):
                click(sender, 'disconnect')
                join(recipient, scale)
                recipient.keyboard.type(suffix, delay=35)
                expected += suffix
                note(expected)
            check(f'Cross-DPR input round trip {index + 1} needs no second attempt')
        def current():
            return desk.window(NOTES['APP'])

        def button(action):
            NOTES['click_button'](desk, current(), action)

        def chrome():
            return NOTES['diagnostic'](run, window)[1]['chrome']

        def close_note():
            desk.click(current(), chrome()['chrome']['close'])
            wait(lambda: chrome().get('saveBeforeClose'), 'closing an unsaved note offers Save')

        def capture_dialog(name):
            # Qt reports the dialog before the remote compositor frame has
            # reached the browser. Let the screenshot settle after the check.
            first.wait_for_timeout(400)
            first.screenshot(path=base/name, scale='css')

        close_note()
        capture_dialog('confirm-close.png')
        button('cancelDiscard')
        wait(lambda: not chrome().get('cancelDiscard'), 'Cancel keeps the original editor')
        note(expected)
        path = base/'home/a.txt'
        first.keyboard.press('Control+s')
        def focused_dialog():
            dialog = NOTES['named_window'](control, 'Save Note')
            return dialog['id'] if dialog and dialog['active'] else None

        # Send the chord as soon as the modal gains focus, without a click.
        dialog_id = wait(focused_dialog, 'the new Save Note dialog gains focus')
        first.keyboard.down('Meta')
        try:
            first.keyboard.press('Backquote')
            preview = wait(lambda: (s := control.state()['state']['switcher'])['active'] and s,
                           'keyboard switcher opens over Save Note')
            assert preview['keyboard'] and preview['mode'] == 'windows'
            wait(lambda: (ui := SESSION.read(run/'shell-state.json')['switcher_ui'])['active']
                 and ui['generation'] == preview['generation'], 'Shell presents this preview')
            first.screenshot(path=base/'save-switcher.png', scale='css')
            first.keyboard.press('Escape')
        finally:
            first.keyboard.up('Meta')
        wait(lambda: not control.state()['state']['switcher']['active'] and focused_dialog() == dialog_id,
             'cancelling the switcher returns to the original Save Note dialog')
        check('The keyboard switcher opens immediately on a new dialog and cancels back to it')
        NOTES['save_dialog'](desk, path)
        wait(lambda: path.exists() and path.read_text() == expected, 'temporary Notes saves to disk')
        NOTES['note_state'](run, window, expected, name=path.name)
        check('Closing temporary Notes can be cancelled and Ctrl+S saves the original text')
        first.keyboard.press('Control+End')
        first.keyboard.type(' additional')
        expected += ' additional'
        note(expected)
        fresh = path.with_suffix('.incoming')
        fresh.write_text('Updated by a collaborator')
        fresh.replace(path)
        button('compareNote')
        wait(lambda: chrome().get('comparing'), 'comparison view opens')
        capture_dialog('compare.png')
        first.keyboard.press('Escape')
        button('reloadNote')
        button('cancelDiscard')
        wait(lambda: not chrome().get('cancelDiscard'), 'reload cancellation')
        note(expected)
        button('reloadNote')
        button('discardNote')
        saved = expected = path.read_text()
        NOTES['note_state'](run, window, expected, name=path.name)
        first.keyboard.press('Control+End')
        check('Replacing a file offers compare and reload, preserving unsaved changes until confirmation')
        for width in (1440, 804, 760, 520, 390):
            first.set_viewport_size(dict(width=width, height=844))
            first.wait_for_timeout(440)
            state(first, 'connected')
            first.wait_for_timeout(200)
            layout = first.evaluate("""() => {
                const toolbar = document.querySelector('.actions');
                const visible = id => {
                    const r = document.getElementById(id).getBoundingClientRect();
                    return r.width >= 30 && r.left >= 0 && r.right <= innerWidth && r.height > 0;
                };
                return [toolbar.scrollWidth - toolbar.clientWidth, visible('status'), visible('disconnect'),
                        document.querySelector('header').offsetHeight];
            }""")
            assert layout == [0, True, True, 44], (width, layout)
            first.screenshot(path=base/f'width-{width}.png', scale='css')
            if width in (804, 390):
                if ime:
                    click(first, 'local-text-open')
                    field = first.locator('#local-text')
                    expect(field).to_be_focused()
                    expect(first.locator('#local-text-panel kbd')).to_be_visible()
                    field.fill('未发送')
                    first.keyboard.press('Escape')
                    expect(first.locator('#keep-text')).to_be_focused()
                    first.keyboard.press('Escape')
                    expect(field).to_have_value('未发送')
                    expect(field).to_be_focused()
                    first.keyboard.press('Escape')
                    click(first, 'discard-text-confirm')
                    expect(first.locator('#desktop canvas')).to_be_focused()
                else:
                    expect(first.locator('#local-text-open')).to_be_hidden()
                # The first pass is clean after Reload. The second already
                # has a local edit. Discarding a browser draft changes neither.
                assert path.read_text() == saved
                NOTES['note_state'](run, window, expected, name=path.name, dirty=expected != saved)
                click(first, 'files-open')
                expect(first.locator('#files-panel')).to_be_visible()
                first.keyboard.press('Escape')
                expect(first.locator('#desktop canvas')).to_be_focused()
                first.keyboard.press('Control+Alt+Shift+P')
                expect(first.locator('#fit')).to_be_focused()
                back = first.locator('#return-desktop')
                expect(back).to_be_visible()
                assert back.evaluate("""b => {
                    const r = b.getBoundingClientRect();
                    return r.y >= 0 && r.bottom <= document.querySelector('header').getBoundingClientRect().bottom;
                }""")
                first.screenshot(path=base/f'keyboard-{width}.png', scale='css')
                first.keyboard.press('Escape')
                expect(first.locator('#desktop canvas')).to_be_focused()
                first.keyboard.type('x')
                expected += 'x'
                note(expected)
        check('44px toolbar, visible session controls and Escape returns to the same editor')
        if ime:
            check('Draft dismissal preserves unsent text until confirmed')
        before, = control.state()['state']['outputs']
        assert before['width'] > 390
        click(first, 'toggle-fit')
        expect(first.locator('#pan-hint')).to_be_visible()
        expect(first.locator('#toggle-fit')).to_have_text('原尺寸')
        click(first, 'toggle-fit')
        expect(first.locator('#pan-hint')).to_be_hidden()
        click(first, 'display-options')
        click(first, 'fixed-size-open')
        actual = f"{before['width']}×{before['height']}"
        expect(first.locator('#fixed-size-actual')).to_contain_text(actual)
        expect(first.locator('#fixed-width')).to_have_value(str(before['width']))
        first.locator('#fixed-width').fill('1024')
        expect(first.locator('#fixed-size-actual')).to_contain_text(actual)
        first.screenshot(path=base/'target.png', scale='css')
        first.keyboard.press('Escape')
        expect(first.locator('#desktop canvas')).to_be_focused()
        assert control.state()['state']['outputs'][0]['configuration_id'] == before['configuration_id']
        check('Preview zoom and cancelling an edited size leave the actual desktop unchanged')
        close_note()
        button('saveBeforeClose')
        wait(lambda: path.read_text() == expected and not current(), 'Save closes the edited document')
        check('Save on close writes the reviewed version')
        click(first, 'files-open')
        inbox = run/'remote-files/Inbox'
        name, copy = '合成文档.txt', '合成文档 (2).txt'

        def upload(content):
            first.locator('#files-input').set_input_files(dict(name=name, mimeType='text/plain', buffer=content))
            click(first, 'files-upload')

        upload(b'initial')
        result = first.locator('#files-results button')
        expect(result).to_have_text('在远端定位')
        replacement = inbox/'incoming'
        replacement.write_bytes(b'original')
        replacement.replace(inbox/name)
        result.click()
        expect(first.locator('#files-status')).to_contain_text('无法定位')
        expect(first.locator('#files-panel')).to_be_visible()
        check('An earlier upload cannot locate a replacement with the same name')
        upload(b'another')
        field = first.locator('.rename-upload input')
        expect(field).to_have_value(copy)
        first.screenshot(path=base/'rename.png', scale='css')
        field.press('Enter')
        expect(result).to_have_text('在远端定位')
        assert (inbox/name).read_bytes() == b'original' and (inbox/copy).read_bytes() == b'another'
        result.click()
        expect(first.locator('#files-panel')).to_be_hidden()
        expect(first.locator('#desktop canvas')).to_be_focused()

        def selected():
            ui = SESSION.read(run/'files-state.json')
            return (ui.get('path', '').endswith('/Inbox') and len(ui.get('selected_rows', [])) == 1
                    and ui['ui'].get('nativeFocused')
                    and ui['rows'][ui['selected_rows'][0]]['name'] == copy)

        wait(selected, 'the real Files application selects the newly published item')
        first.wait_for_timeout(380)
        first.screenshot(path=base/'located.png', scale='css')
        first.keyboard.press('F2')
        wait(lambda: (ui := SESSION.read(run/'files-state.json')['ui'])['operationVisible']
             and ui['operationKind'] == 'rename' and ui['destinationText'] == copy and ui['destination']['focused'],
             'F2 immediately edits the selected upload without another click')
        first.keyboard.press('Escape')
        wait(lambda: not SESSION.read(run/'files-state.json')['ui']['operationVisible'], 'cancel rename')
        assert (inbox/copy).read_bytes() == b'another'
        check('Rename in the 390px panel preserves both files and hands keyboard focus to the new copy')
    finally:
        for index, active in enumerate(pages):
            if not active.is_closed():
                active.screenshot(path=base/f'last-{index}.png', scale='css')
                print('viewer', index, active.locator('body').get_attribute('data-state'),
                      active.locator('#join-context').text_content(), flush=True)
        if errors:
            print(errors[:3], flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--firefox', action='store_true')
    parser.add_argument('--cross-browser', action='store_true', help='use the other engine for the second viewer')
    runtime = parser.add_mutually_exclusive_group()
    runtime.add_argument('--hosted', action='store_true', help='use the Wayland CI runtime without X11, IME or audio')
    runtime.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--cycles', type=int, default=2)
    args = parser.parse_args()
    if args.cycles < 0:
        parser.error('--cycles cannot be negative')
    parent = ROOT/'.local/verification'
    parent.mkdir(exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='desktop-handoff-', dir=parent))
    print(base, flush=True)
    home, run = base/'home', base/'session'
    home.mkdir(mode=0o700)
    report = dict(checks=[], first_attempts=[])
    if args.hosted:
        launcher = None
        options = ['--direct-desktop', '--profile', 'release', '--with-remote-files', '--with-remote-clipboard']
    else:
        launcher = [str(ROOT/'luma'), 'desktop']
        options = ['--files', '--clipboard', '--audio']
    if args.installed_bundle:
        options.extend(['--installed-bundle', *args.installed_bundle])
    try:
        with (SESSION.launch(run, home, None, demo=False, launcher=launcher,
                              extra_args=options,
                              extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1'}) as (_, live),
              ControlClient(live['runtime']) as control, sync_playwright() as driver, ExitStack() as stack):
            def launch(firefox):
                return stack.enter_context(driver.firefox.launch() if firefox else driver.chromium.launch(
                    executable_path=os.getenv('LUMA_TEST_CHROMIUM', '/usr/bin/chromium')))

            browser = launch(args.firefox)
            partner = launch(not args.firefox) if args.cross_browser else browser
            report.update(browser=browser.browser_type.name, version=browser.version,
                          partner=partner.browser_type.name, partner_version=partner.version)
            exercise(browser, partner, run, live, control, report, base, args.cycles, ime=not args.hosted)
        if args.hosted:
            elapsed = [round(row['seconds'] * 1000) for row in report['first_attempts']]
            assert len(elapsed) == 5 + 2 * args.cycles
            print('CI_HANDOFF_MS', len(elapsed), statistics.median(elapsed), max(elapsed))
        report['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')


if __name__ == '__main__':
    main()
