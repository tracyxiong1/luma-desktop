#!/usr/bin/env python3
"""Verify painted keyboard choices, pointer selection and cancellation in the real viewer."""
import argparse
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import tempfile

from PIL import Image, ImageColor

from keyboard_profile import catalog
from validation import wait
from validation_apps import ROOT, SESSION, desktop


APP = 'org.luma.Settings'


def exercise(desk, page, out, result):
    press = page.keyboard.press
    colors = json.loads((ROOT/'ui/tokens.json').read_text())['colors']
    desk.open_app('System Settings', APP)
    canvas = desk.remote.canvas.bounding_box()

    def ui():
        return SESSION['read'](desk.run/'display-settings.json').get('ui', {})

    def keyboard():
        return ui()['keyboard']

    def shortcuts():
        return keyboard()['shortcuts']

    def find(query, control):
        press('Meta+f')
        wait(lambda: ui()['finder']['field']['focused'], 'search focus')
        page.keyboard.type(query, delay=30)
        wait(lambda: len(ui()['finder']['names']) == 1 and ui()['finder']['query'] == query, query)
        press('Enter')
        # Focus can briefly return to the old control while the finder
        # closes. Wait for the page, catalogue and target to be ready.
        section = 'keyboard' if query.startswith('keyboard') else 'appearance'
        wait(lambda: (state := ui())['native_focused'] and not state['finder']['query']
             and state['section'] == section and not state['keyboard']['busy']
             and (target := control())['enabled'] and target['focused'], query + ' receives focus')

    def snapshot(label, option=None):
        # A visible Popup can have a zero-height list. Require the rendered
        # highlight and the contrasting text inside the selected row.
        name = ui()['scheme'] + '-' + label
        page.wait_for_timeout(350)
        assert page.locator('body').get_attribute('data-state') == 'connected'
        data = page.screenshot(path=out/(name+'.png'))
        sample = dict(keyboard=keyboard(), sha256=sha256(data).hexdigest())
        result['frames'][name] = sample
        if option:
            box = option()
            assert box and box['width'] > 80 and box['height'] > 12, box
            x, y = desk.hit_point(desk.window(APP), box)
            left = round(x + canvas['x'] - box['width']/2)
            top = round(y + canvas['y'] - box['height']/2)
            row = Image.open(BytesIO(data)).crop((left, top, left+round(box['width']), top+round(box['height'])))
            fill = ImageColor.getrgb(colors[ui()['scheme']]['accent'])
            ink = ImageColor.getrgb(colors[ui()['scheme']]['onAccent'])
            pixels = row.convert('RGB').getcolors(row.width*row.height)
            def count(target):
                return sum(n for n, rgb in pixels if max(abs(a-b) for a,b in zip(target, rgb)) <= 28)
            sample['row'] = stats = dict(fill=count(fill), ink=count(ink), area=row.width*row.height)
            assert stats['fill'] > stats['area']*.60 and stats['ink'] > 8, stats
        print(name, sample.get('row', ''), flush=True)

    wait(lambda: ui().get('native_focused') and ui().get('finder', {}).get('field', {}).get('enabled'),
         'Settings is ready for search')
    initial = desk.state()['shortcuts']
    layout, entry = next((i, item) for i, item in enumerate(catalog(), 1) if item['variants'])
    for scheme in ('light', 'dark'):
        if ui()['scheme'] != scheme:
            find(scheme + ' appearance', lambda: ui()[scheme])
            press('Space')
            wait(lambda: ui()['scheme'] == scheme, scheme + ' appearance')
        find('keyboard layout', lambda: keyboard()['layout'])
        press('Space')
        wait(lambda: keyboard()['layout_popup'], 'layout menu opens from search')
        for index in range(1, layout+1):
            press('ArrowDown')
            wait(lambda: keyboard()['layout_highlight'] == index, 'next layout')
        snapshot('layout', lambda: keyboard()['layout_option'])
        press('Enter')
        wait(lambda: keyboard()['selection'] == [entry['value'], ''], 'layout draft')
        press('Tab')
        wait(lambda: keyboard()['variant']['focused'], 'Tab reaches variant')
        press('Space')
        wait(lambda: keyboard()['variant_popup'], 'variant menu')
        press('ArrowDown')
        wait(lambda: keyboard()['variant_highlight'] == 1, 'first alternate variant')
        snapshot('variant', lambda: keyboard()['variant_option'])
        press('Escape')
        wait(lambda: not keyboard()['variant_popup'], 'variant dismissed')
        assert keyboard()['selection'] == [entry['value'], '']
        press('Shift+Tab')
        wait(lambda: keyboard()['layout']['focused'], 'back to layout')
        press('Space')
        wait(lambda: keyboard()['layout_popup'], 'layout menu reopens')
        press('Home')
        press('Enter')
        wait(lambda: keyboard()['selection'] == ['', ''], 'restore default layout draft')

        find('keyboard shortcuts', lambda: shortcuts()['show_desktop'])
        press('Space')
        wait(lambda: shortcuts()['show_desktop']['popup'], 'show desktop menu')
        snapshot('desktop', lambda: shortcuts()['show_desktop']['option'])
        press('Escape')
        wait(lambda: not shortcuts()['show_desktop']['popup_visible'], 'show desktop menu dismissed')
        action = 'application_overview'
        desk.click_settled(APP, lambda: shortcuts()[action], 'Application Overview shortcut')
        for select in (False, True):
            wait(lambda: shortcuts()[action]['popup'], 'Application Overview menu')
            press('ArrowUp')
            wait(lambda: shortcuts()[action]['highlight'] == initial['keys'].index('F9'), 'Super+F9 highlighted')
            if not select:
                snapshot('app-popup', lambda: shortcuts()[action]['option'])
                press('Escape')
                wait(lambda: not shortcuts()[action]['popup_visible'], 'shortcut menu dismissed')
                assert shortcuts()['draft'] == initial['bindings'] and not shortcuts()['conflict']
                press('Space')
            elif scheme == 'dark':
                press('Enter')
            else:
                desk.click_settled(APP, lambda: shortcuts()[action]['option'], 'click highlighted shortcut')
        wait(lambda: shortcuts()['conflict'] and not shortcuts()['apply']['enabled'], 'duplicate cannot be applied')
        assert shortcuts()['draft'][action] == 'F9'
        expected = ('工作区概览', '应用概览') if result['chinese'] else ('Workspace Overview', 'Application Overview')
        assert all(part in shortcuts()['message'] for part in (*expected, 'Super+F9')), shortcuts()['message']
        snapshot('conflict')
        desk.click_settled(APP, lambda: shortcuts()['defaults'], 'restore default shortcuts')
        wait(lambda: not shortcuts()['conflict'] and shortcuts()['draft'] == initial['bindings'], 'reset draft')
        assert desk.state()['shortcuts'] == initial
        result['checks'].append(scheme + ' layout, variant, shortcuts, cancellation, conflict and reset')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--chinese', action='store_true')
    args = parser.parse_args()
    directory = ROOT/'.local/verification'
    directory.mkdir(parents=True, exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix='keyboard-choices-', dir=directory))
    print(out, flush=True)
    sources = ('settings/Keyboard.qml', 'settings/ShortcutPreferences.qml', 'settings/PreferenceChoice.qml',
               'settings/Displays.qml', 'shell/panel_translations.py', 'scripts/verify-keyboard-choices.py')
    result = dict(passed=False, chinese=args.chinese, frames={}, checks=[],
                  source_sha256={name: sha256((ROOT/name).read_bytes()).hexdigest() for name in sources})
    try:
        env = {'LC_ALL': 'zh_CN.UTF-8'} if args.chinese else {}
        with tempfile.TemporaryDirectory(prefix='luma-keyboard-') as base:
            with desktop(Path(base), extra_env=env) as (desk, page):
                result['core'] = desk.session['compositor_build']['sha256']
                result['browser'] = page.context.browser.version
                exercise(desk, page, out, result)
        result['passed'] = True
    finally:
        (out/'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False)+'\n')


if __name__ == '__main__':
    main()
