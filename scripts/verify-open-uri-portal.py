#!/usr/bin/env python3
"""Drive real OpenURI callers, the chooser and a Wayland URI handler."""
import argparse
import asyncio
from configparser import ConfigParser
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import tempfile
import traceback
from uuid import uuid4

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from document_portal_validation import SandboxValidation, enter_namespace, reap_adopted
from session_profile import SessionProfile
from validation import (add_chooser_runtime_check, chooser_libraries, config_monitor, path_identity, record_bundle_seal,
                        upstream_qt_mappings, verification_root, wait)
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
PORTAL = runpy.run_path(str(ROOT/'scripts/verify-screenshot-portal.py'))
HELPERS = PORTAL['HELPERS']
APP_A, APP_B = 'org.luma.PortalUriA', 'org.luma.PortalUriB'
APP_C = 'org.luma.PortalUriC'
SCHEME_HANDLER_PATCH = 'dependencies/portal/0010-openuri-resolve-current-scheme-handlers.patch'
PROBE = ROOT/'tests/clients/portal_uri_probe.py'
INTERFACE = 'org.freedesktop.portal.OpenURI'
CHOOSER = 'org.luma.OpenLink'
MAILTO = 'x-scheme-handler/mailto'
HTTPS = 'x-scheme-handler/https'
SINGLE = 'x-scheme-handler/luma-retire'


def portal_presentation(desk, desktop_id, window):
    generation = window.get('launch_instance_generation')
    source = 'session_launch' if generation else 'portal_launch'
    application = wait(lambda: next((row for row in desk.state()['applications']
        if row['desktop_id'] == desktop_id and row['identity_source'] == source
        and window['id'] in row['mapped_window_ids']), None), 'Portal window grouped under its desktop entry')
    dock = wait(lambda: next((row for row in HELPERS['read'](desk.run/'shell-state.json')
        .get('switcher_ui', {}).get('dock_buttons', [])
        if row['application'] == application['id'] and row['desktop_id'] == desktop_id
        and row['window_count']), None), 'named running application in the real Dock')
    def launches():
        return HELPERS['read'](desk.run/'application-service-state.json')['launches']
    if generation:
        wait(lambda: any(row['pid'] == window['pid'] and row['desktop_id'] == desktop_id
                         and row['instance_generation'] == generation and window['id'] in row['window_ids']
                         for row in launches()), 'application worker owns the exact Portal window')
    else:
        assert all(row['pid'] != window['pid'] for row in launches())
    return dict(application=application['id'], instance=application['instance'],
                name=application['name'], dock_key=dock['key'])


def install_handler(profile, base, app_id, supported, product=ROOT):
    entry = install_fixture_entry(profile/'data', app_id+'.desktop', 'URI Handler '+app_id[-1],
        [product/'.local/venv/bin/python', product/PROBE.relative_to(ROOT), app_id, base/'opened.jsonl'],
        visible=True, app_ids=(app_id,), mime_types=supported)
    lines = entry.read_text().splitlines()
    entry.write_text('\n'.join(line+' %U' if line.startswith('Exec=') else line for line in lines)+'\n')
    return entry


def install(profile, base, web_default=False, *, product=ROOT, single_default=False):
    SessionProfile(profile).close()
    data = profile/'data'
    members = (APP_A, APP_B, APP_C) if web_default else (APP_A, APP_B)
    https = HTTPS
    http = 'x-scheme-handler/http'
    schemes = (http, https) if web_default else (https,)
    for app_id in members:
        supported = (*schemes, MAILTO) if web_default and app_id != APP_B else schemes
        if single_default and app_id == APP_B:
            supported += (SINGLE,)
        install_handler(profile, base, app_id, supported, product)
    broken = base/'broken-handler'
    broken.write_text('#!/no-such-interpreter\n')
    broken.chmod(0o700)
    failed = install_fixture_entry(data, 'org.luma.PortalUriFail.desktop', 'Broken URI Handler',
        [broken], mime_types=('x-scheme-handler/luma-fail',))
    lines = failed.read_text().splitlines()
    failed.write_text('\n'.join(line+' %U' if line.startswith('Exec=') else line for line in lines)+'\n')
    common = ''.join(f'{app}.desktop;' for app in members)
    added = {https: common, 'x-scheme-handler/luma-fail': 'org.luma.PortalUriFail.desktop;'}
    defaults = {https: APP_A+'.desktop;'}
    if single_default:
        defaults[SINGLE] = added[SINGLE] = APP_B+'.desktop;'
    if web_default:
        defaults[http] = APP_B+'.desktop;'
        defaults['text/plain'] = 'org.luma.Notes.desktop;'
        added[http] = common
        defaults[MAILTO] = APP_A+'.desktop;'
        added[MAILTO] = f'{APP_A}.desktop;{APP_C}.desktop;'
        inherited = {mime: defaults[mime] for mime in (http, https, MAILTO)}
        (data/'applications/mimeapps.list').write_text(
            '[Default Applications]\n'+''.join(f'{mime}={value}\n' for mime,value in inherited.items()))
        for app_id, registered, field in (
            ('HttpsOnly', (https,), ' %U'), ('FilesOnly', schemes, ' %F'),
            ('MailFilesOnly', (MAILTO,), ' %F'),
        ):
            name = 'org.luma.'+app_id+'.desktop'
            entry = install_fixture_entry(data, name, app_id, ['/bin/true'], mime_types=registered)
            entry.write_text('\n'.join(line+field if line.startswith('Exec=') else line
                                       for line in entry.read_text().splitlines())+'\n')
            for scheme in registered:
                added[scheme] += name+';'
    cache = ''.join(f'{mime}={value}\n' for mime, value in added.items())
    (data/'applications/mimeinfo.cache').write_text('[MIME Cache]\n'+cache)
    current = ''.join(f'{mime}={value}\n' for mime, value in defaults.items())
    (profile/'config/mimeapps.list').write_text('[Default Applications]\n'+current+'[Added Associations]\n'+cache)


class WebDefaultControls:
    """Operate the existing Settings page through real pointer and keyboard input."""

    app_id = 'org.luma.Settings'

    def __init__(self, desk):
        self.desk = desk
        self.window = desk.open_app('System Settings', self.app_id)
        desk.control_click('display-settings.json', self.app_id, 'applications')
        wait(lambda: (value := self.model()).get('mime_type') == 'text/plain' and not value['busy'],
             'Settings initial type')
        self.select_type('web-links', 'Web links')

    def select_type(self, mime_type, query):
        self.mime_type = mime_type
        self.click('search')
        def search_focused():
            ui = self.state().get('ui', {})
            return ui.get('native_focused') and ui.get('defaults', {}).get('search', {}).get('focused')

        wait(search_focused, 'the default application type search has keyboard focus')
        if self.model().get('query'):
            self.desk.send('key', 'ctrl+a', 'BackSpace')
            wait(lambda: self.model().get('query') == '', 'the previous type search is cleared')
        self.desk.send('type', '--clearmodifiers', '--', query)

        def exact_type():
            value = self.model()
            return value.get('query') == query and [row['mime_type'] for row in value.get('filtered_types', [])] == [mime_type]

        wait(exact_type, f'{mime_type} is discoverable from Settings search')
        self.desk.send('key', 'Down')
        return wait(self.ready, f'the default applications for {mime_type} are described')

    def state(self):
        return HELPERS['read'](self.desk.run/'display-settings.json')

    def model(self):
        return self.state().get('defaults', {})

    def click(self, name):
        def available():
            value = self.state().get('ui', {})
            box = value.get('defaults', {}).get(name)
            window = self.desk.window(self.app_id)
            if not window or window['layout_pending'] or not value.get('native_focused') or not box or not box['enabled']:
                return None
            viewport = value['viewport']
            if viewport['y'] <= box['y'] and box['y']+box['height'] <= viewport['y']+viewport['height']+1:
                return window, box
        self.desk.click(*wait(available, f'original default applications control {name} is visible'))

    def ready(self):
        value = self.model()
        return value if value.get('mime_type') == self.mime_type and not value['busy'] and value['handlers'] else None

    def reload(self):
        generation = self.model()['generation']
        self.click('reload')
        return wait(lambda: (value := self.ready()) and value['generation'] > generation and value,
                    'the new preference description completes')

    def choose(self, desktop_id):
        self.click('application')
        wait(lambda: self.state()['ui']['defaults']['application_popup'], 'original application selection popup')
        self.desk.send('key', 'Home')
        index = [row['desktop_id'] for row in self.model()['handlers']].index(desktop_id)
        for _ in range(index):
            self.desk.send('key', 'Down')
        self.desk.send('key', 'Return')
        wait(lambda: self.model()['chosen'] == desktop_id and not self.state()['ui']['defaults']['application_popup'],
             'actual application selection for the type')

    def save(self, desktop_id):
        self.click('save')
        wait(lambda: not self.model()['busy'] and self.model()['default'] == desktop_id,
             'the chosen default is confirmed')

    def clear_override(self):
        self.click('clear_override')
        def cleared():
            value = self.model()
            if not value['busy'] and value['message'] == 'Default override cleared.' and not value['can_clear_override']:
                return value
        return wait(cleared, 'the original application override is cleared')


