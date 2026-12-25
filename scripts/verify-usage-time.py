#!/usr/bin/env python3
"""Exercise the usage collector and profile controls in a real desktop."""
import argparse
from contextlib import ExitStack, closing, contextmanager
from datetime import date, datetime, timedelta
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import shlex
import signal
import subprocess
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

from capture import capture
from control_client import ControlClient
from session_profile import SessionProfile
from usage_store import UsageStore
from usage_time import Collector, FLUSH_MS, IDLE_LIMIT_MS, foreground
from validation import path_identity, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
HELPERS = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
LOCK = runpy.run_path(str(ROOT/'scripts/verify-session-lock.py'))
SETTINGS = 'org.luma.Settings.desktop'
FILES = 'org.luma.Files.desktop'


def store_cases(base, record, *, reminders=False, launch_limits=False):
    state = base/'storage-check'
    reader = UsageStore(state)
    collector_store = UsageStore(state)
    try:
        assert reader.mode() == (False, 0)
        reader.enable(True)
        collector = Collector(collector_store)
        assert collector.read_consent()
        midnight = int(datetime.combine(date.today(), datetime.min.time()).timestamp() * 1000)
        app = (FILES, 'Files')
        collector.sample(app, 1000, midnight - 300)
        collector.sample(app, 1600, midnight + 300)
        collector.sample(app, 2100, midnight + 7200)
        collector.flush(2100)
        today, last_week = reader.report(1), reader.report(7)
        assert today[0]['milliseconds'] == 300 and last_week[0]['milliseconds'] == 600
        record('continuous samples split at local midnight and a wall clock jump adds no time')

        generation = reader.mode()[1]
        late = [(date.today().isoformat(), FILES, 'Files', 345)]
        reader.clear()
        collector_store.record(generation, late)
        assert not reader.report(7)
        generation = reader.mode()[1]
        reader.enable(False)
        reader.enable(True)
        collector_store.record(generation, late)
        assert not reader.report(7)
        record('independent connections cannot restore cleared or pre-disable samples')

        old = (date.today() - timedelta(days=31)).isoformat()
        collector_store.record(reader.mode()[1], [(old, FILES, 'Files', 1000), *late])
        reader.prune(date.today())
        assert collector_store.db.execute('SELECT day FROM durations').fetchall() == [(date.today().isoformat(),)]
        record('retention removes old persisted days and leaves the current day')

        reader.clear()
        assert collector.read_consent()
        reply = {'status': 'accepted', 'foreground': {'id': FILES, 'name': 'Files'}}
        control = SimpleNamespace(request=lambda command: reply)
        assert foreground(control) == app
        for tick, age in ((10000, None), (10500, IDLE_LIMIT_MS - 1000), (11000, IDLE_LIMIT_MS - 500),
                          (11500, IDLE_LIMIT_MS), (21500, 0), (22000, 500)):
            reply['idle_ms'] = age
            collector.sample(foreground(control), tick, midnight + tick)
        collector.flush(22000)
        assert reader.report(1)[0]['milliseconds'] == 1000
        record('the five-minute boundary drops idle samples and the next real session activity starts a new interval')
        if reminders:
            today = date.today()
            tomorrow = today + timedelta(days=1)
            generation = reader.mode()[1]
            reader.set_reminder(FILES, 1)
            collector_store.record(generation, [(today.isoformat(), FILES, 'Files', 60000)])
            assert collector_store.claim_reminder(generation, today) == (FILES, 'Files', 1)
            assert reader.claim_reminder(generation, today) is None
            collector_store.record(generation, [(tomorrow.isoformat(), FILES, 'Files', 60000)])
            reader.enable(False)
            assert collector_store.claim_reminder(generation, tomorrow) is None
            reader.enable(True)
            assert reader.claim_reminder(reader.mode()[1], tomorrow) == (FILES, 'Files', 1)
            assert collector_store.claim_reminder(reader.mode()[1], today) is None
            record('a reminder is claimed once across connections and respects date rollover, clock rollback and consent')
        if launch_limits:
            today = date.today()
            tomorrow = today + timedelta(days=1)
            reader.clear()
            generation = reader.mode()[1]
            collector_store.record(generation, [(today.isoformat(), FILES, 'Files', 59999),
                                                (today.isoformat(), SETTINGS, 'System Settings', 60000)])
            reader.set_launch_limit(FILES, 1)
            assert not collector_store.launch_blocked(FILES, today)
            collector_store.record(generation, [(today.isoformat(), FILES, 'Files', 1)])
            assert reader.launch_blocked(FILES, today)
            assert not reader.launch_blocked(FILES, tomorrow)
            reader.enable(False)
            assert not collector_store.launch_blocked(FILES, today)
            reader.enable(True)
            assert collector_store.launch_blocked(FILES, today)
            # Simulate the original version-one profile with an existing limit.
            with reader.db:
                reader.db.execute('ALTER TABLE usage_launch_limits DROP COLUMN grace_started')
            with closing(UsageStore(state)) as upgraded:
                assert upgraded.launch_limits()[FILES]['minutes'] == 1 and upgraded.launch_blocked(FILES)
            record('an existing profile keeps its launch rule and recorded duration after migration')
            noon = datetime.combine(today, datetime.min.time()).replace(hour=12).timestamp()
            with patch('usage_store.time.time', return_value=noon) as clock:
                reader.allow_launch_briefly(FILES)
                clock.return_value += 899
                with closing(UsageStore(state)) as reopened:
                    assert reopened.launch_limits()[FILES]['temporary'] and not reopened.launch_blocked(FILES)
                    reopened.allow_launch_briefly(FILES)
                clock.return_value += 1
                assert reader.launch_blocked(FILES)
                clock.return_value = datetime.combine(tomorrow, datetime.min.time()).timestamp() - 10
                reader.allow_launch_briefly(FILES)
                assert not reader.launch_blocked(FILES)
                clock.return_value += 10
                assert not reader.launch_limits()[FILES]['exception']
            record('a brief launch pass survives reopen without renewal and expires at 15 minutes or midnight')
            reader.set_launch_exception(FILES, True, today)
            collector_store.record(reader.mode()[1], [(tomorrow.isoformat(), FILES, 'Files', 60000)])
            with closing(UsageStore(state)) as reopened:
                assert reopened.launch_limits(today)[FILES]['exception']
                assert not reopened.launch_blocked(FILES, today)
                assert not reopened.launch_limits(tomorrow)[FILES]['exception']
                assert reopened.launch_blocked(FILES, tomorrow)
                reopened.set_launch_exception(FILES, False, today)
            assert not reader.launch_limits(today)[FILES]['exception'] and reader.launch_blocked(FILES, today)
            try:
                reader.set_launch_limit(SETTINGS, 1)
            except ValueError:
                pass
            else:
                raise AssertionError('Settings must remain available for recovery')
            reader.set_launch_limit(FILES, 0)
            assert not collector_store.launch_limits()
            record('a daily launch limit respects the exact threshold, consent, date rollover, and the Settings recovery path')
    finally:
        collector_store.close()
        reader.close()


