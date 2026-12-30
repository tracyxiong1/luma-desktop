#!/usr/bin/env python3
"""Exercise the real Launcher against cold and already-running D-Bus apps."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import runpy
import select
import subprocess
import time

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from desktop_catalog import read_entry
from portal_runtime import verify as verify_runtime
from validation import path_identity, wait
from validation_dock import activate_window, activate_window_menu, open_window_menu
from validation_orca import OrcaSpeech
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
COLD = 'org.luma.Cold-Application'
WARM = 'org.luma.WarmApplication'
DELAYED = 'org.luma.DelayedApplication'
READER = 'org.luma.DocumentReader'
ACTION_APP = 'org.luma.ActionProbe'
EXEC_APP = 'org.luma.LauncherProbe'
spec = importlib.util.spec_from_file_location('session_validation', ROOT/'scripts/verify-session-profile.py')
helpers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)


def install_service(run, base, name, mode):
    python = ROOT/'.local/venv/bin/python'
    probe = ROOT/'tests/clients/dbus_launcher_probe.py'
    program = f'"{python}" "{probe}" {name} "{base/(name+".json")}" {mode}'
    services = run/'data/dbus-1/services'
    (services/(name+'.service')).write_text(f'[D-BUS Service]\nName={name}\nExec={program}\n')


def verify_tokens(probe, members):
    tokens = probe['tokens']
    assert [row['method'] for row in tokens] == members
    assert len({row['digest'] for row in tokens}) == len(members)


def exercise(desk, base, record, owners):
    run = desk.run
    applications = run/'data/applications'
    sentinel = base/'exec-used'
    for name in (COLD, WARM, DELAYED):
        fallback = f'Exec=/usr/bin/touch {sentinel}\n' if name == COLD else ''
        (applications/(name+'.desktop')).write_text('[Desktop Entry]\nType=Application\n'
                                                     f'Name={name}\nDBusActivatable=true\n'+fallback)

    def shell():
        return helpers.read(run/'shell-state.json')

    def launch(name):
        value = helpers.read(run/'application-service-state.json')
        return next((row for row in reversed(value.get('launches', [])) if row['desktop_id'] == name+'.desktop'), None)

    def query(name):
        desk.send('key', 'Super_L+F6')
        wait(lambda: shell().get('switcher_ui', {}).get('dock_focus') == 'launcher', 'trusted Dock navigation')
        desk.send('key', 'space')
        wait(lambda: shell().get('switcher_ui', {}).get('catalog_popup_native_focused'), 'actual Launcher focus')
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', name)
        wait(lambda: [row['desktop_id'] for row in shell().get('filtered_catalog', [])] == [name+'.desktop'],
             'exact application result')

    def proved_window(name):
        snapshot = desk.state()
        slot = launch(name)
        if not slot or slot['state'] != 'running':
            return None
        app = next((app for app in snapshot['applications'] if app['desktop_id'] == name+'.desktop'
                    and app['instance'] == slot['instance'] and app['identity_source'] == 'session_launch'), None)
        return next((w for w in snapshot['windows'] if app and w['application'] == app['id'] and w['mapped']
                     and w['active'] and w['pid'] == slot['pid']), None)

    def observation(name, calls):
        result = helpers.read(base/(name+'.json'))
        return result if result.get('calls') == calls else None

    def accepted(name, calls):
        record_value = wait(lambda: observation(name, calls), 'the original service received Activate')
        verify_tokens(record_value, ['Activate']*calls)
        if record_value['pid'] not in owners:
            owners[record_value['pid']] = os.pidfd_open(record_value['pid'])
        window = wait(lambda: proved_window(name), 'the authorized launch binds and focuses the exact original window')
        assert window['pid'] == record_value['pid']
        wait(lambda: not shell().get('catalog_popup_visible'), 'successful activation closes its Launcher')
        return window

    wait(lambda: shell().get('application_service_ready'), 'application directory')
    query(COLD)
    desk.send('key', 'Return')
    wait(lambda: (row := launch(COLD)) and row['state'] == 'failed' and 'D-Bus' in row['detail'], 'actual service lookup fails')
    wait(lambda: shell().get('launch_actions', {}).get('committing') == 0, 'Launcher receives the rejected method result')
    assert not sentinel.exists() and shell()['catalog_popup_visible']
    assert shell()['switcher_ui']['catalog_popup_native_focused']
    record('missing D-Bus service returns an actionable failure without running Exec or losing the search')

    install_service(run, base, COLD, 'cold')
    desk.send('key', 'Return')
    first = accepted(COLD, 1)
    desk.send('type', '--clearmodifiers', '--', 'real-dbus-terminal-input')
    wait(lambda: helpers.read(base/(COLD+'.json')).get('text') == 'real-dbus-terminal-input', 'real focus reaches the bus-launched application')
    record('same-query retry cold-starts the D-Bus service, binds its native window and receives real input')

    query(COLD)
    desk.send('key', 'Return')
    same = accepted(COLD, 2)
    assert (same['id'], same['pid']) == (first['id'], first['pid']) and not sentinel.exists()
    record('choosing a running bus application calls Activate on its original owner and keeps the same window')

    install_service(run, base, WARM, 'warm')
    address = desk.session['dbus_address']
    subprocess.run(['busctl', '--address='+address, '--timeout=3', 'call', 'org.freedesktop.DBus',
                    '/org/freedesktop/DBus', 'org.freedesktop.DBus', 'StartServiceByName', 'su', WARM, '0'],
                   check=True, capture_output=True, timeout=5)
    preexisting = wait(lambda: desk.window(WARM), 'an already-running bus service maps before Launcher authorization')
    sibling = wait(lambda: desk.window('org.luma.UnrelatedBusWindow'), 'same process exposes a different desktop window')
    assert preexisting['pid'] == sibling['pid'] and preexisting['client_generation'] == sibling['client_generation']
    assert observation(WARM, 0) and launch(WARM) is None
    query(WARM)
    desk.send('key', 'Return')
    window = accepted(WARM, 1)
    assert (window['id'], window['pid']) == (preexisting['id'], preexisting['pid'])
    unrelated = desk.window('org.luma.UnrelatedBusWindow')
    assert unrelated and unrelated['id'] == sibling['id'] and unrelated['application'] != window['application']
    record('an already-connected service without an Exec field binds only its original matching Wayland window')

    install_service(run, base, DELAYED, 'slow')
    query(DELAYED)
    desk.send('key', 'Return')
    delayed = wait(lambda: observation(DELAYED, 1), 'the accepted call entered the delayed application method')
    owners[delayed['pid']] = os.pidfd_open(delayed['pid'])
    assert shell()['launch_actions']['committing'] == 1
    desk.send('key', 'Escape')
    wait(lambda: not shell().get('catalog_popup_visible') and shell()['switcher_ui']['root_focused'],
         'Escape dismisses the actual pending Launcher and returns to the Dock')
    desk.send('key', 'Escape')
    wait(lambda: any(w['id'] == window['id'] and w['active'] for w in desk.state()['windows']),
         'the second Escape returns focus to the original application')
    background = wait(lambda: desk.window(DELAYED), 'the already-authorized delayed application eventually maps')
    wait(lambda: (row := launch(DELAYED)) and row['state'] == 'running', 'late window binds the accepted desktop ID')
    state = desk.state()
    assert not any(w['id'] == background['id'] and w['active'] for w in state['windows'])
    assert any(w['id'] == window['id'] and w['active'] for w in state['windows'])
    record('Escape revokes foreground while the accepted D-Bus method and its background window complete')


def exercise_open(desk, base, record, owners):
    run = desk.run
    data = run/'data'
    fixture = base/'home/Documents'
    fixture.mkdir()
    first = fixture/'01 中文.txt'
    first.write_text('original content\n')
    desktop_id = READER+'.desktop'
    entry = data/'applications'/desktop_id
    entry.write_text('[Desktop Entry]\nType=Application\nName=Document Reader\n'
                     'NoDisplay=true\nDBusActivatable=true\nMimeType=text/plain;\n')
    (run/'config/mimeapps.list').write_text(f'[Default Applications]\ntext/plain={desktop_id};\n')
    install_service(run, base, READER, 'cold')
    files_id = 'org.luma.Files.desktop'
    argv = read_entry(files_id, data/'applications'/files_id, os.environ).argv(os.environ)
    install_fixture_entry(data, files_id, 'Files', [*argv, '--directory', fixture],
                          visible=True, app_ids=['org.luma.Files'])
    files_window = desk.open_app('Files', 'org.luma.Files')

    def files():
        return helpers.read(run/'files-state.json')

    def chooser():
        return helpers.read(run/'shell-state.json').get('content_open', {})

    def dialog():
        return next((w for w in desk.state()['windows']
                     if w.get('shell_panel') == 'content_dialog' and w['visible'] and w['buffer']), None)

    def launch():
        state = helpers.read(run/'application-service-state.json')
        return next((row for row in reversed(state.get('launches', []))
                     if row['desktop_id'] == desktop_id and row.get('pid')), None)

    def probe():
        return helpers.read(base/(READER+'.json'))

    def prepare_requests():
        return [event['request'] for line in (run/'application-authority.jsonl').read_text().splitlines()
                if (event := json.loads(line))['command'] == 'worker_prepare_plan'
                and event['request']['desktop_id'] == desktop_id and event['reply']['status'] == 'accepted']

    def bus_owner():
        result = subprocess.run(['busctl', '--address='+desk.session['dbus_address'], '--timeout=3',
                                 'call', 'org.freedesktop.DBus', '/org/freedesktop/DBus',
                                 'org.freedesktop.DBus', 'NameHasOwner', 's', READER],
                                check=True, capture_output=True, text=True, timeout=5)
        return result.stdout.strip()

    def select_file(count, index=0):
        current = desk.window('org.luma.Files')
        if not current['active']:
            activate_window(desk.control, run, current['id'], desk.send)
        value = wait(lambda: view if len((view := files()).get('rows', [])) == count
                     and not view['busy'] and view.get('ui', {}).get('listing') else None, 'Files listing')
        box = value['ui']['listing']
        height = value['ui']['rowHeight']
        desk.click(current, dict(x=box['x'], y=box['y'] + index*height, width=200, height=height))
        wait(lambda: files().get('selected_rows') == [index], 'the real Files row is selected')

    def choose():
        desk.send('key', 'ctrl+alt+o')
        try:
            result = wait(lambda: value if (value := chooser()).get('request')
                          and value.get('ui', {}).get('request') == value['request']
                          and value.get('ui', {}).get('open', {}).get('enabled')
                          and not value['busy'] and dialog() else None, 'the actual Open With confirmation')
        except AssertionError:
            (base/'open-with-timeout.json').write_text(json.dumps(dict(
                files=files(), chooser=chooser(), window=desk.window('org.luma.Files'),
                dialog=dialog()), indent=2)+'\n')
            raise
        assert result['handlers'][result['selected']]['desktop_id'] == desktop_id
        assert result['handlers'][result['selected']]['default']
        return result

    def click_dialog(button):
        desk.click(dialog(), chooser()['ui'][button])

    def delivered(count):
        observed = wait(lambda: state if len((state := probe()).get('opens', [])) == count
                        else None, 'application received the exact D-Bus Open call')
        assert observed['calls'] == 0
        verify_tokens(observed, ['Open']*count)
        wait(lambda: not chooser().get('request') and not dialog() and not files()['open_message'],
             'Files receives successful completion and closes the original request')
        return observed

    select_file(1)
    choose()
    first.write_text('changed while awaiting confirmation\n')
    updated_file = first.stat()
    click_dialog('open')
    wait(lambda: 'changed before execution' in chooser().get('message', ''), 'visible stale-file refusal')
    assert not probe() and bus_owner() == 'b false'
    record('stale cold confirmation reports the changed file and leaves the service stopped')
    click_dialog('cancel')
    wait(lambda: not chooser().get('request') and not dialog(), 'original dialog closes')

    wait(lambda: any(row['name'] == first.name and row['size'] == updated_file.st_size
                     and row['modified'] == updated_file.st_mtime_ns for row in files().get('rows', ())),
         'Files watcher publishes the changed row before a new selection')
    record('Files refreshes the edited row after the stale confirmation is dismissed')
    select_file(1)
    choose()
    click_dialog('open')
    observed = delivered(1)
    owners[observed['pid']] = os.pidfd_open(observed['pid'])
    window = wait(lambda: w if (w := desk.window(READER)) and w['active'] else None, 'active document window')
    original = wait(launch, 'registered bus application')
    assert observed['opens'] == [[first.as_uri()]] and window['pid'] == original['pid'] == observed['pid']
    assert any(row['instance'] == original['instance'] and row['desktop_id'] == desktop_id
               and row['identity_source'] == 'session_launch' and window['id'] in row['mapped_window_ids']
               for row in desk.state()['applications'])
    record('a hidden handler without Exec cold-starts through Open and owns the focused Wayland window')

    second = fixture/'02 spaced name.txt'
    second.write_text('second plain text\n')
    raw = fixture/os.fsdecode(b'03 raw-\xff.txt')
    raw.write_text('raw filename bytes\n')
    select_file(3)
    desk.send('key', 'ctrl+a')
    wait(lambda: files().get('selected_rows') == [0, 1, 2], 'all three real Files rows selected')
    prepared_before = len(prepare_requests())
    desk.send('key', 'ctrl+o')
    observed = delivered(2)
    assert observed['opens'][1] == [first.as_uri(), second.as_uri(), raw.as_uri()]
    receipt, = prepare_requests()[prepared_before:]
    source = receipt['content_source']
    assert source['window'] == str(files_window['id']) and source['pid'] == files_window['pid']
    assert source['instance_generation'] == files_window['launch_instance_generation']
    assert source['press'] != source['release'] and receipt['mode'] == 'existing'
    assert receipt['instance'] == original['instance']
    assert receipt['trusted_existing_instance_generation'] == window['launch_instance_generation']
    current = wait(lambda: w if (w := desk.window(READER)) and w['active'] else None, 'original reader refocused')
    assert (current['id'], current['pid']) == (window['id'], window['pid'])
    assert launch()['instance'] == original['instance'] and observed['pid'] == original['pid']
    record('warm direct default uses the real Files receipt and sends ordered encoded URIs to the same window and PID')

    refused = fixture/'refuse.txt'
    refused.write_text('application rejects this chosen document\n')
    select_file(4, 3)
    choose()
    click_dialog('open')
    wait(lambda: 'The probe refused this file' in chooser().get('message', ''), 'application error in original dialog')
    assert probe()['opens'] == observed['opens'] and launch()['state'] == 'running'
    assert chooser()['request'] and dialog() and not desk.window(READER)['active']
    assert desk.window('org.luma.Files')['active']
    record('Open method failure keeps the chooser and original running instance available')
    click_dialog('cancel')
    wait(lambda: not chooser().get('request') and not dialog(), 'failed dialog closes')

    select_file(4, 3)
    desk.send('key', 'ctrl+Down')
    wait(lambda: 'The probe refused this file' in files().get('open_message', ''), 'Files reports the direct Open failure')
    assert not chooser().get('request') and not dialog() and probe()['opens'] == observed['opens']
    assert desk.window('org.luma.Files')['active'] and launch()['instance'] == original['instance']
    record('a rejected direct default reports the method error in Files without changing the focused application')

    select_file(4, 1)
    choose()
    click_dialog('open')
    recovered = delivered(3)
    assert recovered['opens'][2] == [second.as_uri()] and recovered['pid'] == original['pid']
    record('selecting another document after failure delivers it to the same bus owner')

    entry.write_text(entry.read_text().replace('NoDisplay=true', 'NoDisplay=false'))
    desk.open_app('Document Reader', READER)
    after = wait(lambda: state if (state := probe()).get('calls') == 1 else None,
                 'ordinary Launcher Activate uses the existing Open instance')
    assert after['pid'] == original['pid'] and after['opens'] == recovered['opens']
    verify_tokens(after, ['Open', 'Open', 'Open', 'Activate'])
    assert launch()['instance'] == original['instance']
    record('ordinary Activate after a cold Open reuses the same registered instance')


def install_action_entries(run, base):
    application = ACTION_APP+'.desktop'
    exec_app = EXEC_APP+'.desktop'
    entry = run/'data/applications'/application
    fallback = base/'dbus-fallback-executed'
    entry_text = f'''[Desktop Entry]
Type=Application
Name=Bus desktop actions
DBusActivatable=true
Actions=First;Reject;Second;MissingGroup;MissingName;First;invalid_id;
[Desktop Action First]
Name=First action
Name[zh_CN]=第一个动作
Exec=/usr/bin/touch {fallback}
[Desktop Action Reject]
Name=Reject action
[Desktop Action Second]
Name=Second action
[Desktop Action MissingName]
Exec=/usr/bin/true
[Desktop Action Unlisted]
Name=Unlisted action
'''
    entry.write_text(entry_text)
    python = ROOT/'.local/venv/bin/python'
    probe = ROOT/'tests/clients/launcher_probe.py'
    command = f'"{python}" "{probe}"'
    (run/'data/applications'/exec_app).write_text(f'''[Desktop Entry]
Type=Application
Name=Exec desktop actions
Exec={command} normal-launch
Actions=Run;NoCommand;
[Desktop Action Run]
Name=Run action
Exec={command} "separate action" %%
[Desktop Action NoCommand]
Name=Missing command
''')
    return entry, entry_text, fallback


def exercise_actions(desk, base, record, owners):
    run = desk.run
    application = ACTION_APP+'.desktop'
    exec_app = EXEC_APP+'.desktop'
    entry, entry_text, fallback = install_action_entries(run, base)

    def shell():
        return helpers.read(run/'shell-state.json')

    def service():
        return helpers.read(run/'application-service-state.json')

    def observation():
        return helpers.read(base/(ACTION_APP+'.json'))

    def rows():
        return shell().get('filtered_catalog', [])

    def action_ui():
        return shell().get('switcher_ui', {}).get('catalog_actions', {})

    def query(desktop_id):
        desk.send('key', 'Super_L+F6')
        wait(lambda: shell().get('switcher_ui', {}).get('dock_focus') == 'launcher', 'trusted Launcher shortcut')
        desk.send('key', 'space')
        wait(lambda: shell().get('switcher_ui', {}).get('catalog_popup_native_focused'), 'original Launcher popup')
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', '--', desktop_id)
        wait(lambda: [row['desktop_id'] for row in rows()] == [desktop_id], 'one real Launcher result')

    def actions(expected, pointer=False):
        if pointer:
            def button():
                box = action_ui().get('button', {})
                return box if box.get('visible') and box['width'] > 0 else None
            box = wait(button, 'visible Actions button of the selected application')
            dock = next(window for window in desk.state()['windows'] if window['shell_panel'] == 'dock')
            desk.click(dock, box)
        else:
            desk.send('key', 'Down')
            desk.send('key', 'Right')
        def matches():
            current = rows()
            return current if [row.get('desktop_action') for row in current] == expected else None
        return wait(matches, 'original Launcher now lists the application actions')

    def settled():
        wait(lambda: not shell().get('catalog_popup_visible') and not shell()['launch_actions']['committing'],
             'successful invocation closes its original Launcher popup')

    def active(app_id):
        return wait(lambda: window if (window := desk.window(app_id)) and window['active'] else None,
                    'matching Wayland window has actual focus')

    wait(lambda: shell().get('application_service_ready'), 'application directory ready')
    expected = ['First', 'Reject', 'Second']
    query(application)
    offered = actions(expected)
    assert [row['name'] for row in offered] == ['第一个动作', 'Reject action', 'Second action']
    assert all(row['entry_fingerprint'] for row in offered)
    desk.send('key', 'Left')
    wait(lambda: [row['desktop_id'] for row in rows()] == [application]
         and not rows()[0].get('desktop_action'), 'keyboard back restores the original query')
    assert shell().get('catalog_query') == application
    desk.send('key', 'Right')
    wait(lambda: [row.get('desktop_action') for row in rows()] == expected, 'right opens actions of the same row')
    record('the action list preserves declared order, localizes labels, ignores invalid groups and returns to the original search')

    accepted_before = desk.state()['launch_intents']['total_accepted']
    desk.send('keydown', 'Return')
    try:
        wait(lambda: shell()['launch_actions']['presses'] == 1, 'real held Return targets the original action')
        replacement = entry.with_suffix('.tmp')
        replacement.write_text(entry_text.replace('第一个动作', '更新动作'))
        replacement.replace(entry)
        wait(lambda: rows() and rows()[0]['name'] == '更新动作', 'live update of the action in the open popup')
    finally:
        desk.send('keyup', 'Return')
    wait(lambda: shell()['launch_actions']['presses'] == 0, 'old action press is invalidated')
    assert desk.state()['launch_intents']['total_accepted'] == accepted_before and not observation()
    record('replacing a desktop action while holding Enter invalidates the original press')

    desk.send('key', 'Return')
    wait(lambda: 'D-Bus activation failed' in action_ui().get('error', ''), 'missing service error in the same action list')
    assert shell()['catalog_popup_visible'] and not fallback.exists()
    install_service(run, base, ACTION_APP, 'cold')
    desk.send('key', 'Return')
    activated = wait(lambda: observed if (observed := observation()).get('actions') == [
        dict(name='First', parameters=0, platform_keys=['activation-token'])] else None, 'actual cold ActivateAction delivery')
    owner = activated['pid']
    owners[owner] = os.pidfd_open(owner)
    first = active(ACTION_APP)
    settled()
    assert activated['calls'] == 0 and activated['opens'] == [] and not fallback.exists() and first['pid'] == owner
    record('missing service reports failure, and fresh Enter in the same list cold-starts the service for the exact action')

    query(application)
    actions(expected, pointer=True)
    desk.send('key', 'Down')
    desk.send('key', 'Return')
    wait(lambda: 'The probe refused this desktop action' in action_ui().get('error', ''), 'action method error in Launcher')
    assert observation()['actions'] == activated['actions'] and shell()['catalog_popup_visible']
    desk.send('key', 'Down')
    desk.send('key', 'Return')
    second = wait(lambda: observed if len((observed := observation()).get('actions', [])) == 2 else None,
                  'a different action is delivered to the original owner')
    assert second['actions'][-1] == dict(name='Second', parameters=0, platform_keys=['activation-token'])
    verify_tokens(second, ['ActivateAction', 'ActivateAction'])
    current = active(ACTION_APP)
    settled()
    assert (current['id'], current['pid']) == (first['id'], owner)
    record('the pointer Actions button opens the same list, and a rejected action can be followed by another action on the same owner')

    query(exec_app)
    actions(['Run'])
    desk.send('key', 'Return')
    settled()
    started = active(EXEC_APP)
    first_exec = next(row for row in service()['launches'] if row['desktop_id'] == exec_app and row['pid'] == started['pid'])
    owners[started['pid']] = os.pidfd_open(started['pid'])
    assert helpers.read(run/'applications'/first_exec['instance']/'probe.json')['argv'] == ['separate action', '%']
    record('the Exec action starts its own command with the original literal arguments and owns the active window')

    query(exec_app)
    desk.send('key', 'Return')
    settled()
    normal = wait(lambda: next((row for row in service()['launches'] if row['desktop_id'] == exec_app
                               and row['pid'] and row['pid'] != started['pid'] and row['state'] == 'running'), None),
                  'ordinary launcher starts the main Exec of the application')
    owners[normal['pid']] = os.pidfd_open(normal['pid'])
    assert helpers.read(run/'applications'/normal['instance']/'probe.json')['argv'] == ['normal-launch']
    assert any(window['pid'] == normal['pid'] and window['active'] for window in desk.state()['windows'])
    record('ordinary launch still runs the main entry after the separate Exec action')


def exercise_short_actions(desk, record, owners, evidence):
    desktop_id = EXEC_APP + '.desktop'
    command = [ROOT/'.local/venv/bin/python', ROOT/'tests/clients/launcher_probe.py']
    label = 'Open the last document in a separate window'
    narrow = (640, 480) if desk.remote else (320, 240)
    install_fixture_entry(desk.run/'data', desktop_id, 'Launcher Actions Fixture', [*command, 'ordinary'],
                          visible=True, app_ids=(EXEC_APP,), desktop_actions=[
                              ('First', 'Open a new window', [*command, 'first']),
                              ('Last', label, [*command, 'original last action']),
                          ])

    def shell():
        return helpers.read(desk.run/'shell-state.json')

    def ui():
        return shell().get('switcher_ui', {}).get('catalog_actions', {})

    def inside(popup, box):
        return (box and box['visible'] and box['enabled']
                and 0 <= box['x'] < box['x'] + box['width'] <= popup['width']
                and 0 <= box['y'] < box['y'] + box['height'] <= popup['height'])

    def resize(width, height):
        if desk.remote:
            desk.remote.configure_output(width, height, 1)
        else:
            desk.send('windowsize', '--sync', desk.session['host_window'], width, height)

        def presented():
            output, = desk.state()['outputs']
            return ((output['width'], output['height']) == (width, height)
                    and output['configuration_id'] == output['presented_configuration_id']
                    and shell().get('top_panel', {}).get('width') == width)

        wait(presented, 'the private single output presents the requested size')

    def focus_action(opening, step):
        def observed():
            current = ui()
            if current.get('opening') != opening or current.get('focused') != 'Last':
                return None
            popup = desk.control.request('metrics')['shell_popup_geometry']
            output, = desk.state()['outputs']
            dock = next((row for row in desk.state()['windows'] if row['shell_panel'] == 'dock' and row['visible']), None)
            if (not popup or not dock or popup['height'] != min(484, dock['y'] - 36)
                    or not 0 <= popup['x'] < popup['x'] + popup['width'] <= output['width']
                    or not 28 <= popup['y'] < popup['y'] + popup['height'] <= dock['y']):
                return None
            evidence[step] = dict(popup=popup, action=current)
            if (current['result_in_view'] and not current['result_title']['truncated']
                    and inside(popup, current['result_popup_geometry'])):
                return current

        return wait(observed, f'the original last action fully fits after {step}')

    resize(1280, 800)
    desk.send('key', 'Super_L+F6')
    wait(lambda: shell().get('switcher_ui', {}).get('dock_focus') == 'launcher', 'trusted Launcher shortcut')
    desk.send('key', 'space')
    wait(lambda: ui().get('search_focused'), 'original Launcher search focus')
    desk.send('type', '--clearmodifiers', '--', desktop_id)
    wait(lambda: [row['desktop_id'] for row in shell()['filtered_catalog']] == [desktop_id],
         'the original app is the only result')
    opening = ui()['opening']
    desk.send('key', 'Down', 'Right')
    wait(lambda: ui()['desktop_id'] == desktop_id and ui()['focused'] == 'First',
         'the original application opens its self-contained action list')
    desk.send('key', 'End')
    focus_action(opening, 'wide')
    resize(*narrow)
    focus_action(opening, 'short')
    assert shell()['catalog_query'] == desktop_id
    record('the same last desktop action and its full label stay focused when the screen gets shorter')

    count = desk.state()['launch_intents']['total_accepted']
    desk.send('key', 'Tab')

    def visible_pin():
        current = ui()
        popup = desk.control.request('metrics')['shell_popup_geometry']
        box = current.get('pin_popup_geometry')
        if (popup and current['opening'] == opening and current['pin_button']['focused']
                and current['pin_button']['text'] == 'Pin to Dock' and inside(popup, box)):
            return popup, box

    popup, box = wait(visible_pin, 'the original Pin control is focused and fully inside the popup')
    evidence['pin'] = dict(popup=popup, button=box)
    if desk.remote:
        desk.send('key', 'Return')
    else:
        probe = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
        actor = probe(desk.session, desk.run)
        try:
            actor.node('Launcher Actions Fixture', 'dialog')
            actor.node(label, 'list item')
            actor.node('Pin to Dock', 'push button', focused=True)
            record('AT-SPI exposes the short action dialog, full command name and focused Pin')
        finally:
            actor.close()
        capture(desk.session['display'], desk.session['xauthority'],
                desk.run/'short-launcher-actions.png', desk.session['host_window'])
        desk.send('mousemove', round(popup['x'] + box['x'] + box['width']/2),
                  round(popup['y'] + box['y'] + box['height']/2), 'click', 1)
    wait(lambda: any(row['pin_id'] == desktop_id and row['pinned'] for row in shell()['dock_applications'])
         and ui()['pin_button']['text'] == 'Remove from Dock', 'only this application becomes pinned')
    assert desk.state()['launch_intents']['total_accepted'] == count and not desk.window(EXEC_APP)
    desk.send('key', 'shift+Tab')
    focus_action(opening, 'after_pin')
    record('pinning the original app leaves it stopped and returns to the same selected action')

    resize(1280, 800)
    focus_action(opening, 'wider')
    desk.send('key', 'Left')
    wait(lambda: ui()['opening'] == opening and not ui()['desktop_id'] and ui()['result_focused']
         and ui()['result_desktop_id'] == desktop_id, 'Back restores the original application search result')
    assert shell()['catalog_query'] == desktop_id
    desk.send('key', 'Right', 'End')
    focus_action(opening, 'reentered')
    resize(*narrow)
    focus_action(opening, 'short_again')
    desk.send('key', 'Return')
    window = wait(lambda: w if (w := desk.window(EXEC_APP)) and w['active'] else None,
                  'the original desktop action maps its own application window')
    wait(lambda: not shell()['catalog_popup_visible'], 'the original action closes its popup')
    owners[window['pid']] = os.pidfd_open(window['pid'])
    launch = next(row for row in helpers.read(desk.run/'application-service-state.json')['launches']
                  if row['desktop_id'] == desktop_id and row['pid'] == window['pid'])
    assert helpers.read(desk.run/'applications'/launch['instance']/'probe.json')['argv'] == ['original last action']
    record('Back and reopening retain the query and a fresh Enter starts only the declared action')


def exercise_action_accessibility(desk, base, record, owners, orca_runtime):
    run = desk.run
    app = 'Bus desktop actions'
    error_text = 'The probe refused this desktop action'
    accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))
    actor = accessibility['Accessibility'](desk.session, run)
    speech = OrcaSpeech(orca_runtime, desk.session, run)
    install_action_entries(run, base)
    install_service(run, base, ACTION_APP, 'cold')

    def shell():
        return helpers.read(run/'shell-state.json')

    def focus(text, key):
        checkpoint = speech.checkpoint()
        desk.send('key', key)
        actor.node(text, 'list item', focused=True, selected=True)
        return speech.hear(checkpoint, text)

    try:
        record('Orca starts real speech synthesis', speech=speech.start())
        desk.send('key', 'Super_L+F6')
        wait(lambda: shell().get('switcher_ui', {}).get('dock_focus') == 'launcher', 'trusted Launcher shortcut')
        desk.send('key', 'space')
        actor.node('Search applications', 'text', focused=True)
        desk.send('type', '--clearmodifiers', '--', app)
        actor.node(app, 'list item')
        desk.send('key', 'Down')
        actor.node(app, 'list item', focused=True)
        first = focus('First action', 'Right')
        actions = actor.node('Actions for '+app, 'list')
        record('AT-SPI exposes the owning application and Orca speaks the focused action',
               list_name=actions['name'], speech=first)
        rejected = focus('Reject action', 'Down')
        checkpoint = speech.checkpoint()
        desk.send('key', 'Return')
        reason = wait(lambda: value if error_text in (value := shell().get('switcher_ui', {})
                      .get('catalog_actions', {}).get('error', '')) else None, 'real ActivateAction refusal')
        standard = any(value.casefold().rstrip(':') == 'object:announcement'
                       for value in actor.request('registered_event_types'))
        feedback_role = 'label' if standard else 'notification'

        def popup_feedback():
            return next((node for node in accessibility['popup_subtree'](actor.snapshot(), name=app)
                         if node['name'] == reason and node['role'] == feedback_role
                         and {'showing', 'visible'} <= set(node['states'])), None)

        wait(popup_feedback, 'the original action dialog exposes the failure')
        actor.node('Reject action', 'list item', focused=True)
        record('Orca speaks the real rejection while the attempted action retains focus',
               action=rejected, speech=speech.hear(checkpoint, error_text))

        second = focus('Second action', 'Down')
        wait(lambda: popup_feedback() is None, 'previous action feedback is withdrawn from its own popup')
        assert shell()['catalog_popup_visible']
        record('selecting another action withdraws the prior failure and speaks the new selection', speech=second)
        focus(app, 'Left')
        assert shell()['catalog_query'] == app
        focus('First action', 'Right')
        focus('Second action', 'End')
        if desk.remote:
            desk.send('key', 'Return')
        else:
            actor.press('Second action', 'list item')
        dispatched = wait(lambda: observed if (observed := helpers.read(base/(ACTION_APP+'.json'))).get('actions')
                          == [dict(name='Second', parameters=0, platform_keys=['activation-token'])] else None,
                          'only the selected successful action reaches the D-Bus service')
        owner = dispatched['pid']
        owners[owner] = os.pidfd_open(owner)
        verify_tokens(dispatched, ['ActivateAction'])
        active = wait(lambda: window if (window := desk.window(ACTION_APP)) and window['active'] else None,
                      'the activated D-Bus window has focus')
        wait(lambda: not shell().get('catalog_popup_visible'), 'successful action closes the original launcher')
        assert active['pid'] == owner
        record('Back restores the search and the exact selected action activates its real window',
               input='RFB keyboard' if desk.remote else 'AT-SPI Press', window=active['id'])
    finally:
        cleaned = speech.close()
        actor.close()
    assert cleaned
    record('isolated screen reader and speech synthesis processes exit')


def exercise_dock_action_accessibility(desk, base, record, owners, orca_runtime):
    run = desk.run
    error_text = 'The probe refused this desktop action'
    accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))
    actor = accessibility['Accessibility'](desk.session, run)
    speech = OrcaSpeech(orca_runtime, desk.session, run)
    install_action_entries(run, base)
    install_service(run, base, ACTION_APP, 'cold')

    def observed():
        return helpers.read(base/(ACTION_APP+'.json'))

    try:
        record('the private Orca starts real synthesis', speech=speech.start(key_echo=False))
        original = desk.open_app('Bus desktop actions', ACTION_APP)
        owner = observed()['pid']
        owners[owner] = os.pidfd_open(owner)
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '640', '480'],
                       env=desk.env, check=True, timeout=5)
        wait(lambda: (desk.state()['outputs'][0]['width'], desk.state()['outputs'][0]['height']) == (640, 480)
             and helpers.read(run/'shell-state.json').get('top_panel', {}).get('width') == 640,
             'the compact output and shell layout are presented')
        menu, opened, _ = open_window_menu(desk.control, run, original['id'], desk.send)
        opening = opened['opening']
        desk.send('key', 'Down')
        wait(lambda: (current := menu()) and current['desktop_action_toggle']['focused'],
             'the original Dock menu focuses Actions')
        desk.send('key', 'Return')
        actor.node('First action', 'menu item', focused=True)
        checkpoint = speech.checkpoint()
        desk.send('key', 'Down')
        rejection = actor.node('Reject action', 'menu item', focused=True)
        selected_rejection = speech.hear(checkpoint, 'Reject action', timeout=18)

        attempts = []
        for _ in range(2):
            checkpoint = speech.checkpoint()
            desk.send('key', 'Return')
            reason = wait(lambda: current['error'] if (current := menu()) and current['opening'] == opening
                          and error_text in current['error'] else None, 'the original Dock action reports refusal')
            attempts.append(speech.hear(checkpoint, error_text))
            current = actor.node('Reject action', 'menu item', focused=True)
            assert (current['service'], current['path']) == (rejection['service'], rejection['path'])
            assert observed()['actions'] == []
        record('Orca completes both rejection announcements while the same Dock action keeps focus',
               selection=selected_rejection, speech=attempts, opening=opening, error=reason)

        checkpoint = speech.checkpoint()
        desk.send('key', 'Down')
        actor.node('Second action', 'menu item', focused=True)
        selected = speech.hear(checkpoint, 'Second action')
        wait(lambda: (current := menu()) and current['opening'] == opening and not current['error'],
             'moving to the next action withdraws the previous feedback')
        desk.send('key', 'Return')
        wait(lambda: [item['name'] for item in observed()['actions']] == ['Second'],
             'only the newly confirmed action reaches the original D-Bus owner')
        assert observed()['pid'] == owner and desk.window(ACTION_APP)['id'] == original['id']
        wait(lambda: menu() is None, 'successful confirmation closes the original Dock menu')
        record('the next action is spoken and its confirmation uses the original app process', speech=selected)
    finally:
        cleaned = speech.close()
        actor.close()
    assert cleaned
    record('the private screen reader and speech synthesis processes stop')


def exercise_dock_actions(desk, base, record, owners):
    run = desk.run
    entry, entry_text, fallback = install_action_entries(run, base)
    install_service(run, base, ACTION_APP, 'cold')

    def shell():
        return helpers.read(run/'shell-state.json')

    def bus_probe():
        return helpers.read(base/(ACTION_APP+'.json'))

    def launch_rows(app):
        return [row for row in helpers.read(run/'application-service-state.json').get('launches', [])
                if row['desktop_id'] == app+'.desktop' and row['pid']]

    def active(app_id):
        return wait(lambda: window if (window := desk.window(app_id)) and window['active'] else None,
                    'original application window is active')

    def open_menu(window_id):
        menu, opened, _visited = open_window_menu(desk.control, run, window_id, desk.send)
        wait(lambda: any(item['focused'] for item in menu()['items']), 'the original window row receives keyboard focus')
        return menu, opened['opening']

    def menu_for(app):
        return next((row for row in shell().get('switcher_ui', {}).get('window_menus', [])
                     if row['application'] == app and row['visible'] and row['opening']), None)

    def position_on_dock(box):
        state = desk.state()
        dock = next(window for window in state['windows'] if window['shell_panel'] == 'dock')
        scale = state['outputs'][0]['scale']
        if local := box.get('popup_geometry'):
            if popup := desk.control.request('metrics')['shell_popup_geometry']:
                return (popup['x'] + local['x'] + local['width']/2,
                        popup['y'] + local['y'] + local['height']/2, scale)
        offset = dock['geometry_offset']
        return (dock['x'] - offset['x'] + box['x'] + box['width']/2,
                dock['y'] - offset['y'] + box['y'] + box['height']/2, scale)

    def move_on_dock(box):
        x, y, scale = position_on_dock(box)
        desk.send('mousemove', round(x*scale), round(y*scale))

    def click_on_dock(box, button=1):
        move_on_dock(box)
        desk.send('click', button)

    def action(menu, action_id):
        current = menu()
        if current:
            return next((row for row in current['desktop_actions'] if row['action'] == action_id), None)

    def click_action(menu, action_id):
        def pointer_box(item):
            return dict(item['geometry'], popup_geometry=item.get('popup_geometry'))

        move_on_dock(pointer_box(action(menu, action_id)))
        def hovered():
            item = action(menu, action_id)
            if item and item['hovered']:
                return item
            if item and item['geometry']['visible']:
                move_on_dock(pointer_box(item))
        wait(hovered, 'the original action receives the actual pointer')
        desk.send('mousedown', 1)
        try:
            wait(lambda: shell()['launch_actions']['presses'] == 1, 'the actual pointer press is captured')
        finally:
            desk.send('mouseup', 1)

    def keyboard_actions(menu):
        desk.send('key', 'Down')
        wait(lambda: menu()['desktop_action_toggle']['focused'], 'Down reaches the Actions button from the window list')
        desk.send('key', 'Return')
        wait(lambda: menu()['desktop_actions'] and menu()['desktop_actions'][0]['focused'],
             'the desktop actions receive native keyboard focus')

    original = desk.open_app('Bus desktop actions', ACTION_APP)
    observed = wait(lambda: view if (view := bus_probe()).get('calls') == 1 else None, 'the ordinary D-Bus launch')
    owners[observed['pid']] = os.pidfd_open(observed['pid'])
    original = active(ACTION_APP)
    assert launch_rows(ACTION_APP)[0]['pid'] == observed['pid']
    activate_window_menu(desk.control, run, original['id'], desk.send)
    assert not bus_probe()['actions']
    record('opening the original window row remains a window action for an app with desktop actions')

    # The right-button path opens the actual xdg popup from the running Dock row.
    target = desk.window(ACTION_APP)['application']
    dock_button = wait(lambda: next((row['geometry'] for row in shell()['switcher_ui']['dock_buttons']
                                    if row['application'] == target and row['geometry']['visible']), None),
                       'the original visible Dock item')
    click_on_dock(dock_button, 3)
    opened = wait(lambda: item if (item := menu_for(target)) and item['native_focused'] else None,
                  'the actual right-clicked Dock menu')
    assert opened['desktop_action_toggle']['visible']
    menu = lambda: menu_for(target)

    def toggle_layout():
        current = menu()
        if not current or current['opening'] != opened['opening'] or not current['native_focused']:
            return None
        box = current['desktop_action_toggle']
        popup = desk.control.request('metrics')['shell_popup_geometry']
        if box['visible'] and box['enabled'] and popup:
            return box, popup

    def presented_toggle():
        if layout := toggle_layout():
            box, popup = layout
            x, y, _ = position_on_dock(box)
            if (popup['x'] <= x < popup['x'] + popup['width']
                    and popup['y'] <= y < popup['y'] + popup['height']):
                return box

    position, changed = None, time.monotonic()
    def settled_layout():
        nonlocal position, changed
        layout = toggle_layout()
        if layout != position:
            position, changed = layout, time.monotonic()
        return layout if layout and time.monotonic() - changed >= .6 else None

    scroll_steps = 0
    for _ in range(12):
        # Finish each wheel animation before making the next visibility or
        # direction decision. An intermediate position can cross the edge.
        box, popup = wait(settled_layout, 'the original menu scroll position settles')
        if button := presented_toggle():
            move_on_dock(button)
            break
        _, y, scale = position_on_dock(box)
        x = round((popup['x'] + popup['width'] / 2) * scale)
        viewport_y = round((popup['y'] + popup['height'] * .75) * scale)
        desk.send('mousemove', x, viewport_y, 'click', 4 if y < popup['y'] else 5)
        scroll_steps += 1
        wait(lambda: (layout := toggle_layout()) and layout[0]['y'] != box['y'],
             'the original menu scrolls toward Actions')
    else:
        raise AssertionError('The Actions button did not scroll into the original native popup')
    desk.send('mousedown', 1)
    try:
        wait(lambda: desk.control.request('metrics')['pointer_buttons_pressed'] == 1
             and presented_toggle(), 'the pointer press reaches the original Actions button')
    finally:
        desk.send('mouseup', 1)
    first = wait(lambda: action(menu, 'First'), 'the exact First action in the original popup')
    assert menu()['opening'] == opened['opening'] and first['name'] == '第一个动作'
    click_action(menu, 'First')
    wait(lambda: [item['name'] for item in bus_probe()['actions']] == ['First'], 'actual Dock pointer action reaches D-Bus')
    wait(lambda: menu() is None and not shell()['launch_actions']['committing'],
         'the exact successful Dock action closes the original popup')
    assert active(ACTION_APP)['id'] == original['id'] and not fallback.exists()
    record('the actual right-click menu and pointer selection call the exact action on the original service',
           scroll_steps=scroll_steps)

    menu, opening = open_menu(original['id'])
    keyboard_actions(menu)
    desk.send('key', 'Left')
    wait(lambda: not menu()['desktop_actions'] and any(item['focused'] for item in menu()['items']),
         'Left returns to the original focused window row')
    assert menu()['opening'] == opening
    keyboard_actions(menu)
    desk.send('key', 'Down')
    wait(lambda: (item := action(menu, 'Reject')) and item['focused'], 'keyboard chooses the rejecting action')
    desk.send('key', 'Return')
    wait(lambda: 'The probe refused this desktop action' in menu()['error'],
         'application error appears in its original Dock popup')
    assert menu()['opening'] == opening and bus_probe()['calls'] == 1
    assert [item['name'] for item in bus_probe()['actions']] == ['First']
    record('keyboard navigation preserves the same popup and an action failure leaves the original list usable')

    desk.send('key', 'Down')
    wait(lambda: (item := action(menu, 'Second')) and item['focused'], 'keyboard chooses the second action')
    count = desk.state()['launch_intents']['total_accepted']
    desk.send('keydown', 'Return')
    try:
        wait(lambda: shell()['launch_actions']['presses'] == 1, 'the real key press holds the original Dock action')
        replacement = entry.with_suffix('.tmp')
        replacement.write_text(entry_text.replace('Name=Second action', 'Name=Updated action'))
        replacement.replace(entry)
        wait(lambda: (item := action(menu, 'Second')) and item['name'] == 'Updated action',
             'updated desktop action is published in the same Dock menu')
    finally:
        desk.send('keyup', 'Return')
    wait(lambda: shell()['launch_actions']['presses'] == 0, 'the original held launch action is retired')
    assert desk.state()['launch_intents']['total_accepted'] == count and menu()['opening'] == opening
    assert [item['name'] for item in bus_probe()['actions']] == ['First']
    click_action(menu, 'Second')
    wait(lambda: [item['name'] for item in bus_probe()['actions']] == ['First', 'Second'],
         'fresh action delivery reaches the same D-Bus owner')
    wait(lambda: menu() is None, 'fresh Dock action closes the original popup')
    verify_tokens(bus_probe(), ['Activate', 'ActivateAction', 'ActivateAction'])
    assert active(ACTION_APP)['pid'] == observed['pid']
    record('replacing an action under a held key cancels its launch, and new input reaches the updated action only once')

    desk.open_app('Exec desktop actions', EXEC_APP)
    initial = active(EXEC_APP)
    owners[initial['pid']] = os.pidfd_open(initial['pid'])
    initial_launch = next(row for row in launch_rows(EXEC_APP) if row['pid'] == initial['pid'])
    menu, _opening = open_menu(initial['id'])
    keyboard_actions(menu)
    desk.send('key', 'Return')
    wait(lambda: menu() is None, 'the successful Exec action closes the original Dock menu')
    launched = wait(lambda: next((row for row in launch_rows(EXEC_APP) if row['pid'] != initial['pid']
                                  and row['state'] == 'running'), None), 'separate Exec action runs with an owned window')
    owners[launched['pid']] = os.pidfd_open(launched['pid'])
    assert helpers.read(run/'applications'/launched['instance']/'probe.json')['argv'] == ['separate action', '%']
    assert any(window['id'] == initial['id'] and window['pid'] == initial['pid'] for window in desk.state()['windows'])
    record('the running Exec application gets a separate action process while preserving its original window')

    activate_window_menu(desk.control, run, initial['id'], desk.send)
    desk.send('key', 'ctrl+w')
    headless = wait(lambda: next((row for row in shell().get('dock_applications', [])
                                  if row['instance'] == initial_launch['instance'] and row['window_count'] == 0), None),
                    'the original process remains in Dock without a mapped window')
    row_id = headless['id']
    box = wait(lambda: next((item['geometry'] for item in shell()['switcher_ui']['dock_buttons']
                             if item['key'] == f'application:{row_id}' and item['geometry']['visible']), None),
               'the exact windowless application Dock item')
    click_on_dock(box, 3)
    def windowless_menu():
        return next((item for item in shell()['switcher_ui']['window_menus']
                     if item['dock_id'] == row_id and item['visible'] and item['opening'] and item['native_focused']), None)
    wait(lambda: action(windowless_menu, 'Run'), 'a windowless application opens its action list directly')
    assert not windowless_menu()['items']
    desk.send('key', 'Return')
    started = wait(lambda: next((row for row in launch_rows(EXEC_APP) if row['pid'] not in owners
                                 and row['state'] == 'running'), None), 'the windowless application runs its desktop action')
    owners[started['pid']] = os.pidfd_open(started['pid'])
    assert not select.select([owners[initial['pid']]], [], [], 0)[0] and started['pid'] != initial['pid']
    assert helpers.read(run/'applications'/started['instance']/'probe.json')['argv'] == ['separate action', '%']
    wait(lambda: windowless_menu() is None, 'successful windowless action closes its own Dock menu')
    record('a still-running app with no mapped window opens its actions directly from the Dock')

    extra = [f'Extra{index}' for index in range(1, 10)]
    text = entry.read_text()
    line = next(line for line in text.splitlines() if line.startswith('Actions='))
    extended = entry.with_suffix('.tmp')
    extended.write_text(text.replace(line, line + ';'.join(extra) + ';', 1) + ''.join(
        f'\n[Desktop Action {item}]\nName=Extra action {index}\n' for index, item in enumerate(extra, 1)))
    extended.replace(entry)
    subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '320', '240'],
                   env=desk.env, check=True, timeout=5)
    wait(lambda: (desk.state()['outputs'][0]['width'], desk.state()['outputs'][0]['height']) == (320, 240)
         and shell().get('top_panel', {}).get('width') == 320, 'the isolated short desktop presents the new size')
    activate_window_menu(desk.control, run, original['id'], desk.send)
    menu, opening = open_menu(original['id'])
    keyboard_actions(menu)
    names = ['First', 'Reject', 'Second', *extra]
    assert [item['action'] for item in menu()['desktop_actions']] == names

    def focused(index):
        def observed():
            current = menu()
            item = action(menu, names[index])
            if current and current['opening'] == opening and item and item['focused'] and item.get('in_view', True):
                return item
        return wait(observed, f'the same Dock action menu fully reveals {names[index]}')

    desk.send('key', 'End')
    last = len(names) - 1
    focused(last)
    desk.send('key', 'Home')
    focused(0)
    step = next((index for index, row in enumerate(menu()['desktop_actions']) if not row['in_view']), len(names))
    assert 0 < step < last
    old_actions = list(bus_probe()['actions'])
    desk.send('keydown', 'Return')
    try:
        wait(lambda: shell()['launch_actions']['presses'] == 1, 'the original action has a held confirmation')
        desk.send('key', 'Page_Down')
        focused(step)
        wait(lambda: shell()['launch_actions']['presses'] == 0, 'paging cancels the original action confirmation')
    finally:
        desk.send('keyup', 'Return')
    desk.send('key', 'Page_Up')
    focused(0)
    desk.send('key', 'Page_Up', 'Page_Down')
    focused(step)
    visited = [0, step]
    while visited[-1] < last:
        desk.send('key', 'Page_Down')
        index = min(last, visited[-1] + step)
        focused(index)
        visited.append(index)
    desk.send('key', 'Page_Down', 'Tab')
    wait(lambda: (current := menu()) and current['opening'] == opening
         and current['desktop_action_toggle']['focused'], 'Tab still reaches Back after the final action')
    desk.send('key', 'Page_Up')
    focused(last)
    assert bus_probe()['actions'] == old_actions
    record('the short Dock action list pages and clamps without executing the held action',
           step=step, visited=visited, opening=opening)

    desk.send('key', 'Return')
    wait(lambda: [item['name'] for item in bus_probe()['actions']] == [
        *[item['name'] for item in old_actions], names[-1]], 'only the freshly confirmed action reaches D-Bus')
    assert bus_probe()['pid'] == observed['pid']
    wait(lambda: menu() is None, 'the fresh long-list action closes its own popup')
    record('fresh Return runs the exact final action on the original process', action=names[-1], window=original['id'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--open', action='store_true', help='exercise Files document delivery')
    group.add_argument('--actions', action='store_true', help='exercise Launcher desktop actions')
    group.add_argument('--short-actions', action='store_true', help='resize a live action list, pin and run the original entry')
    group.add_argument('--dock-actions', action='store_true', help='exercise desktop actions in the actual Dock popup')
    parser.add_argument('--orca-runtime', type=Path, help='exercise Launcher or Dock desktop actions with real Orca')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--report-dir', type=Path, help='new directory for isolated sessions and results')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    if args.orca_runtime and not (args.actions or args.dock_actions):
        parser.error('--orca-runtime requires --actions or --dock-actions')
    scenario = 'open' if args.open else 'actions' if args.actions else 'dock-actions' if args.dock_actions else 'launcher'
    if args.short_actions:
        scenario = 'short-actions'
    if args.orca_runtime:
        scenario = 'dock-actions-orca' if args.dock_actions else 'actions-orca'
    base = args.report_dir.resolve() if args.report_dir else (
        ROOT/'.local/verification'/f'dbus-{scenario}-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}')
    base.mkdir(parents=True, mode=0o700)
    home, run = base/'home', base/'session'
    home.mkdir(mode=0o700)
    paths = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    references = [path_identity(p) for p in paths]
    owners = {}
    sources = [Path(__file__), ROOT/'tests/clients/dbus_launcher_probe.py',
               *[ROOT/'scripts'/name for name in ('application_dbus.py', 'application_service.py', 'application_content.py',
                 'desktop_catalog.py', 'application_model.py', 'run-session.py', 'run-session.sh',
                 'verify-session-profile.py', 'validation_remote.py')],
               ROOT/'shell/Shell.qml', ROOT/'shell/main.py', ROOT/'shell/launch_actions.py',
               ROOT/'crates/luma-compositor/src/launch_intents.rs', ROOT/'crates/luma-compositor/src/launch_intents/capacity.rs',
               ROOT/'crates/luma-compositor/src/shell_actions.rs', ROOT/'crates/luma-compositor/src/shell_input/popup.rs',
               ROOT/'crates/luma-compositor/src/dock_keyboard.rs',
               ROOT/'crates/luma-compositor/src/workspaces.rs']
    if args.open:
        sources.extend([ROOT/'scripts'/name for name in ('content_handlers.py', 'content_open_worker.py',
                        'validation_dock.py')] + [ROOT/name for name in ('files/Files.qml', 'files/open_content.py',
                        'shell/ContentOpenWindow.qml', 'shell/content_open.py',
                        'crates/luma-compositor/src/control.rs')])
    if args.actions or args.short_actions or args.dock_actions:
        sources.extend(ROOT/name for name in ('tests/clients/launcher_probe.py', 'shell/launch_owners.py',
                                              'crates/luma-compositor/src/control.rs'))
    if args.dock_actions:
        sources.append(ROOT/'scripts/validation_dock.py')
    if args.orca_runtime:
        sources.extend(ROOT/name for name in ('scripts/verify-shell-accessibility.py', 'scripts/validation_orca.py',
                                              'tests/clients/atspi_probe.py'))
    hashes = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in sources}
    result = dict(passed=False, checks=[], source_sha256=hashes, remote=args.remote_input, scenario=scenario,
                  short_actions={} if args.short_actions else None)

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        env = {'PYTHONPATH': str(verify_runtime()), 'XDG_DATA_DIRS': str(base/'empty-system-data')}
        if args.orca_runtime:
            env.update(QT_LINUX_ACCESSIBILITY_ALWAYS_ON='1', GSETTINGS_BACKEND='memory',
                       GSETTINGS_SCHEMA_DIR='/usr/share/glib-2.0/schemas', LC_ALL='C.UTF-8')
        elif args.actions or args.dock_actions:
            env['LC_ALL'] = 'zh_CN.UTF-8'
        elif args.short_actions:
            env.update(QT_LINUX_ACCESSIBILITY_ALWAYS_ON='1', GSETTINGS_BACKEND='memory',
                       GSETTINGS_SCHEMA_DIR='/usr/share/glib-2.0/schemas', LC_ALL='C.UTF-8')
        product, bundle, launch = ROOT, None, helpers.launch
        if args.installed_bundle:
            product, bundle, launch = helpers.installed_launch(*args.installed_bundle)
            result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
        with launch(run, home, None, remote=args.remote_input, extra_env=env,
                    extra_args=('--profile', bundle['profile'] if bundle else args.profile)) as (_, session):
            if bundle:
                assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                    product/'target'/bundle['profile']/'luma-compositor')
            result['compositor_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = helpers.Desktop(run, session, control, remote)
                    if args.orca_runtime:
                        check = exercise_dock_action_accessibility if args.dock_actions else exercise_action_accessibility
                        check(desk, base, record, owners, args.orca_runtime)
                    elif args.short_actions:
                        exercise_short_actions(desk, record, owners, result['short_actions'])
                    else:
                        check = {'open': exercise_open, 'actions': exercise_actions, 'dock-actions': exercise_dock_actions,
                                 'launcher': exercise}[scenario]
                        check(desk, base, record, owners)
                except Exception:
                    state = control.state()['state']
                    result['failure'] = {key: state[key] for key in ('launch_intents', 'windows', 'applications')}
                    raise
                finally:
                    if remote:
                        remote.close(control)
        assert len(owners) == (1 if args.open or args.orca_runtime or args.short_actions else 4 if args.dock_actions else 3)
        assert all(select.select([fd], [], [], 3)[0] for fd in owners.values())
        assert [path_identity(p) for p in paths] == references
        record('all real activated owners stop with the isolated session and the reference display stays intact')
        assert all(hashlib.sha256((ROOT/path).read_bytes()).hexdigest() == sha for path, sha in hashes.items())
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        for fd in owners.values():
            os.close(fd)
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
