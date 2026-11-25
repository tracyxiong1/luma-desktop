#!/usr/bin/env python3
"""Recover real X11 document maximization and fullscreen across Core failures."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile

from control_client import ControlClient
from releasectl import Releases
from validation import wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
DOCUMENTS = runpy.run_path(str(ROOT/'scripts/verify-document-recovery.py'))
RECOVERY, HELPERS, PLACEMENT = (DOCUMENTS[key] for key in ('recovery', 'helpers', 'placement'))
MAX, HORIZONTAL, VERTICAL, STARTUP = ('Maximized', 'Horizontal fullscreen', 'Vertical', 'Startup maximized')
TITLES = (MAX, HORIZONTAL, VERTICAL, STARTUP)
GEOMETRY_FIELDS = ('Absolute upper-left X', 'Absolute upper-left Y', 'Width', 'Height')
ATOMS = ('_NET_WM_STATE_MAXIMIZED_HORZ', '_NET_WM_STATE_MAXIMIZED_VERT', '_NET_WM_STATE_FULLSCREEN')


class Fixture:
    def __init__(self, control, manifest):
        self.control = control
        self.env = dict(os.environ, DISPLAY=manifest['xwayland_display'], XAUTHORITY=manifest['xwayland_authority'])

    def window(self, title):
        return next((w for w in DOCUMENTS['document_windows'](self.control) if w['title'] == title), None)

    def x11(self, *argv):
        return subprocess.check_output(argv, env=self.env, text=True, timeout=5)

    def request_axis(self, title, action, axis):
        self.x11(sys.executable, str(ROOT/'scripts/x11-modal-state.py'),
                 str(self.window(title)['x11_id']), action, '--state', axis)

    def applied(self, title, axes, fullscreen=False, rect=None):
        def confirmed():
            window = self.window(title)
            if not window or window['layout_pending'] or window['fullscreen'] != fullscreen:
                return None
            if (window['maximized_horizontal'], window['maximized_vertical']) != axes:
                return None
            geometry = PLACEMENT.rect(window)
            if not window['buffer'] or (rect is not None and geometry != rect):
                return None
            if [window['buffer']['width'], window['buffer']['height']] != geometry[2:]:
                return None
            xid = str(window['x11_id'])
            properties = self.x11('xprop', '-id', xid, '_NET_WM_STATE')
            if tuple(atom in properties for atom in ATOMS) != (*axes, fullscreen):
                return None
            actual = self.x11('xwininfo', '-id', xid)
            server_geometry = [int(re.search(r'^\s*' + key + r':\s*(-?\d+)', actual, re.M)[1])
                               for key in GEOMETRY_FIELDS]
            return geometry if geometry == server_geometry else None
        return wait(confirmed, f'{title} committed {axes=} {fullscreen=}')


def session_options(installed, profile='debug'):
    product, bundle, launcher = ROOT, None, None
    extra_args = ('--with-x11',)
    if installed:
        store, name = installed
        releases = Releases(Path(store))
        product, bundle = releases.validate(name)
        launcher = ['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'), '--store',
                    str(releases.store), 'launch', '--bundle', name, '--']
    else:
        extra_args += ('--profile', profile)
    options = dict(restore_documents=True, demo=False, extra_args=extra_args,
                   session_root=product, launcher=launcher)
    return options, bundle


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--rollback-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug',
                        help='build profile for a source checkout')
    parser.add_argument('--narrow-reopen', action='store_true',
                        help='restore a large saved document after starting a narrower session')
    parser.add_argument('--secondary-reopen', action='store_true',
                        help='restore saved document layouts on a mixed-scale secondary')
    topology = parser.add_mutually_exclusive_group()
    topology.add_argument('--shift-secondary', action='store_true',
                        help='restart the mixed-scale session with a different screen split')
    topology.add_argument('--reconnect-secondary', action='store_true',
                          help='reattach the secondary after document layouts recover on the primary')
    args = parser.parse_args()
    if (args.shift_secondary or args.reconnect_secondary) and not args.secondary_reopen:
        parser.error('topology options require --secondary-reopen')
    options, bundle = session_options(args.installed_bundle, args.profile)
    base = Path(tempfile.mkdtemp(prefix='x11-document-ewmh-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, profile = base/'home', base/'profile'
    home.mkdir(mode=0o700)
    paths = {title: home/(title+'.txt') for title in TITLES}
    for title, path in paths.items():
        path.write_text(title+'\n', encoding='utf-8')
    reopen = profile/'state/document-recovery.json'
    layouts = profile/'state/window-document-placements.json'
    axis_layouts = profile/'state/window-x11-axis-placements.json'
    result = dict(passed=False, checks=[], core_builds=[])
    if bundle:
        result['bundle_commit'] = bundle['commit']

    def record(name, **details):
        result['checks'].append(dict(name=name, **details))
        print(name, flush=True)

    def build(manifest, options, bundle):
        process = Path(f"/proc/{manifest['compositor_pid']}/exe").resolve(strict=True)
        digest = hashlib.sha256(process.read_bytes()).hexdigest()
        assert digest == manifest['compositor_build']['sha256']
        if bundle:
            assert process == options['session_root']/'target'/bundle['profile']/'luma-compositor'
        return digest

    def checkpoint(fixture, title, mode, geometry=None):
        def loaded():
            value = DOCUMENTS['record_placement'](layouts, keys[title].fingerprint)
            axis = DOCUMENTS['record_placement'](axis_layouts, keys[title].fingerprint)
            expected = mode
            if mode and mode['base'] in ('maximized_horizontal', 'maximized_vertical'):
                expected = {'base':'floating', 'fullscreen':True} if mode['fullscreen'] else None
                if not axis or axis.get('layout') != mode or PLACEMENT.rect(axis) != PLACEMENT.rect(value or axis):
                    return None
            elif axis is not None:
                return None
            if (value and value.get('layout') == expected
                    and (geometry is None or PLACEMENT.rect(value) == geometry)
                    and fixture.control.state()['state']['window_placement_storage']['status'] == 'saved'):
                return value
        return wait(loaded, f'{title} layout checkpoint {mode}', 6)

    def activate(desk, fixture, title, key):
        DOCUMENTS['window_action'](desk, fixture.window(title))
        desk.send('key', key)

    def configure(control, width, height):
        reply = control.request('configure_output', width=width, height=height, scale=1)
        assert reply['status'] == 'accepted', reply
        return wait(lambda: o if (o := control.state()['state']['outputs'][0])['presented_configuration_id']
                    == reply['configuration_id'] else None, 'the requested work area is presented')['work_area']

    def hotplug(control, connected):
        reply = control.request('set_virtual_secondary_connected', connected=connected)
        assert reply['status'] == 'accepted', reply
        return wait(lambda: outputs if len(outputs := control.state()['state']['outputs']) == (2 if connected else 1)
                    and outputs[0]['presented_configuration_id'] == reply['configuration_id'] else None,
                    'the display change has been presented')

    def prepare_narrow_reopen(desk, fixture):
        large = [780, 510]
        original = fixture.window(MAX)
        fixture.x11('xdotool', 'windowsize', str(original['x11_id']), *map(str, large))
        wait(lambda: PLACEMENT.rect(fixture.window(MAX))[2:] == large, 'GTK accepts the large floating window')
        activate(desk, fixture, MAX, 'ctrl+m')
        fixture.applied(MAX, (True, True), rect=work)
        activate(desk, fixture, MAX, 'ctrl+u')
        saved = fixture.applied(MAX, (False, False))
        assert saved[2:] == large
        checkpoint(fixture, MAX, None, saved)

        horizontal_window = fixture.window(HORIZONTAL)
        fixture.x11('xdotool', 'windowsize', str(horizontal_window['x11_id']), *map(str, large))
        wait(lambda: PLACEMENT.rect(fixture.window(HORIZONTAL))[2:] == large,
             'GTK accepts the larger size before horizontal maximization')
        horizontal_base = fixture.applied(HORIZONTAL, (False, False))
        fixture.request_axis(HORIZONTAL, 'add', 'horizontal')
        fixture.applied(HORIZONTAL, (True, False), rect=[work[0], horizontal_base[1], work[2], large[1]])
        checkpoint(fixture, HORIZONTAL, {'base':'maximized_horizontal', 'fullscreen':False}, horizontal_base)

        area = configure(desk.control, 800, 480)
        display_file = profile/'config/display-single.json'
        wait(lambda: HELPERS.read(display_file).get('mode', {}).get('width') == 800,
             'the narrow display profile is written')
        return saved, horizontal_base, area

    try:
        if args.secondary_reopen:
            options['extra_args'] += ('--with-virtual-dual-output', '--virtual-secondary-scale', '1.25')
            run = base/'initial'
            titles = (MAX, HORIZONTAL, VERTICAL)
            initial = options
            if args.shift_secondary:
                initial = dict(options, extra_args=options['extra_args'] + ('--max-output-size', '3200x2400'))
            with HELPERS.launch(run, home, profile, **initial) as (process, manifest):
                result['core_builds'].append(build(manifest, options, bundle))
                DOCUMENTS['install_reader'](base, profile, 'x11', product=options['session_root'])
                with ControlClient(manifest['runtime']) as control:
                    desk = HELPERS.Desktop(run, manifest, control)
                    fixture = Fixture(control, manifest)
                    if args.shift_secondary:
                        desk.send('windowsize', '--sync', manifest['host_window'], 1920, 800)
                        wait(lambda: desk.state()['outputs'][1]['x'] == 960, 'the wide virtual canvas is presented')
                    files = desk.open_app('Files', RECOVERY.FILES)
                    _, right = desk.state()['outputs']
                    work = PLACEMENT.rect(right['work_area'])
                    floats = {}
                    for title in titles:
                        window = DOCUMENTS['open_document'](desk, files, paths[title])
                        DOCUMENTS['window_action'](desk, window, 'move_to_other_display')
                        wait(lambda: (w := fixture.window(title)) and w['x'] >= right['x'] and not w['layout_pending'],
                             'the original document moves to the secondary')
                        floats[title] = fixture.applied(title, (False, False))
                    by_uri = {paths[title].as_uri():title for title in titles}
                    keys = wait(lambda: {by_uri[doc.content.uris[0]]:doc for doc in rows}
                                if len(rows := DOCUMENTS['checkpoint'](reopen)) == len(titles) else None,
                                'three saved document identities')
                    preferred = {title:PLACEMENT.rect(checkpoint(fixture, title, None)) for title in titles}
                    activate(desk, fixture, MAX, 'ctrl+m')
                    fixture.applied(MAX, (True, True), rect=work)
                    checkpoint(fixture, MAX, {'base':'maximized', 'fullscreen':False}, preferred[MAX])
                    activate(desk, fixture, HORIZONTAL, 'F11')
                    fixture.applied(HORIZONTAL, (False, False), fullscreen=True, rect=PLACEMENT.rect(right))
                    checkpoint(fixture, HORIZONTAL, {'base':'floating', 'fullscreen':True}, preferred[HORIZONTAL])
                    pids = {title:fixture.window(title)['pid'] for title in titles}
                    record('three original X11 documents save secondary positions in floating, filled and fullscreen layouts',
                           visible=floats, saved=preferred)
                    if args.reconnect_secondary:
                        hotplug(control, False)
                        wait(lambda: HELPERS.read(profile/'config/display-virtual.json').get('mode', {}).get('connected') is False,
                             'the disconnected display state is saved')
                    RECOVERY.stop_core(process, manifest)

            run = base/'reopened-secondary'
            with HELPERS.launch(run, home, profile, remote=not args.reconnect_secondary, **options) as (_, manifest):
                result['core_builds'].append(build(manifest, options, bundle))
                with ControlClient(manifest['runtime']) as control:
                    fixture = Fixture(control, manifest)
                    if args.reconnect_secondary:
                        primary, = control.state()['state']['outputs']
                        fallback = {MAX:fixture.applied(MAX, (True, True), rect=PLACEMENT.rect(primary['work_area'])),
                                    HORIZONTAL:fixture.applied(HORIZONTAL, (False, False), fullscreen=True,
                                                               rect=PLACEMENT.rect(primary)),
                                    VERTICAL:fixture.applied(VERTICAL, (False, False))}
                        pids_in_fallback = {title:fixture.window(title)['pid'] for title in titles}
                        assert all(pids_in_fallback[title] != pids[title] for title in titles)
                        record('the restarted GTK windows first recover on the available primary', visible=fallback)
                        _, target = hotplug(control, True)
                    else:
                        _, target = control.state()['state']['outputs']
                    delta = target['x'] - right['x']
                    assert (delta != 0) == args.shift_secondary, (right, target)
                    target_area = target['work_area']
                    target_preferred = {title:[rect[0]+delta, *rect[1:]] for title, rect in preferred.items()}

                    def visible(title):
                        x, y, width, height = target_preferred[title]
                        fit_x = min(max(x, target_area['x']), target_area['x']+target_area['width']-width)
                        fit_y = min(max(y, target_area['y']), target_area['y']+target_area['height']-height)
                        return [fit_x, fit_y, width, height]

                    checks = ((MAX, (True, True), False, PLACEMENT.rect(target_area)),
                              (HORIZONTAL, (False, False), True, PLACEMENT.rect(target)),
                              (VERTICAL, (False, False), False, visible(VERTICAL)))
                    observed = {title:fixture.applied(title, axes, fullscreen) for title, axes, fullscreen, _ in checks}
                    expected = {title:geometry for title, _, _, geometry in checks}
                    result['secondary_reopen'] = {'x_before':right['x'], 'x_after':target['x'],
                                                  'expected':expected, 'observed':observed}
                    assert observed == expected, result['secondary_reopen']
                    assert all(fixture.window(title)['pid'] != pids[title] for title in titles)
                    if args.reconnect_secondary:
                        assert {title:fixture.window(title)['pid'] for title in titles} == pids_in_fallback
                    record('Core restart restores the three layouts on the saved secondary with matching X server geometry')
                    remote = None if args.reconnect_secondary else RemoteInput(manifest, run, control)
                    try:
                        desk = HELPERS.Desktop(run, manifest, control, remote)
                        for title, key in ((MAX, 'ctrl+u'), (HORIZONTAL, 'F11')):
                            activate(desk, fixture, title, key)
                            fixture.applied(title, (False, False), rect=visible(title))
                            checkpoint(fixture, title, None, target_preferred[title])
                        record(f"actual {'RFB' if remote else 'native'} input exits both layouts to the saved secondary positions")
                    finally:
                        if remote:
                            remote.close(control)
            assert len(set(result['core_builds'])) == 1
            result['passed'] = True
            return
        run = base/'initial'
        with HELPERS.launch(run, home, profile, **options) as (process, manifest):
            result['core_builds'].append(build(manifest, options, bundle))
            DOCUMENTS['install_reader'](base, profile, 'x11', product=options['session_root'],
                                        initially_maximized=STARTUP)
            with ControlClient(manifest['runtime']) as control:
                first_epoch = control.epoch
                fixture = Fixture(control, manifest)
                desk = HELPERS.Desktop(run, manifest, control)
                files = desk.open_app('Files', RECOVERY.FILES)
                opened = {title: DOCUMENTS['open_document'](desk, files, path) for title, path in paths.items()}
                titles_by_uri = {path.as_uri(): title for title, path in paths.items()}
                keys = wait(lambda: {titles_by_uri[doc.content.uris[0]]: doc for doc in rows}
                            if len(rows := DOCUMENTS['checkpoint'](reopen)) == len(TITLES) else None,
                            'four independent X11 document identities')
                assert set(keys) == set(TITLES)
                assert all(w['backend'] == 'x11' for w in opened.values())
                floats = {title: PLACEMENT.rect(opened[title]) for title in TITLES if title != STARTUP}
                output = desk.state()['outputs'][0]
                work = PLACEMENT.rect(output['work_area'])
                desktop = [0, 0, output['physical_width'], output['physical_height']]
                horizontal = [work[0], floats[HORIZONTAL][1], work[2], floats[HORIZONTAL][3]]
                vertical = [floats[VERTICAL][0], work[1], floats[VERTICAL][2], work[3]]

                activate(desk, fixture, MAX, 'ctrl+m')
                fixture.applied(MAX, (True, True), rect=work)
                result['baseline_observation'] = {
                    'applied_maximized': True,
                    'prior_placement': DOCUMENTS['record_placement'](layouts, keys[MAX].fingerprint),
                }
                checkpoint(fixture, MAX, {'base':'maximized', 'fullscreen':False}, floats[MAX])
                fixture.applied(STARTUP, (True, True), rect=work)
                initial = checkpoint(fixture, STARTUP, {'base':'maximized', 'fullscreen':False})
                floats[STARTUP] = PLACEMENT.rect(initial)
                record('GTK maximization before mapping and from the keyboard commits the saved base layout')

                fixture.request_axis(HORIZONTAL, 'add', 'horizontal')
                fixture.applied(HORIZONTAL, (True, False), rect=horizontal)
                checkpoint(fixture, HORIZONTAL, {'base':'maximized_horizontal', 'fullscreen':False}, floats[HORIZONTAL])
                fixture.request_axis(VERTICAL, 'add', 'vertical')
                fixture.applied(VERTICAL, (False, True), rect=vertical)
                checkpoint(fixture, VERTICAL, {'base':'maximized_vertical', 'fullscreen':False}, floats[VERTICAL])
                record('both X11 maximization axes persist independently with the original floating rectangles')

                activate(desk, fixture, HORIZONTAL, 'F11')
                fixture.applied(HORIZONTAL, (True, False), fullscreen=True, rect=desktop)
                checkpoint(fixture, HORIZONTAL, {'base':'maximized_horizontal', 'fullscreen':True}, floats[HORIZONTAL])
                record('GTK fullscreen preserves the committed horizontal base')
                RECOVERY.stop_core(process, manifest)

        if args.rollback_bundle:
            previous, old = session_options(args.rollback_bundle)
            with HELPERS.launch(base/'rollback', home, profile, **previous) as (_, manifest):
                result['rollback'] = dict(commit=old['commit'], compositor_sha256=build(manifest, previous, old))
                with ControlClient(manifest['runtime']) as control:
                    fixture = Fixture(control, manifest)
                    fixture.applied(MAX, (True, True), rect=work)
                    fixture.applied(HORIZONTAL, (False, False), fullscreen=True, rect=desktop)
                    fixture.applied(VERTICAL, (False, False), rect=floats[VERTICAL])
                    record('previous installed Core reads the same profile with full maximization and fullscreen intact')

        run = base/'reopened'
        with HELPERS.launch(run, home, profile, remote=True, **options) as (process, manifest):
            result['core_builds'].append(build(manifest, options, bundle))
            with ControlClient(manifest['runtime']) as control:
                assert control.epoch != first_epoch
                fixture = Fixture(control, manifest)
                fixture.applied(MAX, (True, True), rect=work)
                fixture.applied(STARTUP, (True, True), rect=work)
                fixture.applied(VERTICAL, (False, True), rect=vertical)
                fixture.applied(HORIZONTAL, (True, False), fullscreen=True, rect=desktop)
                record('new Core reopens four documents with their X properties, geometry and buffers before input')
                remote = RemoteInput(manifest, run, control)
                try:
                    desk = HELPERS.Desktop(run, manifest, control, remote)
                    activate(desk, fixture, HORIZONTAL, 'F11')
                    fixture.applied(HORIZONTAL, (True, False), rect=horizontal)
                    checkpoint(fixture, HORIZONTAL, {'base':'maximized_horizontal', 'fullscreen':False})
                    record('RFB input to the GTK client exits fullscreen to the original horizontal state')
                    fixture.request_axis(HORIZONTAL, 'remove', 'horizontal')
                    fixture.request_axis(VERTICAL, 'remove', 'vertical')
                    activate(desk, fixture, MAX, 'ctrl+u')
                    for title in (HORIZONTAL, VERTICAL, MAX):
                        fixture.applied(title, (False, False), rect=floats[title])
                        checkpoint(fixture, title, None, floats[title])
                    record('removing both single-axis and dual-axis maximization restores and checkpoints floating geometry')
                finally:
                    remote.close(control)
                RECOVERY.stop_core(process, manifest)

        run = base/'reopened-floating'
        with HELPERS.launch(run, home, profile, **options) as (_, manifest):
            result['core_builds'].append(build(manifest, options, bundle))
            with ControlClient(manifest['runtime']) as control:
                fixture = Fixture(control, manifest)
                for title in (HORIZONTAL, VERTICAL, MAX):
                    fixture.applied(title, (False, False), rect=floats[title])
                fixture.applied(STARTUP, (True, True), rect=work)
                record('a second Core restart preserves the cleared states and the fourth document still maximized')
                if args.narrow_reopen:
                    saved, horizontal_base, narrow_area = prepare_narrow_reopen(
                        HELPERS.Desktop(run, manifest, control), fixture)

        if args.narrow_reopen:
            with HELPERS.launch(base/'reopened-narrow', home, profile, **options) as (_, manifest):
                result['core_builds'].append(build(manifest, options, bundle))
                with ControlClient(manifest['runtime']) as control:
                    fixture = Fixture(control, manifest)
                    assert control.state()['state']['outputs'][0]['work_area'] == narrow_area
                    narrow = wait(lambda: bounds if (w := fixture.window(MAX)) and not w['layout_pending']
                                  and (bounds := PLACEMENT.rect(w))[2:] == [saved[2], narrow_area['height']] else None,
                                  'GTK restores its saved size within the narrow work area')
                    result['narrow_reopen'] = fixture.applied(MAX, (False, False), rect=narrow)
                    identity = fixture.window(MAX)['id'], fixture.window(MAX)['pid']
                    desk = HELPERS.Desktop(base/'reopened-narrow', manifest, control)
                    activate(desk, fixture, MAX, 'ctrl+m')
                    fixture.applied(MAX, (True, True), rect=PLACEMENT.rect(narrow_area))
                    checkpoint(fixture, MAX, {'base':'maximized', 'fullscreen':False}, saved)
                    activate(desk, fixture, MAX, 'ctrl+u')
                    fixture.applied(MAX, (False, False), rect=narrow)
                    checkpoint(fixture, MAX, None, saved)
                    record('GTK layout mode changes on the narrow output checkpoint the full saved rectangle')
                    horizontal_narrow = fixture.applied(HORIZONTAL, (True, False))
                    assert horizontal_narrow[2:] == [narrow_area['width'], narrow_area['height']]
                    configure(control, desktop[2], desktop[3])
                    result['first_after_reopen_expansion'] = PLACEMENT.rect(fixture.window(MAX))
                    expanded = fixture.applied(MAX, (False, False), rect=saved)
                    assert narrow[1] == narrow_area['y']
                    assert (fixture.window(MAX)['id'], fixture.window(MAX)['pid']) == identity
                    persisted = DOCUMENTS['record_placement'](layouts, keys[MAX].fingerprint)
                    assert PLACEMENT.rect(persisted) == saved and persisted.get('layout') is None, persisted
                    record('recovered GTK document expands to its saved rectangle on the same new X11 window',
                           saved=saved, narrow=narrow, expanded=expanded)
                    horizontal_expanded = fixture.applied(HORIZONTAL, (True, False))
                    assert horizontal_expanded[2:] == [work[2], horizontal_base[3]]
                    fixture.request_axis(HORIZONTAL, 'remove', 'horizontal')
                    restored = fixture.applied(HORIZONTAL, (False, False), rect=horizontal_base)
                    record('a recovered horizontal maximization retains the original floating height and size',
                           narrow=horizontal_narrow, expanded=horizontal_expanded, restored=restored)
        assert len(set(result['core_builds'])) == 1
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