@contextmanager
def desktop(run, home, profile, *, remote, options, launch, product, bundle, environment):
    with launch(run, home, profile, demo=False, remote=remote,
                extra_args=options, extra_env=environment) as (proc, session):
        if bundle is not None:
            assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product
            assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                product / 'target' / bundle['profile'] / 'luma-compositor')
        with ControlClient(session['runtime']) as control:
            input_device = RemoteInput(session, run, control) if remote else None
            try:
                yield HELPERS['Desktop'](run, session, control, input_device)
            finally:
                if input_device:
                    input_device.close(control)
    assert proc.returncode == 0


def settings_ui(desk):
    return HELPERS['read'](desk.run/'display-settings.json').get('ui', {})


def current_usage(desk):
    return settings_ui(desk).get('usage', {})


def observed_app(desk, identity):
    return wait(lambda: (value if (value := foreground(desk.control)) and value[0] == identity else None),
                f'actual foreground {identity}')


def settings_page(desk):
    desk.open_app('System Settings', 'org.luma.Settings')
    observed_app(desk, SETTINGS)
    if settings_ui(desk).get('section') != 'usage':
        desk.control_click('display-settings.json', 'org.luma.Settings', 'usage_navigation')
    wait(lambda: current_usage(desk).get('ready') and
         settings_ui(desk).get('section') == 'usage',
         'actual Usage Time settings page')


