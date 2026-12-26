#!/usr/bin/env python3
"""Observe real application directory changes without reopening the Launcher."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import runpy
import signal
import time

from application_model import install_fixture_entry
from control_client import ControlClient
from validation import DesktopTarget, path_identity, source_digests, wait
from validation_remote import RemoteInput
from validation_shell_supervision import presented_shell

ROOT = Path(__file__).resolve().parents[1]
IDENTITY = 'nested-live.desktop'
APP_ID = 'org.luma.LauncherProbe'
QUERY = 'Livecatalog Sentinel'
CHANGED_FEEDBACK = 'The application list changed. Choose from the updated results.'

spec = importlib.util.spec_from_file_location('session_validation', ROOT/'scripts/verify-session-profile.py')
helpers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)


def exercise(desk, process, external, record, evidence, *, worktree, home):
    run = desk.run
    system_entry = external/'applications/nested/live.desktop'
    user_entry = run/'data/applications'/IDENTITY
    editor = ROOT/'tests/clients/launcher_probe.py'
    python = ROOT/'.local/venv/bin/python'

    def shell():
        return helpers.read(run/'shell-state.json')

    def install(destination, name, marker, *, hidden=False):
        fixture = install_fixture_entry(run/'fixtures', 'source.desktop', name, [python, editor, marker],
                                        visible=True, app_ids=[APP_ID])
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix('.tmp')
        temporary.write_bytes(fixture.read_bytes() + (b'Hidden=true\n' if hidden else b''))
        temporary.replace(destination)

    def result(titles, description):
        def observed():
            view = shell()
            rows = view.get('filtered_catalog', [])
            return view if (view.get('catalog_popup_visible') and view.get('catalog_query') == QUERY
                            and [row['name'] for row in rows] == titles) else None

        view = wait(observed, description, 5)
        assert all(row['desktop_id'] == IDENTITY for row in view['filtered_catalog'])
        return view['filtered_catalog']

    def open_launcher():
        desk.send('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L')
        wait(lambda: shell().get('switcher_ui', {}).get('dock_focus') == 'launcher', 'trusted keyboard Launcher entry')
        desk.send('key', 'space')
        wait(lambda: shell().get('switcher_ui', {}).get('catalog_popup_native_focused'), 'real search popup focus')

    wait(lambda: shell().get('application_service_ready'), 'ready application directory')
    open_launcher()
    desk.send('type', '--clearmodifiers', QUERY)
    result([], 'the original search returns no applications')

    install(system_entry, QUERY + ' System', 'original')
    row, = result([QUERY + ' System'], 'the open search discovers a new nested XDG root')
    record('a new nested XDG root appears in the current query')

    install(user_entry, QUERY + ' User', 'override')
    override, = result([QUERY + ' User'], 'higher-priority entry appears in place')
    assert row['id'] == override['id']
    install(user_entry, QUERY + ' Hidden', 'hidden', hidden=True)
    result([], 'Hidden masks the system entry')
    user_entry.unlink()
    original, = result([QUERY + ' System'], 'removing the override restores the system entry')
    assert row['id'] == original['id']
    record('override, Hidden and fallback update in the same search with stable application identity')

    desk.send('keydown', 'Return')
    wait(lambda: shell().get('launch_actions', {}).get('presses') == 1, 'real held Return captures the original result')
    try:
        if worktree:
            wait(lambda: shell()['switcher_ui']['catalog_actions'].get('confirmation_stage') == 'pressed',
                 'held Return reaches the selected catalog item')
        install(system_entry, QUERY + ' Replacement', 'replacement')
        replacement, = result([QUERY + ' Replacement'], 'atomic replacement appears before key release')
        assert replacement['entry_fingerprint'] != original['entry_fingerprint']
        assert replacement['id'] == original['id']
    finally:
        desk.send('keyup', 'Return')
    wait(lambda: shell()['launch_actions']['presses'] == 0, 'original gesture is revoked')
    assert not helpers.read(run/'application-service-state.json')['launches']
    record('a held Enter cannot launch a result replaced before release')

    outside = external/'retired-applications'
    (external/'applications').rename(outside)
    result([], 'renamed-away applications directory removes its results')
    install(system_entry, QUERY + ' Returned', 'new-directory')
    result([QUERY + ' Returned'], 'a replacement applications directory is watched')
    with system_entry.open('a') as destination:
        destination.write('Comment=updated in place\n')
    wait(lambda: any(row.get('comment') == 'updated in place' for row in shell().get('filtered_catalog', [])),
         'in-place metadata change arrives while the search is open')
    record('directory replacement and in-place file edits both update the same popup')

    visible, = result([QUERY + ' Returned'], 'the current entry is visible before replacement')
    # Keep Shell and real input running while preventing the private session's
    # application service from publishing the replacement before Enter.
    process.send_signal(signal.SIGSTOP)
    try:
        status = Path('/proc', str(process.pid), 'stat')
        wait(lambda: status.read_text().rsplit(') ', 1)[1].split()[0] == 'T',
             'the private application service is paused', 3)
        install(system_entry, QUERY + ' Updated', 'after-retry')
        desk.send('key', 'Return')
        def preparing():
            state = shell()
            action = state['launch_actions']
            if action['preparing'] == 1 and action['last']['desktop_id'] == IDENTITY:
                return state['filtered_catalog'][0]['entry_fingerprint']
        evidence['selected_fingerprint'] = wait(preparing, 'Enter prepares the old visible entry', 3)
        assert evidence['selected_fingerprint'] == visible['entry_fingerprint']
        if worktree:
            wait(lambda: shell()['switcher_ui']['catalog_actions'].get('confirmation_stage') == 'submitted',
                 'paired input reaches launch preparation')
    finally:
        process.send_signal(signal.SIGCONT)

    updated, = result([QUERY + ' Updated'], 'the changed entry is published without reopening')
    evidence['updated_fingerprint'] = updated['entry_fingerprint']
    assert evidence['updated_fingerprint'] != evidence['selected_fingerprint']
    evidence['feedback'] = wait(lambda: shell()['switcher_ui']['catalog_actions']['error'],
                                'visible feedback for the stale Enter')
    evidence['launches_before_retry'] = len(helpers.read(run/'application-service-state.json')['launches'])
    assert evidence['launches_before_retry'] == 0
    assert evidence['feedback'] == CHANGED_FEEDBACK, evidence
    record('a stale Enter shows how to retry without launching either entry')

    desk.send('key', 'Return')
    window = wait(lambda: desk.window(APP_ID), 'a fresh Enter launches the currently listed application')
    launch, = helpers.read(run/'application-service-state.json')['launches']
    assert launch['desktop_id'] == IDENTITY and window['pid'] == launch['pid']
    assert Path('/proc', str(launch['pid']), 'cwd').samefile(home)
    evidence['launch_in_private_home'] = True
    probe = run/'applications'/launch['instance']/'probe.json'
    assert helpers.read(probe)['argv'] == ['after-retry']
    evidence['fresh_launch_window'] = window['id']
    record('fresh input launches only the current result after empty-to-populated recovery')

    other = 'second-live.desktop'
    install(external/'applications'/other, QUERY+' Z Choice', 'kept-selection')
    wait(lambda: not shell().get('catalog_popup_visible'), 'first successful launch closes the popup')
    open_launcher()
    wait(lambda: len(shell().get('filtered_catalog', [])) == 2, 'the unchanged query now shows both entries')
    desk.send('key', 'Down', 'key', 'End')

    def selected_other():
        view = shell()
        ui = view.get('switcher_ui', {})
        actions = ui.get('catalog_actions', {})
        return (view.get('catalog_query') == QUERY and ui.get('catalog_popup_native_focused')
                and actions.get('result_desktop_id') == other and actions.get('result_in_view')
                and actions.get('opening'))

    prior = wait(selected_other, 'the second application becomes the selected result')
    desk.send('key', 'Escape')
    wait(lambda: not shell().get('catalog_popup_visible'), 'close the menu without launching the selected result')
    if desk.state()['dock_keyboard']['active']:
        desk.send('key', 'Escape')
        wait(lambda: not desk.state()['dock_keyboard']['active'], 'restore the original application focus')
    assert len(helpers.read(run/'application-service-state.json')['launches']) == 1
    open_launcher()
    after = wait(selected_other, 'reopening Launcher restores the query and selected result')
    assert after != prior
    desk.send('key', 'Return')
    second = wait(lambda: next((item for item in helpers.read(run/'application-service-state.json').get('launches', [])
                               if item['desktop_id'] == other and item['state'] == 'running'), None),
                  'a fresh Enter launches the previously selected second application')
    probe = run/'applications'/second['instance']/'probe.json'
    wait(lambda: helpers.read(probe).get('argv') == ['kept-selection'], 'the real process receives the second entry arguments')
    record('Launcher retains its query and exact selected result across a new popup opening')
    wait(lambda: not shell().get('catalog_popup_visible'), 'second successful launch closes the popup')
    open_launcher()
    wait(lambda: shell().get('catalog_query') == QUERY, 'previous query is still available')

    def popup_bounds():
        return desk.control.request('metrics').get('shell_popup_geometry')

    two = wait(popup_bounds, 'two-result panel is mapped')
    desk.send('type', '--clearmodifiers', 'Sentinel Updated')
    wait(lambda: shell().get('catalog_query') == 'Sentinel Updated'
         and [row['desktop_id'] for row in shell()['filtered_catalog']] == [IDENTITY],
         'new typing replaces the retained query without Ctrl+A', 5)
    record('Typing on reopen replaces the query and filters to the new result')
    one = wait(lambda: box if (box := popup_bounds()) and box['height'] < two['height'] else None,
               'the panel contracts to a single result')
    wait(lambda: shell()['switcher_ui']['catalog_actions']['result_in_view'], 'single result fully visible')
    desk.send('key', 'ctrl+a', 'key', 'BackSpace')
    full = wait(lambda: box if (box := popup_bounds()) and box['height'] > two['height'] else None,
                'clearing the query restores the full panel')
    assert all(one[k] == two[k] == full[k] for k in ('x', 'y', 'width')), (one, two, full)
    evidence['search_bounds'] = dict(one=one, two=two, full=full)
    desk.send('key', 'Escape')
    wait(lambda: not shell().get('catalog_popup_visible'), 'dismiss the replacement search')
    record('Filtering and clearing resize the result panel without moving its search field')


def exercise_quick_return(desk, record, evidence, *, home):
    """Restore one filtered row and press Return in the same physical input burst."""
    target = 'quick-result.desktop'
    query = 'zqfastlaunch'
    probe = ROOT/'tests/clients/launcher_probe.py'
    for identity, title in ((target, query), ('quick-other.desktop', 'zqfastother')):
        install_fixture_entry(desk.run/'data', identity, title, [ROOT/'.local/venv/bin/python', probe, title],
                              visible=True, app_ids=[APP_ID])

    def shell():
        return helpers.read(desk.run/'shell-state.json')

    def launches():
        return helpers.read(desk.run/'application-service-state.json').get('launches', [])

    def empty(text=query):
        state = shell()
        ui = state['switcher_ui']['catalog_actions']
        return (state['catalog_query'] == text + 'x' and not state['filtered_catalog']
                and ui.get('search_focused') and not ui.get('result_desktop_id'))

    wait(lambda: shell().get('application_service_ready'), 'live application directory')
    desk.click_panel_control('dock', lambda: shell()['switcher_ui']['buttons']['launcher'],
                             'hover the Launcher control', hovered=lambda: shell()['switcher_ui']['launcher_hovered'])
    wait(lambda: shell()['switcher_ui'].get('catalog_popup_native_focused')
         and shell()['switcher_ui']['catalog_actions'].get('search_focused')
         and target in [row['desktop_id'] for row in shell()['application_catalog']], 'search and fixture ready')
    desk.send('type', '--clearmodifiers', query + 'x')
    wait(empty, 'the query has no results')
    desk.send('key', 'Return')
    desk.send('key', 'BackSpace')
    wait(lambda: shell()['switcher_ui']['catalog_actions'].get('result_desktop_id') == target,
         'the matching application appears without executing the empty confirmation')
    assert not launches()
    desk.send('keydown', 'Return')
    try:
        wait(lambda: shell()['launch_actions']['presses'] == 1, 'Return holds this application')
        desk.send('key', 'x')
        wait(empty, 'typing invalidates the held result')
    finally:
        desk.send('keyup', 'Return')
    wait(lambda: shell()['launch_actions']['presses'] == 0, 'the changed result cancels the old confirmation')
    assert empty() and not launches()
    record('no result and a changed query cannot spend a Return press')

    # Empty and single-result menus use the same height. Isolate the
    # delegate update from legitimate cancellation on popup relocation.
    delays = () if desk.remote else ('--delay', '0')
    evidence['held'] = []
    for text, identity in (('zqfastother', 'quick-other.desktop'), (query, target)) * 3:
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', text + 'x')
        wait(lambda: empty(text), 'the query has no visible or pending match')
        desk.send('key', *delays, 'BackSpace', 'keydown', *delays, 'Return')
        try:
            def held():
                state = shell()
                return state if state['catalog_query'] == text and state['launch_actions']['presses'] == 1 else None
            state = wait(held, 'a rapid Return holds the current result before release', 3)
            actions = state['switcher_ui']['catalog_actions']
            evidence['held'].append(actions.get('result_desktop_id'))
            assert [row['desktop_id'] for row in state['filtered_catalog']] == [identity]
            assert actions['result_desktop_id'] == identity
            desk.send('key', 'x')
            wait(lambda: empty(text) and not shell()['launch_actions']['presses'],
                 'the held confirmation is revoked after a query change')
        except AssertionError:
            desk.record_launch_state('failed_quick_return', shell())
            raise
        finally:
            desk.send('keyup', 'Return')
        assert not launches()
    record('successive quick confirmations follow the current result and cancel before release')

    # No Shell poll or delegate wait between the edit and confirmation.
    desk.send('key', *delays, 'BackSpace', 'Return')
    try:
        wait(lambda: any(row['desktop_id'] == target and row['state'] == 'running' for row in launches()),
             'immediate Return launches the restored match', 6)
        wait(lambda: not shell()['catalog_popup_visible'], 'successful launch closes the original popup')
        window = wait(lambda: desk.window(APP_ID), 'the probe maps its real window')
        launch, = launches()
        assert launch['desktop_id'] == target and launch['pid'] == window['pid']
        assert Path('/proc', str(launch['pid']), 'cwd').samefile(home)
        evidence['launch_in_private_home'] = True
        calls = [json.loads(line)['command'] for line in (desk.run/'application-authority.jsonl').read_text().splitlines()]
        evidence['worker_actions'] = {key: calls.count(key) for key in
                                      ('worker_prepare_plan', 'worker_claim_launch', 'worker_register_instance')}
        assert all(count == 1 for count in evidence['worker_actions'].values())
        record('an immediate Return launches only the current application once')
    finally:
        state = shell()
        actions = state['switcher_ui']['catalog_actions']
        evidence.update(query=state['catalog_query'], rows=[row['desktop_id'] for row in state['filtered_catalog']],
                        stage=actions.get('confirmation_stage'), selected=actions.get('result_desktop_id'),
                        launches=[row['desktop_id'] for row in launches()])


def exercise_accessible_context(desk, record, evidence):
    def view():
        return helpers.read(desk.run/'shell-state.json')

    def popup():
        return view().get('switcher_ui', {})

    def open_by_pointer():
        dock = wait(lambda: next((w for w in desk.state()['windows']
                                  if w['shell_panel'] == 'dock' and w['visible'] and w['buffer']), None),
                    'the real Dock is visible')
        box = wait(lambda: popup().get('buttons', {}).get('launcher'), 'the Launcher button is laid out')
        desk.click(dock, box)
        wait(lambda: popup().get('catalog_popup_native_focused'), 'the actual popup takes focus')

    def open_by_keyboard():
        desk.send('key', 'Super_L+F6')
        wait(lambda: popup().get('dock_focus') == 'launcher', 'the Applications button has keyboard focus')
        desk.send('key', 'space')
        wait(lambda: popup().get('catalog_popup_native_focused'), 'Space opens the actual Launcher')

    def replace_query(query):
        desk.send('key', 'ctrl+a')
        if query:
            desk.send('type', '--clearmodifiers', '--', query)
        else:
            desk.send('key', 'BackSpace')

    a11y = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility'](desk.session, desk.run)
    try:
        wait(lambda: a11y.request('locate'), 'real Shell accessibility is registered')
        notes = wait(lambda: desk.window('org.luma.Probe'), 'the original Notes window is visible')
        desk.click(notes, dict(x=100, y=120, width=16, height=16))
        wait(lambda: desk.window('org.luma.Probe')['active'], 'the original Notes window has focus')
        open_by_pointer()
        evidence['contexts'] = contexts = []
        opening = wait(lambda: popup().get('catalog_actions', {}).get('opening'), 'the original popup opening')

        def last_event():
            events = a11y.request('events')
            return events[-1]['sequence'] if events else 0

        def observe(heading_name, field_name, after=None):
            def tree():
                nodes = {node['path']: node for node in a11y.snapshot() if not node.get('error')}
                headings = [node for node in nodes.values() if node['role'] == 'heading'
                            and node['name'] == heading_name and 'showing' in node['states']]
                if not headings:
                    return None
                node = headings[0]
                visited = set()
                while node['role'] != 'dialog' and node['path'] not in visited:
                    visited.add(node['path'])
                    parent = nodes.get(node['parent'][1])
                    if not parent or [node['service'], node['path']] not in parent['children']:
                        return None
                    node = parent
                if node['role'] == 'dialog' and 'showing' in node['states']:
                    return node
            dialog = wait(tree, 'the real heading belongs to the visible Launcher dialog')
            contexts.append(dict(heading=heading_name,name=dialog['name'],path=dialog['path'],
                                 opening=popup()['catalog_actions']['opening']))
            assert dialog['name'] == heading_name, contexts[-1]
            if after is not None:
                event = wait(lambda: next((event for event in a11y.request('events', after=after)
                                           if (event['sender'], event['path']) == (dialog['service'], dialog['path'])
                                           and event['member'] == 'PropertyChange'
                                           and event['args'][:4] == ['accessible-name', 0, 0, heading_name]), None),
                             'AT-SPI signals the updated name on the original dialog')
                contexts[-1]['name_event'] = event['sequence']
            if field_name:
                a11y.node(field_name, 'text', focused=True)
            return dialog['path']

        original = observe('Applications','Search applications')
        for query, heading, field in (
            ('?', 'Search Files', 'Search filenames'),
            ('??', 'Search File Contents', 'Search document text'),
            ('>', 'Desktop Actions', 'Search desktop actions'),
            ('>>', 'Review Automation', 'Edit automation instructions'),
            ('', 'Applications', 'Search applications'),
        ):
            mark = last_event()
            replace_query(query)
            assert observe(heading, field, mark) == original
            assert popup()['catalog_actions']['opening'] == opening
        record('the same accessible Launcher dialog names each mode and keeps search focused')

        replace_query('System Settings')
        wait(lambda: any(row['desktop_id'] == 'org.luma.Settings.desktop' for row in view()['filtered_catalog']),
             'the live catalog has the original Settings entry')
        desk.send('key', 'Down')
        a11y.node('System Settings', 'list item', focused=True)
        mark = last_event()
        desk.send('key', 'Right')
        assert observe('System Settings', None, mark) == original
        a11y.node('Back to applications', 'push button')
        desk.send('key', 'Escape')
        wait(lambda: not view().get('catalog_popup_visible'), 'the original Launcher closes')
        wait(lambda: (w := desk.window('org.luma.Probe')) and w['id'] == notes['id'] and w['active'],
             'the original Notes receives focus again')
        record('the application actions page names the selected application and Escape restores the original editor')

        open_by_keyboard()
        replace_query('')
        observe('Applications','Search applications')
        assert popup()['catalog_actions']['opening'] != opening
        desk.send('key', 'Escape')
        wait(lambda: not view().get('catalog_popup_visible'), 'Escape closes the new keyboard opening')
        if desk.state()['dock_keyboard']['active']:
            desk.send('key', 'Escape')
        wait(lambda: (w := desk.window('org.luma.Probe')) and w['id'] == notes['id'] and w['active'],
             'keyboard dismissal restores the original editor')
        record('keyboard reopening exposes the normal name and restores the original editor on dismissal')
    finally:
        a11y.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--quick-return', action='store_true', help='confirm a changed search without waiting for paint')
    modes.add_argument('--accessible-context', action='store_true',
                        help='verify the Launcher dialog title while changing pages')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'launcher-catalog-live-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    external = base/'new-system-root/share'
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    output = dict(passed=False, checks=[], stale_activation={},
                  accessible_context=args.accessible_context,
                  input_mode='authenticated RFB' if args.remote_input else 'native XTEST')

    def record(name):
        output['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    target = DesktopTarget(vars(helpers), args.installed_bundle)
    product, bundle = target.root, target.manifest
    if bundle:
        output['installed_bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile', 'payload')}

    def sources():
        return source_digests(ROOT, product,
            drivers=(str(Path(__file__).relative_to(ROOT)), 'scripts/verify-session-profile.py', 'scripts/validation.py',
                     'scripts/validation_remote.py', 'scripts/validation_shell_supervision.py',
                     'scripts/application_model.py', 'tests/clients/launcher_probe.py'),
            runtime=('scripts/application_catalog_watch.py', 'scripts/desktop_catalog.py', 'scripts/application_content.py',
                     'scripts/application_service.py', 'shell/Shell.qml', 'shell/main.py'))

    output['source_sha256'] = sources()
    output['shell_sha256'] = output['source_sha256']['shell/Shell.qml']
    environment = ({'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1'} if args.accessible_context
                   else {'XDG_DATA_DIRS': str(external)})
    try:
        with target.launch(run, home, None, remote=args.remote_input, demo=args.accessible_context,
                            extra_env=environment,
                            extra_args=('--profile', bundle['profile'] if bundle else args.profile)) as (process, session):
            output['running_core_sha256'] = session['compositor_build']['sha256']
            if bundle:
                assert Path('/proc', str(session['shell_pid']), 'cwd').resolve(strict=True) == product
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = helpers.Desktop(run, session, control, remote)
                    wait(lambda: presented_shell(control, run), 'presented Shell and current application service')
                    if not remote:
                        wait(lambda: control.request('metrics')['native_host_keys']['focused'], 'native keyboard focus')
                    if args.quick_return:
                        exercise_quick_return(desk, record, output.setdefault('quick_return', {}), home=home)
                    elif args.accessible_context:
                        evidence = output['context_observations'] = {}
                        exercise_accessible_context(desk, record, evidence)
                    else:
                        exercise(desk, process, external, record, output['stale_activation'], worktree=not bundle, home=home)
                finally:
                    if remote:
                        remote.close(control)
        assert [path_identity(path) for path in references] == before
        output['sources_unchanged'] = output['source_sha256'] == sources()
        assert output['sources_unchanged']
        if bundle:
            target.check_seal(output)
        if args.accessible_context:
            warnings = [line for line in (run/'shell.log').read_text().splitlines()
                        if 'QML Popup: Accessible attached property must be attached' in line]
            output['popup_accessibility_warnings'] = warnings
            assert not warnings, warnings
        record('the isolated session cleans up and leaves the reference display intact')
        output['passed'] = True
    except Exception as error:
        output['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(output, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
