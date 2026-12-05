#!/usr/bin/env python3
"""Measure approved desktop widgets in a private released session."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import resource
import runpy
import tempfile
import time
import traceback

from PIL import ImageChops

from control_client import ControlClient
from releasectl import Releases
from session_profile import SessionProfile
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput
from widget_registry import MAX_ENTRIES, WidgetRegistry, review_manifest


ROOT = Path(__file__).resolve().parents[1]
MANAGER = runpy.run_path(str(ROOT/'scripts/verify-widget-manager.py'))
HOST = MANAGER['SHARED']
SESSION = HOST['HELPERS']
RESOURCES = runpy.run_path(str(ROOT/'scripts/measure-idle-resources.py'))
SOURCE = 'def render(inputs):\n    return str(inputs["uptime"])\n'
INTERVAL = 5


def prepare_registry(base):
    profile, home = base/'profile', base/'home'
    home.mkdir(mode=0o700)
    SessionProfile(profile).close()
    program = home/'seconds.py'
    program.write_text(SOURCE)
    manifest = home/'widget.json'
    registry = WidgetRegistry(profile/'config')

    def approved(number):
        manifest.write_text(json.dumps(dict(version=1, widgets=[
            dict(id=f'uptime-{number}', type='extension', label=f'Uptime {number}',
                 program=program.name, permissions=['read_uptime'])])))
        return dict(review_manifest(manifest), permissions=['read_uptime'], enabled=False)

    for number in range(1, MAX_ENTRIES + 1):
        registry.install(approved(number))
    installed = registry.read()
    try:
        registry.install(approved(MAX_ENTRIES + 1))
    except ValueError as error:
        assert str(error) == 'Only four desktop extensions can be installed.'
    else:
        raise AssertionError('The registry accepted a fifth widget')
    assert registry.read() == installed
    return home, profile, registry, installed


def running(desk, ids):
    def ready():
        state = HOST['widget_state'](desk)
        current = state.get('extensions', {})
        if (state['registry'] == 'ready' and set(current) == set(ids)
                and all(row['status'] == 'running' and row['pid'] and not row['restarts']
                        for row in current.values())):
            rows = HOST['snapshot'](desk).get('rows', [])
            if [row['id'] for row in rows] == list(ids):
                return {'pids': {identifier: current[identifier]['pid'] for identifier in ids}}
    return wait(ready, f'{len(ids)} approved providers populate the current desktop', 20)['pids']


def runner_limits(roots):
    groups = RESOURCES['process_groups'](roots)
    observed = {}
    for name, group in groups.items():
        interpreters = []
        for pid in group:
            tokens = (Path(f'/proc/{pid}')/'cmdline').read_bytes().strip(b'\0').split(b'\0')
            if Path(os.fsdecode(tokens[0])).name.startswith('python') and tokens[-1] == b'/runner.py':
                interpreters.append(pid)
        (pid,) = interpreters
        limits = {'address_space_bytes': (resource.RLIMIT_AS, 64 << 20),
                  'cpu_seconds': (resource.RLIMIT_CPU, 30),
                  'file_descriptors': (resource.RLIMIT_NOFILE, 3)}
        for number, limit in limits.values():
            assert resource.prlimit(pid, number) == (limit, limit)
        observed[name] = dict(interpreter=pid, limits={key: limit for key, (_, limit) in limits.items()})
    return observed


def observe(desk, roots, widgets, seconds):
    readings = []
    values = {name: [] for name in widgets}
    received = []
    started = time.monotonic()
    for offset in [*range(0, seconds, INTERVAL), seconds]:
        while True:
            remaining = started + offset - time.monotonic()
            frame = HOST['snapshot'](desk)
            assert [row['id'] for row in frame.get('rows', [])] == list(widgets)
            if frame and (not received or frame['received_ns'] != received[-1]):
                received.append(frame['received_ns'])
                for row in frame['rows']:
                    value = int(row['value'])
                    history = values[row['id']]
                    if not history or history[-1] != value:
                        assert not history or history[-1] < value
                        history.append(value)
            if remaining <= 0:
                break
            time.sleep(min(.16, remaining))
        readings.append(RESOURCES['sample'](desk.control, roots))
    assert running(desk, widgets) == widgets
    assert all(seconds / 3 <= len(history) <= seconds + 2 for history in values.values())
    summary = RESOURCES['summarize'](readings)
    assert all(row['stable_process_set'] and row['cpu_ticks'] is not None for row in summary['components'].values())
    return dict(summary=summary, snapshot_updates=len(received),
                widget_updates={key: len(history) for key, history in values.items()}, samples=readings)


def retired(known):
    for pid, initial in known.items():
        current = RESOURCES['process_stat'](pid)
        if current and current['start_ticks'] == initial['start_ticks']:
            return False
    return True


def exercise(desk, registry, entries, seconds, result, record):
    ids = [entry['id'] for entry in entries]
    assert running(desk, []) == {}
    MANAGER['page'](desk)
    settings = desk.window(MANAGER['SETTINGS'])
    session = desk.session
    roots = dict(compositor=session['compositor_pid'], shell=session['shell_pid'],
                 supervisor=session['session_pid'], settings=settings['pid'])
    HOST['desktop'](desk, True)
    HOST['painted'](desk, 'baseline-desktop', color=None)
    result['baseline'] = observe(desk, roots, {}, seconds)
    record('the widget manager remains idle with the four approved entries disabled')

    for entry in entries:
        registry.update(entry, changes={'enabled': True})
    widgets = running(desk, ids)
    provider_roots = {f'widget-{identifier}': pid for identifier, pid in widgets.items()}
    result['interpreter_limits'] = runner_limits(provider_roots)
    first = HOST['painted'](desk, 'four-widgets')
    HOST['painted'](desk, 'four-widgets-second-row', 130)
    result['active'] = observe(desk, roots | provider_roots, widgets, seconds)
    last = HOST['painted'](desk, 'four-widgets-after-sampling', 130)
    for y in (68, 124):
        for x in (24, 152):
            area = (x, y, x + 98, y + 14)
            assert ImageChops.difference(first.crop(area), last.crop(area)).getbbox(), area
    trees = RESOURCES['process_groups'](provider_roots)
    record('four measured extensions keep updating their original cards with the shipped limits')

    HOST['desktop'](desk, False)
    if not desk.window(MANAGER['SETTINGS'])['active']:
        activate_window_menu(desk.control, desk.run, settings['id'], desk.send)
    MANAGER['review'](desk, ids[0])
    MANAGER['change'](desk, 'enabled', False)
    MANAGER['click'](desk, 'save')
    survivors = {identifier: widgets[identifier] for identifier in ids[1:]}
    assert running(desk, survivors) == survivors
    gone = trees.pop(f'widget-{ids[0]}')
    wait(lambda: retired(gone), 'disabled widget and its interpreter are reaped')
    assert [entry['enabled'] for entry in registry.read()] == [False, True, True, True]
    note = wait(lambda: desk.window('org.luma.Probe'), 'original Notes is mapped')
    activate_window_menu(desk.control, desk.run, note['id'], desk.send)
    desk.send('type', '--clearmodifiers', '--', 'widgets remain independent')
    wait(lambda: HOST['read'](desk.run/'qt-ime.json').get('text') == 'widgets remain independent',
         'foreground Notes still accepts input')
    record('disabling one widget clears its card and processes while the other original providers and Notes remain usable')
    return {pid: stat for group in trees.values() for pid, stat in group.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, required=True, metavar=('STORE', 'NAME'))
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--seconds', type=int, default=30)
    args = parser.parse_args()
    if args.seconds < 10:
        parser.error('Use a measurement of at least 10 seconds')
    directory = ROOT/'.local/verification'
    directory.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='widget-resources-', dir=directory))
    sources = [Path(__file__), *(ROOT/'scripts'/name for name in (
        'measure-idle-resources.py', 'verify-widget-host.py', 'verify-widget-manager.py', 'widget_host.py',
        'widget_registry.py', 'widget_extension_runner.py', 'verify-session-profile.py'))]
    result = dict(passed=False, remote_input=args.remote_input, checks=[], source_sha256={
        str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in sources})

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = list(map(path_identity, references))
    store, name = args.installed_bundle
    try:
        product, manifest, launch = SESSION['installed_launch'](store, name)
        result['installed_bundle'] = manifest
        proof = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
        home, profile, registry, entries = prepare_registry(base)
        record('the private registry accepts four approved entries and rejects a fifth without changing them')
        run = base/'desktop'
        with launch(run, home, profile, remote=args.remote_input,
                    extra_args=['--with-widget-manager']) as (process, session):
            proof['verify_compositor'](session, product, manifest)
            proof['verify_qt'](session['shell_pid'], product, 'shell/main.py')
            result['compositor_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desk = SESSION['Desktop'](run, session, control, remote)
                    providers = exercise(desk, registry, entries, args.seconds, result, record)
                finally:
                    if remote:
                        remote.close(control)
        assert process.returncode == 0 and retired(providers)
        assert not Path(session['runtime']).exists() and before == list(map(path_identity, references))
        result['sealed_after_run'] = Releases(Path(store)).validate(name) == (product, manifest)
        assert result['sealed_after_run']
        record('shutdown reaps all remaining widget processes and preserves the reference display and sealed bundle')
        result['passed'] = True
    except Exception as error:
        result.update(error=repr(error), traceback=traceback.format_exc())
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