def settings_click(desk, key):
    def target():
        ui = settings_ui(desk)
        if ui.get('section') == 'usage':
            return ui.get('usage', {}).get(key)

    desk.click_settled('org.luma.Settings', target, f'actual Usage Time {key} control')


def durations(store):
    return {row['id']: row['milliseconds'] for row in store.report(7)}


def settle():
    time.sleep(FLUSH_MS / 1000 + 1)


def first_session(desk, store, locker, record):
    settings_page(desk)
    assert not current_usage(desk)['tracking'] and not durations(store)
    time.sleep(1.2)
    assert not durations(store)
    record('real settings show recording off by default, including while an app has focus')

    settings_click(desk, 'track')
    wait(lambda: store.mode()[0] and current_usage(desk)['tracking'], 'explicit real recording opt-in')
    wait(lambda: durations(store).get(SETTINGS, 0) >= 1000, 'foreground Settings time is persisted')
    desk.open_app('Files', 'org.luma.Files')
    observed_app(desk, FILES)
    wait(lambda: durations(store).get(FILES, 0) >= 1000, 'foreground Files time is persisted')
    assert set(durations(store)) == {SETTINGS, FILES}
    record('the actual Launcher apps accumulate durations under two distinct verified desktop IDs')

    assert desk.control.request('usage_foreground')['idle_ms'] is not None
    wait(lambda: foreground(desk.control, idle_limit_ms=1200) is None,
         'the real idle age crosses the validation cutoff while Files stays in front')
    assert desk.window('org.luma.Files')['active']
    desk.send('key', 'Shift_L')
    wait(lambda: foreground(desk.control, idle_limit_ms=1200) == (FILES, 'Files'),
         'accepted input resumes foreground observation for the same window', 4)
    record('a real inactive foreground window reaches the idle cutoff and a fresh key resets its activity age')

    def launcher_button():
        return HELPERS['read'](desk.run/'shell-state.json').get('switcher_ui', {}).get('buttons', {}).get('launcher')

    dock = wait(lambda: next((w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock'
                             and w.get('visible')), None), 'real Dock')
    desk.click(dock, wait(launcher_button, 'Launcher entry'))
    wait(lambda: HELPERS['read'](desk.run/'shell-state.json').get('catalog_popup_visible')
         and foreground(desk.control) is None, 'a Shell popup stops application attribution')
    settle()
    paused = durations(store)
    time.sleep(1.2)
    assert durations(store) == paused
    desk.send('key', 'Escape')
    observed_app(desk, FILES)
    record('using the Launcher pauses counting for the previously focused application')

    desk.send('keydown', 'Super_L', 'key', 'l', 'keyup', 'Super_L')
    metric = lambda: desk.control.request('metrics')['session_lock']
    wait(lambda: metric() == 'locked', 'actual session locks')
    assert foreground(desk.control) is None
    settle()
    paused = durations(store)
    settle()
    assert durations(store) == paused
    (locker/'draw').touch()
    wait((locker/'keyboard').exists, 'lock fixture has keyboard focus')
    desk.send('key', 'a', 'Return')
    wait(lambda: metric() == 'unlocked', 'actual session unlocks')
    observed_app(desk, FILES)
    wait(lambda: durations(store)[FILES] > paused[FILES], 'unlocked foreground usage resumes')
    record('real lock and unlock pause and resume the same application without charging locked time')


