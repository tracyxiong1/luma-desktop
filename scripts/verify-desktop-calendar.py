#!/usr/bin/env python3
"""Verify the native desktop calendar, its local date, and RFB output changes."""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import time

from PIL import Image, ImageColor

from capture import capture
from control_client import ControlClient
from profile_record import read_private_json, write_private_json
from validation import DesktopTarget, record_bundle_seal, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput
from validation_wallpaper import ASSET


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('desktop_items_validation', ROOT/'scripts/verify-desktop-items.py')
items = importlib.util.module_from_spec(spec)
spec.loader.exec_module(items)
wallpaper = items.wallpaper
helpers = items.helpers


def view(desk):
    return items.shell(desk).get('desktop_calendar_ui', {})


def current(desk):
    value = view(desk)
    return value if value.get('shown') and wallpaper.background(desk) else None


def set_calendar(desk, enabled, *, keyboard=False):
    wallpaper.settings_page(desk)
    state = lambda: wallpaper.ui(desk).get('wallpaper', {})
    button = wait(lambda: state().get('desktop_calendar'), 'real calendar checkbox')
    assert state()['calendar_shown'] != enabled
    if keyboard:
        # Walk the real focus chain, including the sidebar on wider outputs.
        # Stop if focus wraps instead of assuming a fixed number of controls.
        seen = set()
        def focused():
            ui = wallpaper.ui(desk)
            return ui.get('focus_item') if ui.get('native_focused') else None
        while not state()['desktop_calendar']['focused']:
            item = wait(focused, 'Settings reports the current keyboard focus')
            assert item not in seen, ('Tab wrapped before Calendar', item)
            seen.add(item)
            desk.send('key', 'Tab')
            wait(lambda: (next_item := focused()) and next_item != item, 'Tab advances Settings focus')
        print(f'Calendar reached after {len(seen)} Tab steps', flush=True)
        desk.send('key', 'space')
    else:
        desk.click(desk.window(wallpaper.SETTINGS), button)
    wait(lambda: state().get('calendar_shown') == enabled, 'actual Calendar preference updated')


def screen(desk, filename):
    session = desk.session
    return capture(session['display'], session['xauthority'], desk.run/(filename+'.png'), session['host_window'])


def highlight(desk, filename):
    def highlighted():
        value = current(desk)
        if not value:
            return None
        geometry = value['today']
        assert geometry['width'] == geometry['height'] == 22
        assert value['weeks'] == value['days'].index(max(value['days'])) // 7 + 1
        assert value['width'] == 210 and value['height'] <= 80 + value['weeks'] * 24, value
        scale = desk.state()['outputs'][0]['scale']
        x, y, width, height = [geometry[key] for key in ('x', 'y', 'width', 'height')]
        rect = tuple(round(edge * scale) for edge in (x, y, x + width, y + height))
        image = screen(desk, filename)
        color = ImageColor.getrgb(value['highlight'])
        count = sum(pixel == color for pixel in image.crop(rect).get_flattened_data())
        if color == (216, 41, 56):
            inner = tuple(round(edge * scale) for edge in (x+4, y+5, x+18, y+17))
            if image.crop(inner).convert("L").getextrema()[1] <= 215:
                return None
        return dict(rect=rect, color=color, accent_pixels=count) if count > 100 else None
    return wait(highlighted, 'actual today highlight pixels')


