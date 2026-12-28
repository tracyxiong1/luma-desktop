"""Exercise installed-launcher pins and the temporary browser alias in isolated HD sessions."""
from contextlib import contextmanager
import json
from pathlib import Path
import runpy
import tempfile

from playwright.sync_api import sync_playwright

from control_client import ControlClient
from desktop_catalog import SESSION_BROWSER_ID
from profile_record import read_private_json, write_private_json
from session_profile import SessionProfile
from validation import wait
from validation_remote import ViewerInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
CHROME = 'google-chrome.desktop'
CHROMIUM = 'chromium.desktop'


@contextmanager
def desktop(browser, base, home, profile, name, executable):
    run = base/name
    args = ['--direct-desktop', '--profile', 'release']
    if executable:
        args += ['--chromium-executable', executable, '--with-chromium']
    with SESSION['launch'](run, home, profile, demo=False, extra_args=args) as (_, session), \
            ControlClient(session['runtime']) as ctl:
        page = browser.new_page(viewport=dict(width=940, height=984), device_scale_factor=2)
        try:
            page.goto((run/'remote-url').read_text().strip())
            page.locator('body[data-state=connected]').wait_for(timeout=25000)
            desk = SESSION['Desktop'](run, session, ctl, ViewerInput(page))
            wait(lambda: desk.state()['outputs'][0]['scale'] == 2, 'the HD viewer is ready')
            yield desk
        finally:
            page.close()


def shell(desk):
    return SESSION['read'](desk.run/'shell-state.json')


def rows(desk):
    return shell(desk).get('dock_applications', [])


def check_pins(desk, pin_file, expected):
    wait(lambda: [row['pin_id'] for row in rows(desk) if row['pinned']] == expected, 'saved Dock order')
    assert read_private_json(pin_file, 4096) == dict(version=1, entries=expected)
    if SESSION_BROWSER_ID not in expected:
        return
    old = next(r for r in rows(desk) if r['pinned'] and r['pin_id'] == SESSION_BROWSER_ID)
    assert old['launch_state'] == 'unavailable' and old['can_pin']
    assert not any(old[k] for k in ('application_id', 'window_ids', 'desktop_id', 'entry_fingerprint',
                                     'desktop_actions', 'file_drop_capability'))


def check_external(desk, target):
    window = wait(lambda: next((w for w in desk.state()['windows'] if w['mapped']
                                and w['pid'] == desk.session['chromium_pid']), None), 'external browser')
    entry = wait(lambda: next((r for r in rows(desk) if window['id'] in r['window_ids']
                               and r.get('pin_candidate_id') == target), None), 'installed launcher offered')
    assert entry['external_browser'] and entry['can_pin'] and entry['pin_candidate_fingerprint']
    assert not any(entry[k] for k in ('desktop_id', 'pin_id', 'entry_fingerprint',
                                       'desktop_actions', 'file_drop_capability', 'pinned'))
    return entry


def toggle_from_menu(desk, entry):
    def menu():
        return next((m for m in shell(desk)['switcher_ui']['window_menus']
                     if m['dock_id'] == entry['id'] and m['visible'] and m['opening']), {})

    def click(action):
        previous = None

        def location():
            nonlocal previous
            state = menu()
            button = state.get(action, {})
            popup = desk.control.request('metrics').get('shell_popup_geometry')
            if popup and button.get('visible') and button.get('in_view'):
                box = button['popup_geometry']
                scale = desk.state()['outputs'][0]['scale']
                current = tuple(round((popup[axis]+box[axis]+box[size]/2)*scale)
                                for axis, size in [('x', 'width'), ('y', 'height')])
                if current == previous:
                    return current
                previous = current
                desk.remote.page.wait_for_timeout(150)
            else:
                previous = None

        hit = wait(location, 'settled Dock '+action)
        desk.send('mousemove', *hit, 'click', 1)

    dock = wait(lambda: next((w for w in desk.state()['windows']
                             if w.get('shell_panel') == 'dock' and w['visible']), None), 'visible Dock')
    button = wait(lambda: next((b for b in shell(desk)['switcher_ui']['dock_buttons']
                  if b['key'] == 'application:'+str(entry['id'])), None), 'Dock button')
    if not entry['pinned']:
        assert not button['pin_grip']['visible']
    desk.send('mousemove', *desk.hit_point(dock, button['geometry']), 'click', 3)
    opening = wait(menu, 'browser Dock menu')['opening']
    click('options_action')
    current = wait(lambda: (m := menu()) and m.get('page') == 'options' and m, 'same popup options')
    assert current['opening'] == opening
    if entry['pinned']:
        assert current['pin_action']['name'] == 'Remove from Dock'
    else:
        assert entry['pin_candidate_name'] in current['pin_action']['name']
    click('pin_action')
    wait(lambda: not menu(), 'pin closes the menu')


