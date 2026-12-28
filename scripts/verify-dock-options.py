"""Check native Dock page navigation and stale confirmation after a direct viewer reconnect."""
import json
from pathlib import Path
import runpy
import tempfile

from playwright.sync_api import sync_playwright

from validation import wait
from validation_dock import open_dock_options
from validation_remote import ViewerInput


ROOT = Path(__file__).resolve().parents[1]
BROWSER = runpy.run_path(str(ROOT/'scripts/verify-browser-dock-identity.py'))


def exercise(desk, base, profile, record):
    def ui():
        return BROWSER['shell'](desk)['switcher_ui']

    def menu():
        return next((m for m in ui()['window_menus'] if m['visible'] and m['native_focused']
                     and m['dock_id'] == entry['id']), {})

    def open_main():
        button = next(b for b in ui()['dock_buttons'] if b['key'] == 'application:'+str(entry['id']))
        dock = next(w for w in desk.state()['windows'] if w.get('shell_panel') == 'dock')
        desk.send('mousemove', *desk.hit_point(dock, button['geometry']), 'click', 3)
        return wait(lambda: m if (m := menu()).get('page') == 'main' and m['items'][0]['focused'] else None,
                    'the running Chrome window in its main menu')

    def capture(name):
        # Leave the input idle for a frame before saving the real viewer for visual review.
        page.wait_for_timeout(500)
        page.screenshot(path=base/(name+'.png'))

    entry = BROWSER['check_external'](desk, BROWSER['CHROME'])
    page = desk.remote.page
    pin_file = profile/'config/luma/dock-pins.json'
    original = pin_file.read_bytes()
    assert not ui()['dock_magnification']
    opened = open_main()
    opening = opened['opening']
    assert not opened['thumbnail_enabled'] and not opened['pin_action']['visible']
    assert all(opened[k]['in_view'] for k in ('options_action', 'window_actions_page'))
    capture('main')
    record('the new direct profile has static icons and a compact context menu')
    options = open_dock_options(desk, menu, opened)
    assert not options['pin_action']['truncated'] and entry['pin_candidate_name'] in options['pin_action']['name']
    capture('options')
    desk.send('key', 'Escape')
    wait(lambda: (m := menu()).get('opening') == opening and m['options_action']['focused']
         and desk.control.request('metrics').get('shell_popup_geometry'),
         'Escape returns to Options with a live popup')
    desk.send('key', 'Up')
    wait(lambda: menu()['window_actions_page']['focused'], 'move to Window actions')
    desk.send('key', 'Return')
    wait(lambda: (m := menu()).get('page') == 'window' and m['opening'] == opening and m['thumbnail_enabled']
         and any(action['focused'] and action['window'] == opened['items'][0]['window']
                 for action in m['state_controls']), 'the same window has a focused command and preview')
    wait(lambda: str((desk.state().get('dock_thumbnail') or {}).get('window')) == opened['items'][0]['window'],
         'the compositor presents the selected window preview after Escape')
    capture('window')
    desk.send('key', 'Left')
    current = wait(lambda: m if (m := menu()).get('opening') == opening and m['window_actions_page']['focused']
                   else None, 'Left returns to Window actions')
    record('the two child pages retain the same opening and return to their own parent controls')
    open_dock_options(desk, menu, current)
    desk.send('keydown', 'Return')
    wait(lambda: menu()['pin_action']['down'], 'Return is held on the pin command')
    page.reload()
    page.locator('body[data-state=connected]').wait_for(timeout=25000)
    desk.remote = ViewerInput(page)
    desk.send('keyup', 'Return')
    wait(lambda: not menu() and not desk.control.request('metrics').get('shell_popup_geometry'),
         'the previous popup retires on disconnect')
    assert BROWSER['check_external'](desk, BROWSER['CHROME'])['window_ids'] == entry['window_ids']
    assert pin_file.read_bytes() == original
    record('reconnecting while holding Return keeps the original window and leaves the pin file intact')
    BROWSER['toggle_from_menu'](desk, entry)
    BROWSER['check_pins'](desk, pin_file, json.loads(original)['entries']+[BROWSER['CHROME']])
    record('fresh pointer input after reconnect keeps the installed launcher exactly once')


def main():
    base = Path(tempfile.mkdtemp(prefix='dock-options-hd-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    result = dict(passed=False, checks=[])

    def record(message):
        result['checks'].append(message)
        print(message, flush=True)

    try:
        with tempfile.TemporaryDirectory() as tmp, sync_playwright() as p:
            home, profile = Path(tmp)/'home', Path(tmp)/'profile'
            home.mkdir(mode=0o700)
            browser = p.chromium.launch(executable_path='/usr/bin/chromium', chromium_sandbox=True)
            with BROWSER['desktop'](browser, base, home, profile, 'chrome', '/usr/bin/google-chrome-stable') as desk:
                exercise(desk, base, profile, record)
            browser.close()
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