def usage_list_navigation(desk, store, record, accessibility, atspi_result):
    day = date.today().isoformat()
    fixture = [(day, f'org.luma.UsageFixture{index:02}.desktop', f'Fixture app {index:02}', (index + 1) * 10)
               for index in range(24)]
    store.record(store.mode()[1], fixture)
    wait(lambda: current_usage(desk).get('listCount') == 26, 'the actual usage page loads all recorded applications')
    wait(lambda: current_usage(desk)['period']['focused'], 'the period selector has keyboard focus')
    desk.send('key', 'Tab')
    wait(lambda: current_usage(desk)['applications']['focused'], 'Tab reaches the usage application list')
    desk.send('key', 'Home')
    wait(lambda: current_usage(desk)['selectedIndex'] == 0, 'Home reaches the first usage row')

    last_id, previous_id = fixture[0][1], fixture[1][1]

    def selected_in_view(identity, index=None):
        view = current_usage(desk)
        row, bounds = view['selectedRow'], view['applications']
        return (bounds['focused'] and view['selectedApplication'] == identity
                and (index is None or view['selectedIndex'] == index)
                and row.get('height', 0) > 0
                and row['y'] >= bounds['y'] - 2
                and row['y'] + row['height'] <= bounds['y'] + bounds['height'] + 2)

    desk.send('key', 'End')
    wait(lambda: selected_in_view(last_id, 25), 'End scrolls the last usage row into view')
    if accessibility:
        atspi_result['list'] = accessibility.node('Applications by usage', 'list', focused=True)
        atspi_result['last'] = accessibility.node('Fixture app 00, 0 s', 'list item', selected=True)
    desk.send('key', 'Up')
    wait(lambda: selected_in_view(previous_id, 24), 'Up reaches the previous application')
    desk.send('key', 'Down')
    wait(lambda: selected_in_view(last_id, 25), 'Down returns to the last application')
    if accessibility:
        cursor = max((event['sequence'] for event in accessibility.request('events')), default=0)
        assert accessibility.request('subscribe_announcements')
        row = accessibility.press('Fixture app 01, 0 s', 'list item')
        wait(lambda: selected_in_view(previous_id, 24), 'AT-SPI activates the visible application')
        atspi_result['activated'] = accessibility.node('Fixture app 01, 0 s', 'list item', selected=True)
        assert row['path'] == atspi_result['activated']['path']
        desk.send('key', 'Down')
        wait(lambda: selected_in_view(last_id, 25), 'keyboard returns to the last row after AT-SPI selection')
        atspi_result['announcements'] = wait(
            lambda: [event for event in accessibility.request('events', after=cursor)
                     if event['member'] == 'Announcement'
                     and 'Fixture app 01, 0 s' in event['args']],
            'the selected application and duration are announced through AT-SPI')
        record('AT-SPI exposes the focused usage list and announces an application selected with its press action')
    _, app, label, _ = fixture[0]
    store.record(store.mode()[1], [(day, app, label, 600000)])
    wait(lambda: selected_in_view(last_id, 0), 'a live ranking change keeps the same focused application visible')
    if accessibility:
        atspi_result['ranked_first'] = accessibility.node('Fixture app 00, 10 min 0 s', 'list item', selected=True)
        record('the same selected application exposes its updated duration through AT-SPI after reordering')
    desk.send('key', 'Tab')
    wait(lambda: current_usage(desk)['clear']['focused'], 'Tab leaves the read-only usage list')
    record('keyboard navigation exposes all usage rows and keeps the same app selected across an actual ranking change')


def tab_to_usage_control(desk, key, steps):
    for _ in range(steps):
        if current_usage(desk)[key]['focused']:
            return
        before = settings_ui(desk).get('focus_item')
        desk.send('key', 'Tab')
        wait(lambda: settings_ui(desk).get('focus_item') != before, 'real Tab changes Settings focus')
    assert current_usage(desk)[key]['focused'], f'Tab did not reach {key}'


def find_usage_page(desk):
    # The compositor may announce the foreground application before
    # Qt has delivered focus to the actual Settings window.
    wait(lambda: settings_ui(desk).get('focus_item'), 'Settings has an active keyboard target')
    desk.send('key', 'ctrl+f')
    wait(lambda: settings_ui(desk).get('finder', {}).get('field', {}).get('focused'), 'the actual Settings search is focused')
    desk.send('type', '--clearmodifiers', '--', 'Usage Time')
    wait(lambda: settings_ui(desk)['finder'].get('names') == ['Usage Time'], 'the actual Usage Time search result')
    desk.send('key', 'Return')
    wait(lambda: settings_ui(desk).get('section') == 'usage' and current_usage(desk)['track']['focused'],
         'the search opens Usage Time and focuses recording consent')