def main():
    (ROOT/'.local/verification').mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='browser-dock-identity-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    result = {'passed': False, 'checks': []}

    def record(message):
        result['checks'].append(message)
        print(message, flush=True)

    try:
        with tempfile.TemporaryDirectory() as tmp, sync_playwright() as p:
            home, profile = Path(tmp)/'home', Path(tmp)/'profile'
            home.mkdir(mode=0o700)
            SessionProfile(profile).close()
            pin_file = profile/'config/luma/dock-pins.json'
            pin_file.parent.mkdir(mode=0o700, exist_ok=True)
            legacy = ['org.luma.Files.desktop', SESSION_BROWSER_ID, 'org.luma.Notes.desktop']
            write_private_json(pin_file, dict(version=1, entries=legacy))
            browser = p.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
            with desktop(browser, base, home, profile, 'chrome', '/usr/bin/google-chrome-stable') as desk:
                entry = check_external(desk, CHROME)
                check_pins(desk, pin_file, legacy)
                record('isolated Chrome offers its installed launcher without claiming its window or the legacy pin')
                toggle_from_menu(desk, entry)
                check_pins(desk, pin_file, legacy+[CHROME])
                original = next(r for r in rows(desk) if r['id'] == entry['id'])
                assert original['application_id'] == entry['application_id'] and not original['pin_id']
                assert not original['can_pin'] and not original.get('pin_candidate_id')
                installed = next(r for r in rows(desk) if r['pin_id'] == CHROME)
                assert installed['pinned'] and installed['launch_state'] == 'stopped'
                record('right-click and Options pin only the standard Chrome launcher, leaving the running instance alone')
            with desktop(browser, base, home, profile, 'chromium', '/usr/bin/chromium') as desk:
                check_external(desk, CHROMIUM)
                check_pins(desk, pin_file, legacy+[CHROME])
                record('changing the temporary entry to Chromium preserves Chrome and cannot activate the stale alias')
                desk.request_app(SESSION_BROWSER_ID)
                running = wait(lambda: next((r for r in rows(desk) if r['desktop_id'] == SESSION_BROWSER_ID
                                and r.get('pin_candidate_id') == CHROMIUM and r['window_count']), None),
                               'the separate managed Chromium window owns its running row')
                assert not running['pinned'] and running['pin_id'] == SESSION_BROWSER_ID
                toggle_from_menu(desk, running)
                check_pins(desk, pin_file, legacy+[CHROME, CHROMIUM])
                record('the managed temporary browser offers the installed Chromium launcher, not the legacy pin')
            with desktop(browser, base, home, profile, 'no-alias', None) as desk:
                check_pins(desk, pin_file, legacy+[CHROME, CHROMIUM])
                assert SESSION_BROWSER_ID not in {entry['desktop_id'] for entry in shell(desk)['application_catalog']}
                record('removing the temporary entry preserves every saved position')
                old = next(r for r in rows(desk) if r['pin_id'] == SESSION_BROWSER_ID)
                toggle_from_menu(desk, old)
                check_pins(desk, pin_file, [legacy[0], legacy[2], CHROME, CHROMIUM])
                record('removing the unavailable legacy pin leaves both installed browser pins intact')
            browser.close()
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
