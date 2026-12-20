#!/usr/bin/env python3
"""Find Settings pages and controls through real input or native accessibility."""
import argparse
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import runpy
import tempfile
import time

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from validation import path_identity, upstream_qt_mappings, wait
from validation_orca import OrcaSpeech
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT / 'scripts/verify-session-profile.py'))
APP_ID = 'org.luma.Settings'


def exercise_file_type_actions(desk, actor, record):
    def state():
        return SESSION['read'](desk.run / 'display-settings.json')

    def type_query(mime):
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', mime)

    field_name = 'Search default application types'
    # The preceding action leaves one settings result, Web links, in this field.
    # Let its pending description arrive before observing edits to the new query.
    one_match = '1 matching type.'
    field = wait(lambda: search if (search := actor.find(field_name, 'text', focused=True))
                 and search['description'] == one_match else None,
                 'the previous MIME filter finishes announcing before the next edit')
    previous_events = actor.request('events')
    checkpoint = previous_events[-1]['sequence'] if previous_events else 0
    type_query('image/jpeg')
    wait(lambda: state()['defaults']['query'] == 'image/jpeg', 'MIME query is committed before leaving')
    desk.send('key', 'ctrl+f')
    wait(lambda: (report := state())['defaults']['query'] == 'image/jpeg'
         and report['ui']['finder']['field']['focused'], 'leaving the MIME filter after editing the query')
    time.sleep(1.4)  # Longer than the result description debounce.
    changed = [event for event in actor.request('events', after=checkpoint)
               if event['sender'] == field['service'] and event['path'] == field['path']
               and event['member'] == 'PropertyChange' and event['args'][0] == 'accessible-description'
               and event['args'][3]]
    assert not changed, changed
    record('leaving the file type field cancels a pending AT-SPI description')

    desk.send('type', '--clearmodifiers', '--', 'mime handler')
    wait(lambda: state()['ui']['finder']['names'] == ['Default Applications'], 'returning to Default Applications')
    desk.send('key', 'Return')
    wait(lambda: (search := actor.find(field_name, 'text', focused=True))
         and search['description'] == one_match,
         'the original query is described again after returning to the field')
    record('returning to the file type field restores the description for the current query')

    type_query('image/png')
    entries = wait(lambda: model['filtered_types'] if (model := state()['defaults'])['query'] == 'image/png'
                   and len(model['filtered_types']) == 1 else None, 'one PNG file type result')
    name = f"{entries[0]['label']}, {entries[0]['mime_type']}"
    previous = state()['defaults']['generation']
    actor.press(name, 'list item')
    wait(lambda: (report := state())['defaults']['mime_type'] == 'image/png'
         and report['defaults']['generation'] > previous and report['defaults']['last']['command'] == 'describe'
         and report['ui']['defaults']['list']['focused'],
         'AT-SPI Press selects the PNG result and focuses the list')
    actor.node(name, 'list item', selected=True)
    record('AT-SPI Press activates a MIME result from the search field')


