#!/usr/bin/env python3
"""Exercise Command shortcuts through a disposable viewer, Notes and Linux Chromium."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import runpy
import tempfile

from validation import wait
from validation_apps import ROOT, SESSION, desktop, executable, foreground, launch


NOTES = runpy.run_path(str(ROOT/'scripts/verify-notes-recovery.py'))
TEXT = 'May report'
PAGE = '''<!doctype html><meta charset=utf-8><title>Dispatch</title>
<style>body{margin:70px;font:22px sans-serif;color:#24394b}
input{width:70%;font:24px monospace;padding:10px}</style>
<h2>Orbit</h2><p>Dispatch note · 16:00</p><input id=field autofocus value="May report">
<script>
const f=document.getElementById('field');
const navigation = performance.getEntriesByType('navigation')[0].type;
function report() {
    document.title = [f.value, f.selectionStart, f.selectionEnd, document.hasFocus(), navigation].join('|');
}
for (const name of ['input', 'keydown', 'keyup', 'blur', 'focus', 'select'])
    f.addEventListener(name, report);
for (const name of ['blur', 'focus']) window.addEventListener(name, report);
f.select();
report();
</script>'''


def sources():
    paths = [Path(__file__).resolve(), ROOT/'scripts/validation_apps.py', ROOT/'shell/TopPanel.qml',
             ROOT/'shell/Shell.qml', ROOT/'shell/Probe.qml', ROOT/'remote/viewer.js',
             ROOT/'remote/text-input.js', ROOT/'shell/main.py', ROOT/'shell/menu_label.py', ROOT/'settings/Displays.qml',
             ROOT/'target/release/luma-compositor']
    return {str(path.relative_to(ROOT)): sha256(path.read_bytes()).hexdigest() for path in paths}


def registered_browser(snapshot, launched):
    # A mapped Chromium can still belong to a provisional application. Keep
    # the original window and process, but join its current group to the Dock
    # in one Shell snapshot after the session registers the launch.
    current = next((w for w in snapshot['state']['windows'] if w['id'] == launched['id']), None)
    if not current or not launched['pid'] or current['pid'] != launched['pid']:
        return None
    if current['app_id'] != launched['app_id'] or current['application'] is None:
        return None
    generation = launched.get('launch_instance_generation')
    if generation is not None and current.get('launch_instance_generation') != generation:
        return None
    icon = next((row for row in snapshot['dock_applications']
                 if row.get('application_id') == current['application'] and row.get('has_icon')), None)
    if icon and icon.get('desktop_id') == 'chromium.desktop':
        return current, icon
    return None


def exercise(desk, page, out, result):
    key = page.keyboard
    press = key.press

    def shell():
        return SESSION['read'](desk.run/'shell-state.json')

    def check(name):
        def idle():
            metrics = desk.control.request('metrics')
            system, gate = metrics['system_keys'], metrics['ime_gate']
            return not (system['physical_keys'] or system['consumed_keys'] or system['pending_prefix']
                        or system['passthrough'] or system['gesture'] or gate['intercepted_chords']
                        or gate['pending_keys'] or gate['suppressed_keys'])

        wait(idle, 'physical and projected keys have drained')
        result['checks'].append(name)
        print(name, flush=True)

    def capture(name):
        page.wait_for_timeout(500)
        assert page.locator('body').get_attribute('data-state') == 'connected'
        image = out/(name+'.png')
        page.screenshot(path=image)
        result['images'][image.name] = sha256(image.read_bytes()).hexdigest()

    def document(value):
        NOTES['note_state'](desk.run, note, value, dirty=bool(value))

    def focused():
        return (not desk.state()['dock_keyboard']['active'] and foreground(desk, lambda w: w['id'] == note['id'])
                and NOTES['diagnostic'](desk.run, note)[1].get('focused'))

    def search(query):
        current = shell()
        return (current.get('catalog_popup_visible') and current.get('catalog_query') == query
                and current.get('switcher_ui', {}).get('catalog_actions', {}).get('search_focused'))

    def dock_icon():
        return next((d['geometry'] for d in shell()['switcher_ui']['dock_buttons']
                     if d.get('desktop_id') == NOTES['DESKTOP']), None)

    note = desk.open_app('Luma Notes', NOTES['APP'], desktop_id=NOTES['DESKTOP'])
    wait(focused, 'Notes is ready')
    key.type(TEXT)
    document(TEXT)
    press('Meta+a')
    wait(lambda: NOTES['diagnostic'](desk.run, note)[1]['selection'] == [0, len(TEXT)], 'selected note')
    capture('note')
    # Start over the document, away from the reveal strip. Both press orders
    # must leave the selected text, clipboard and focused window alone.
    desk.send('mousemove', 660, 440)
    preference = desk.run/'config/luma/appearance.json'
    generation = desk.control.request('metrics')['clipboard_generation']

    def dock_presents(hidden):
        state = desk.state()
        return (state.get('dock_auto_hide') is hidden
                and any(w['shell_panel'] == 'dock' and w['buffer'] and w['visible'] is not hidden
                        for w in state['windows'])
                and preference.exists()
                and SESSION['read'](preference).get('dock_auto_hide', False) is hidden)

    def keep_draft():
        wait(focused, 'Notes keeps the keyboard')
        document(TEXT)
        assert NOTES['diagnostic'](desk.run, note)[1]['selection'] == [0, len(TEXT)]
        assert desk.control.request('metrics')['clipboard_generation'] == generation

    assert not desk.state()['dock_auto_hide']
    for combo, hidden in [('Meta+Alt+d', True), ('Alt+Meta+d', False)]:
        press(combo)
        wait(lambda: dock_presents(hidden), combo+' is applied to both the Dock and the saved preference')
        capture('dock-hidden' if hidden else 'dock-shown')
        keep_draft()
        check(combo+' toggles auto-hide once without changing the document')

    key.down('Meta')
    key.down('Alt')
    key.up('Alt')
    key.up('Meta')
    page.wait_for_timeout(180)
    assert dock_presents(False)
    keep_draft()
    check('Releasing the modifiers without D leaves the Dock in place and drains all held keys')
    if result['mac_keys']:
        # A Mac browser can omit the companion release until after Command.
        # Check the resulting surface before sending the late physical event.
        for code, scope in [('Space', None), ('F9', 'workspace'), ('F10', 'application')]:
            key.down('MetaRight')
            key.down(code)
            key.up('MetaRight')
            try:
                if scope:
                    wait(lambda: (desk.state().get('overview') or {}).get('scope') == scope,
                         'Command-up keeps '+scope+' overview open')
                else:
                    wait(lambda: search(''), 'Command-up commits the original search press')
            finally:
                key.up(code)
            press('Escape')
            keep_draft()
        check('Command released before Space, F9 or F10 preserves the shortcut and selection')
    for dismiss in ('Escape', 'Meta+Space'):
        press('Meta+Space')
        wait(lambda: search(''), 'the menu bar search field has focus')
        key.type('Notes')
        wait(lambda: search('Notes'), 'the query reached the launcher')
        if dismiss == 'Escape':
            capture('search')
        press(dismiss)
        wait(focused, 'the original window owns the keyboard after dismissing search')
        document(TEXT)
        assert NOTES['diagnostic'](desk.run, note)[1]['selection'] == [0, len(TEXT)]
        check(dismiss+' returns from search to the same selected draft')
    press('End')
    key.type('!')
    document(TEXT+'!')
    capture('returned')
    press('Meta+m')
    wait(lambda: any(w['id'] == note['id'] and w['minimized'] for w in desk.state()['windows']),
         'the original window is minimized')
    capture('minimized')
    desk.click_panel_control('dock', dock_icon, 'pinned Notes icon')
    wait(focused, 'the Dock restores the same window')
    document(TEXT+'!')
    capture('restored')
    check('Command-M minimizes and the Dock restores the same unsaved note')

    # Launch the local fixture as an ordinary third-party Wayland client.
    home = desk.run.parent/'home'
    web = home/'Dispatch.html'
    web.write_text(PAGE)
    launch(desk, [executable('chromium'), '--ozone-platform=wayland', '--disable-gpu', '--no-first-run',
                  '--no-default-browser-check', '--disable-background-networking', '--disable-component-update',
                  '--host-resolver-rules=MAP * ~NOTFOUND', '--disable-sync', '--password-store=basic',
                  '--test-type', f'--user-data-dir={home}/.browser', web.as_uri()])
    chrome = wait(lambda: foreground(desk, lambda w: w['app_id'] == 'chromium'), 'local browser')
    assert chrome['backend'] == 'wayland'

    def field(text=TEXT, *, active=True, selected=False, reloaded=False):
        window = foreground(desk, lambda w: w['id'] == chrome['id'])
        parts = window['title'].split(' - Chromium')[0].split('|') if window else []
        return (len(parts) == 5 and parts[0] == text and parts[3] == str(active).lower()
                and (not reloaded or parts[4] == 'reload')
                and (not selected or parts[1:3] == ['0', str(len(text))]))

    wait(field, 'local editable form')
    press('End')
    wait(lambda: field() and not field(selected=True), 'no initial form selection')
    press('Meta+a')
    wait(lambda: field(selected=True), 'Command-A selects the input')
    capture('selected')
    key.down('Meta')
    key.down('f')
    wait(lambda: field(active=False), 'Command-F leaves the field without replacing it')
    page.wait_for_timeout(850)
    key.up('f')
    key.up('Meta')
    capture('held-find')
    key.type('Orbit')
    capture('find')
    assert field(active=False)
    press('Escape')
    wait(field, 'the original input still contains the initial value')
    check('Holding Command-F opens Find without typing into the selected field')
    press('End')
    press('Meta+l')
    wait(lambda: field(active=False), 'Command-L leaves the input unchanged')
    capture('location')
    press('Meta+c')
    if result['mac_keys']:
        # Two or more real Tab presses can arrive without intermediate keyups.
        # Unlike keyboard.down twice, CDP can mark each as a fresh press.
        def selected(window):
            switcher = desk.state()['switcher']
            return switcher['active'] and any(
                e['id'] == switcher['selected'] and e['window'] == window['id'] for e in switcher['entries'])

        cdp = page.context.new_cdp_session(page)
        try:
            key.down('Meta')
            for target in (note, chrome, note):
                cdp.send('Input.dispatchKeyEvent', dict(type='rawKeyDown', code='Tab', key='Tab',
                                                       windowsVirtualKeyCode=9, modifiers=4, autoRepeat=False))
                wait(lambda: selected(target), 'each fresh Tab advances the active switcher once')
            key.up('Meta')
            cdp.send('Input.dispatchKeyEvent', dict(type='keyUp', code='Tab', key='Tab', windowsVirtualKeyCode=9))
        finally:
            cdp.detach()
        check('A single Command hold cycles over both applications before the late Tab-up')
    else:
        press('Meta+Tab')
    wait(focused, 'original Notes window after the switch')
    press('Meta+a')
    press('Meta+v')
    document(web.as_uri())
    check('Command-L selected the complete local address, independently pasted into Notes')
    press('Meta+z')
    document(TEXT+'!')
    press('Meta+Tab')
    wait(lambda: foreground(desk, lambda w: w['id'] == chrome['id']), 'browser regains focus')
    # Escape may leave focus on the address bar. The input is the first web control.
    press('Escape')
    press('Control+r')
    wait(lambda: field(selected=True, reloaded=True), 'the reloaded local fixture has focus')
    press('Meta+x')
    wait(lambda: field(''), 'Command-X cuts the selected input')
    press('Meta+v')
    wait(field, 'Command-V pastes the same text')
    press('Meta+a')
    key.type('B')
    wait(lambda: field('B'), 'ordinary input remains ordinary')
    press('Meta+z')
    wait(field, 'Command-Z undoes the replacement')
    press('Meta+Shift+z')
    wait(lambda: field('B'), 'Command-Shift-Z redoes the replacement')
    press('Control+z')
    wait(field, 'Ctrl-Z still works')
    check('Browser selection, cut, paste, undo, redo and Linux Ctrl-Z retain their own semantics')
    press('Meta+a')
    press('Meta+c')
    press('Meta+Tab')
    wait(focused, 'Notes owns the editor after copying the form')
    press('Meta+a')
    press('Meta+v')
    document(TEXT)
    press('Meta+f')
    def find():
        return NOTES['diagnostic'](desk.run, note)[1].get('chrome', {}).get('find', {})

    wait(lambda: find().get('focused'), 'the query field has focus')
    key.type('report')
    wait(lambda: find().get('count') == 1, 'one exact match in the note')
    press('Enter')
    wait(lambda: NOTES['diagnostic'](desk.run, note)[1]['selection'] == [4, len(TEXT)],
         'independent Notes selection confirms the search result')
    capture('roundtrip')
    document(TEXT)
    check('A real browser copy reaches Notes, and Find selects report without changing the text')
    press('Escape')
    press('Meta+Space')
    wait(lambda: search(''), 'reopen search')
    key.type('Notes')
    wait(lambda: search('Notes'), 'the query matches running Notes')
    press('Enter')
    wait(focused, 'Return restored the original note')
    assert len([w for w in desk.state()['windows'] if w['app_id'] == NOTES['APP']]) == 1
    document(TEXT)
    check('Launcher Return activates the existing Notes window once')
    if not result['browser_artwork']:
        return

    def icon(window):
        return next((row for row in shell()['dock_applications']
                     if row.get('application_id') == window['application'] and row.get('has_icon')), None)

    # The fixture was launched by a separate, iconless entry. It must never
    # become the installed browser's launch or file-drop target.
    fixture = wait(lambda: icon(chrome), 'the unclaimed browser has a verified icon')
    assert not fixture.get('desktop_id') and fixture.get('pin_id') == 'org.example.AppTest.desktop'
    assert not any(fixture.get(k) for k in ('pin_candidate_id', 'desktop_actions', 'file_drop_capability'))
    assert not fixture.get('external_browser')
    press('Meta+Tab')
    wait(lambda: foreground(desk, lambda w: w['id'] == chrome['id']), 'original local Chromium')
    # Change the title at the existing local URL without sending any input
    # through the address bar's web search.
    web.write_text('<title>Dispatch</title><h1>Dispatch</h1><p>Pickup reference · 16:00</p>')
    press('Control+r')
    wait(lambda: foreground(desk, lambda w: w['id'] == chrome['id'] and w['title'].startswith('Dispatch')),
         'the same fixture loads the revised local page')
    assert icon(chrome)['icon_url'] == fixture['icon_url']
    check('Changing the page preserves artwork without claiming the installed browser identity')

    press('Meta+Space')
    wait(lambda: search(''), 'open application search')
    key.type('Chromium')
    wait(lambda: search('Chromium') and [r['desktop_id'] for r in shell()['filtered_catalog']] ==
         ['chromium.desktop'], 'the installed Chromium launcher')
    capture('browser-launcher')
    press('Enter')
    launched = wait(lambda: foreground(desk, lambda w: w['app_id'] == 'chromium' and w['pid'] != chrome['pid']),
                    'an independent Chromium from the installed launcher')
    regular, official = wait(lambda: registered_browser(shell(), launched), 'artwork for the registered application')
    assert official['desktop_id'] == 'chromium.desktop' and regular['application'] != chrome['application']
    assert official['icon_url'] == fixture['icon_url']
    press('Meta+Tab')
    wait(lambda: foreground(desk, lambda w: w['id'] == chrome['id']), 'return to the local page')
    capture('browser-dock')
    key.down('Meta')
    try:
        press('Tab')
        def selected():
            switcher = desk.state()['switcher']
            return (switcher['active'] and shell()['switcher_ui']['active']
                    and any(e['id'] == switcher['selected'] and e['window'] == regular['id']
                            and e['application'] == regular['application']
                            for e in switcher['entries'])
                    and {chrome['application'], regular['application']} <=
                    {e['application'] for e in switcher['entries']})
        wait(selected, 'both browser applications are present with the correct original target')
        capture('browser-switcher')
    finally:
        key.up('Meta')
    wait(lambda: foreground(desk, lambda w: w['id'] == regular['id'] and w['pid'] == regular['pid']
                           and w['application'] == regular['application']), 'the selected browser gets focus')
    assert icon(chrome)['pin_id'] == fixture['pin_id']
    check('Both browser launches display the same icon and keep distinct window and Dock targets')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ime', action='store_true')
    parser.add_argument('--mac-keys', action='store_true', help='simulate Mac keyboard mapping in the viewer')
    parser.add_argument('--browser-artwork', action='store_true', help='compare with the installed Chromium desktop entry')
    args = parser.parse_args()
    directory = ROOT/'.local/verification'
    directory.mkdir(parents=True, exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix='desktop-commands-', dir=directory))
    print(out, flush=True)
    result = dict(passed=False, checks=[], images={}, source_sha256=sources(), ime=args.ime,
                  browser_artwork=args.browser_artwork)
    try:
        with tempfile.TemporaryDirectory(prefix='luma-commands-') as base:
            result['mac_keys'] = args.mac_keys
            with desktop(Path(base), ime=args.ime, mac_keys=args.mac_keys,
                         extra_env={'LUMA_VERIFY_NOTE_DIGEST': '1'}) as (desk, page):
                result['core'] = desk.session['compositor_build']['sha256']
                assert result['core'] == result['source_sha256']['target/release/luma-compositor']
                result['browser'] = page.context.browser.version
                try:
                    exercise(desk, page, out, result)
                except AssertionError:
                    page.screenshot(path=out/'failed.png')
                    result['input'] = desk.control.request('metrics')['ime_gate']
                    raise
        assert result['source_sha256'] == sources(), 'sources changed during validation'
        assert len(result['checks']) == 11 + 2 * args.browser_artwork + 2 * args.mac_keys
        result['passed'] = True
    finally:
        (out/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