def save_web_default(desk, base, opened, record):
    config = base/'profile/config/mimeapps.list'
    initial = config.read_bytes()
    opened_before = opened()
    settings = WebDefaultControls(desk)
    chosen = settings.model()
    assert config.read_bytes() == initial and opened() == opened_before
    handlers = {row['desktop_id'] for row in chosen['handlers']}
    assert {app+'.desktop' for app in (APP_A, APP_B, APP_C)} <= handlers, handlers
    assert not handlers.intersection({'org.luma.HttpsOnly.desktop', 'org.luma.FilesOnly.desktop'}), handlers
    assert chosen['default_name'] == 'Different HTTP and HTTPS defaults' and not chosen['default']
    record('Settings reports split HTTP and HTTPS defaults and lists only applications that accept both link schemes')

    desktop_id = APP_C+'.desktop'
    settings.choose(desktop_id)
    external = initial+b'# independent edit\n'
    config.write_bytes(external)
    settings.click('save')
    wait(lambda: not settings.model()['busy'] and settings.model()['error'], 'stale web defaults are refused')
    assert config.read_bytes() == external and opened() == opened_before
    record('a stale web setting preserves the external edit and both prior defaults')
    assert settings.reload()['can_save']
    settings.choose(desktop_id)
    settings.save(desktop_id)
    assert opened() == opened_before and b'# independent edit\n' in config.read_bytes()
    actual = ConfigParser(interpolation=None)
    actual.read_string(config.read_text())
    defaults = actual['Default Applications']
    assert defaults['text/plain'] == 'org.luma.Notes.desktop;'
    for scheme in ('http', 'https'):
        key = 'x-scheme-handler/'+scheme
        for group in (defaults, actual['Added Associations']):
            assert group[key].split(';', 1)[0] == desktop_id
    assert settings.reload()['default'] == desktop_id
    record('one confirmed Settings action saves both associations and reloads them without starting a handler')
    return settings


def save_email_default(settings, base, opened, record):
    config = base/'profile/config/mimeapps.list'
    original = config.read_bytes()
    opened_before = opened()
    chosen = settings.select_type(MAILTO, 'mailto')
    handlers = {row['desktop_id'] for row in chosen['handlers']}
    assert {APP_A+'.desktop', APP_C+'.desktop'} <= handlers, handlers
    assert not handlers.intersection({APP_B+'.desktop', 'org.luma.MailFilesOnly.desktop'}), handlers
    assert chosen['filtered_types'][0]['label'] == 'Email links (mailto)'
    assert chosen['default'] == APP_A+'.desktop'
    assert config.read_bytes() == original and opened() == opened_before
    record('the Email links preference offers apps that can receive mailto URIs and excludes file-only handlers')

    desktop_id = APP_C+'.desktop'
    settings.choose(desktop_id)
    settings.save(desktop_id)
    assert settings.reload()['default'] == desktop_id
    assert opened() == opened_before
    before, after = ConfigParser(interpolation=None), ConfigParser(interpolation=None)
    before.read_string(original.decode())
    after.read_string(config.read_text())
    for group in ('Default Applications', 'Added Associations'):
        expected = {key: value for key, value in before[group].items() if key != MAILTO}
        assert {key: value for key, value in after[group].items() if key != MAILTO} == expected
        assert after[group][MAILTO].split(';')[0] == desktop_id
    assert b'# independent edit\n' in config.read_bytes()
    record('saving the email default preserves the browser defaults and the existing file associations without starting an app')


def clear_link_defaults(settings, base, opened, record):
    config = base/'profile/config/mimeapps.list'
    inherited = base/'profile/data/applications/mimeapps.list'
    original_inherited = inherited.read_bytes()
    original_launches = opened()
    activate_window_menu(settings.desk.control, settings.desk.run, settings.window['id'], settings.desk.send)
    settings.select_type('web-links', 'Web links')
    external = config.read_bytes()+b'# edit before clearing\n'
    config.write_bytes(external)
    settings.click('clear_override')
    wait(lambda: not settings.model()['busy'] and settings.model()['error'],
         'the stale clear shows a preference conflict')
    assert config.read_bytes() == external
    record('clearing from a stale Settings snapshot preserves the external preference edit')

    assert settings.reload()['can_clear_override']
    cleared = settings.clear_override()
    assert cleared['default_name'] == 'Different HTTP and HTTPS defaults'
    settings.select_type(MAILTO, 'mailto')
    assert settings.model()['default'] == APP_C+'.desktop'
    assert settings.clear_override()['default'] == APP_A+'.desktop'
    before, after = ConfigParser(interpolation=None), ConfigParser(interpolation=None)
    before.read_string(external.decode())
    after.read_string(config.read_text())
    keys = {'x-scheme-handler/http', 'x-scheme-handler/https', MAILTO}
    assert dict(after['Default Applications']) == {key:value for key,value in before['Default Applications'].items() if key not in keys}
    assert dict(after['Added Associations']) == dict(before['Added Associations'])
    assert b'# edit before clearing\n' in config.read_bytes()
    assert inherited.read_bytes() == original_inherited and opened() == original_launches
    record('Clear Override removes both web defaults together and clears email separately without editing inherited settings')