def exercise_file_types(desk, orca, record):
    report = desk.run / 'display-settings.json'

    def current():
        return SESSION['read'](report)

    desk.send('key', 'ctrl+f')
    wait(lambda: current()['ui']['finder']['field']['focused'], 'global Settings search is focused')
    desk.send('type', '--clearmodifiers', '--', 'file type association')
    wait(lambda: current()['ui']['finder']['names'] == ['Default Applications'], 'default applications result')
    desk.send('key', 'Return')
    wait(lambda: (state := current())['ui']['section'] == 'applications'
         and state['ui']['defaults']['search']['focused'], 'file type search is focused')

    def results(query, populated):
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', query)
        model = wait(lambda: model if (model := current()['defaults'])['query'] == query
                     and bool(model['filtered_types']) == populated else None,
                     'file type filter reflects ' + query)
        return model['filtered_types']

    checkpoint = orca.checkpoint()
    entries = results('image/', populated=True)
    assert len(entries) > 1
    assert current()['ui']['defaults']['search']['focused']
    summary = f'{len(entries)} matching types.'
    record('Orca speaks the number of matching file types without moving focus',
           speech=orca.hear(checkpoint, summary))

    accessible = runpy.run_path(str(ROOT / 'scripts/verify-shell-accessibility.py'))['Accessibility']
    actor = accessible(desk.session, desk.run)
    try:
        settings = desk.window(APP_ID)
        wait(lambda: actor.request('retarget', pid=settings['pid']), 'accessible Settings process')
        search = actor.node('Search default application types', 'text', focused=True)
        assert search['description'] == summary
        record('the original focused search field exposes the result count on AT-SPI', count=len(entries))
    finally:
        actor.close()

    for position, entry in enumerate(entries[:2], start=1):
        checkpoint = orca.checkpoint()
        desk.send('key', 'Down')
        wait(lambda: (state := current())['defaults']['mime_type'] == entry['mime_type']
             and state['ui']['defaults']['type_index'] == position - 1
             and state['ui']['defaults']['list']['focused'], 'keyboard selects the actual MIME type')
        name = f"{entry['label']}, {entry['mime_type']}"
        record('Orca reads the selected type and its position',
               speech=orca.hear(checkpoint, f'{name}. {position} of {len(entries)}'))

    checkpoint = orca.checkpoint()
    desk.send('key', 'shift+Tab')
    wait(lambda: current()['ui']['defaults']['search']['focused'], 'Shift+Tab returns to the file type filter')
    orca.hear(checkpoint, 'Search default application types')
    checkpoint = orca.checkpoint()
    results('zzzz-no-luma-file-type', populated=False)
    record('Orca speaks when no file types match', speech=orca.hear(checkpoint, 'No matching types.'))


