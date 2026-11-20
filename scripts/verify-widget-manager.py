#!/usr/bin/env python3
"""Drive widget installation and persistent grants through actual Settings UI."""
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import tempfile
import time

from capture import capture
from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput
from widget_registry import WidgetRegistry


ROOT = Path(__file__).resolve().parents[1]
SHARED = runpy.run_path(str(ROOT/'scripts/verify-widget-host.py'))
HELPERS = SHARED['HELPERS']
SETTINGS = 'org.luma.Settings'
STATE_LOG = 'display-settings.json'
FLAGS = ['--with-widget-manager']
SOURCE = '''def render(inputs):
    return 'Original ' + (' '.join(sorted(inputs)) or 'no grants')
'''


def ui(desk):
    return HELPERS['read'](desk.run/STATE_LOG).get('ui', {})


def section(desk):
    return ui(desk).get('widgets', {})


def page(desk):
    desk.open_app('System Settings', SETTINGS)
    desk.control_click(STATE_LOG, SETTINGS, 'widgets_navigation')
    wait(lambda: ui(desk).get('section') == 'widgets', 'real Desktop Widgets page')


def click(desk, name):
    box = wait(lambda: section(desk).get(name), 'Settings control '+name)
    assert box['enabled']
    desk.click(desk.window(SETTINGS), box)


def picker(desk):
    click(desk, 'choose')
    dialog = wait(lambda: next((w for w in desk.state()['windows'] if w['visible'] and w['buffer']
                                and w['title'].startswith('Choose Widget Manifest')), None),
                  'real Qt widget manifest dialog')
    desk.click(dialog, dict(x=dialog['width']*.38, y=dialog['height']*.135, width=0, height=0))
    desk.send('key', 'Return')
    wait(lambda: section(desk).get('draft') == 'reviewed', 'real review for the selected source')


def review(desk):
    controls = wait(lambda: section(desk).get('reviews'), 'installed widget Manage button')
    desk.click(desk.window(SETTINGS), controls[0])
    wait(lambda: section(desk).get('draft') == 'reviewed', 'actual extension settings')


def change(desk, setting, expected):
    click(desk, setting)
    wait(lambda: section(desk).get('checked_'+setting) is expected, 'review choice '+setting)


def current_provider(desk):
    return SHARED['widget_state'](desk).get('extensions', {}).get('reviewed')


def running(desk, text, before=None):
    def ready():
        value = current_provider(desk)
        rows = SHARED['snapshot'](desk).get('rows', [])
        return value if (value and value['status'] == 'running' and value['pid'] != before
                         and [row['value'] for row in rows] == [text]) else None
    return wait(ready, 'active sandbox publishes '+text, 14)


def absent(desk):
    wait(lambda: not current_provider(desk) and not SHARED['snapshot'](desk), 'extension leaves the desktop')


def screen(desk, name):
    time.sleep(.35)
    session = desk.session
    return capture(session['display'], session['xauthority'], desk.run/(name+'.png'), session['host_window'])


def native(desk, registry, program, record):
    page(desk)
    assert SHARED['widget_state'](desk)['registry'] == 'ready'
    assert not registry.path.exists()
    picker(desk)
    choice = section(desk)
    assert choice['importing'] and not choice['checked_clock'] and not choice['checked_uptime']
    assert not registry.path.exists() and current_provider(desk) is None
    click(desk, 'cancel')
    wait(lambda: not section(desk).get('draft'), 'review is canceled')
    assert not registry.path.exists() and current_provider(desk) is None
    record('the real file picker opens an ungranted review, and cancellation changes no state')

    picker(desk)
    screen(desk, 'permission-review')
    change(desk, 'uptime', True)
    program.write_text('def render(inputs):\n    return "Modified after review"\n')
    click(desk, 'save')
    first = running(desk, 'Original uptime')
    entries = registry.read()
    assert entries[0]['digest'] == sha256(SOURCE.encode()).hexdigest()
    assert entries[0]['permissions'] == ['read_uptime']
    assert registry.path.stat().st_mode & 0o777 == 0o600
    SHARED['desktop'](desk, True)
    SHARED['painted'](desk, 'installed-desktop', columns=(130,))
    SHARED['desktop'](desk, False)
    record('Install saves only reviewed bytes and selected grants, and the live card paints immediately')

    review(desk)
    change(desk, 'uptime', False)
    click(desk, 'save')
    revoked = running(desk, 'Original no grants', first['pid'])
    assert registry.read()[0]['permissions'] == []
    record('revoking a grant replaces the sandbox and the original code receives an empty input')

    original = registry.path.read_bytes()
    invalid = json.loads(original)
    invalid['entries'][0]['digest'] = '0'*64
    replacement = registry.path.with_suffix('.fixture')
    replacement.write_text(json.dumps(invalid))
    replacement.replace(registry.path)
    absent(desk)
    assert SHARED['widget_state'](desk)['registry'] == 'invalid'
    wait(lambda: 'could not be read' in section(desk).get('message', ''), 'Settings reports invalid registry')
    replacement.write_bytes(original)
    replacement.chmod(0o600)
    replacement.replace(registry.path)
    running(desk, 'Original no grants', revoked['pid'])
    wait(lambda: not section(desk).get('message'), 'Settings clears the registry error')
    record('a mismatched saved digest withdraws the card and restoring approved data restores operation')

    review(desk)
    change(desk, 'enabled', False)
    click(desk, 'save')
    absent(desk)
    assert registry.read()[0]['enabled'] is False
    wait(lambda: section(desk).get('installed') == [dict(id='reviewed', label='Reviewed clock', enabled=False)],
         'disabled extension remains in Settings')
    record('disabling a card withdraws it live and saves the disabled state')