async def exercise(desk, base, record, sandbox, web_default, compact_geometry=None, *,
                   scheme_lookup=False, upstream_evidence=None, live_choices=False, withdrawn_choice=None,
                   dispatch_policy=False, product=ROOT,
                   chooser_mappings=None, qt_libraries=None, order=None, late_lock=None, commands=None):
    frontend, object_path, backend = (PORTAL[key] for key in ('FRONTEND', 'OBJECT', 'BACKEND'))
    bus = await PORTAL['MessageBus'](bus_address=desk.session['dbus_address'], negotiate_unix_fd=True).connect()
    caller = PORTAL['PortalClient'](bus)
    Variant = PORTAL['Variant']
    await caller.init()

    async def open_uri(uri, ask=False):
        if sandbox:
            sequence = sandbox.a.send('open-uri', uri=uri, ask=ask)
            return sandbox.event(sandbox.a, 'request', sequence)['handle']
        handle, = await caller.call(frontend, object_path, INTERFACE, 'OpenURI', 'ssa{sv}', [
            '', uri, {'handle_token': Variant('s', 'open_'+uuid4().hex), 'ask': Variant('b', ask)}])
        return handle

    async def response(handle):
        if sandbox:
            event = sandbox.event(sandbox.a, 'response', handle=handle)
            return [event['response'], event['results']]
        return await caller.response(handle)

    async def close(handle):
        if sandbox:
            sequence = sandbox.a.send('close', handle=handle)
            assert not sandbox.event(sandbox.a, 'closed', sequence)['error']
        else:
            await caller.call(frontend, handle, PORTAL['REQUEST'], 'Close')

    def opened():
        log = base/'opened.jsonl'
        return [json.loads(line) for line in log.read_text().splitlines(keepends=True)
                if line.endswith('\n')] if log.exists() else []

    def recipient(app_id, uri):
        value = wait(lambda: next((row for row in opened() if row['uri'] == uri), None),
                     'real URI handler argv')
        assert value['app_id'] == app_id, (uri, app_id, value['app_id'])
        window = wait(lambda: next((item for item in desk.state()['windows']
            if item['app_id'] == app_id and item['pid'] == value['pid'] and item['mapped']
            and item['visible'] and item['buffer']), None), 'actual Wayland handler window')
        if upstream_evidence is not None:
            delivery = dict(uri=uri, app_id=app_id, pid=value['pid'],
                window_id=window['id'], launch_instance_generation=window.get('launch_instance_generation'))
            if live_choices or dispatch_policy:
                delivery['presentation'] = portal_presentation(desk, app_id+'.desktop', window)
            upstream_evidence['deliveries'].append(delivery)
            return
        assert wait(lambda: any(app['desktop_id'] == app_id+'.desktop' and window['id'] in app['mapped_window_ids']
                                for app in desk.state()['applications']), 'worker-owned application window')

    def chooser_pid(handle):
        pid = wait(lambda: next((row['pid'] for row in HELPERS['read'](desk.run/'portal-state.json').get('requests', [])
                                if row['handle'] == handle and row['pid']), None), 'original chooser process')
        if chooser_mappings is not None:
            # The backend created the Wayland socketpair. Check its recorded
            # child PID for this request, also used by the AT-SPI probe.
            chooser_mappings[pid] = upstream_qt_mappings(pid, qt_libraries)
        return pid

    def accessibility():
        client = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
        return client(desk.session, desk.run, namespace=sandbox.a if sandbox and sandbox.flatpak_fixture else None)

    def choose(handle, window, application):
        access = accessibility()
        try:
            access.request('retarget', pid=chooser_pid(handle))
            bounds = access.node('Open Link With')['rect']
            if sandbox:
                access.node('Requested by '+sandbox.a.app_id)
            for name in (application, 'Open'):
                rect = access.node(name)['rect']
                desk.click(window, dict(x=rect[0]-bounds[0], y=rect[1]-bounds[1],
                                        width=rect[2], height=rect[3]))
        finally:
            access.close()

    async def unavailable_handler():
        uri = 'luma-fail:original-interpreter'
        upstream_evidence['direct_failed_exec_response'] = await response(await open_uri(uri))
        assert not desk.window(CHOOSER) and not opened()
        failed = await asyncio.wait_for(response(await open_uri(uri, ask=True)), timeout=10)
        assert failed == [2, {}] and not desk.window(CHOOSER) and not opened()
        upstream_evidence['unavailable_interpreter_response'] = failed
        record('explicit selection reports failure when its only installed handler has no interpreter')

        executable = base/'broken-handler'
        original = executable.read_bytes()
        executable.write_text('#!/usr/bin/env luma-missing-portal-interpreter\nexit 0\n')
        try:
            handle = await open_uri('luma-fail:missing-env-interpreter', ask=True)
            failed = await asyncio.wait_for(response(handle), timeout=10)
            assert failed == [2, {}] and not desk.window(CHOOSER) and not opened()
            upstream_evidence['unavailable_env_interpreter_response'] = failed
            record('explicit selection excludes a script whose env interpreter is missing from PATH')
        finally:
            executable.write_bytes(original)

        interpreter = base/'uri-handler-interpreter'
        interpreter.symlink_to('/bin/sh')
        executable.write_text(f'#!/usr/bin/env -S {interpreter} -e\nexit 0\n')
        try:
            handle = await open_uri('luma-fail:removed-interpreter', ask=True)
            window = wait(lambda: desk.window(CHOOSER), 'valid script handler offered by the original Portal')
            interpreter.unlink()
            choose(handle, window, 'Broken URI Handler')
            failed = await response(handle)
            assert failed == [2, {}] and not opened()
            upstream_evidence['interpreter_removed_at_confirmation_response'] = failed
            record('the chooser rechecks a valid env -S script when its interpreter disappears before confirmation')
        finally:
            executable.write_bytes(original)

    def open_bounds(access, window):
        dialog_x, dialog_y, _, _ = access.node('Open Link With')['rect']
        x, y, width, height = access.node('Open', 'push button')['rect']
        return (x - dialog_x + window['x'] - window['geometry_offset']['x'],
                y - dialog_y + window['y'] - window['geometry_offset']['y'], width, height)

    @contextmanager
    def held_open(access, window):
        def pixel(point):
            frame = capture(desk.session['display'], desk.session['xauthority'], None, desk.session['host_window'])
            return frame.getpixel(point)

        bounds = open_bounds(access, window)
        x, y, width, height = bounds
        point = x + width // 4, y + height - 6
        idle = pixel(point)
        desk.send('mousemove', *point, 'mousedown', 1)
        try:
            pressed = wait(lambda: current if (current := pixel(point)) != idle else None,
                           'the original Open button shows its pressed color')
            yield dict(before=bounds, point=point, idle=idle, pressed=pressed)
        finally:
            desk.send('mouseup', 1)

    async def withdraw_default():
        profile = base/'profile'
        entry = profile/'data/applications'/(APP_B+'.desktop')
        original = path_identity(entry), entry.read_bytes()
        proof = upstream_evidence['withdrawn_choice'] = dict(mode='default')
        # Verify the actual offer and Qt runtime, then cancel without changing it.
        handle = await open_uri('luma-retire:cancel', ask=True)
        wait(lambda: desk.window(CHOOSER), 'single-handler chooser')
        access = accessibility()
        try:
            access.request('retarget', pid=chooser_pid(handle))
            access.node('URI Handler B', 'list item')
            access.node('Cancel', 'push button', focused=True)
            desk.send('key', 'Escape')
            assert await response(handle) == [1, {}] and not opened()
        finally:
            access.close()
        first = 'luma-retire:before'
        assert await response(await open_uri(first)) == [0, {}]
        recipient(APP_B, first)
        assert upstream_evidence['deliveries'][-1]['launch_instance_generation']
        delivered = opened()
        assert len(delivered) == 1 and not desk.window(CHOOSER)
        record('the sole app opens a native URI through the application worker after explicit cancellation')

        config = profile/'config/mimeapps.list'
        proof['monitor'] = config_monitor(desk.session['portal_frontend_pid'], config.parent)
        after = ConfigParser(interpolation=None)
        after.optionxform = str
        after.read(config)
        for section in ('Default Applications', 'Added Associations'):
            assert after[section].pop(SINGLE) == APP_B+'.desktop;'
        after['Removed Associations'] = {SINGLE: APP_B+'.desktop;'}
        temp = config.with_suffix('.new')
        with temp.open('w') as stream:
            after.write(stream, space_around_delimiters=False)
        temp.replace(config)
        uri = 'luma-retire:withdrawn'
        proof['rejection'] = await response(await open_uri(uri))
        if proof['rejection'] == [0, {}]:
            proof['unexpected_delivery'] = wait(lambda: next((item for item in opened() if item['uri'] == uri), None),
                                                 'recipient of the withdrawn default')
        assert (path_identity(entry), entry.read_bytes()) == original
        assert proof['rejection'] == [2, {}] and opened() == delivered and not desk.window(CHOOSER)
        record('explicit withdrawal prevents a second silent launch of the still-installed default')

    async def withdraw_association():
        # The program itself remains installed. Its desktop file and launch
        # fingerprint must not suffice once the user withdraws this handler.
        uri = 'https://example.invalid/association-removed'
        profile = base/'profile'
        entry = profile/'data/applications'/(APP_B+'.desktop')
        config_path = profile/'config/mimeapps.list'
        original = entry.read_bytes()
        identity = path_identity(entry)
        handle = await open_uri(uri, ask=True)
        window = wait(lambda: desk.window(CHOOSER), 'original chooser mapped')
        access = accessibility()
        proof = upstream_evidence['withdrawn_choice'] = dict(mode=withdrawn_choice)
        try:
            pid = chooser_pid(handle)
            access.request('retarget', pid=pid)
            access.press('URI Handler B', 'list item')
            access.node('URI Handler B', 'list item', selected=True)
            assert not opened()
            proof['monitor'] = config_monitor(desk.session['portal_frontend_pid'], profile/'config')
            with held_open(access, window):
                after = ConfigParser(interpolation=None)
                after.optionxform = str
                after.read(config_path)
                after['Added Associations'][HTTPS] = APP_A+'.desktop;'
                after['Removed Associations'] = {HTTPS: APP_B+'.desktop;'}
                temp = config_path.with_suffix('.new')
                with temp.open('w') as stream:
                    after.write(stream, space_around_delimiters=False)
                temp.replace(config_path)
                if withdrawn_choice == 'held':
                    wait(lambda: not access.find('URI Handler B', 'list item'), 'retired handler withdrawn')
                    access.node('Cancel', 'push button', focused=True)
            assert path_identity(entry) == identity and entry.read_bytes() == original
            await asyncio.sleep(.35)
            current = desk.window(CHOOSER)
            if current:
                assert current['id'] == window['id'] and chooser_pid(handle) == pid
                wait(lambda: not access.find('URI Handler B', 'list item'), 'retired handler removed')
                access.node('Cancel', 'push button', focused=True)
                assert 'enabled' not in access.node('Open', 'push button')['states']
                access.node('URI Handler A', 'list item')
                desk.send('key', 'Escape')
                proof['cancel'] = await response(handle)
                assert proof['cancel'] == [1, {}]
            else:
                assert withdrawn_choice == 'immediate'
                proof['rejection'] = await response(handle)
                if proof['rejection'] == [0, {}]:
                    proof['unexpected_delivery'] = wait(opened, 'recipient of the retired choice')
                assert proof['rejection'] in ([1, {}], [2, {}])
            assert not opened()
            record('removing an association with Open pressed prevents launch without uninstalling the handler')
        finally:
            access.close()

    async def refresh_choices():
        profile = base/'profile'
        applications = profile/'data/applications'

        def monitors():
            frontend_pid = desk.session['portal_frontend_pid']
            return {name: config_monitor(frontend_pid, profile/name) for name in ('config', 'data/applications')}

        def associate(mime, *members):
            for path, section in ((applications/'mimeinfo.cache', 'MIME Cache'),
                                  (profile/'config/mimeapps.list', 'Added Associations')):
                config = ConfigParser()
                config.read(path)
                config[section][mime] = ''.join(f'{app}.desktop;' for app in members)
                temporary = path.with_suffix('.new')
                with temporary.open('w') as stream:
                    config.write(stream, space_around_delimiters=False)
                temporary.replace(path)

        uri = 'https://example.invalid/live-choices?q=first%20and%20last#keep'
        handle = await open_uri(uri, ask=True)
        window = wait(lambda: desk.window(CHOOSER), 'original chooser mapped')
        access = accessibility()
        try:
            pid = chooser_pid(handle)
            access.request('retarget', pid=pid)
            access.press('URI Handler B', 'list item')
            access.node('URI Handler B', 'list item', selected=True)
            assert not access.find('URI Handler C', 'list item') and not opened()
            upstream_evidence['monitors_before_add'] = monitors()
            with held_open(access, window):
                associate(HTTPS, APP_A, APP_B, APP_C)
                install_handler(profile, base, APP_C, (HTTPS,), product)
                try:
                    access.node('URI Handler C', 'list item')
                finally:
                    upstream_evidence['monitors_after_add'] = monitors()
                access.node('URI Handler B', 'list item', selected=True)
            await asyncio.sleep(.35)
            assert desk.window(CHOOSER)['id'] == window['id'] and chooser_pid(handle) == pid and not opened()
            record('addition refreshes the original chooser, preserves selection by desktop ID and withdraws a held click')

            associate(HTTPS, APP_A, APP_C)
            (applications/(APP_B+'.desktop')).unlink()
            wait(lambda: access.find('URI Handler B', 'list item') is None, 'removed handler no longer shown')
            access.node('Cancel', 'push button', focused=True)
            assert 'enabled' not in access.node('Open', 'push button')['states']
            assert desk.window(CHOOSER)['id'] == window['id'] and chooser_pid(handle) == pid and not opened()
            record('removal clears only the retired selection and keeps the same chooser open with Open disabled')
        finally:
            access.close()
        choose(handle, window, 'URI Handler C')
        assert await response(handle) == [0, {}]
        recipient(APP_C, uri)
        assert len(opened()) == 1
        record('a fresh confirmation opens the exact URI once in the newly registered Wayland application')
        record('the Portal launch matches its mapped Dock identity and application service records')

        delivered = upstream_evidence['deliveries'][-1]
        presentation = delivered['presentation']
        note = desk.open_app('Luma Notes', 'org.luma.Probe', desktop_id='org.luma.Notes.desktop')
        wait(lambda: any(w['id'] == note['id'] and w['active'] for w in desk.state()['windows']),
             'real Notes window gets focus before switching')
        desk.send('keydown', 'Super_L', 'key', 'Tab')
        try:
            switcher = wait(lambda: state if (state := desk.state()['switcher'])['active'] else None,
                            'real application switcher opened by keyboard')
            entry = next(item for item in switcher['entries'] if item['id'] == switcher['selected'])
            assert (entry['application'], entry['window'], entry['name']) == (
                presentation['application'], delivered['window_id'], presentation['name'])
            presentation['switcher_entry'] = entry
        finally:
            desk.send('keyup', 'Super_L')
        wait(lambda: any(w['id'] == delivered['window_id'] and w['active'] for w in desk.state()['windows']),
             'switcher focuses the original Portal handler on confirmation')
        record('the keyboard switcher shows the desktop entry name and focuses its actual Portal window')

        # A fixture-only scheme has no installed browser as a fallback.
        fixture_mime = 'x-scheme-handler/luma-live-choices'
        associate(fixture_mime, APP_A, APP_C)
        for app_id in (APP_A, APP_C):
            install_handler(profile, base, app_id, (HTTPS, fixture_mime), product)
        handle = await open_uri('luma-live-choices://fixture/no-current-handlers', ask=True)
        window = wait(lambda: desk.window(CHOOSER), 'second chooser mapped')
        access = accessibility()
        try:
            access.request('retarget', pid=chooser_pid(handle))
            access.node('URI Handler C', 'list item')
            associate(fixture_mime)
            for app_id in (APP_A, APP_C):
                (applications/(app_id+'.desktop')).unlink()
            access.node('No applications available')
            assert 'enabled' not in access.node('Open', 'push button')['states']
            assert desk.window(CHOOSER)['id'] == window['id']
            desk.send('key', 'Escape')
            assert await response(handle) == [1, {}]
            assert len(opened()) == 1
            record('an empty offer explains the missing applications and can still be dismissed normally')
        finally:
            access.close()

    async def compact():
        def resize(width, height):
            # Resize only the private Xvfb host window. The remote viewer's minimum is wider.
            subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), str(width), str(height)],
                           env=desk.env, check=True, timeout=5)

            def resized():
                output = desk.state()['outputs'][0]
                return output if (output['width'], output['height']) == (width, height) else None

            return wait(resized, 'resized private output')

        def inspect(label, output, *, resized=None):
            def ready():
                item = desk.window(CHOOSER)
                if item and item['active'] and not item['layout_pending'] and (resized is None or resized(item)):
                    return item

            window = wait(ready, 'active link chooser at ' + label)
            value = compact_geometry[label] = {
                'output': {key: output[key] for key in ('x', 'y', 'width', 'height', 'work_area')},
                'window': {key: window[key] for key in ('id', 'x', 'y', 'width', 'height', 'buffer')},
            }
            area = output['work_area']
            for axis, size in (('x', 'width'), ('y', 'height')):
                assert area[axis] <= window[axis] < window[axis]+window[size] <= area[axis]+area[size], value
            return window

        guarded_uri = 'https://example.invalid/moved-open'
        handle = await open_uri(guarded_uri, ask=True)
        initial = inspect('held-open-initial', resize(440, 490))
        access = accessibility()
        try:
            access.request('retarget', pid=chooser_pid(handle))
            with held_open(access, initial) as gesture:
                moved = inspect('held-open-moved', resize(420, 490),
                                resized=lambda item: item['width'] < initial['width'])
                moved_bounds = open_bounds(access, moved)
                nx, ny, nw, nh = moved_bounds
                compact_geometry['held-open-moved']['open'] = dict(gesture, after=moved_bounds)
                px, py = gesture['point']
                assert moved['id'] == initial['id'] and moved_bounds != gesture['before']
                assert nx <= px < nx + nw and ny <= py < ny + nh
            # Wait through the release and the portal's queued launch decision.
            await asyncio.sleep(.35)
            remaining = desk.window(CHOOSER)
            if not remaining or opened():
                unexpected = await response(handle)
                compact_geometry['held-open-moved']['unexpected_response'] = unexpected
                if unexpected == [0, {}]:
                    recipient(APP_A, guarded_uri)
                raise AssertionError('the old held press closed the chooser: ' + repr(unexpected))
            assert remaining['id'] == initial['id']
            desk.send('mousemove', nx + nw // 2, ny + nh // 2, 'click', 1)
            assert await response(handle) == [0, {}]
            recipient(APP_A, guarded_uri)
            delivered_count = len(opened())
            assert delivered_count == 1
            record('moving Open withdraws the held press inside the moved button and a new click confirms the same request')
        finally:
            access.close()

        small = resize(320, 280)
        uri = 'https://example.invalid/compact/'+('sample%20segment/'*12)+'?one=%26#keep'
        handle = await open_uri(uri, ask=True)
        original = inspect('initial', small)
        capture(desk.session['display'], desk.session['xauthority'], base/'initial-open-link.png',
                desk.session['host_window'])
        access = accessibility()
        try:
            access.request('retarget', pid=chooser_pid(handle))

            def control(window, label, name, **states):
                bounds = access.node('Open Link With')['rect']
                x, y, width, height = access.node(name, **states)['rect']
                x, y = x-bounds[0], y-bounds[1]
                box = dict(x=x, y=y, width=width, height=height)
                compact_geometry[label].setdefault('controls', {})[name] = box
                assert 0 <= x < x+width <= window['width'] and 0 <= y < y+height <= window['height'], box
                return box

            # The scrollable address exposes the full text extent. Its top and horizontal extent are on screen.
            bounds = access.node('Open Link With')['rect']
            address = access.node('Link address')['rect']
            applications = control(original, 'initial', 'Applications')
            assert 0 <= address[0]-bounds[0] < address[0]-bounds[0]+address[2] <= applications['x'], address
            assert applications['y'] <= address[1]-bounds[1] < applications['y']+applications['height'], address
            if sandbox:
                control(original, 'initial', 'Requested by '+sandbox.a.app_id)
            for name in ('Cancel', 'Open'):
                button = control(original, 'initial', name)
                assert applications['y']+applications['height'] <= button['y'], button
            record('the chooser and its address, list and buttons fit the initial narrow and short output')
            access.node('Cancel', 'push button', focused=True)
            desk.send('key', 'shift+Tab')
            access.node('URI Handler A', 'list item', focused=True, selected=True)
            desk.send('key', 'Down')
            access.node('URI Handler B', 'list item', focused=True, selected=True)
            desk.send('key', 'Up')
            access.node('URI Handler A', 'list item', focused=True, selected=True)
            assert len(opened()) == delivered_count
            record('the initially safe Cancel focus leads back to the real application rows for keyboard selection')

            wide = resize(640, 490)
            window = inspect('expanded', wide, resized=lambda item: item['width'] > original['width']
                             and item['height'] > original['height'])
            assert window['id'] == original['id'], window
            desk.send('type', '--clearmodifiers', 'zz')
            access.node('URI Handler A', 'list item', focused=True, selected=True)
            desk.send('type', '--clearmodifiers', 'uri handler b')
            access.node('URI Handler B', 'list item', focused=True, selected=True)
            desk.send('key', 'Return')
            access.node('URI Handler B', 'list item', focused=True, selected=True)
            assert len(opened()) == delivered_count
            record('typing a matching name selects the original row and Return on that row does not open the URI')

            small = resize(320, 280)
            window = inspect('restored', small, resized=lambda item: item['width'] == original['width']
                             and item['height'] == original['height'])
            assert window['id'] == original['id'], window
            applications = control(window, 'restored', 'Applications')
            chosen = control(window, 'restored', 'URI Handler B', role='list item', focused=True, selected=True)
            assert applications['y'] <= chosen['y'] < chosen['y']+chosen['height'] <= applications['y']+applications['height']
            access.press('URI Handler A', 'list item')
            access.node('URI Handler A', 'list item', focused=True, selected=True)
            access.press('URI Handler B', 'list item')
            access.node('URI Handler B', 'list item', focused=True, selected=True)
            assert len(opened()) == delivered_count
            record('AT-SPI Press selects the original application row without confirming Open')
            with held_open(access, window):
                desk.send('key', 'Up')
                access.node('URI Handler A', 'list item', focused=True, selected=True)
            await asyncio.sleep(.35)
            current = desk.window(CHOOSER)
            assert current and current['id'] == window['id'] and len(opened()) == delivered_count
            desk.send('key', 'Down')
            access.node('URI Handler B', 'list item', focused=True, selected=True)
            record('changing the choice while Open is held withdraws the press and preserves the new selection')
            open_button = control(window, 'restored', 'Open')
            capture(desk.session['display'], desk.session['xauthority'], base/'compact-open-link.png',
                    desk.session['host_window'])
            assert len(opened()) == delivered_count
            desk.click(window, open_button)
            assert await response(handle) == [0, {}]
            recipient(APP_B, uri)
            assert len(opened()) == delivered_count + 1
            record('shrinking retains the selected handler and clicking Open delivers the exact original long URI')
        finally:
            access.close()

        handle = await open_uri('https://example.invalid/compact-cancel', ask=True)
        inspect('cancel', small)
        desk.send('key', 'space')
        assert await response(handle) == [1, {}] and len(opened()) == delivered_count + 1
        record('Space on the initially focused Cancel button closes the compact chooser without opening the link')

    try:
        if withdrawn_choice == 'default':
            await withdraw_default()
            return
        if withdrawn_choice:
            await withdraw_association()
            return
        if live_choices:
            await unavailable_handler()
            await refresh_choices()
            return
        if compact_geometry is not None:
            await compact()
            return
        version, = await caller.call(frontend, object_path, 'org.freedesktop.DBus.Properties', 'Get',
                                     'ss', [INTERFACE, 'version'])
        assert version.value >= 1
        await caller.call(backend, object_path, 'org.luma.impl.portal.OpenURI', 'Launch',
                          'ossba(ttutxtxt)h', [object_path+'/request/test/forged', APP_A+'.desktop',
                                              'https://example.invalid/', False, [], 0],
                          error='org.freedesktop.DBus.Error.AccessDenied')
        if scheme_lookup:
            await caller.call(backend, object_path, 'org.luma.impl.portal.OpenURI', 'GetSchemeHandlers',
                              's', ['https'], error='org.freedesktop.DBus.Error.AccessDenied')
            record('an ordinary caller cannot use the frontend-only scheme handler lookup')
        denied = desk.control.request('worker_register_portal_instance', worker_generation='1',
            portal_sequence='1', desktop_id=APP_A+'.desktop', pid=os.getpid(), start_ticks='1',
            process_handle_generation='1')
        assert denied['status'] == 'rejected', denied
        assert not opened()
        record('standard OpenURI is exported and a direct client cannot invoke the private launch method')

        first = 'https://example.invalid/first%20link?one=1&two=%26#keep'
        assert await response(await open_uri(first)) == [0, {}]
        recipient(APP_A, first)
        assert not desk.window(CHOOSER)
        record('the configured HTTPS default receives the exact URI in its real Wayland window')

        second = 'https://example.invalid/chosen'
        handle = await open_uri(second, ask=True)
        chooser = wait(lambda: desk.window(CHOOSER), 'actual AppChooser window')
        assert len(opened()) == 1
        choose(handle, chooser, 'URI Handler B')
        assert await response(handle) == [0, {}]
        recipient(APP_B, second)
        record('ask mode launches only the alternative actually selected in the native chooser')

        if late_lock is not None:
            from validation_portal_order import delayed_choice
            uri = 'https://example.invalid/late-lock'
            handle = await open_uri(uri, ask=True)
            window = wait(lambda: desk.window(CHOOSER), 'actual chooser before the delayed URI reply')
            late_lock['chooser'] = chooser_pid(handle)
            with delayed_choice(desk, commands, late_lock):
                choose(handle, window, 'URI Handler B')
                assert handle not in caller.replies and len(opened()) == 2
            reply = await response(handle)
            late_lock.update(status=reply[0], outputs=list(reply[1]))
            if reply[0] == 0:
                wait(lambda: any(row['uri'] == uri and row['app_id'] == APP_B for row in opened()),
                     'the handler received the exact URI')
            late_lock['launches'] = len(opened())-2
            if late_lock['mode'] == 'control':
                assert reply == [0, {}] and len(opened()) == 3, late_lock
                recipient(APP_B, uri)
                record('without a lock the delayed choice delivers the URI once to the selected application')
                return
            assert reply == [2, {}] and len(opened()) == 2, late_lock
            record('a lock after the chooser exited invalidates its approved URI before execution')
            if late_lock['mode'] == 'round-trip':
                fresh = 'https://example.invalid/fresh'
                handle = await open_uri(fresh, ask=True)
                choose(handle, wait(lambda: desk.window(CHOOSER), 'new URI chooser after unlock'), 'URI Handler B')
                assert await response(handle) == [0, {}]
                recipient(APP_B, fresh)
                assert len(opened()) == 3
                record('after unlocking the selected handler receives only the freshly approved URI')
            return

        if order is not None:
            from validation_portal_order import cancel_application
            access = accessibility()
            try:
                for label in ('cancel_only', 'cancel_first'):
                    uri = 'https://example.invalid/'+label
                    handle = await open_uri(uri, ask=True)
                    window = wait(lambda: (w := desk.window(CHOOSER)) and w['active'] and w,
                                  'active chooser for ordered cancellation')
                    access.request('retarget', pid=chooser_pid(handle))
                    with cancel_application(desk, access, window, 'URI Handler B', order, label) as evidence:
                        reply = await response(handle)
                        evidence.update(status=reply[0], outputs=list(reply[1]))
                    if reply[0] == 0:
                        # On a regression the response may precede the real recipient's first frame.
                        recipient(APP_B, uri)
                    evidence['launches'] = len(opened())-2
                    assert reply == [1, {}] and len(opened()) == 2, evidence
                    wait(lambda: not desk.window(CHOOSER), 'cancelled chooser retires')
            finally:
                access.close()
            record('keyboard cancellation prevents a queued click from launching the selected application')

        handle = await open_uri('https://example.invalid/closed', ask=True)
        wait(lambda: desk.window(CHOOSER), 'second native chooser')
        await close(handle)
        wait(lambda: not desk.window(CHOOSER), 'closed original chooser retires')
        assert len(opened()) == 2
        record('closing the original request before confirmation does not launch a handler')

        handle = await open_uri('https://example.invalid/cancelled', ask=True)
        chooser = wait(lambda: desk.window(CHOOSER), 'chooser for cancellation')
        desk.click(chooser, dict(x=15, y=100, width=4, height=4))
        desk.send('key', 'Escape')
        assert await response(handle) == [1, {}]
        assert len(opened()) == 2
        record('explicit user cancellation leaves the original URI unopened')

        broken = await response(await open_uri('luma-fail:broken'))
        assert len(opened()) == 2
        if upstream_evidence is not None:
            upstream_evidence['broken_handler_response'] = broken
            record(f'the isolated broken handler received response {broken[0]}')
        else:
            assert broken == [2, {}]
            record('an executable whose real exec fails returns a standard unsuccessful response')

        if dispatch_policy:
            store = 'org.freedesktop.impl.portal.PermissionStore'
            endpoint = (store, '/org/freedesktop/impl/portal/PermissionStore', store)
            key = ['desktop-used-apps', HTTPS]
            await caller.call(*endpoint, 'Lookup', 'ss', key, error='org.freedesktop.portal.Error.NotFound')
            policy = Variant('a{sv}', {'always-ask': Variant('b', True)})
            await caller.call(*endpoint, 'Set', 'sbsa{sas}v', [key[0], True, key[1], {}, policy])
            try:
                handle = await open_uri('https://example.invalid/explicit-policy')
                wait(lambda: desk.window(CHOOSER), 'explicit always-ask policy despite the HTTPS default')
                await close(handle)
                wait(lambda: not desk.window(CHOOSER), 'dismissed policy chooser')
                permissions, data = await caller.call(*endpoint, 'Lookup', 'ss', key)
                assert permissions == {} and data.value['always-ask'].value is True and len(opened()) == 2
                record('the session default leaves no stored preference and honors an explicit always-ask record')
            finally:
                await caller.call(*endpoint, 'Delete', 'ss', key)

            # The file passes interpreter preflight but the kernel rejects its format.
            executable = base/'broken-handler'
            original = executable.read_bytes()
            try:
                executable.write_bytes(b'Invalid executable image\n')
                assert await response(await open_uri('luma-fail:bad-image')) == [2, {}]
                wait(lambda: any(row['desktop_id'] == 'org.luma.PortalUriFail.desktop'
                                 and row['execution_state'] == 'exec_failed' for row in
                                 HELPERS['read'](desk.run/'application-service-state.json')['launches']),
                     'actual exec failure recorded by the application worker')
                assert len(opened()) == 2
                record('kernel exec rejection reaches the requester as failure with no fallback launch')
            finally:
                executable.write_bytes(original)

        if upstream_evidence is None or dispatch_policy:
            supervisor = desk.session['session_pid']
            pidfd = os.pidfd_open(supervisor)
            try:
                signal.pidfd_send_signal(pidfd, signal.SIGSTOP)
                try:
                    stat = Path('/proc', str(supervisor), 'stat')
                    wait(lambda: stat.read_text().rsplit(') ', 1)[1][0] == 'T', 'original worker has stopped')
                    assert await response(await open_uri('https://example.invalid/expired')) == [2, {}]
                finally:
                    signal.pidfd_send_signal(pidfd, signal.SIGCONT)
            finally:
                os.close(pidfd)
            log = desk.run/'application-authority.jsonl'
            wait(lambda: 'Invalid or expired portal launch' in log.read_text(), 'resumed worker rejects the expired request')
            assert len(opened()) == 2
        recovered = 'https://example.invalid/after-timeout'
        assert await response(await open_uri(recovered)) == [0, {}]
        recipient(APP_A, recovered)
        assert len(opened()) == 3
        record('a request after the failed executable launches normally' if upstream_evidence is not None and not dispatch_policy else
               'the real stalled worker rejects the expired original and a subsequent request launches normally')
        if web_default:
            original, = await caller.call('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                                          'GetNameOwner', 's', [frontend])
            uri = 'http://example.invalid/before-save%20link'
            assert await response(await open_uri(uri)) == [0, {}]
            recipient(APP_B, uri)
            original_mail = 'mailto:before+draft@example.invalid?subject=Original%20draft'
            assert await response(await open_uri(original_mail)) == [0, {}]
            recipient(APP_A, original_mail)
            settings = save_web_default(desk, base, opened, record)
            save_email_default(settings, base, opened, record)
            for scheme in ('http', 'https'):
                uri = f'{scheme}://example.invalid/after-save%20link?flag=%26#fragment'
                assert await response(await open_uri(uri)) == [0, {}]
                recipient(APP_C, uri)
            mail = 'mailto:local+draft@example.invalid?subject=New%20draft&body=Line%201%0ALine%202'
            assert await response(await open_uri(mail)) == [0, {}]
            recipient(APP_C, mail)
            current, = await caller.call('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                                         'GetNameOwner', 's', [frontend])
            assert current == original and len(opened()) == 8 and not desk.window(CHOOSER)
            record('the same OpenURI frontend delivers exact HTTP, HTTPS and mailto URIs to the saved defaults')

            manual = 'https://example.invalid/chosen-after-save'
            handle = await open_uri(manual, ask=True)
            chooser = wait(lambda: desk.window(CHOOSER), 'the explicit ask still opens the native chooser')
            choose(handle, chooser, 'URI Handler B')
            assert await response(handle) == [0, {}]
            recipient(APP_B, manual)
            assert len(opened()) == 9
            record('an explicit chooser selection still overrides the newly saved default for that request')

            clear_link_defaults(settings, base, opened, record)
            for handler, uri in (
                (APP_B, 'http://example.invalid/inherited'),
                (APP_A, 'https://example.invalid/inherited'),
                (APP_A, 'mailto:inherited@example.invalid?subject=Inherited%20draft'),
            ):
                assert await response(await open_uri(uri)) == [0, {}]
                recipient(handler, uri)
            current, = await caller.call('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                                         'GetNameOwner', 's', [frontend])
            assert current == original and len(opened()) == 12 and not desk.window(CHOOSER)
            record('the original OpenURI frontend uses the inherited web and email handlers after the overrides are cleared')
    finally:
        bus.disconnect()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    add_chooser_runtime_check(parser)
    parser.add_argument('--sandbox', action='store_true')
    parser.add_argument('--flatpak-fixture', type=Path, metavar='DIR',
                        help='exercise the real Flatpak clients and document service')
    runtime = parser.add_mutually_exclusive_group()
    runtime.add_argument('--upstream-portal', action='store_true',
                         help='run stock Portal and record launch ownership and failure-response differences')
    runtime.add_argument('--upstream-portal-version', choices=('1.22.1',))
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument('--web-default', action='store_true')
    scope.add_argument('--compact', action='store_true')
    scope.add_argument('--late-lock', choices=('locked', 'round-trip', 'control'),
                       help='delay the private backend until after approval, optionally locking the desktop')
    scope.add_argument('--chooser-order', action='store_true',
                       help='check keyboard cancellation followed by a queued Open click over RFB')
    scope.add_argument('--dispatch-policy', action='store_true',
                       help='check explicit policy, kernel exec errors and worker expiry with the stock Portal')
    scope.add_argument('--withdrawn-choice', choices=('held', 'immediate', 'default'),
                       help='remove the chosen URI association without deleting its desktop file')
    scope.add_argument('--live-choices', action='store_true',
                       help='check live handler registration with the stock Portal 1.22.1')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.flatpak_fixture:
        args.flatpak_fixture = args.flatpak_fixture.resolve(strict=True)
        args.sandbox = True
    if args.upstream_portal and (args.installed_bundle or args.compact):
        parser.error('--upstream-portal requires a workspace run outside the compact chooser check')
    if args.upstream_portal_version and (not args.live_choices or args.installed_bundle or args.sandbox):
        parser.error('--upstream-portal-version requires a workspace run with --live-choices and without --sandbox')
    if args.live_choices and args.sandbox:
        parser.error('--live-choices needs the native application fixture')
    if args.chooser_order and (args.sandbox or not args.remote_input):
        parser.error('--chooser-order requires --remote-input and the native application fixture')
    product, bundle, launch = ROOT, None, HELPERS['launch']
    from portal_frontend import default_version

    portal_version = args.upstream_portal_version or (None if args.upstream_portal else default_version())
    if args.installed_bundle:
        store, bundle_name = args.installed_bundle
        product, bundle, launch = HELPERS['installed_launch'](store, bundle_name)
        portal_version = bundle.get('portal', {}).get('version')
    if args.withdrawn_choice and (portal_version != '1.22.1' or args.sandbox):
        parser.error('--withdrawn-choice requires Portal 1.22.1 and the native application fixture')
    if args.live_choices and portal_version != '1.22.1':
        parser.error('--live-choices requires Portal 1.22.1')
    if args.dispatch_policy and (portal_version != '1.22.1' or args.sandbox):
        parser.error('--dispatch-policy requires Portal 1.22.1 and the native application fixture')
    if args.late_lock and (portal_version != '1.22.1' or args.sandbox):
        parser.error('--late-lock requires Portal 1.22.1 and the native application fixture')
    if args.sandbox:
        enter_namespace(Path(__file__).resolve())
    base = Path(tempfile.mkdtemp(prefix='open-uri-portal-', dir=verification_root(ROOT)))
    print(base, flush=True)
    home, profile, run = (base/name for name in ('home', 'profile', 'desktop'))
    home.mkdir(mode=0o700)
    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in reference]
    names = ('scripts/portal_backend.py', 'scripts/portal_open_uri.py', 'scripts/portal_uri_chooser.py',
             'scripts/mime_associations.py', 'scripts/filename_jump.py', 'ui/Luma/NameJump.qml',
             'scripts/output_observer.py',
             'scripts/application_service.py', 'scripts/application_model.py', 'scripts/application_content.py',
             'scripts/desktop_catalog.py', 'scripts/run-session.py', 'portal/luma.portal',
             'shell/Shell.qml', 'shell/main.py',
             'portal/ConsentButton.qml', 'portal/OpenLink.qml',
             'scripts/document_portal_probe.py', 'scripts/document_portal_validation.py', 'scripts/portal_sandbox.py',
             'crates/luma-compositor/src/launch_intents.rs', 'crates/luma-compositor/src/control.rs',
             'crates/luma-compositor/src/applications.rs', 'crates/luma-compositor/src/switcher.rs',
             'crates/luma-compositor/src/launch_intents/capacity.rs', 'scripts/application_exec_gate.py')
    if (product/'scripts/portal_qt.py').is_file():
        names += ('scripts/portal_qt.py',)
    if not portal_version:
        names += ('dependencies/portal/frontend-source.json', 'dependencies/portal/0002-openuri-through-luma-worker.patch')
    if portal_version:
        names += ('dependencies/portal/modern-source.json',)
        names += tuple(name for name in ('scripts/portal_permission_bridge.py', 'scripts/portal_chooser_hints.py')
                       if (product/name).is_file())
    inputs = [Path(__file__), PROBE, ROOT/'scripts/validation.py']
    if args.withdrawn_choice:
        names += ('scripts/mime_preferences.py', 'scripts/session_bus_services.py')
    if args.chooser_order or args.late_lock or args.withdrawn_choice:
        inputs.extend(ROOT/name for name in ('scripts/validation_portal_order.py', 'scripts/validation_remote.py',
                                            'scripts/verify-shell-accessibility.py', 'tests/clients/atspi_probe.py'))
    if not portal_version:
        inputs.append(ROOT/('dependencies/portal/upstream-source.json' if args.upstream_portal else SCHEME_HANDLER_PATCH))
    if args.web_default:
        inputs.extend(ROOT/name for name in (
            'settings/Displays.qml', 'settings/DefaultApplications.qml', 'settings/default_applications.py',
            'scripts/default_applications_model.py', 'scripts/default_applications_worker.py',
            'scripts/content_handlers.py', 'scripts/mime_preferences.py',
        ))
    result = dict(passed=False, remote_input=args.remote_input, sandbox=args.sandbox, web_default=args.web_default, checks=[],
                  sources={str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in inputs})
    result['sources'].update({name: hashlib.sha256((product/name).read_bytes()).hexdigest() for name in names})
    compact_geometry = result.setdefault('compact_geometry', {}) if args.compact else None
    qt_libraries = chooser_libraries(args, product)
    chooser_mappings = result.setdefault('chooser_qt', {}) if qt_libraries is not None else None
    upstream = result.setdefault('upstream', dict(deliveries=[])) if args.upstream_portal or portal_version else None
    if portal_version:
        upstream['version'] = portal_version
    def record(note):
        result['checks'].append(note)
        print(note, flush=True)
    try:
        extra_args = ['--with-portal']
        commands = late_lock = None
        if args.late_lock:
            from validation_portal_order import choice_locker
            locker, protocol, commands, wrapper = choice_locker(base, PORTAL['LOCK']['build_fixture'])
            result.update(locker_sha256=hashlib.sha256(locker.read_bytes()).hexdigest(),
                          lock_protocol_sha256=hashlib.sha256(protocol.read_bytes()).hexdigest())
            late_lock = result['late_lock'] = dict(mode=args.late_lock)
            extra_args.extend(('--session-locker', str(wrapper)))
        if args.flatpak_fixture:
            from flatpak_document_client import fixture_digests
            result['flatpak_fixture'] = fixture_digests(args.flatpak_fixture)
            extra_args.append('--with-flatpak-document-portal')
        elif args.sandbox:
            extra_args.append('--with-document-portal')
        if bundle:
            proof = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
            result['installed_bundle'] = bundle
            product_names = (PROBE.relative_to(ROOT).as_posix(), *names)
            if (product/SCHEME_HANDLER_PATCH).is_file():
                product_names += (SCHEME_HANDLER_PATCH,)
            result['product_source_sha256'] = {
                name: hashlib.sha256((product/name).read_bytes()).hexdigest()
                for name in product_names
            }
        else:
            extra_args.extend(('--profile', args.profile))
        if args.upstream_portal_version:
            extra_args.extend(('--upstream-portal-version', args.upstream_portal_version))
        elif args.upstream_portal:
            extra_args.append('--with-upstream-portal')
        install(profile, base, args.web_default, product=product, single_default=args.withdrawn_choice == 'default')
        with launch(run, home, profile, demo=False, remote=args.remote_input, extra_args=extra_args,
                    extra_env={'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'}) as (_, session):
            result['core'] = session['compositor_build']
            if bundle:
                proof['verify_compositor'](session, product, bundle)
                result['frontend_sha256'] = proof['verify_portal_frontend'](session, product)
            elif upstream is not None:
                executable = Path('/proc', str(session['portal_frontend_pid']), 'exe').resolve(strict=True)
                if portal_version:
                    from portal_upstream_runtime import verify as verify_upstream

                    assert executable == verify_upstream()/'libexec/xdg-desktop-portal'
                with executable.open('rb') as binary:
                    result['frontend_sha256'] = hashlib.file_digest(binary, 'sha256').hexdigest()
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    sandbox = SandboxValidation(session=session, run=base, result=result,
                                                flatpak_fixture=args.flatpak_fixture) if args.sandbox else None
                    try:
                        if sandbox:
                            sandbox.check_identities()
                            record('the real filtered caller and its read-only application identity were verified')
                        asyncio.run(exercise(HELPERS['Desktop'](run, session, control, remote), base, record, sandbox,
                                             args.web_default, compact_geometry,
                                             scheme_lookup=upstream is None and (product/SCHEME_HANDLER_PATCH).is_file(),
                                             upstream_evidence=upstream, live_choices=args.live_choices,
                                             withdrawn_choice=args.withdrawn_choice,
                                             dispatch_policy=args.dispatch_policy, product=product,
                                             chooser_mappings=chooser_mappings, qt_libraries=qt_libraries,
                                             late_lock=late_lock, commands=commands,
                                             order=result.setdefault('order', {}) if args.chooser_order else None))
                        if qt_libraries is not None:
                            assert chooser_mappings, 'missing chooser runtime evidence'
                    finally:
                        if sandbox:
                            sandbox.close()
                finally:
                    if remote:
                        remote.close(control)
        if args.withdrawn_choice == 'default':
            # A fresh frontend may already omit B. That cannot prove the backend rejected a stale offer.
            log = (run/'portal-frontend.log').read_text()
            _, marker, block = log.partition('Content type for luma-retire:withdrawn uri ')
            lines = block.partition('XDP: Content type for ')[0].splitlines()
            assert marker and f'XDP: Recommended handlers for luma-retire, {SINGLE}: {APP_B}' in lines, (
                'the frontend did not offer the withdrawn default to the backend')
            assert 'XDP: Refusing to skip app chooser: always-ask enabled' in lines and 'XDP: Opening app chooser' in lines
            record('the stock Portal still offered the withdrawn application to the backend')
        if args.sandbox:
            result['adopted_children_reaped'] = reap_adopted()
        assert before == [path_identity(path) for path in reference]
        record('the private application runtime retired without changing the reference display')
        if upstream is None or args.live_choices or args.withdrawn_choice or args.compact or args.late_lock:
            result['passed'] = True
        else:
            upstream['behavior_checks_completed'] = True
            upstream['application_service_ownership'] = all(
                item['launch_instance_generation'] for item in upstream['deliveries'])
            result['passed'] = upstream['application_service_ownership'] and upstream['broken_handler_response'] == [2, {}]
    except Exception:
        result['error'] = traceback.format_exc()
        raise
    finally:
        if bundle:
            record_bundle_seal(result, store, bundle_name, product, bundle)
            if result['sealed_after_run'] and 'error' not in result:
                record('the real OpenURI frontend and compositor use the selected sealed bundle')
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
    if not result['passed']:
        raise SystemExit('OpenURI acceptance failed. See the upstream evidence in result.json.')


if __name__ == '__main__':
    main()