def cases(product):
    environment = dict(os.environ, PYTHONPATH=os.pathsep.join(str(product/name) for name in ('shell', 'scripts')))
    result = subprocess.check_output([str(product/'.local/venv/bin/python'), '-B', '-c', '''
from PySide6.QtCore import QDate, QLocale
from desktop_calendar import month_view

uk = month_view(QDate(2024, 2, 29), QLocale("en_GB"))
us = month_view(QDate(2024, 2, 29), QLocale("en_US"))
common = month_view(QDate(2100, 2, 28), QLocale("en_GB"))
# A shorter adjacent month must not inherit a clamped today marker.
anchor = QDate(2024, 1, 31)
for offset, heading, last in [(-1, "December 2023", 31), (1, "February 2024", 29),
                              (2, "March 2024", 31), (13, "February 2025", 28)]:
    page = month_view(anchor, QLocale("en_GB"), offset)
    assert page["heading"] == heading and max(page["days"]) == last
    assert page["day"] not in page["days"]
assert month_view(anchor, QLocale("en_GB"), 0)["day"] == 31
assert uk["weekdays"][0] == "Mon" and uk["days"].index(1) == 3
assert us["weekdays"][0] == "Sun" and us["days"].index(1) == 4
assert uk["days"].count(29) == us["days"].count(29) == 1
assert uk['heading'] == 'February 2024'
for name in ('zh_CN', 'zh_TW', 'yue_HK', 'ja_JP', 'ko_KR'):
    title = month_view(QDate(2026, 3, 1), QLocale(name))['heading']
    assert title == ('2026년 3월' if name == 'ko_KR' else '2026年3月'), (name, title)
assert uk['restColumns'] == [False]*5 + [True, True]
assert us['restColumns'] == [True] + [False]*5 + [True]
assert us['initials'][0] == 'S' and uk['initials'][0] == 'M'
for year, month, count in [(2021, 2, 4), (2024, 2, 5), (2024, 9, 6)]:
    view = month_view(QDate(year, month, 1), QLocale('en_GB'))
    assert view['weeks'] == count and view['days'].index(max(view['days'])) // 7 == count - 1
assert 29 not in common["days"] and max(common["days"]) == 28
assert len(uk["days"]) == len(us["days"]) == len(common["days"]) == 42
'''], cwd=product, env=environment, text=True, timeout=10)
    assert not result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    target = DesktopTarget(vars(helpers), args.installed_bundle)
    product = target.root
    base = ROOT/'.local/verification'/f'desktop-calendar-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, profile = base/'home', base/'profile'
    (home/'Desktop'/'One folder').mkdir(parents=True, mode=0o700)
    config = profile/'config'
    pref = config/'show-desktop-calendar'
    image_path = config/'wallpaper.png'
    wallpaper_rgb = (12, 48, 83)

    sources = items.workspace.sources(product)
    paths = [Path(__file__), ROOT/'scripts/capture.py', ROOT/'scripts/verify-desktop-items.py',
             ROOT/'scripts/verify-wallpaper.py', ROOT/'scripts/validation_wallpaper.py', ASSET]
    sources.update({str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths})
    sources.update(target.sources([ROOT/name for name in (
        'scripts/desktop_preferences.py', 'scripts/wallpaper.py', 'scripts/preference_watch.py',
        'shell/CalendarPalette.qml', 'shell/desktop_calendar.py', 'shell/desktop_items.py', 'shell/DesktopCalendar.qml',
        'shell/WallpaperWindow.qml', 'shell/DesktopItemsWindow.qml', 'settings/main.py', 'settings/Wallpaper.qml',
        'settings/Displays.qml', 'ui/tokens.json', 'ui/Luma/WallpaperImage.qml')]))
    result = dict(passed=False, checks=[], source_sha256=sources, core_builds=[])
    if target.manifest:
        result['bundle'] = {key: target.manifest[key] for key in ('name', 'commit', 'payload')}

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        assert (product/ASSET.relative_to(ROOT)).read_bytes() == ASSET.read_bytes()
        cases(product)
        record('calendar model applies locale week starts and Gregorian leap-year rules')
        # A private TZ makes this Shell cross local midnight shortly after
        # startup. The host clock and other sessions are untouched.
        change = int(time.time()) + 32
        offset = change % 86400
        zone = f'LST{offset//3600}:{offset//60%60:02d}:{offset%60:02d}'
        next_day = datetime.fromtimestamp(change - offset, timezone.utc).date()
        prior_day = next_day - timedelta(days=1)
        run = base/'native'
        with target.launch(run, home, profile, extra_env={'TZ': zone}) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                desk = helpers.Desktop(run, session, control)
                assert not pref.exists() and not current(desk)
                wait(lambda: wallpaper.background(desk), 'bundled background without the calendar')
                set_calendar(desk, True)
                wallpaper.key(desk, 'd')
                wait(lambda: items.workspace.model(desk)['desktop_shown'], 'actual Show Desktop')
                visible = wait(lambda: current(desk), 'calendar appears with the default background')
                assert visible['date'] == prior_day.isoformat(), visible
                assert pref.read_text() == '1\n'
                assert len(visible['weekdays']) == 7 and len(visible['days']) == 42
                before = highlight(desk, 'before-midnight')
                record('native Settings enables the calendar on the default desktop and highlights the actual date',
                       date=visible['date'], highlight=before)

                wait(lambda: view(desk).get('date') == next_day.isoformat(),
                     'live private Shell crosses its own local midnight', 45)
                after = highlight(desk, 'after-midnight')
                assert before['rect'] != after['rect']
                record('the running Shell advances the highlighted day across actual local midnight',
                       timezone=zone, date=next_day.isoformat(), highlight=after)

                panel_id = wallpaper.background(desk)['id']
                pending_image = config/'.test-wallpaper.png'
                def luminance(rgb):
                    values = [v / 255 for v in rgb]
                    linear = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055)**2.4 for v in values]
                    return sum(c*w for c, w in zip(linear, (.2126, .7152, .0722)))

                samples = []
                for name, rgb in [('white', (255, 255, 255)), ('wallpaper', wallpaper_rgb)]:
                    Image.new('RGB', (320, 180), rgb).save(pending_image)
                    pending_image.chmod(0o600)
                    pending_image.replace(image_path)
                    wallpaper.pixels(desk, 'calendar-with-'+name, rgb)
                    assert wallpaper.background(desk)['id'] == panel_id
                    highlight(desk, 'calendar-above-'+name)
                    with Image.open(run/('calendar-above-'+name+'.png')) as frame:
                        x, y = visible['x'], visible['y']
                        # Compare painted date strokes and the empty right margin.
                        background = frame.getpixel((x+201, y+88))
                        grid = frame.crop((x+14, y+60, x+196, y+130))
                        darkest = min(map(luminance, grid.get_flattened_data()))
                        ratio = (luminance(background)+.05)/(darkest+.05)
                        assert ratio >= 4.5, (background, ratio)
                        samples.append((background, ratio))
                assert samples[0][0] != samples[1][0], samples
                record('date ink contrasts with the tinted panel over white and navy', samples=samples)
                preference = config/'luma/appearance.json'
                original = read_private_json(preference, 4096)
                palette = json.loads((product/'ui/tokens.json').read_text())
                def inspect_theme(scheme, contrast):
                    colors = palette['highContrastColors' if contrast else 'colors'][scheme]
                    label = scheme + ('-contrast' if contrast else '-normal')
                    write_private_json(preference, dict(original, scheme=scheme, high_contrast=contrast))
                    def painted():
                        frame = screen(desk, 'calendar-'+label)
                        bg = frame.getpixel((x+201, y+88))
                        if contrast:
                            if bg != ImageColor.getrgb(colors['panel']):
                                return None
                        elif (max(bg) < 100) != (scheme == 'dark') or bg == ImageColor.getrgb(
                                palette['highContrastColors'][scheme]['panel']):
                            return None
                        ink = ImageColor.getrgb(colors['text'])
                        grid = frame.crop((x+14, y+60, x+196, y+130))
                        if ink not in grid.get_flattened_data():
                            return None
                        lo, hi = sorted((luminance(ink), luminance(bg)))
                        return (hi+.05)/(lo+.05)
                    ratio = wait(painted, 'calendar switches to '+label)
                    assert ratio >= (7 if contrast else 4.5), ratio
                    mark = highlight(desk, 'calendar-'+label)
                    if contrast:
                        assert mark['color'] == ImageColor.getrgb(colors['accent'])
                    assert wallpaper.background(desk)['id'] == panel_id
                    record('calendar repaints '+label+' on the same desktop', ratio=ratio, marker=mark)
                try:
                    for scheme, contrast in [('dark', False), ('dark', True), ('light', True), ('light', False)]:
                        inspect_theme(scheme, contrast)
                finally:
                    write_private_json(preference, original)
                items.toggled(desk, True)
                icon = wait(lambda: items.row(desk, 'One folder'), 'real icon with calendar enabled')
                assert current(desk)['x'] + current(desk)['width'] <= icon['x']
                record('custom wallpaper and the separate desktop icon grid coexist with the calendar')

                note = next(w for w in desk.state()['windows'] if w['pid'] == session['demo_pid'])
                activate_window_menu(control, run, note['id'], desk.send)
                wait(lambda: (w := desk.window('org.luma.Probe')) and w['active'], 'activate Notes before maximize')
                activate_window_menu(control, run, note['id'], desk.send, operation='maximize')
                note = wait(lambda: w if (w := desk.window('org.luma.Probe')) and w['maximized']
                            and not w['layout_pending'] else None, 'original Notes covers the widget')
                desk.click(note, dict(x=100, y=205, width=0, height=0))
                wait(lambda: (w := desk.window('org.luma.Probe')) and w['active'], 'real click focuses the covered widget area')
                desk.send('type', '--clearmodifiers', '--', 'calendar leaves Notes input alone')
                wait(lambda: helpers.read(run/'qt-ime.json').get('text') == 'calendar leaves Notes input alone',
                     'foreground Notes accepts real pointer and keyboard')
                activate_window_menu(control, run, note['id'], desk.send, operation='fullscreen')
                wait(lambda: note['id'] in (presented := control.request('metrics')['presented_windows'])
                     and panel_id not in presented, 'fullscreen omits the calendar surface')
                activate_window_menu(control, run, note['id'], desk.send, operation='unfullscreen')
                wait(lambda: (w := desk.window('org.luma.Probe')) and not w['fullscreen']
                     and not w['layout_pending'], 'actual Notes leaves fullscreen before opening Settings')
                record('foreground Notes retains pointer and text input and fullscreen omits the calendar')

                wallpaper.settings_page(desk)
                wallpaper.click(desk, 'clear')
                wait(lambda: not image_path.exists(), 'actual Use Default clears wallpaper')
                wallpaper.key(desk, 'd')
                wait(lambda: items.workspace.model(desk)['desktop_shown'], 'Show Desktop after clearing wallpaper')
                wallpaper.default_pixels(desk, 'calendar-default-again')
                assert wallpaper.background(desk)['id'] == panel_id and current(desk)
                record('clearing the wallpaper keeps the same calendar and its enabled preference')

        run = base/'remote'
        with target.launch(run, home, profile, remote=True, demo=False,
                           extra_env={'LC_ALL': 'zh_CN.UTF-8'}) as (_, session):
            result['core_builds'].append(session['compositor_build']['sha256'])
            with ControlClient(session['runtime']) as control:
                client = RemoteInput(session, run, control)
                try:
                    desk = helpers.Desktop(run, session, control, client)
                    wait(lambda: current(desk), 'calendar survives a same-profile session reopen')
                    today = datetime.fromisoformat(current(desk)['date'])
                    assert current(desk)['heading'] == f'{today.year}年{today.month}月', current(desk)
                    request = client.configure_output(640, 480, 1.25)
                    assert request['status'] == 'accepted'
                    panel = wait(lambda: w if (w := wallpaper.background(desk))
                                 and desk.state()['outputs'][0]['configuration_id'] == request['configuration_id']
                                 and (w['width'], w['height'], w['buffer']['width'], w['buffer']['height']) == (640,480,800,600)
                                 else None, 'calendar fills the verified fractional-scale output')
                    icon = wait(lambda: row if (row := items.row(desk, 'One folder')) and row['x'] < 640 else None,
                                'actual desktop item relayout')
                    assert current(desk)['x'] + current(desk)['width'] <= icon['x']
                    record('authenticated RFB reopens the saved widget and presents it at 640 by 480 and 1.25x',
                           panel=panel['id'], highlight=highlight(desk, 'scaled-calendar'))

                    set_calendar(desk, False, keyboard=True)
                    wait(lambda: not view(desk).get('shown'), 'disabling the calendar hides its widget')
                    assert wallpaper.background(desk)['id'] == panel['id']
                    assert pref.read_text() == '0\n'
                    assert items.row(desk, 'One folder') and items.panel(desk, 'desktop_items')
                    wallpaper.key(desk, 'd')
                    wait(lambda: items.workspace.model(desk)['desktop_shown'], 'expose the remaining desktop')
                    pixels = wallpaper.default_pixels(desk, 'scaled-default-without-calendar')
                    record('the narrow Settings keyboard control removes the calendar while retaining the default wallpaper',
                           pixels=pixels)
                finally:
                    client.close(control)
        for phase in ('native', 'remote'):
            errors = [line for line in (base/phase/'shell.log').read_text().splitlines() if 'DesktopCalendar.qml:' in line]
            assert not errors, errors[:3]
        record('calendar bindings stay valid when the preference clears its page')
        result['passed'] = True
    finally:
        completed = result['passed']
        if target.manifest:
            record_bundle_seal(result, *args.installed_bundle, product, target.manifest)
        (base/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')
        print(base, flush=True)
        if completed and not result['passed']:
            raise AssertionError('the installed bundle changed during verification')


if __name__ == '__main__':
    main()