def enable_reopened(desk, registry, record):
    page(desk)
    assert [entry['enabled'] for entry in registry.read()] == [False]
    absent(desk)
    review(desk)
    assert not section(desk)['checked_enabled'] and not section(desk)['checked_uptime']
    change(desk, 'clock', True)
    change(desk, 'enabled', True)
    click(desk, 'save')
    running(desk, 'Original clock')
    SHARED['desktop'](desk, True)
    SHARED['painted'](desk, 'reopened-card', columns=(130,))
    SHARED['desktop'](desk, False)
    record('a fresh authenticated RFB session restores saved policy and can re-enable the imported copy')


def remove_reopened(desk, registry, record):
    running(desk, 'Original clock')
    page(desk)
    review(desk)
    assert section(desk)['checked_enabled'] and section(desk)['checked_clock']
    assert not section(desk)['checked_uptime']
    record('an enabled saved extension starts with its prior grants in a fresh session')

    click(desk, 'remove')
    wait(lambda: section(desk).get('confirm_removal'), 'explicit removal confirmation')
    assert registry.read()
    click(desk, 'cancel')
    wait(lambda: not section(desk).get('draft'), 'removal is canceled')
    running(desk, 'Original clock')
    review(desk)
    click(desk, 'remove')
    wait(lambda: section(desk).get('confirm_removal'), 'second confirmation opens')
    click(desk, 'remove')
    absent(desk)
    assert not registry.read()
    record('canceling removal keeps the card, and confirming retires it and clears the registry')


def main():
    directory = ROOT/'.local/verification'
    directory.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='widget-manager-', dir=directory))
    home = base/'home'
    home.mkdir(mode=0o700)
    program = home/'widget.py'
    program.write_text(SOURCE)
    manifest = home/'widget.json'
    manifest.write_text(json.dumps(dict(version=1, widgets=[
        dict(id='reviewed', type='extension', label='Reviewed clock', program=program.name,
             permissions=['read_clock', 'read_uptime'])])))
    manifest_bytes = manifest.read_bytes()
    profile = base/'profile'
    registry = WidgetRegistry(profile/'config')
    sources = [Path(__file__), *(ROOT/'scripts'/name for name in (
        'run-session.py', 'widget_host.py', 'widget_registry.py', 'widget_sandbox.py',
        'widget_extension_runner.py', 'verify-widget-host.py')),
        *(ROOT/'settings'/name for name in ('main.py', 'Displays.qml', 'Widgets.qml', 'widget_extensions.py'))]
    result = dict(passed=False, checks=[], source_sha256={
        str(path.relative_to(ROOT)): sha256(path.read_bytes()).hexdigest() for path in sources})

    def record(name, **details):
        result['checks'].append(dict(name=name, **details))
        print(name, flush=True)

    reference = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    identity = [path_identity(path) for path in reference]
    try:
        run = base/'native'
        with HELPERS['launch'](run, home, profile, extra_args=FLAGS) as (_, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                native(HELPERS['Desktop'](run, session, control), registry, program, record)

        program.unlink()
        manifest.unlink()
        run = base/'remote'
        with HELPERS['launch'](run, home, profile, remote=True, extra_args=FLAGS) as (_, session):
            assert result['compositor_sha256'] == session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control)
                try:
                    enable_reopened(HELPERS['Desktop'](run, session, control, remote), registry, record)
                finally:
                    remote.close(control)

        run = base/'reopened'
        with HELPERS['launch'](run, home, profile, extra_args=FLAGS) as (_, session):
            with ControlClient(session['runtime']) as control:
                remove_reopened(HELPERS['Desktop'](run, session, control), registry, record)

        manifest.write_bytes(manifest_bytes)
        program.write_text(SOURCE)
        run = base/'temporary'
        with HELPERS['launch'](run, home, None, extra_args=FLAGS) as (_, session):
            with ControlClient(session['runtime']) as control:
                desk = HELPERS['Desktop'](run, session, control)
                page(desk)
                picker(desk)
                click(desk, 'save')
                running(desk, 'Original no grants')
                assert WidgetRegistry(run/'config').read()
                assert not registry.read()
        record('a session without a persistent profile uses its own temporary registry')

        run = base/'default'
        with HELPERS['launch'](run, home, profile) as (_, session):
            assert session['widgets'] == {'status': 'disabled'}
            with ControlClient(session['runtime']) as control:
                desk = HELPERS['Desktop'](run, session, control)
                desk.open_app('System Settings', SETTINGS)
                wait(lambda: 'widgets' in ui(desk), 'ordinary Settings loads')
                assert not section(desk)['available']
        assert [path_identity(path) for path in reference] == identity
        record('ordinary sessions keep the management page disabled and the host reference display intact')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
