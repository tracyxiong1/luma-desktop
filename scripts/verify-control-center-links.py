#!/usr/bin/env python3
"""Check Control Center handoff and remote-only guidance via the real desktop viewer."""
import argparse
import json
from pathlib import Path
import runpy
import tempfile
import time

from validation import focus_control_center, source_digests, wait
from validation_apps import ROOT, desktop


Accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
SETTINGS = 'org.luma.Settings'
DISPLAY_ACTION = 'Open Display Settings'


def sources():
    return source_digests(ROOT, ROOT,
                          drivers=('scripts/verify-control-center-links.py', 'scripts/verify-shell-accessibility.py',
                                   'scripts/validation_apps.py'),
                          runtime=('scripts/run-session.py', 'scripts/settings_sections.py', 'shell/main.py',
                                   'shell/ControlCenter.qml', 'shell/SettingsLaunchButton.qml', 'shell/launch_owners.py',
                                   'shell/ClipboardHistoryPage.qml', 'shell/panel_translations.py', 'settings/main.py',
                                   'settings/Displays.qml', 'settings/Battery.qml', 'settings/Sound.qml'))


def exercise(desk, page, a11y, out, result):
    scale, press = result['scale'], page.keyboard.press

    def panel():
        return json.loads((desk.run/'shell-state.json').read_text()).get('top_panel', {})

    def controls():
        return panel().get('control_center', {})

    def settings():
        log = desk.run/'display-settings.json'
        return json.loads(log.read_text()) if log.exists() else {}

    def ui():
        return settings().get('ui', {})

    def visible_hint(*phrases):
        # Qt includes hidden labels from inactive pages in the complete AT-SPI tree.
        wait(lambda: any({'visible', 'showing'}.issubset(node.get('states', ()))
                         and all(phrase in node.get('name', '') for phrase in phrases)
                         for node in a11y.snapshot()), 'visible guidance: ' + ', '.join(phrases))

    def record(check, screenshot=None):
        if screenshot:
            page.mouse.move(120, 480)
            page.wait_for_timeout(420)
            assert page.locator('body').get_attribute('data-state') == 'connected'
            page.screenshot(path=out/(screenshot+'.png'), scale='css')
        print(check, flush=True)
        result['checks'].append(check)

    def click(box, dx=None):
        x, y, width, height = box
        desk.send('mousemove', round((x + (dx if dx is not None else width/2)) * scale),
                  round((y + height/2) * scale), 'click', 1)

    def open_center(keyboard=False):
        if keyboard:
            press('Meta+F2')
            wait(lambda: panel().get('native_focused') and panel().get('desktop_focused'), 'menu bar focus')
            focus_control_center(desk.send, panel)
            press('ArrowDown')
        else:
            box = wait(lambda: panel().get('control_button'), 'Control Center menu icon')
            click([box[k] for k in ('x', 'y', 'width', 'height')])
        wait(lambda: controls().get('native_focused') and controls().get('opening'), 'Controls open with focus')
        button = a11y.node(DISPLAY_ACTION, 'push button')
        if keyboard:
            for _ in range(12):
                if 'focused' in button['states']:
                    break
                press('Tab')
                button = a11y.node(DISPLAY_ACTION, 'push button')
            assert 'focused' in button['states'], 'Display settings missing from Tab order'
        return button['rect']

    def display_page():
        window = wait(lambda: w if (w := desk.window(SETTINGS)) and w['active'] and ui().get('native_focused')
                      and ui().get('section') == 'displays' and settings().get('model', {}).get('remote')
                      and not controls()['visible'] else None, 'settings owns focus on Displays')
        model = settings()['model']
        assert not any(model[k] for k in ('can_edit', 'can_apply', 'can_edit_virtual_scale'))
        label = page.locator('#desktop-size').inner_text()
        assert label and label in ui()['display_status']['text'], 'settings names the live viewer size control'
        return window

    wait(lambda: a11y.request('locate'), 'Shell AT-SPI registration')
    x, y, w, h = open_center()
    title = a11y.node('Displays', 'heading')['rect']
    assert x < title[0] and title[0]+title[2] < x+w and y < title[1] and title[1]+title[3] < y+h
    audio = a11y.node('Audio service is not configured for this session', 'label')
    assert 'System Settings' in audio['description'] and 'Sound' in audio['description']
    assert not a11y.find('Increase volume', 'push button')
    battery = a11y.node('Battery status unavailable', 'label')
    assert 'local device' in battery['description']
    clip = a11y.node('Clipboard History', 'push button')
    assert clip['description'] == 'Local sessions only' and not controls()['clipboard']['loaded']
    record('Remote Controls explains unconfigured sound, local battery and clipboard scope before any history request',
           'control')
    click(clip['rect'])
    history = wait(lambda: c if (c := controls()['clipboard'])['open'] and c['loaded'] else None, 'history loaded')
    assert not (history['available'] or history['enabled'] or history['count'] or history['enable'])
    assert not (history['images'] or history['formatting'] or history['remove'])
    visible_hint('copy and paste between apps')
    record('Core denies remote history, with no opt-in controls and a separate in-session paste explanation', 'clipboard')
    click(a11y.node('Back to Control Center', 'push button')['rect'])
    a11y.node('Clipboard History', 'push button', focused=True)
    press('Escape')
    wait(lambda: not controls()['visible'], 'original popup closes')

    open_center(keyboard=True)
    record('Menu-bar navigation and Tab focus the full Displays card', 'display-focus')
    page.keyboard.down('Enter')
    try:
        press('Escape')
        wait(lambda: not controls()['visible'], 'cancel the original opening while the key is held')
    finally:
        page.keyboard.up('Enter')
    page.wait_for_timeout(450)
    assert not desk.window(SETTINGS) and not settings()
    press('Escape')
    wait(lambda: not panel().get('native_focused'), 'exit menu bar')
    record('Releasing a cancelled Enter cannot open Settings')
    open_center(keyboard=True)
    press('Enter')
    first = display_page()
    record('Enter opens Displays and leaves remote resolution controls read-only', 'displays')
    page.locator('#fixed-size-open').click()
    page.locator('#fixed-size-panel').wait_for()
    record('The viewer control named in Settings opens the real fixed-size dialog', 'size-dialog')
    page.locator('#fixed-size-cancel').click()
    page.locator('#fixed-size-panel').wait_for(state='hidden')
    desk.click(first, ui()['close'])
    wait(lambda: not desk.window(SETTINGS), 'first Settings window closed')

    click(open_center(), dx=24)
    second = display_page()
    assert first['id'] != second['id']
    record('Clicking the display icon also opens a fresh Settings window')
    desk.click(second, ui()['close'])
    wait(lambda: not desk.window(SETTINGS), 'second Settings window closed')
    click(open_center())
    third = display_page()
    assert third['id'] != second['id']
    record('Clicking the card body reaches the same Displays page')
    assert a11y.request('retarget', pid=third['pid'])
    desk.click(third, ui()['battery_navigation'])
    wait(lambda: ui().get('section') == 'battery' and ui()['battery']['supply'].get('status') == 'unavailable',
         'remote battery status unavailable')
    visible_hint('device running your browser')
    record('Battery distinguishes the remote machine from the device running the browser', 'battery')
    desk.click(third, ui()['sound_navigation'])
    wait(lambda: ui()['section'] == 'sound' and not ui()['sound']['state']['configured'], 'sound unavailable')
    visible_hint('luma desktop --audio', '播放声音')
    record('Sound explains how to request audio for a new session', 'sound')
    desk.click(third, ui()['close'])
    wait(lambda: not desk.window(SETTINGS), 'dismiss Settings')

    assert a11y.request('retarget', pid=desk.session['shell_pid'])
    open_center()
    click(a11y.node('Dark appearance', 'radio button')['rect'])
    wait(lambda: 'checked' in a11y.node('Dark appearance', 'radio button')['states'], 'dark appearance selected')
    click(a11y.node('Turn on Do Not Disturb for 1 hour', 'push button')['rect'])
    until = wait(lambda: panel()['notification_center']['quiet_until_ms'], 'quiet hour started')
    assert 3500000 < until - time.time()*1000 <= 3600000
    record('Dark appearance and one hour of Do Not Disturb remain available', 'dark-quiet')
    box = panel()['notification_button']
    click([box[k] for k in ('x', 'y', 'width', 'height')])
    wait(lambda: panel()['notification_center']['native_focused'], 'notification center gained focus')
    assert panel()['notification_center']['quiet_until_ms'] == until
    record('Notification Center shares the same quiet deadline', 'notification')
    click(a11y.node('Do Not Disturb', 'check box')['rect'])
    wait(lambda: not panel()['notification_center']['quiet'], 'notifications resumed')
    record('The user can end Do Not Disturb early', 'resume')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scale', choices=(1, 2), default=1, type=int)
    args = parser.parse_args()
    directory = ROOT/'.local/verification'
    directory.mkdir(exist_ok=True, parents=True)
    out = Path(tempfile.mkdtemp(prefix='control-center-links-', dir=directory))
    print(out, flush=True)
    result = dict(passed=False, scale=args.scale, checks=[], sources=sources())
    try:
        with tempfile.TemporaryDirectory(prefix='luma-control-links-') as base:
            environment = {'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}
            with desktop(Path(base), scale=args.scale, extra_env=environment) as (desk, page):
                result.update(core=desk.session['compositor_build']['sha256'], browser=page.context.browser.version)
                a11y = Accessibility(desk.session, desk.run)
                try:
                    exercise(desk, page, a11y, out, result)
                except Exception:
                    page.screenshot(path=out/'failure.png', scale='css')
                    raise
                finally:
                    a11y.close()
        assert sources() == result['sources'], 'Sources changed while exercising Control Center'
        result['passed'] = True
    finally:
        (out/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