def select_usage_application(desk, identity, *, compact=False):
    if compact:
        find_usage_page(desk)
        tab_to_usage_control(desk, 'applications', 8)
    else:
        settings_click(desk, 'period')
        wait(lambda: current_usage(desk)['periodOpen'], 'period menu opens')
        desk.send('key', 'Escape')
        wait(lambda: not current_usage(desk)['periodOpen'] and current_usage(desk)['period']['focused'],
             'the period field retains focus when its popup closes')
        desk.send('key', 'Tab')
    desk.send('key', 'Home')
    wait(lambda: current_usage(desk)['applications']['focused'] and current_usage(desk)['selectedIndex'] == 0,
         'the application list is focused at its first row')
    for _ in range(3):
        if current_usage(desk)['selectedApplication'] == identity:
            break
        index = current_usage(desk)['selectedIndex']
        desk.send('key', 'Down')
        wait(lambda: current_usage(desk)['selectedIndex'] != index, 'the next application is selected')
    assert current_usage(desk)['selectedApplication'] == identity


def type_usage_minutes(desk, editor, save):
    def draft_ready(enabled):
        view = current_usage(desk)
        return view[editor]['focused'] and view[save]['enabled'] == enabled

    desk.send('key', 'ctrl+a', '1', '2')
    wait(lambda: draft_ready(True), 'typing minutes enables Save without leaving the editor')
    desk.send('key', 'ctrl+a', 'BackSpace')
    wait(lambda: draft_ready(False), 'empty minutes disable Save while the editor stays focused')
    desk.send('key', '1')
    wait(lambda: draft_ready(True), 'the replacement minute is ready to save')


def usage_reminder(desk, store, record):
    select_usage_application(desk, FILES)
    desk.send('key', 'Tab')
    wait(lambda: current_usage(desk)['clear']['focused'], 'Clear follows the list')
    desk.send('key', 'Tab')
    wait(lambda: current_usage(desk)['reminderMinutes']['focused'], 'daily reminder input follows Clear')
    type_usage_minutes(desk, 'reminderMinutes', 'saveReminder')
    assert FILES not in store.reminders()
    settings_click(desk, 'saveReminder')
    wait(lambda: current_usage(desk)['savedReminder'] == 1 and store.reminders().get(FILES, {}).get('minutes') == 1,
         'one minute is persisted for the selected application')
    record('typing and clearing reminder minutes update Save before the pointer persists the one-minute reminder')

    today = date.today().isoformat()
    total = next(row['milliseconds'] for row in store.report(1) if row['id'] == FILES)
    assert total < 55000
    store.record(store.mode()[1], [(today, FILES, 'Files', 55000 - total)])
    assert not store.reminders()[FILES]['notified_on']
    desk.open_app('Files', 'org.luma.Files')
    observed_app(desk, FILES)
    Accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
    accessibility = Accessibility(desk.session, desk.run)
    try:
        accessibility.node('Daily usage reminder', 'label')
        accessibility.node('1 min of foreground use for Files.', 'label')
        assert store.reminders()[FILES]['notified_on'] == today
        assert durations(store)[FILES] >= 60000
        wait(lambda: not any(w['visible'] and w.get('shell_panel') == 'notification' for w in desk.state()['windows']),
             'the real reminder banner expires')
        settle()
        assert not any(w['visible'] and w.get('shell_panel') == 'notification' for w in desk.state()['windows'])
    finally:
        accessibility.close()
    record('real foreground time crosses the saved threshold and displays a single session notification')
    settings_page(desk)