def exercise(desk, args, record, orca, qt_libraries=None):
    run, session = desk.run, desk.session
    if desk.remote:
        resize = desk.remote.configure_output(640, 480, 1.25)
    else:
        resize = desk.control.request('configure_output', width=640, height=480, scale=1.25)
    assert resize['status'] == 'accepted'
    wait(lambda: desk.state()['outputs'][0]['configuration_id'] == resize['configuration_id'], 'narrow fractional output')
    window = desk.open_app('System Settings', APP_ID)
    if args.expect_stock_qt:
        record('Settings maps wheel Qt Gui, Wayland client and xdg-shell',
               mappings=upstream_qt_mappings(window['pid'], qt_libraries))

    def view():
        return SESSION['read'](run / 'display-settings.json').get('ui', {})

    def finder():
        return view().get('finder', {})

    def query(text, expected):
        desk.send('key', 'ctrl+f')
        wait(lambda: finder().get('field', {}).get('focused'), 'Ctrl+F focuses Find a setting')
        desk.send('type', '--clearmodifiers', '--', text)
        return wait(lambda: find if (find := finder()).get('query') == text and find['names'] == expected else None,
                    'visible settings results match ' + text)

    def page(section, control=None):
        def current():
            ui = view()
            if ui.get('section') != section or ui.get('finder', {}).get('visible'):
                return None
            if control is not None:
                box, viewport = ui[control], ui['viewport']
                if not box['focused'] or not viewport['y'] <= box['y'] <= box['y'] + box['height'] <= viewport['y'] + viewport['height']:
                    return None
            return ui
        return wait(current, 'the result opens the real ' + section + ' page')

    initial = page('displays')
    # The first page snapshot can arrive before the Wayland keyboard enter.
    wait(lambda: view().get('native_focused'), 'Settings has native keyboard focus before search')
    if orca:
        record('Orca starts private speech synthesis', speech=orca.start())
        accessible = runpy.run_path(str(ROOT / 'scripts/verify-shell-accessibility.py'))['Accessibility']
        with ExitStack() as stack:
            actor = accessible(session, run)
            stack.callback(actor.close)
            wait(lambda: actor.request('retarget', pid=window['pid']), 'accessible Settings process')
            standard = any(value.casefold().rstrip(':') == 'object:announcement'
                           for value in actor.request('registered_event_types'))
            checkpoint = orca.checkpoint()
            desk.send('key', 'ctrl+f')
            wait(lambda: finder()['field']['focused'], 'Ctrl+F focuses the actual search field')
            orca.hear(checkpoint, 'Find a setting')
            events = actor.request('events')
            first = events[-1]['sequence'] if events else 0
            checkpoint = orca.checkpoint()
            desk.send('type', '--clearmodifiers', '--', 'translucent')
            wait(lambda: len(finder().get('names', [])) == 3, 'three settings results')
            label = '3 matching settings. Translucent menu bar, Appearance'
            speech = orca.hear(checkpoint, label)
            status = actor.node(label, 'label' if standard else 'notification')
            assert 'focused' not in status['states']
            dispatched = [event for event in actor.request('events', after=first)
                          if event['sender'] == status['service'] and event['path'] == status['path']]
            announcements = [event for event in dispatched if event['member'] == 'Announcement']
            if standard:
                assert len(announcements) == 1 and announcements[0]['args'][1:4] == [1, 0, label], dispatched
                assert not actor.find(label, 'notification')
            else:
                assert not announcements and any(event['member'] == 'StateChanged'
                                                 and event['args'][:2] == ['showing', 1] for event in dispatched)
            record('Orca speaks the result count and the first selected control',
                   speech=speech, standard_announcement=standard, atspi_role=status['role'])

        checkpoint = orca.checkpoint()
        desk.send('key', 'Down')
        wait(lambda: finder()['current'] == 1 and finder()['field']['focused'], 'next result with editable focus')
        record('the search field keeps focus while Orca reads the next control',
               speech=orca.hear(checkpoint, 'Translucent Dock, Appearance. 2 of 3'))
        desk.send('key', 'Tab')
        wait(lambda: finder()['list_focused'], 'Tab reaches the result list')
        checkpoint = orca.checkpoint()
        desk.send('key', 'Down')
        wait(lambda: finder()['current'] == 2, 'third result in the focused list')
        record('Orca reads the next item from the focused result list',
               speech=orca.hear(checkpoint, 'Translucent popups, Appearance. 3 of 3'))
        desk.send('key', 'Return')
        assert page('appearance', 'popup_material_control')['translucent_popups'] == initial['translucent_popups']

        desk.send('key', 'ctrl+f')
        wait(lambda: finder()['field']['focused'], 'search focus before cancellation')
        checkpoint = orca.checkpoint()
        desk.send('key', 'z', 'Escape')
        page('appearance')
        assert finder()['query'] == ''
        query('charging', ['Battery'])
        orca.hear(checkpoint, '1 matching setting. Battery')
        assert not any('No matching settings.' in text for text, _ in orca.utterances_since(checkpoint))
        record('a cleared query leaves no stale empty announcement')

        checkpoint = orca.checkpoint()
        query('zzzz-no-setting', [])
        record('Orca speaks the empty result',
               speech=orca.hear(checkpoint, 'No matching settings.'))
        desk.send('key', 'Escape')
        page('appearance')
        assert finder()['field']['focused']
        checkpoint = orca.checkpoint()
        query('charging', ['Battery'])
        speech = orca.hear(checkpoint, '1 matching setting. Battery')
        desk.send('key', 'Return')
        wait(lambda: page('battery')['battery_navigation']['focused'], 'Battery navigation receives focus')
        record('Escape restores search and a battery keyword opens the Battery page', speech=speech)
        last = ('usage_navigation', 'Usage Time') if args.optionals else ('battery_navigation', 'Battery')
        for key, control, label in (('Home', 'displays_navigation', 'Displays'), ('Down', 'appearance', 'Appearance'),
                                    ('End', *last)):
            checkpoint = orca.checkpoint()
            desk.send('key', key)
            wait(lambda: (ui := view())['section'] == 'battery' and ui[control]['focused'],
                 f'{key} focuses {label} without changing the current page')
            record(f'Orca reads the focused {label} category', speech=orca.hear(checkpoint, label))
        exercise_file_types(desk, orca, record)
        return

    query('  DaRK MoDe  ', ['Dark appearance'])
    desk.send('key', 'Return')
    applied = page('appearance', 'dark')
    assert applied['mode'] == initial['mode']
    record('Ctrl+F and Return focus the actual Dark control without changing appearance')

    ui = query('translucent', ['Translucent menu bar', 'Translucent Dock', 'Translucent popups'])
    assert ui['current'] == 0
    desk.send('key', 'Tab')
    wait(lambda: finder()['list_focused'], 'Tab reaches the actual result list')
    desk.send('key', 'Down')
    wait(lambda: finder()['current'] == 1, 'Down highlights next matching control')
    desk.send('key', 'Return')
    focused = page('appearance', 'dock_material_control')
    assert focused['translucent_dock'] == initial['translucent_dock']
    record('Tab, Down and Return reveal the offscreen Dock material option without toggling it')

    result = query('desktop background', ['Wallpaper'])
    row = wait(lambda: next((r['box'] for r in finder()['rows'] if r['title'] == 'Wallpaper'), None),
               'the Wallpaper result has a rendered row')
    assert result['current'] == 0
    desk.click(desk.window(APP_ID), row)
    page('wallpaper')
    wait(lambda: view()['wallpaper']['choose']['focused'], 'pointer result focuses Choose Image')
    assert not view()['wallpaper']['chooser_visible']
    record('mouse selection for a keyword opens Wallpaper and focuses the original button')

    empty = query('zzzz-no-setting', [])
    assert empty['empty']
    desk.send('key', 'Return')
    assert view()['section'] == 'wallpaper' and finder()['visible']
    desk.send('key', 'Escape')
    page('wallpaper')
    assert finder()['field']['focused'] and finder()['query'] == ''
    record('an empty result cannot navigate and Escape returns to the original page')

    order = view()['wallpaper']['desktop_item_order']
    expected = ['Sort Desktop Items']
    if args.optionals:
        expected.append('Desktop Widgets')
    assert query('extension', expected)['current'] == 0
    desk.send('key', 'Return')
    page('wallpaper')
    wait(lambda: view()['wallpaper']['desktop_item_order_control']['focused'],
         'the first extension result focuses Sort Desktop Items')
    wallpaper = view()['wallpaper']
    assert wallpaper['desktop_item_order'] == order and not wallpaper['desktop_item_order_popup']
    record('extension finds desktop sorting without opening the menu or changing the order')
    if args.optionals:
        query('extension', expected)
        desk.send('key', 'Tab')
        wait(lambda: finder()['list_focused'], 'Tab reaches both extension results')
        desk.send('key', 'Down')
        wait(lambda: finder()['current'] == 1, 'Down selects Desktop Widgets')
        desk.send('key', 'Return')
        page('widgets')
    expected = ['Usage Time'] if args.optionals else []
    query('foreground app', expected)
    if args.optionals:
        desk.send('key', 'Return')
        page('usage')
    else:
        desk.send('key', 'Escape')
        page('wallpaper')
    record('optional pages are searchable only when their original navigation is available', enabled=args.optionals)
    query('rotation', [])
    desk.send('key', 'Escape')

    applications = run / 'data/applications'
    applications.mkdir(parents=True, exist_ok=True)
    mailto = 'x-scheme-handler/mailto'
    web_schemes = ('x-scheme-handler/http', 'x-scheme-handler/https')
    defaults = {}
    for name, schemes in [('Mail', (mailto,)), ('Browser', web_schemes)]:
        desktop_id = f'org.luma.Finder{name}.desktop'
        (applications / desktop_id).write_text(
            f'[Desktop Entry]\nType=Application\nName=Finder {name}\nExec=/usr/bin/true %u\n'
            f'MimeType={";".join(schemes)};\n')
        defaults.update({scheme: desktop_id for scheme in schemes})
    preferences = run / 'config/mimeapps.list'
    original = '[Default Applications]\n' + ''.join(f'{scheme}={app};\n' for scheme, app in defaults.items())
    preferences.write_text(original)

    def selected_type(mime, desktop_id):
        page('applications')

        def ready():
            state = SESSION['read'](run / 'display-settings.json')
            model, controls = state['defaults'], state['ui']['defaults']
            return (not model['busy'] and not model['error'] and model['last']['command'] == 'describe'
                    and model['mime_type'] == mime and model['default'] == desktop_id
                    and [entry['mime_type'] for entry in model['filtered_types']] == [mime]
                    and controls['search']['focused'] and controls['application']['enabled'])

        wait(ready, 'the matching type and its current application are selected')
        assert preferences.read_text() == original

    assert SESSION['read'](run / 'display-settings.json')['defaults']['type_count'] == 0
    query('default mail client', ['Email links (mailto)'])
    desk.send('key', 'Return')
    selected_type(mailto, defaults[mailto])
    record('a keyboard result opens the email type before the first catalog load without editing defaults')

    title = 'Web links (HTTP and HTTPS)'
    query('default browser', [title])
    row = wait(lambda: next((r['box'] for r in finder()['rows'] if r['title'] == title), None),
               'the browser result has a rendered row')
    desk.click(desk.window(APP_ID), row)
    selected_type('web-links', defaults[web_schemes[0]])
    record('a pointer result replaces the email filter and selects both web schemes without editing defaults')

    query('mime handler', ['Default Applications'])
    desk.send('key', 'Return')
    page('applications')
    wait(lambda: (defaults := view()['defaults'])['search']['focused'] and defaults['type_count'] > 0,
         'the existing Default Apps entry loads file types and focuses its search')
    record('a MIME keyword opens the original Default Apps route and loads file types')

    accessible = runpy.run_path(str(ROOT / 'scripts/verify-shell-accessibility.py'))['Accessibility']
    actor = accessible(session, run)
    try:
        wait(lambda: actor.request('retarget', pid=window['pid']), 'accessible Settings process')
        exercise_file_type_actions(desk, actor, record)
        if not desk.remote:
            desk.send('key', 'ctrl+f')
            field = actor.node('Find a setting', 'text', focused=True)
            assert actor.request('set_text', path=field['path'], text='深色') is True
            wait(lambda: finder()['names'] == ['Dark appearance'], 'Chinese keyword resolves to Dark')
            actor.press('Dark appearance, Appearance', 'list item')
            assert page('appearance', 'dark')['mode'] == initial['mode']
            record('native AT-SPI enters a Chinese keyword and activates the named result without toggling it')
    finally:
        actor.close()

    query('search', ['Launcher Search'])
    desk.send('key', 'Return')
    page('search')
    record('settings search also reaches the independent Launcher Search page')
    query('theme', ['Appearance', 'Light appearance', 'Dark appearance', 'Auto appearance', 'Accent color'])
    capture(session['display'], session['xauthority'], run / 'settings-finder.png', session['host_window'])

    if not args.installed_bundle and not desk.remote:
        # Resize the nested host below the minimum selectable display mode.
        desk.send('windowsize', '--sync', session['host_window'], 600, 450)
        wait(lambda: desk.state()['outputs'][0]['width'] == 480
             and view()['window_height'] < 300, 'short Settings window')
        query('dark mode', ['Dark appearance'])
        desk.send('key', 'Return')
        compact = page('appearance', 'dark')
        assert compact['mode'] == initial['mode']
        buttons = [compact[name] for name in ('light', 'dark', 'automatic')]
        assert all(button['height'] == 32 for button in buttons), buttons
        assert all(a['x'] + a['width'] <= b['x'] for a, b in zip(buttons, buttons[1:])), buttons
        # The accessibility snapshot can precede presentation of the new page.
        window = desk.window(APP_ID)
        scale = desk.state()['outputs'][0]['scale']
        def labels_visible():
            frame = capture(session['display'], session['xauthority'], run / 'short-appearance.png',
                            session['host_window'])
            current = view()
            for name in ("light", "dark", "automatic"):
                button = current[name]
                x = round((window['x'] + button['x'] + button['width']/2) * scale)
                y = round((window['y'] + button['y'] + button['height']/2) * scale)
                low, high = frame.crop((x-25, y-9, x+25, y+9)).convert('L').getextrema()
                if high - low < 80:
                    return False
            return True
        wait(labels_visible, 'all three labels are painted after leaving search')
        record('short windows keep all three appearance choices without changing the saved mode')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--optionals', action='store_true', help='enable Widgets and Usage Time')
    parser.add_argument('--orca-runtime', type=Path, help='verify actual Orca speech in the isolated session')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--expect-stock-qt', action='store_true')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='settings-finder-', dir=ROOT / '.local/verification'))
    print(base, flush=True)
    home, run = base / 'home', base / 'live'
    home.mkdir(mode=0o700)
    refs = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identities = [path_identity(path) for path in refs]
    sources = [Path(__file__), *sorted((ROOT/'settings').glob('*.qml')),
               ROOT/'settings/default_applications.py', ROOT/'settings/main.py',
               ROOT/'scripts/verify-session-profile.py', ROOT/'scripts/validation_remote.py',
               ROOT/'scripts/validation_orca.py', ROOT/'scripts/verify-shell-accessibility.py',
               ROOT/'scripts/atspi_announcements.py', ROOT/'scripts/validation.py', ROOT/'scripts/run-session.py',
               ROOT/'tests/clients/atspi_probe.py']
    result = dict(passed=False, remote_input=args.remote_input, optionals=args.optionals, checks=[],
                  orca=bool(args.orca_runtime),
                  source_sha256={str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sources})
    product, bundle, launch = ROOT, None, SESSION['launch']
    qt_libraries = None
    if args.installed_bundle:
        product, bundle, launch = SESSION['installed_launch'](*args.installed_bundle)
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile', 'payload')}
        if args.expect_stock_qt:
            qt_libraries, = product.glob('.local/venv/lib/python*/site-packages/PySide6/Qt/lib')
    product_sources = [p.relative_to(ROOT) for p in sources if p.parent == ROOT/'settings']
    if args.expect_stock_qt:
        product_sources.extend(Path(p) for p in ('scripts/atspi_announcements.py', 'scripts/run-session.py'))
    result['product_sha256'] = {str(p): hashlib.sha256((product/p).read_bytes()).hexdigest() for p in product_sources}

    def record(name, **detail):
        result['checks'].append(dict(name=name, **detail))
        print(name, flush=True)

    flags = ['--profile', bundle['profile'] if bundle else args.profile]
    if not args.remote_input:
        flags += ['--max-output-size', '3200x2400']
    if args.optionals:
        flags += ['--with-widget-manager', '--with-usage-time']
    try:
        with launch(run, home, None, demo=False, remote=args.remote_input, extra_args=flags,
                    extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (process, session):
            result['compositor_build'] = session['compositor_build']
            with ControlClient(session['runtime']) as control, ExitStack() as stack:
                remote = None
                if args.remote_input:
                    remote = RemoteInput(session, run, control)
                    stack.callback(remote.close, control)
                orca = OrcaSpeech(args.orca_runtime, session, run) if args.orca_runtime else None
                try:
                    exercise(SESSION['Desktop'](run, session, control, remote), args, record, orca, qt_libraries)
                finally:
                    if orca:
                        result['orca_cleanup'] = orca.close()
                assert not orca or result['orca_cleanup']
        assert process.returncode == 0 and [path_identity(path) for path in refs] == identities
        record('private session cleans up and preserves the reference display')
        if args.installed_bundle:
            store, name = args.installed_bundle
            result['sealed_after_run'] = Releases(Path(store)).validate(name) == (product, bundle)
            assert result['sealed_after_run']
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error) or repr(error)
        raise
    finally:
        (base / 'result.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