def usage_launch_limit(desk, store, record, *, compact=False):
    def check_contained(*keys):
        if not compact:
            return

        def ready():
            view = settings_ui(desk)
            viewport = view['viewport']
            return all((box := view['usage'][key])['visible'] and box['width'] > 0 and box['height'] > 0
                       and viewport['x'] <= box['x'] and box['x']+box['width'] <= viewport['x']+viewport['width']
                       and viewport['y'] <= box['y'] and box['y']+box['height'] <= viewport['y']+viewport['height']
                       for key in keys)

        wait(ready, 'the compact viewport contains ' + ', '.join(keys))

    def request_blocked_launch():
        desk.request_app(FILES)
        wait(lambda: HELPERS['read'](desk.run/'shell-state.json').get('switcher_ui', {}).get('catalog_actions', {})
             .get('error', '').startswith('Daily launch limit reached.'), 'the real Launcher explains the denied launch')

    select_usage_application(desk, FILES, compact=compact)
    check_contained('selectedRow')
    tab_to_usage_control(desk, 'launchLimitMinutes', 4)
    check_contained('launchLimitMinutes')
    type_usage_minutes(desk, 'launchLimitMinutes', 'saveLaunchLimit')
    assert FILES not in store.launch_limits()
    if compact:
        desk.send('key', 'Tab')
        wait(lambda: current_usage(desk)['saveLaunchLimit']['focused'], 'daily launch limit Save is focused')
        check_contained('launchLimitMinutes', 'saveLaunchLimit')
        check_contained('launchLimitFields')
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'usage-limit-narrow.png',
                desk.session['host_window'])
        identity = desk.window('org.luma.Settings')['id']
        resize_usage_window(desk, 320, 240, identity, compact=True)
        assert current_usage(desk)['saveLaunchLimit']['focused']
        check_contained('launchLimitMinutes', 'saveLaunchLimit')
        record('shortening the compact output keeps both the edited limit and its focused Save visible')
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'usage-limit-compact.png',
                desk.session['host_window'])
        desk.send('key', 'space')
    else:
        settings_click(desk, 'saveLaunchLimit')
    wait(lambda: current_usage(desk)['savedLaunchLimit'] == 1 and
         store.launch_limits().get(FILES, {}).get('minutes') == 1, 'one-minute launch limit persists')
    record('typing and clearing limit minutes update Save, and explicit activation persists the one-minute limit')

    today = date.today().isoformat()
    total = next(row['milliseconds'] for row in store.report(1) if row['id'] == FILES)
    assert not store.launch_blocked(FILES) and not desk.window('org.luma.Files')
    store.record(store.mode()[1], [(today, FILES, 'Files', 60000 - total)])
    wait(lambda: store.launch_blocked(FILES) and current_usage(desk)['allowLaunchToday']['visible'],
         'the same profile reaches the saved limit')
    request_blocked_launch()
    assert not desk.window('org.luma.Files')
    record('a real Launcher activation at the limit is denied with the Usage Time recovery message')

    desk.send('key', 'Escape')
    observed_app(desk, SETTINGS)
    select_usage_application(desk, FILES, compact=compact)
    check_contained('selectedRow')
    tab_to_usage_control(desk, 'allowLaunchToday', 5)
    tab_to_usage_control(desk, 'allowLaunchBriefly', 1)
    check_contained('allowLaunchBriefly')
    desk.send('key', 'space')
    wait(lambda: store.launch_limits()[FILES]['temporary'] and not store.launch_blocked(FILES)
         and current_usage(desk)['endLaunchException']['focused'], 'temporary launch pass is active')
    check_contained('endLaunchException')
    desk.send('key', 'space')
    wait(lambda: store.launch_blocked(FILES) and current_usage(desk)['allowLaunchToday']['focused'],
         'revoking the temporary pass restores the launch limit')
    record('a keyboard user can grant and revoke 15 minutes before choosing an all-day exception')
    check_contained('allowLaunchToday')
    desk.send('key', 'space')
    wait(lambda: not store.launch_blocked(FILES) and current_usage(desk)['endLaunchException']['focused'],
         'granting today’s exception focuses the real revoke control')
    check_contained('endLaunchException')
    opened = desk.open_app('Files', 'org.luma.Files')
    observed_app(desk, FILES)
    record('a real same-day exception restores Files launch without reducing the stored usage total')
    assert next(row['milliseconds'] for row in store.report(1) if row['id'] == FILES) >= 60000
    settings_page(desk)

    select_usage_application(desk, FILES, compact=compact)
    check_contained('selectedRow')
    tab_to_usage_control(desk, 'endLaunchException', 5)
    check_contained('endLaunchException')
    desk.send('key', 'space')
    wait(lambda: store.launch_blocked(FILES) and current_usage(desk)['allowLaunchToday']['focused'],
         'revoking today’s exception restores the same limit and focuses Allow launches today')
    assert store.launch_limits()[FILES]['minutes'] == 1
    request_blocked_launch()
    assert desk.window('org.luma.Files')['id'] == opened['id']
    desk.send('key', 'Escape')
    observed_app(desk, SETTINGS)
    record('ending the exception restores denial of managed launch and leaves the existing Files window intact')


def resize_usage_window(desk, width, height, identity, *, compact):
    subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), str(width), str(height)],
                   env=desk.env, check=True, timeout=5)

    def ready():
        output = desk.state()['outputs'][0]
        window = desk.window('org.luma.Settings')
        view = settings_ui(desk)
        area = output['work_area']
        return ((output['width'], output['height']) == (width, height) and window and window['id'] == identity
                and view.get('compact_width') is compact and view.get('section') == 'usage'
                and window['width'] <= area['width'] and window['height'] <= area['height']
                and view['window_height'] == window['height']
                and tuple(window['buffer'][axis] for axis in ('width','height')) == (window['width'],window['height']))

    wait(ready, 'the same Settings window presents its new Usage Time layout')


def second_session(desk, store, before, record, *, atspi_result=None, reminders=False,
                   launch_limits=False, compact=False):
    settings_page(desk)
    assert current_usage(desk)['tracking'] and durations(store)[FILES] == before[FILES]
    assert current_usage(desk)['total'] >= sum(before.values())
    settings_click(desk, 'period')
    wait(lambda: current_usage(desk).get('periodOpen'), 'the real period menu is open before keyboard selection')
    desk.send('key', 'End', 'Return')
    wait(lambda: current_usage(desk).get('days') == 7, 'visible weekly period selection')
    time.sleep(.25)
    capture(desk.session['display'], desk.session['xauthority'], desk.run/'usage-time.png',
            desk.session['host_window'])
    record('the same profile restores consent and application totals and exposes the seven-day view')
    with ExitStack() as stack:
        accessibility = None
        if atspi_result is not None:
            Accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
            accessibility = Accessibility(desk.session, desk.run)
            stack.callback(accessibility.close)
            window = desk.window('org.luma.Settings')
            atspi_result['registration'] = wait(lambda: accessibility.request('retarget', pid=window['pid']),
                                                'the real Settings process registers with AT-SPI')
        usage_list_navigation(desk, store, record, accessibility, atspi_result)
    if reminders:
        usage_reminder(desk, store, record)
    if launch_limits:
        if compact:
            output = desk.state()['outputs'][0]
            identity = desk.window('org.luma.Settings')['id']
            resize_usage_window(desk, 320, 360, identity, compact=True)
        usage_launch_limit(desk, store, record, compact=compact)
        if compact:
            resize_usage_window(desk, output['width'], output['height'], identity, compact=False)
            record('compact Usage Time exposes the full controls and preserves the same window when widened')

    if compact:
        find_usage_page(desk)
        desk.send('key', 'space')
    else:
        settings_click(desk, 'track')
    wait(lambda: not store.mode()[0] and not current_usage(desk)['tracking'], 'recording disabled')
    disabled = durations(store)
    settle()
    assert durations(store) == disabled
    settings_click(desk, 'clear')
    wait(lambda: current_usage(desk)['confirming'], 'clear requires a second real confirmation')
    assert durations(store) == disabled
    settings_click(desk, 'confirm')
    wait(lambda: not durations(store) and current_usage(desk)['total'] == 0, 'all usage records cleared')
    settle()
    assert not durations(store)
    record('disable preserves saved readings and confirmed clear removes the history without replay')
    if reminders:
        assert store.reminders()[FILES]['minutes'] == 1
        record('clearing the measured history preserves the separate daily reminder rule')
    if launch_limits:
        assert store.launch_limits()[FILES]['minutes'] == 1 and not store.launch_blocked(FILES)
        record('clearing the measured history preserves the separate daily launch limit')


def fresh_session(desk, profile, original, record):
    settings_page(desk)
    separate = UsageStore(profile/'state')
    try:
        assert not current_usage(desk)['tracking'] and not durations(separate) and durations(original)
        record('an independent profile starts with its own disabled consent and no exposure of the first profile')
        pid = desk.session['usage_time_pid']
        assert pid and pid != desk.session['compositor_pid'] and os.getpgid(pid) == pid
        handle = os.pidfd_open(pid)
        try:
            shell_args = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
            assert b'scripts/usage_time.py' in shell_args
            signal.pidfd_send_signal(handle, signal.SIGKILL)
        finally:
            os.close(handle)
        wait(lambda: HELPERS['read'](desk.run/'session.json').get('usage_time_pid') is None
             and not current_usage(desk).get('ready'), 'usage service retired from actual live session')
        observed_app(desk, SETTINGS)
        assert desk.state()['outputs'] and desk.window('org.luma.Settings')
        record('collector failure is reported while the existing Settings and compositor keep working')
    finally:
        separate.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--atspi-list', action='store_true', help='check the real accessible usage list')
    scenario = parser.add_mutually_exclusive_group()
    scenario.add_argument('--reminders', action='store_true', help='verify a daily usage reminder in the real desktop')
    scenario.add_argument('--launch-limits', action='store_true', help='verify a daily launch limit in the real desktop')
    parser.add_argument('--compact', action='store_true', help='verify the launch-limit controls at 320×360 and 320×240')
    args = parser.parse_args()
    if args.compact and not args.launch_limits:
        parser.error('--compact requires --launch-limits')
    base = Path(tempfile.mkdtemp(prefix='usage-time-', dir=ROOT/'.local/verification'))
    home, profile, locker = base/'home', base/'profile', base/'lock-commands'
    home.mkdir(mode=0o700)
    locker.mkdir(mode=0o700)
    SessionProfile(profile).close()
    binary, _ = LOCK['build_fixture'](base)
    wrapper = base/'locker'
    wrapper.write_text('#!/bin/sh\nexec ' + shlex.join([str(binary), str(locker)]) + '\n')
    wrapper.chmod(0o700)
    sources = (
        'scripts/usage_time.py', 'scripts/usage_store.py', 'scripts/run-session.py',
        'settings/UsageTime.qml', 'settings/usage_settings.py', 'settings/main.py', 'settings/Displays.qml',
        'crates/luma-compositor/src/control.rs', 'crates/luma-compositor/src/input.rs',
        'crates/luma-compositor/src/state.rs', 'crates/luma-compositor/src/session_lock.rs',
        'crates/luma-compositor/src/remote_text_input.rs', 'tests/clients/session-lock.c')
    result = dict(passed=False, remote=args.remote_input, checks=[],
                  source_sha256={str(Path(__file__).relative_to(ROOT)): sha256(Path(__file__).read_bytes()).hexdigest()})
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    reference = [path_identity(path) for path in refs]

    def record(check):
        result['checks'].append(check)
        print(check, flush=True)

    store = None
    try:
        product, bundle, launch = ROOT, None, HELPERS['launch']
        flags = ['--with-usage-time', '--session-locker', wrapper]
        if args.installed_bundle:
            product, bundle, launch = HELPERS['installed_launch'](*args.installed_bundle)
            result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile', 'payload')}
            flags.extend(['--profile', bundle['profile']])
        result['source_sha256'].update({name: sha256((product/name).read_bytes()).hexdigest() for name in sources})
        if args.launch_limits:
            for name in ('scripts/application_service.py', 'shell/Shell.qml'):
                result['source_sha256'][name] = sha256((product/name).read_bytes()).hexdigest()
        if args.atspi_list or args.reminders:
            if args.atspi_list:
                result['atspi'] = {}
            for name in ('scripts/verify-shell-accessibility.py', 'tests/clients/atspi_probe.py'):
                result['source_sha256'][name] = sha256((ROOT/name).read_bytes()).hexdigest()
        environment = {'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'} if args.atspi_list or args.reminders else None
        open_desktop = partial(desktop, remote=args.remote_input, options=flags,
                               launch=launch, product=product, bundle=bundle, environment=environment)
        store_cases(base, record, reminders=args.reminders, launch_limits=args.launch_limits)
        with open_desktop(base/'live', home, profile) as desk:
            result['compositor_sha256'] = desk.session['compositor_build']['sha256']
            store = UsageStore(profile/'state')
            first_session(desk, store, locker, record)
        before = durations(store)
        independent = base/'independent-profile'
        SessionProfile(independent).close()
        with open_desktop(base/'independent', home, independent) as desk:
            assert desk.session['compositor_build']['sha256'] == result['compositor_sha256']
            fresh_session(desk, independent, store, record)
        with open_desktop(base/'reopen', home, profile) as desk:
            assert desk.session['compositor_build']['sha256'] == result['compositor_sha256']
            second_session(desk, store, before, record, atspi_result=result.get('atspi'),
                           reminders=args.reminders, launch_limits=args.launch_limits, compact=args.compact)
        assert [path_identity(path) for path in refs] == reference
        record('all three actual isolated sessions retire with the reference display untouched')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        if store is not None:
            store.close()
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
