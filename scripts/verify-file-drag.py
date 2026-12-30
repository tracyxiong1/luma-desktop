#!/usr/bin/env python3
"""Drive real pointer file drags between Files and GTK in a private Luma session."""
import argparse
from contextlib import ExitStack, closing, contextmanager, nullcontext
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import time

from capture import capture
from control_client import ControlClient
from validation import check_installation_on_exit, path_identity, verification_root, wait
from validation_dock import activate_window_menu
from validation_files import (collect_drag_frames, confirmed_x11_copy, gtk_drag_finished, pause_files_for_drag,
                              press_gtk_source, reveal_drop_tab)
from validation_remote import RemoteInput, desktop_input


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('application_validation', ROOT/'scripts/verify-application-recovery.py')
application = importlib.util.module_from_spec(spec)
spec.loader.exec_module(application)
helpers = application.helpers


@contextmanager
def drag_input(args, run, session, product, bundle, control, result):
    with ExitStack() as viewers:
        def connect():
            if args.direct_desktop:
                return viewers.enter_context(desktop_input(args, run, session, product, bundle, control, result))
            return RemoteInput(session, run, control) if args.remote_input else None

        desk = helpers.Desktop(run, session, control, connect())

        @contextmanager
        def retire():
            previous = desk.remote
            if args.direct_desktop:
                held = control.request('metrics')
                assert held['pointer_grabbed'] and held['pointer_buttons_pressed'] == 1
                assert held['keyboard_pressed_count'] == int(args.breadcrumb_drop)
                result['held_gesture'] = {k: held[k] for k in ('pointer_grabbed', 'pointer_buttons_pressed',
                                                               'keyboard_pressed_count')}
                # Close the real page with the gesture still held. Check the
                # cancelled drop before admitting a second viewer.
                viewers.close()
                result['retired_viewer'] = result.pop('direct_viewer')
                released = control.request('metrics')
                assert not any(released[k] for k in ('pointer_grabbed', 'pointer_buttons_pressed',
                                                      'pointer_internal_pressed_count', 'keyboard_pressed_count',
                                                      'keyboard_forwarded_pressed_count'))
                assert not any(released['keyboard_modifiers']['serialized'].values())
                result['held_gesture']['cleared'] = True
            else:
                previous.close(control)
            yield
            desk.remote = connect()
            if args.direct_desktop:
                assert desk.remote.lease != previous.lease
                assert desk.remote.terminal_count == previous.terminal_count + 1
                assert desk.remote.connection['owner_generation'] == previous.connection['owner_generation']
                assert desk.remote.connection['lease_generation'] > previous.connection['lease_generation']

        try:
            yield desk, retire
        finally:
            if desk.remote and not args.direct_desktop:
                desk.remote.close(control)


def outline_sample(viewer, area, colors, sample):
    """Measure the composited page. Pointer capture can put a transparent layer over the canvas."""
    from io import BytesIO
    from PIL import Image

    box = viewer.canvas.bounding_box(timeout=500)
    display = viewer.connection['viewer']
    sample['canvas'] = box
    if not box or display['dpr'] != 1 or any(box[k] != display[k] for k in ('width', 'height')):
        return
    x, y, w, h = area
    if x < 0 or x+w > box['width'] or y < 0 or y+h > box['height']:
        return
    # A centered canvas can have a half-pixel origin in CSS. Chromium
    # snaps it to the nearest device pixel at native scale.
    clip = dict(x=int(box['x']+x+12+.5), y=int(box['y']+y+.5), width=8, height=h)
    sample['clip'] = clip
    raw = viewer.page.screenshot(clip=clip, timeout=750)
    if viewer.canvas.bounding_box(timeout=500) != box:
        return
    with Image.open(BytesIO(raw)) as image:
        sample['size'] = list(image.size)
        if image.size != (8, h):
            return
        rgb = image.convert('RGB')
        focus = {tuple(color.to_bytes(3, 'big')) for color in colors}
        return [sum(rgb.getpixel((i, j)) in focus for i in range(8)) for j in (0, 1, 2, h-3, h-2, h-1)]


def observe_hd_highlight(desk, files_id, report, phase, *, depth=None, name=None):
    """Optional read-only HD diagnostic. Retain only geometry and color counts."""
    if report is None:
        return

    def locate():
        state = application.files_state(desk.run)
        ui = state['ui']
        if state['busy'] or state['generation'] != ui['generation']:
            return
        if depth is not None:
            item = next((v for v in ui['crumbs'] if v['depth'] == depth), None)
        else:
            item = next((v for v in ui['visibleRows'] if v['name'] == name), None)
        if not item or bool(item.get('mode') or item.get('dropTarget')) != (phase == 'held'):
            return
        win = next((w for w in desk.state()['windows'] if w['id'] == files_id), None)
        if not win or win['layout_pending'] or files_id not in desk.control.request('metrics')['presented_windows']:
            return
        # HDViewer verifies a 1x output. Stay inside the flat border, clear
        # of rounded corners, the center pointer and its right-hand drag icon.
        box = item['geometry']
        x, y = (win[k] - win['geometry_offset'][k] + box[k] for k in ('x', 'y'))
        if box['width'] * (.5 if depth is not None else .4) < 36 or box['height'] < 12:
            return
        return dict(window=files_id, client=win['client_generation'], generation=state['generation'],
                    index=item.get('index', depth), area=[round(x), round(y), round(box['width']), round(box['height'])])

    def sample():
        target = locate()
        if not target:
            return
        reading = report[phase] = dict(target=target)
        counts = outline_sample(desk.remote, target['area'], report['token_colors'], reading)
        if counts is not None and locate() == target:
            reading['counts'] = counts
            # Two 2px stripes, including an adjacent negative control on each side.
            return counts == ([8, 8, 0, 0, 8, 8] if phase == 'held' else [0]*6)

    try:
        wait(sample, 'observe the HD drop outline', .75)
        if phase == 'held' and 'before' in report:
            before, held = report['before'], report['held']
            report['observed'] = (before.get('counts') == [0]*6 and before['target'] == held['target']
                                  and before.get('canvas') == held.get('canvas'))
    except (AssertionError, TimeoutError) as error:
        # Allow the held gesture to complete before failing the visual check.
        report[phase + '_error'] = type(error).__name__


def exercise(desk, source, external, record, xwayland=False, xwayland_source=False, x11_incremental=None,
             folder_row=False, move=False, tab_drop=False, restored_tabs=False, probe_gate=None,
             location_drop=False, breadcrumb_drop=False, favorite_drop=False, assert_x11_drag_icon=False, trace_x11_drop=False,
             x11_status=None, delayed_window=None, delayed_tab=None, *, retire, direct=False, highlight=None):
    run, control = desk.run, desk.control

    def files(slot=1):
        return application.files_state(run, slot)

    def gtk_state():
        return helpers.read(run/('x11-state.json' if xwayland else 'gtk-state.json'))

    def window(window_id):
        return next(w for w in desk.state()['windows'] if w['id'] == window_id)

    if favorite_drop:
        from profile_record import write_private_json

        favorites_record = run.parent/'profile/state/luma/files-favorites.json'
        favorites_record.parent.mkdir(mode=0o700, exist_ok=True)
        pinned = [str(source.parent/name) for name in ('Saved target', 'Saved shortcut')]
        write_private_json(favorites_record, dict(version=1, paths=pinned))

    if restored_tabs:
        files_id = wait(lambda: desk.window(application.FILES), 'the profile reopens Files')['id']
    else:
        files_id = desk.open_app('Files', application.FILES)['id']
        application.expect_tabs(run, [source.parent.parent if breadcrumb_drop else source.parent], 0)
    title = 'Luma X11 Probe' if xwayland else 'Luma GTK Probe'
    gtk_id = wait(lambda: next((w['id'] for w in desk.state()['windows']
                               if w['title'] == title and w['buffer']), None), 'GTK mapped')
    assert window(gtk_id)['backend'] == ('x11' if xwayland else 'wayland')
    gtk_geometry = wait(lambda: helpers.read(run/('x11-geometry.json' if xwayland else 'gtk-geometry.json'))
                        or None, 'actual GTK controls')
    for window_id, slot in ((files_id, 'left'), (gtk_id, 'right')):
        activate_window_menu(control, run, window_id, desk.send, operation='tile_'+slot)
        wait(lambda: window(window_id).get('tile') == slot and not window(window_id)['layout_pending'],
             'actual tiled app in '+slot)

    def activate(window_id):
        activate_window_menu(control, run, window_id, desk.send)

    def stop_x11_probe():
        target = window(gtk_id)
        assert target['pid'] == desk.session['x11_pid']
        pidfd = os.pidfd_open(target['pid'])
        try:
            signal.pidfd_send_signal(pidfd, signal.SIGTERM)
        finally:
            os.close(pidfd)
        wait(lambda: all(w['id'] != gtk_id for w in desk.state()['windows']), 'the actual XDND client exits')

    def point(window_id, box, x_fraction=.5, y_offset=None):
        state = window(window_id)
        offset = state['geometry_offset']
        scale = desk.state()['outputs'][0]['scale']
        return (round((state['x']-offset['x']+box['x']+box['width']*x_fraction)*scale),
                round((state['y']-offset['y']+box['y']+(box['height']/2 if y_offset is None else y_offset))*scale))

    def gtk_point(name):
        return point(gtk_id, dict(zip(('x','y','width','height'), gtk_geometry[name])))

    def list_point(y_offset=None, window_id=files_id, slot=1):
        return point(window_id, files(slot)['ui']['listing'], .4, y_offset)

    def record_start_timeout(src, start_count):
        observed = time.monotonic_ns()
        probe = gtk_state()
        snapshot = dict(
            monotonic_ns=observed, origin=src, source_window=gtk_id, starts_before=start_count,
            source={k: probe.get(k) for k in ('file_drag_presses', 'file_drags_started', 'file_drags_finished',
                                             'file_drag_reads', 'file_drag_accepted')},
            initial_box=gtk_geometry.get('file_drag_source'))
        try:
            geometry = helpers.read(run/('x11-geometry.json' if xwayland else 'gtk-geometry.json'))
            snapshot['current_box'] = geometry.get('file_drag_source')
            metrics = control.request('metrics')
            snapshot['pointer'] = {k: metrics.get(k) for k in (
                'pointer_window', 'pointer_grabbed', 'pointer_buttons_pressed',
                'pointer_internal_pressed_count', 'file_drag_motion_pending', 'file_drag_outcome')}
        finally:
            (run.parent/'gtk-start-timeout.json').write_text(json.dumps(snapshot, indent=2)+'\n')

    def cross_before_drag(*motions):
        with pause_files_for_drag(window(files_id)['pid']):
            desk.send(*motions)
            wait(lambda: control.request('metrics')['pointer_window'] == gtk_id,
                 'pointer reaches GTK before the Files client resumes')

    def cross_files_windows(src, dest, target_id, ready):
        # Both windows belong to this Files process. Neither can negotiate
        # until the compositor has dispatched the final motion.
        pid = window(files_id)['pid']
        assert files_id != target_id and window(target_id)['pid'] == pid
        delayed_window.update(source=files_id, target=target_id, pid=pid, destination=dest)
        with pause_files_for_drag(pid):
            desk.send('mousemove', src[0]+25, src[1], 'sleep', .1, 'mousemove', *dest)

            def crossed():
                state = control.request('metrics')
                return (state['pointer_window'] == target_id and state['pointer_grabbed']
                        and state['pointer_buttons_pressed'] == 1)

            wait(crossed, 'the held pointer reaches the second window while Files is paused')
            delayed_window['crossed_ns'] = time.monotonic_ns()
        try:
            wait(ready, 'the second Files window accepts a stationary cross-window drag')
            delayed_window['ready_ns'] = time.monotonic_ns()
        except AssertionError as error:
            try:
                metrics = control.request('metrics')
                delayed_window.update(held=metrics['pointer_grabbed'], window=metrics['pointer_window'],
                                      buttons=metrics['pointer_buttons_pressed'],
                                      source_active=files()['ui']['fileDragActive'],
                                      destination_active=files(2)['ui']['fileDropActive'])
            except Exception as diagnostic:
                error.add_note(f'Could not observe the held drag: {type(diagnostic).__name__}')
            raise

    def drag(src, dest, ready, start_count=None):
        mode = (x11_status or {}).get('source_mode')
        if mode:
            step = dict(origin=src, start_ns=time.monotonic_ns())
            x11_status['gestures'].append(step)
        if mode in ('active', 'both'):
            wait(lambda: not files()['ui']['fileDragActive'], 'Files reports no active previous drag')
            step['inactive_ns'] = time.monotonic_ns()
        if start_count is not None and not xwayland:
            press_gtk_source(desk.send, src, gtk_state)
        elif mode in ('entry', 'both'):
            desk.send('mousemove', *src)
            wait(lambda: control.request('metrics')['pointer_window'] == files_id, 'pointer reaches Files before pressing')
            step['entered_ns'] = time.monotonic_ns()
            desk.send('mousedown', 1)
        else:
            desk.send('mousemove', *src, 'mousedown', 1)
        if mode == 'delayed' and len(x11_status['gestures']) == 1:
            # Deliver the first drop after Files has fallen behind the pointer.
            # Keep the next gesture ordinary to detect a stale source grab.
            desk.send('sleep', .06)
            # One target motion makes pointer_window proof of the final position.
            cross_before_drag('mousemove', src[0]+25, src[1], 'sleep', .1,
                              'mousemove', dest[0]+2, dest[1])
            step['resumed_ns'] = time.monotonic_ns()
            wait(ready, 'actual destination accepts the late file drag')
            step['ready_ns'] = time.monotonic_ns()
            return
        desk.send('sleep', .06, 'mousemove', src[0]+25, src[1])
        if mode:
            step['moved_ns'] = time.monotonic_ns()
        if mode in ('active', 'both'):
            wait(lambda: files()['ui']['fileDragActive'], 'Files starts the outgoing drag before crossing')
            step['active_ns'] = time.monotonic_ns()
        if start_count is not None:
            try:
                wait(lambda: gtk_state()['file_drags_started'] > start_count,
                     'actual GTK source starts its drag before crossing')
            except AssertionError as error:
                # Releasing the pointer at teardown can start a late drag. Read the
                # source first, before querying the compositor or ending the session.
                try:
                    record_start_timeout(src, start_count)
                except Exception as diagnostic_error:
                    error.add_note(f'Could not capture GTK start state: {type(diagnostic_error).__name__}')
                raise
        desk.send('sleep', .1, 'mousemove', *dest)
        desk.send('sleep', .08, 'mousemove', dest[0]+2, dest[1])
        if ready:
            wait(ready, 'actual destination accepts the file drag')
            if mode:
                step['ready_ns'] = time.monotonic_ns()

    if breadcrumb_drop:
        parent = source.parent
        physical = parent.resolve()
        activate(files_id)
        application.navigate(desk, source)
        application.expect_tabs(run, [source], 0)
        first = source/'a #%.txt'
        second = next(path for path in source.iterdir() if path != first)
        original_inode = second.stat().st_ino
        clipboard = control.request('metrics')['clipboard_generation']

        def settled(after=-1):
            state = files()
            return (state['generation'] > after and state['generation'] == state['ui']['generation']
                    and not state['busy'] and not state['task_busy'] and not state['ui']['breadcrumbsMoving']
                    and not state['ui'].get('fileDragActive', False))

        def crumb(path):
            depth = len(path.parts) - 1
            return next((item for item in files()['ui']['crumbs'] if item['depth'] == depth), None)

        def target(path):
            item = wait(lambda: crumb(path), 'the matching breadcrumb is drawn')
            return point(files_id, item['geometry'])

        def start_local(path, mode):
            wait(settled, 'the source list and breadcrumb geometry are current')
            name = os.fsencode(path.name).decode('utf-8', 'replace')
            row = wait(lambda: next((item for item in files()['ui']['visibleRows'] if item['name'] == name), None),
                       'the selected file is drawn')
            origin = point(files_id, row['geometry'], .4)
            desk.send('mousemove', *origin)
            wait(lambda: control.request('metrics')['pointer_window'] == files_id, 'pointer reaches the source Files window')
            if mode == 'move':
                desk.send('keydown', 'Shift_L')
            # The destination can move as the previous task settles.
            desk.send('mousedown', 1, 'sleep', .06, 'mousemove', origin[0]+25, origin[1])
            wait(lambda: files()['ui'].get('fileDragActive'), 'Files starts the actual drag')
            dest = target(parent)
            desk.send('mousemove', *dest, 'sleep', .08, 'mousemove', dest[0]+2, dest[1])
            wait(lambda: (item := crumb(parent)) and item.get('mode') == mode, 'breadcrumb highlights the drop mode')

        def finish(moving=False):
            desk.send('mouseup', 1)
            if moving:
                desk.send('keyup', 'Shift_L')
            wait(lambda: not control.request('metrics')['pointer_grabbed'], 'the drag releases the pointer')

        observe_hd_highlight(desk, files_id, highlight, 'before', depth=len(parent.parts)-1)
        start_local(first, 'copy')
        observe_hd_highlight(desk, files_id, highlight, 'held', depth=len(parent.parts)-1)
        finish()
        wait(lambda: settled() and (physical/first.name).exists(), 'the actual copy reaches the parent')
        assert (physical/first.name).read_bytes() == first.read_bytes()
        application.expect_tabs(run, [source], 0)
        record('a Files drag copies onto the parent breadcrumb and remains in the current folder')

        start_local(second, 'move')
        finish(moving=True)
        wait(lambda: settled() and not second.exists() and (physical/second.name).exists(), 'the Shift drag moves into the parent')
        undo = wait(lambda: (value := files()['ui']['undoTask'])['enabled'] and value, 'Undo is enabled')
        desk.send('mousemove', *point(files_id, undo), 'click', 1)
        wait(lambda: settled() and second.exists() and not (physical/second.name).exists(), 'Undo restores the source path')
        assert second.stat().st_ino == original_inode
        record('Shift moves into the linked parent and Undo restores the original inode')

        def incoming(path, ready=None):
            previous = gtk_state()
            started = previous['file_drags_started']
            x, y = gtk_point('file_drag_source')
            origin = (x + (8 if started % 2 else -8), y)
            desk.send('mousemove', *origin)
            wait(lambda: control.request('metrics')['pointer_window'] == gtk_id, 'pointer reaches the GTK offer')
            drag(origin, target(path), ready, start_count=started)
            return previous

        previous = incoming(parent.parent, lambda: crumb(parent.parent).get('mode') == 'copy')
        finish()
        wait(lambda: gtk_drag_finished(previous, gtk_state(), delivered=True) and settled()
             and all((parent.parent/path.name).exists() for path in external.iterdir()),
             'GTK finishes and the external URI list reaches the grandparent')
        assert all((parent.parent/path.name).read_bytes() == path.read_bytes() for path in external.iterdir())
        assert control.request('metrics')['clipboard_generation'] == clipboard
        record('a GTK drag copies both pathname byte sequences onto the grandparent breadcrumb')

        activate(files_id)
        wait(settled, 'the original child folder is ready')
        generation = files()['generation']
        worker = files()['worker_pid']
        batches = {batch['id'] for batch in files()['batches']}
        previous = incoming(parent, lambda: crumb(parent).get('mode') == 'copy')
        try:
            physical.chmod(0o555)
            try:
                wait(lambda: not crumb(parent).get('mode'), 'the read-only ancestor loses its held drop highlight', 6)
            except AssertionError as error:
                raise AssertionError(dict(crumb=crumb(parent), generation=files()['generation'],
                                          worker=files()['worker_pid'])) from error
            assert control.request('metrics')['pointer_grabbed']
        finally:
            finish()
        wait(lambda: gtk_drag_finished(previous, gtk_state(), delivered=False), 'GTK finishes the revoked drop')
        assert {batch['id'] for batch in files()['batches']} == batches
        assert not any((physical/path.name).exists() for path in external.iterdir())
        assert (files()['generation'], files()['worker_pid']) == (generation, worker)
        record('an ancestor that becomes read-only withdraws its held drop without rescanning the child folder')

        previous = incoming(parent)
        assert not crumb(parent).get('mode')
        finish()
        wait(lambda: gtk_drag_finished(previous, gtk_state(), delivered=False), 'GTK finishes the refused drop')
        assert {batch['id'] for batch in files()['batches']} == batches
        assert not any((physical/path.name).exists() for path in external.iterdir())
        physical.chmod(0o755)
        record('a read-only breadcrumb refuses the drop without creating a task')

        activate(files_id)
        depth = len(parent.parts) - 1
        wait(lambda: sum(event.get('event') == 'breadcrumb_targets_changed'
                         and event['generation'] == generation and depth in event['depths']
                         for event in files()['events']) >= 2,
             'the original reader observes the restored writable ancestor')
        assert (files()['generation'], files()['worker_pid']) == (generation, worker)

        def cancelled():
            wait(lambda: not crumb(parent).get('mode') and not control.request('metrics')['pointer_grabbed'],
                 'cancel clears the breadcrumb and pointer grab')
            assert second.exists() and not (physical/second.name).exists()
            assert {batch['id'] for batch in files()['batches']} == batches

        if not desk.remote or direct:
            start_local(second, 'move')
            desk.send('key', 'Escape')
            finish(moving=True)
            cancelled()
            if direct:
                record('Escape cancels the held breadcrumb move in the HD viewer')
        if desk.remote:
            start_local(second, 'move')
            with retire():
                cancelled()
        record('cancellation retains the original breadcrumb move source and queue')

        activate(files_id)
        start_local(second, 'move')
        replacement = parent.with_name('Replacement')
        (replacement/source.name).mkdir(parents=True)
        parent.unlink()
        parent.symlink_to(replacement)
        finish(moving=True)
        wait(lambda: settled() and 'drop destination folder changed' in files()['task_message'].lower(),
             'queue refuses the retargeted breadcrumb')
        assert (physical/source.name/second.name).stat().st_ino == original_inode
        assert not (physical/second.name).exists() and list(replacement.iterdir()) == [replacement/source.name]
        record('retargeting the parent link while dragging preserves the original source and both targets')

        activate(files_id)
        wait(settled, 'the path bar is ready for a new drag on the replacement directory')
        next_target = parent.with_name('Next target')
        (next_target/source.name).mkdir(parents=True)
        (next_target/source.name/'arrival.txt').write_text('new directory')
        next_link = parent.with_name('Next link')
        next_link.symlink_to(next_target)
        batches = {batch['id'] for batch in files()['batches']}
        previous = incoming(parent, lambda: crumb(parent).get('mode') == 'copy')
        generation = files()['generation']
        next_link.replace(parent)
        wait(lambda: files()['generation'] > generation and not files()['busy']
             and any(row['name'] == 'arrival.txt' for row in files()['rows']),
             'the replacement child directory is visible while the drag remains held')
        x, y = target(parent)
        desk.send('mousemove', x+4, y, 'sleep', .08, 'mousemove', x+6, y)
        highlight = crumb(parent).get('mode')
        finish()
        wait(lambda: gtk_drag_finished(previous, gtk_state(), delivered=False), 'GTK receives the original drag completion')
        if highlight:
            wait(lambda: all((next_target/item.name).exists() for item in external.iterdir()),
                 'the unexpectedly rearmed breadcrumb writes to the replacement')
        assert not highlight and {batch['id'] for batch in files()['batches']} == batches, highlight
        assert not any((folder/item.name).exists() for item in external.iterdir() for folder in (replacement, next_target))
        record('movement inside a retargeted breadcrumb cannot rebind the held external drag')

        previous = incoming(parent, lambda: crumb(parent).get('mode') == 'copy')
        finish()
        wait(lambda: gtk_drag_finished(previous, gtk_state(), delivered=True) and settled()
             and all((next_target/item.name).exists() for item in external.iterdir()),
             'GTK finishes and a new drag reaches the explicitly targeted replacement')
        assert all((next_target/item.name).read_bytes() == item.read_bytes() for item in external.iterdir())
        record('a new external drag can copy into the newly targeted breadcrumb')
        return

    if location_drop or favorite_drop:
        downloads = source.parent/('Saved target' if favorite_drop else 'Downloads')
        documents = source.parent/('Saved shortcut' if favorite_drop else 'Documents')
        section = 'Favorites' if favorite_drop else 'Locations'
        linked = documents.resolve()
        activate(files_id)
        application.navigate(desk, source)
        application.expect_tabs(run, [source], 0)
        first = source/'a #%.txt'
        second = next(path for path in source.iterdir() if path != first)
        inode = second.stat().st_ino

        def location(path):
            ui = files()['ui']
            if favorite_drop:
                return next((dict(row, geometry=row['open']) for row in ui.get('favoriteRows', [])
                             if row['path'] == str(path)), None)
            return next((row for row in ui['visiblePlaces'] if row['path'] == str(path)), None)

        def location_point(path):
            row = wait(lambda: location(path), 'the actual ' + section + ' row is visible')
            return point(files_id, row['geometry'], .4)

        def settled():
            state = files()
            return (not state['task_busy'] and not state['busy'] and state['generation'] == state['ui']['generation']
                    and not state['ui'].get('fileDragActive', False))

        def local_drag(path, target, mode='copy', wait_for_highlight=True):
            wait(settled, 'source and ' + section + ' geometry are current')
            name = os.fsencode(path.name).decode('utf-8', 'replace')
            row = wait(lambda: next((r for r in files()['ui']['visibleRows'] if r['name'] == name), None),
                       'the actual source row is visible')
            origin = point(files_id, row['geometry'], .4)
            desk.send('mousemove', *origin)
            wait(lambda: control.request('metrics')['pointer_window'] == files_id, 'pointer reaches Files')
            if mode == 'move':
                desk.send('keydown', 'Shift_L')
            drag(origin, location_point(target), None)
            if wait_for_highlight:
                wait(lambda: (item := location(target)) and item.get('mode') == mode,
                     'the ' + section + ' row highlights the ' + mode + ' action')

        def release(moving=False):
            desk.send('mouseup', 1)
            if moving:
                desk.send('keyup', 'Shift_L')
            wait(lambda: not control.request('metrics')['pointer_grabbed'], 'the original drag finishes')

        def copies_exist():
            return settled() and (downloads/first.name).exists()

        def drop_anchors():
            ui = files()['ui']
            location_box = location(downloads)['geometry'] if favorite_drop else ui['visiblePlaces'][0]['geometry']
            targets = (ui['listing'], location_box, ui['crumbs'][-1]['geometry'])
            return [(box['x'], box['y']) for box in targets]

        def breadcrumb_revealed():
            ui = files()['ui']
            last = ui['crumbs'][-1]['geometry']
            return (not ui['breadcrumbsMoving']
                    and last['x'] + last['width'] <= ui['listing']['x'] + ui['listing']['width'] + 1)

        wait(lambda: settled() and files()['ui']['listingFocused'] and breadcrumb_revealed(),
             'the listing and the scrolled path bar are ready')
        assert not files()['ui']['taskFeedbackVisible']
        before = drop_anchors()
        desk.send('key', 'ctrl+c')
        wait(lambda: files()['task_message'] == 'Copied 1 item.' and files()['ui']['taskFeedbackVisible'],
             'the actual Files clipboard command shows feedback')
        assert drop_anchors() == before, (before, drop_anchors())
        clipboard = control.request('metrics')['clipboard_generation']
        record(f'file task feedback appears without moving the list, {section}, or path bar')

        if favorite_drop:
            assert not any(item['path'] in pinned for item in files()['places'])
            original_batches = {batch['id'] for batch in files()['batches']}
            for step in ('early-release', 'timed-out'):
                (probe_gate/'arm').write_text(step)
                local_drag(first, downloads, wait_for_highlight=False)
                held = wait(lambda: helpers.read(probe_gate/(step+'.json')), 'the actual favorite reader is held')
                assert not location(downloads).get('mode')

                def held_reader_retired():
                    try:
                        current = Path(f"/proc/{held['pid']}/stat").read_text().rsplit(') ', 1)[1].split()[19]
                    except FileNotFoundError:
                        return True
                    return current != held['start_ticks']

                if step == 'timed-out':
                    wait(lambda: any(event['event'] == 'favorite_drop_checked' and not event['writable']
                                     for event in files()['events']), 'a held favorite reader times out')
                    assert not location(downloads).get('mode')
                else:
                    assert not held_reader_retired()
                release()
                (probe_gate/'arm').unlink()
                wait(held_reader_retired, 'the held favorite reader retires')
                assert first.exists() and not list(downloads.iterdir())
                assert {batch['id'] for batch in files()['batches']} == original_batches
                if step == 'early-release':
                    record('release before the favorite check completes cancels its worker without creating a file task')
                else:
                    record('a slow favorite check times out while dragging and leaves the source and destination unchanged')

        local_drag(first, downloads)
        release()
        wait(copies_exist, 'copy reaches Downloads')
        assert drop_anchors() == before, (before, drop_anchors())
        assert (downloads/first.name).read_bytes() == first.read_bytes()
        application.expect_tabs(run, [source], 0)
        record(f'a Files drag copies to a folder in {section} and stays in the source folder')

        local_drag(second, downloads, 'move')
        if favorite_drop and not desk.remote:
            capture(desk.session['display'], desk.session['xauthority'], run.parent/'favorite-drop.png',
                    desk.session['host_window'])
        release(moving=True)
        wait(lambda: settled() and not second.exists() and (downloads/second.name).exists(),
             'Shift moves into Downloads')
        button = wait(lambda: (undo := files()['ui']['undoTask']) and undo['enabled'] and undo, 'Undo is enabled')
        desk.send('mousemove', *point(files_id, button), 'click', 1)
        wait(lambda: settled() and second.exists() and not (downloads/second.name).exists(),
             'Undo restores the moved source')
        assert drop_anchors() == before, (before, drop_anchors())
        assert second.stat().st_ino == inode
        record(f'Shift moves through {section} and Undo restores the original inode')

        def incoming(target, check=None):
            started = gtk_state()['file_drags_started']
            x, y = gtk_point('file_drag_source')
            origin = (x + (8 if started % 2 else -8), y)
            desk.send('mousemove', *origin)
            wait(lambda: control.request('metrics')['pointer_window'] == gtk_id, 'pointer reaches GTK')
            drag(origin, location_point(target), check, start_count=started)

        if location_drop:
            def location_access(path):
                return next((row for row in files()['places'] if row['path'] == str(path)), None)

            def expect_same_reader(before):
                after = files()
                assert not after['busy'] and after['generation'] == before['generation']
                assert after['worker_pid'] == before['worker_pid'] and after['path'] == before['path']

            batches = {batch['id'] for batch in files()['batches']}
            finished = gtk_state()['file_drags_finished']
            incoming(documents, lambda: location(documents).get('mode') == 'copy')
            original_point = location_point(documents)
            before = files()
            linked.chmod(0o555)
            wait(lambda: (item := location_access(documents)) and item['read_only']
                 and not location(documents).get('mode'), 'Locations withdraws the held target after a permission change', 7)
            expect_same_reader(before)
            desk.send('mousemove', original_point[0]+4, original_point[1])
            release()
            wait(lambda: gtk_state()['file_drags_finished'] > finished, 'GTK completes the refused drop')
            assert not list(linked.iterdir()) and {batch['id'] for batch in files()['batches']} == batches
            linked.chmod(0o755)
            wait(lambda: not location_access(documents)['read_only'], 'Locations sees that the directory is writable again', 7)
            expect_same_reader(before)
            record('Locations tracks write permission and withdraws a held drop without refreshing the listing')

            next_target = source.parent/'Retargeted documents'
            next_target.mkdir()
            finished = gtk_state()['file_drags_finished']
            incoming(documents, lambda: location(documents).get('mode') == 'copy')
            original_point = location_point(documents)
            before = files()
            new_link = documents.with_name('.replacement-documents')
            new_link.symlink_to(next_target)
            new_link.replace(documents)
            wait(lambda: (item := location(documents)) and not item.get('mode'),
                 'Locations notices a retargeted link without removing its row', 7)
            expect_same_reader(before)
            assert location_point(documents) == original_point
            desk.send('mousemove', original_point[0]+4, original_point[1])
            release()
            wait(lambda: gtk_state()['file_drags_finished'] > finished, 'GTK finishes the retargeted drag')
            assert not list(linked.iterdir()) and not list(next_target.iterdir())
            assert {batch['id'] for batch in files()['batches']} == batches
            record('a Location link changing identity withdraws the held drop without a rescan')

            finished = gtk_state()['file_drags_finished']
            incoming(documents, lambda: location(documents).get('mode') == 'copy')
            original_point = location_point(documents)
            before = files()
            documents.unlink()
            wait(lambda: location_access(documents) is None and location(documents) is None,
                 'Locations removes the vanished directory during the held drag', 7)
            expect_same_reader(before)
            desk.send('mousemove', original_point[0]+4, original_point[1])
            assert not location(downloads).get('mode')
            documents.symlink_to(linked)
            wait(lambda: location_access(documents) and location(documents),
                 'Locations notices when the directory returns', 7)
            expect_same_reader(before)
            desk.send('mousemove', original_point[0]+8, original_point[1])
            release()
            wait(lambda: gtk_state()['file_drags_finished'] > finished, 'GTK finishes the drag after Locations changes')
            assert not any((folder/item.name).exists() for folder in (downloads, linked, next_target)
                           for item in external.iterdir())
            assert {batch['id'] for batch in files()['batches']} == batches
            record('a disappearing and returning Location never rearms the original drag')

            marker = source/'Refresh sidebar fixture.txt'

            def redirect_location(target):
                generation = files()['generation']
                documents.unlink()
                documents.symlink_to(target)
                # Polling readers also need a change to the visible listing.
                if marker.exists():
                    marker.unlink()
                else:
                    marker.touch()
                wait(lambda: (state := files())['generation'] > generation
                     and state['generation'] == state['ui']['generation'] and not state['busy'],
                     'the original listing refreshes the Locations model')

            batches = {batch['id'] for batch in files()['batches']}
            finished = gtk_state()['file_drags_finished']
            incoming(documents, lambda: location(documents).get('mode') == 'copy')
            original_point = location_point(documents)
            redirect_location(next_target)
            assert location_point(documents) == original_point
            desk.send('mousemove', original_point[0]+4, original_point[1])
            time.sleep(.15)
            rearmed = location(documents).get('mode')
            release()
            wait(lambda: gtk_state()['file_drags_finished'] > finished, 'GTK finishes the original held drag')
            if rearmed:
                wait(lambda: all((next_target/item.name).exists() for item in external.iterdir()),
                     'the unexpectedly rearmed Locations row copies to the replaced link')
            assert not rearmed and not list(next_target.iterdir()) and not list(linked.iterdir()), rearmed
            assert {batch['id'] for batch in files()['batches']} == batches
            record('motion inside a replaced Location cannot redirect the original external drag')

            incoming(documents, lambda: location(documents).get('mode') == 'copy')
            release()
            wait(lambda: settled() and all((next_target/item.name).exists() for item in external.iterdir()),
                 'a fresh gesture copies to the explicitly chosen replacement Location')
            assert all((next_target/item.name).read_bytes() == item.read_bytes() for item in external.iterdir())
            record('the replacement Location can receive a new drag')
            for item in external.iterdir():
                (next_target/item.name).unlink()
            redirect_location(linked)

            incoming(downloads, lambda: location(downloads).get('mode') == 'copy')
            redirect_location(next_target)
            assert location(downloads).get('mode') == 'copy'
            desk.send('mousemove', *location_point(documents))
            wait(lambda: location(documents).get('mode') == 'copy' and not location(downloads).get('mode'),
                 'crossing from Downloads explicitly selects the changed Documents row')
            release()
            wait(lambda: settled() and all((next_target/item.name).exists() for item in external.iterdir()),
                 'the deliberate cross-row drag copies both files')
            assert all((next_target/item.name).read_bytes() == item.read_bytes() for item in external.iterdir())
            assert not any((downloads/item.name).exists() for item in external.iterdir())
            record('unrelated sidebar refresh preserves the held row and crossing selects another row')
            redirect_location(linked)

        incoming(documents, lambda: location(documents).get('mode') == 'copy')
        release()
        wait(lambda: settled() and all((linked/path.name).exists() for path in external.iterdir()),
             'the external URI list reaches the linked location')
        assert all((linked/path.name).read_bytes() == path.read_bytes() for path in external.iterdir())
        assert control.request('metrics')['clipboard_generation'] == clipboard
        record(f'GTK copies all offered pathname bytes to a linked folder in {section}')

        activate(files_id)
        occupied = linked/second.name
        occupied.write_bytes(b'existing destination')
        batches = {batch['id'] for batch in files()['batches']}
        local_drag(second, documents, 'move')
        release(moving=True)
        wait(lambda: files()['ui']['conflictVisible'], 'the existing Documents file prompts for a conflict choice')
        replacement = source.parent/'Replacement'
        replacement.mkdir()
        documents.unlink()
        documents.symlink_to(replacement)
        desk.send('mousemove', *point(files_id, files()['ui']['replaceTask']), 'click', 1)
        wait(lambda: settled() and not files()['ui']['conflictVisible']
             and any(batch['id'] not in batches and batch['counts'].get('failed') == 1 for batch in files()['batches']),
             'the worker refuses the changed link after the conflict choice')
        assert second.exists() and not list(replacement.iterdir()) and occupied.read_bytes() == b'existing destination'
        record(f'retargeting a {section} link during a conflict preserves the source and existing file')

        replacement.chmod(0o555)
        if not favorite_drop:
            desk.send('key', 'ctrl+r')
            wait(lambda: settled() and any(row['path'] == str(documents) and row['read_only']
                                           for row in files()['places']), 'the location is read-only')
        batches = {batch['id'] for batch in files()['batches']}
        finished = gtk_state()['file_drags_finished']
        incoming(documents)
        if favorite_drop:
            wait(lambda: any(event['event'] == 'favorite_drop_checked' and event['index'] == 1 and not event['writable']
                             for event in files()['events']), 'the favorite reader identifies the read-only target')
        assert not location(documents).get('mode')
        release()
        wait(lambda: gtk_state()['file_drags_finished'] > finished, 'the refused external drag ends')
        assert not list(replacement.iterdir()) and {batch['id'] for batch in files()['batches']} == batches
        record(f'a read-only {section} row cannot receive a file or create a queue entry')

        activate(files_id)
        local_drag(second, downloads, 'move')
        if desk.remote:
            desk.remote.close(control)
        else:
            desk.send('key', 'Escape')
            release(moving=True)
        wait(lambda: not location(downloads).get('mode') and not control.request('metrics')['pointer_grabbed'],
             'cancellation clears the ' + section + ' destination and pointer grab')
        assert second.exists() and not (downloads/second.name).exists()
        assert {batch['id'] for batch in files()['batches']} == batches
        if desk.remote:
            desk.remote = RemoteInput(desk.session, run, control)
        record(f'cancelling a held {section} move leaves the source and queue unchanged')

        if favorite_drop:
            activate(files_id)
            local_drag(second, downloads, 'move')
            write_private_json(favorites_record, dict(version=1, paths=pinned[1:]))
            wait(lambda: location(downloads) is None, 'the highlighted favorite is removed from the live sidebar')
            release(moving=True)
            assert second.exists() and not (downloads/second.name).exists()
            assert {batch['id'] for batch in files()['batches']} == batches
            write_private_json(favorites_record, dict(version=1, paths=pinned))
            wait(lambda: location(downloads), 'the original favorite is visible again')
            record('removing the highlighted favorite retires its drop even when another favorite takes its row')

            local_drag(second, downloads, 'move')
            reordered = pinned[::-1]
            write_private_json(favorites_record, dict(version=1, paths=reordered))
            wait(lambda: [row['path'] for row in files()['favorites']] == reordered
                 and not location(downloads).get('mode'), 'moving the highlighted favorite clears its original drop')
            release(moving=True)
            assert second.exists() and not (downloads/second.name).exists() and not (replacement/second.name).exists()
            assert {batch['id'] for batch in files()['batches']} == batches
            write_private_json(favorites_record, dict(version=1, paths=pinned))
            wait(lambda: [row['path'] for row in files()['favorites']] == pinned, 'the original favorite order returns')
            record('reordering favorites while a move is held clears the old target before release')

        activate(files_id)
        local_drag(second, downloads, 'move')
        displaced = downloads.with_name('Displaced Downloads')
        downloads.rename(displaced)
        downloads.mkdir()
        release(moving=True)
        if favorite_drop:
            wait(lambda: settled() and 'drop destination folder changed' in files()['task_message'].lower(),
                 'the replaced favorite is refused by the worker')
        else:
            wait(settled, 'the replaced Location is refused before or during admission')
        assert second.exists() and not list(downloads.iterdir()) and not (displaced/second.name).exists()
        record(f'a replaced {section} pathname cannot receive or remove the original source')
        if favorite_drop:
            local_drag(second, downloads, 'move')
            release(moving=True)
            wait(lambda: settled() and not second.exists() and (downloads/second.name).exists(),
                 'a new gesture uses the replacement directory after checking its identity')
            assert (downloads/second.name).stat().st_ino == inode and not (displaced/second.name).exists()
            record('a new gesture rechecks the favorite and can move into the replacement directory')
        return

    if tab_drop:
        target = source.parent/'Destination'
        activate(files_id)
        paths = [source, target]
        if restored_tabs:
            paths += [source.parent/'Locked', source.parent/'Missing']
        else:
            target.mkdir()
            application.navigate(desk, source)
            application.expect_tabs(run, [source], 0)
            desk.send('key', 'ctrl+t')
            application.expect_tabs(run, [source, source], 1)
            application.navigate(desk, target)
            application.expect_tabs(run, paths, 1)
            desk.send('key', 'ctrl+Tab')
        application.expect_tabs(run, paths, 0)

        first = source/'a #%.txt'
        second = next(path for path in source.iterdir() if path != first)
        initial_inode = first.stat().st_ino
        clipboard = control.request('metrics')['clipboard_generation']

        def settled(after=-1):
            state = files()
            return (state['generation'] > after and state['generation'] == state['ui']['generation']
                    and not state['busy'] and not state['ui']['busy'] and not state['task_busy'])

        def row_point(path):
            wait(settled, 'Files model and row geometry are current')
            display_name = os.fsencode(path.name).decode('utf-8', 'replace')
            row = wait(lambda: next((r for r in files()['ui']['visibleRows'] if r['name'] == display_name), None),
                       'the source row is drawn')
            return point(files_id, row['geometry'], .4)

        def tab_point(index=1):
            ui = files()['ui']
            if 'tabTargets' in ui:
                def wheel(strip, button):
                    desk.send('mousemove', *point(files_id, strip), 'click', button)

                return point(files_id, reveal_drop_tab(lambda: files()['ui'], index, wheel))
            # The older build has two 100px tabs and exposes only the strip.
            return point(files_id, ui['tabs'], 154/ui['tabs']['width'])

        def highlighted(mode, index=1):
            return any(t['index'] == index and t['mode'] == mode for t in files()['ui'].get('tabTargets', []))

        def start_local(path, moving=False, index=1, stationary=False, delay=False):
            origin = row_point(path)
            target_point = tab_point(index)
            desk.send('mousemove', *origin)
            wait(lambda: control.request('metrics')['pointer_window'] == files_id, 'pointer reaches Files')
            if moving:
                desk.send('keydown', 'Shift_L')
            if delay:
                pid = window(files_id)['pid']
                delayed_tab.update(source=files_id, pid=pid, destination=target_point, index=index)
                desk.send('mousedown', 1)

                def held(window_id):
                    state = control.request('metrics')
                    return (state['pointer_window'] == window_id and state['pointer_grabbed']
                            and state['pointer_buttons_pressed'] == 1)

                with pause_files_for_drag(pid):
                    # First leave Files so that a hit on Files can only be
                    # from the final motion back to the original surface.
                    desk.send('mousemove', *gtk_point('file_drag_source'))
                    wait(lambda: held(gtk_id), 'the held pointer leaves Files before drag startup')
                    desk.send('mousemove', *target_point)
                    wait(lambda: held(files_id), 'the held pointer returns to the source tab strip')
                    delayed_tab['returned_ns'] = time.monotonic_ns()
            elif stationary:
                x, y = origin
                desk.send('mousedown', 1, 'sleep', .06, 'mousemove', x+25, y)
                desk.send('sleep', .12, 'mousemove', *target_point)
            else:
                drag(origin, target_point, None)

        def finish(moving=False):
            desk.send('mouseup', 1)
            if moving:
                desk.send('keyup', 'Shift_L')
            wait(lambda: not control.request('metrics')['pointer_grabbed'], 'the drag no longer has a pointer grab')

        if probe_gate:
            batches = {batch['id'] for batch in files()['batches']}
            (probe_gate/'arm').write_text('cancel')
            start_local(first, stationary=True)
            held = wait(lambda: helpers.read(probe_gate/'cancel.json'), 'actual filesystem probe pauses before stat')
            assert highlighted('')
            if desk.remote:
                desk.remote.close(control)
            else:
                finish()

            def reader_retired():
                try:
                    stat = Path(f'/proc/{held["pid"]}/stat').read_text().rsplit(') ', 1)[1].split()
                except (FileNotFoundError, ProcessLookupError):
                    return True
                return stat[0] == 'Z' or stat[19] != held['start_ticks']

            wait(reader_retired, 'the actual pending probe process is retired')
            assert first.exists() and not list(target.iterdir())
            assert {batch['id'] for batch in files()['batches']} == batches
            if desk.remote:
                desk.remote = RemoteInput(desk.session, run, control)
                activate(files_id)
            record('releasing or disconnecting with the metadata probe still paused creates no batch')
            (probe_gate/'arm').write_text('allow')

        generation = files()['generation']
        start_local(first, stationary=restored_tabs, delay=delayed_tab is not None)
        if probe_gate:
            wait(lambda: helpers.read(probe_gate/'allow.json'), 'fresh gesture pauses its own metadata probe')
            assert highlighted('')
            (probe_gate/'release-allow').touch()
        if 'tabTargets' in files()['ui']:
            wait(lambda: highlighted('copy'), 'the inactive tab highlights the copy target')
        if delayed_tab is not None:
            assert highlighted('copy')
            delayed_tab['ready_ns'] = time.monotonic_ns()
            assert delayed_tab['ready_ns'] > delayed_tab['returned_ns']
            record('the original Files surface accepts the stationary drag after the pointer returns')
        if probe_gate:
            (probe_gate/'arm').unlink()
            record('the same stationary pointer highlights after the real metadata response arrives')
        if restored_tabs:
            assert any(e['event'] == 'drop_tab_checked' and e['tab'] == 2 for e in files()['events'])
            assert files()['active'] == 0 and files()['generation'] == generation
        finish()
        wait(lambda: (target/first.name).exists() and settled(generation), 'drop copies into the inactive tab directory')
        assert first.stat().st_ino == initial_inode and (target/first.name).read_bytes() == first.read_bytes()
        application.expect_tabs(run, paths, 0)
        record('a Files drag copies to an inactive tab without switching away from the source')
        if restored_tabs:
            original_batches = {batch['id'] for batch in files()['batches']}
            for index in (2, 3):
                start_local(first, index=index)
                checked = wait(lambda: next((e for e in files()['events']
                                              if e['event'] == 'drop_tab_checked' and e['tab'] == index+1), None),
                               'the hovered restored directory check completes')
                assert not checked['writable']
                assert highlighted('', index)
                finish()
            assert not list(paths[2].iterdir()) and not paths[3].exists() and first.exists()
            assert {batch['id'] for batch in files()['batches']} == original_batches
            record('restored read-only and missing directories do not advertise a drop or create tasks')

        generation = files()['generation']
        start_local(second, moving=True)
        wait(lambda: highlighted('move'), 'the inactive tab highlights the move target')
        if not desk.remote and not xwayland:
            capture(desk.session['display'], desk.session['xauthority'], run.parent/'files-tab-drop.png',
                    desk.session['host_window'])
        finish(moving=True)
        wait(lambda: not second.exists() and (target/second.name).exists() and settled(generation),
             'Shift drop moves into the inactive tab directory')
        button = wait(lambda: (v := files()['ui']['undoTask']) and v['enabled'] and v, 'Undo is enabled')
        generation = files()['generation']
        desk.send('mousemove', *point(files_id, button), 'click', 1)
        wait(lambda: second.exists() and not (target/second.name).exists() and settled(generation),
             'Undo restores the second source')
        application.expect_tabs(run, paths, 0)
        record('Shift moves into the inactive tab and Undo restores the original source')

        destination = tab_point()
        source_started = gtk_state()['file_drags_started']
        origin = gtk_point('file_drag_source')
        desk.send('mousemove', *origin)
        wait(lambda: control.request('metrics')['pointer_window'] == gtk_id, 'pointer reaches GTK')
        generation = files()['generation']
        drag(origin, destination, lambda: highlighted('copy'), start_count=source_started)
        finish()
        wait(lambda: settled(generation) and all((target/p.name).exists() for p in external.iterdir()),
             'external URI list copies to the inactive tab')
        assert all((target/p.name).read_bytes() == p.read_bytes() for p in external.iterdir())
        assert control.request('metrics')['clipboard_generation'] == clipboard
        record('GTK copies both files and keeps the clipboard generation and active tab')

        activate(files_id)
        start_local(second, moving=True)
        wait(lambda: highlighted('move'), 'the original directory is pinned while the pointer is held')
        original = target.with_name('Original destination')
        target.rename(original)
        target.mkdir()
        finish(moving=True)
        wait(lambda: 'drop destination' in files()['task_message'].lower() and not files()['task_busy'],
             'the queued tab move refuses the replaced destination')
        assert second.exists() and not list(target.iterdir()) and not (original/second.name).exists()
        record('a directory replaced during the gesture cannot receive or remove the source')

        desk.send('key', 'ctrl+Tab')
        application.expect_tabs(run, paths, 1)
        desk.send('key', 'ctrl+shift+Tab')
        application.expect_tabs(run, paths, 0)
        start_local(second, moving=True)
        wait(lambda: highlighted('move'), 'reopening the tab accepts the new directory identity')
        if desk.remote:
            before = {batch['id'] for batch in files()['batches']}
            desk.remote.close(control)
            wait(lambda: not highlighted('move'), 'losing the lease cancels the tab drop')
            assert second.exists() and not list(target.iterdir()) and {batch['id'] for batch in files()['batches']} == before
            desk.remote = RemoteInput(desk.session, run, control)
            activate(files_id)
            start_local(second, moving=True)
            wait(lambda: highlighted('move'), 'the new lease can start a fresh tab drop')
            record('retiring an RFB lease cancels the held tab drop before admission')
        finish(moving=True)
        wait(lambda: not second.exists() and (target/second.name).exists(), 'a fresh drop moves into the reopened tab')
        record('reopening the inactive tab permits a new drag to the replacement directory')
        return

    if move:
        folder = source/'Target'
        folder.mkdir()
        activate(files_id)
        application.navigate(desk, source)
        application.expect_tabs(run, [source], 0)
        originals = {p.name: (p.stat().st_ino, p.read_bytes()) for p in source.iterdir() if p.is_file()}
        first = source/'a #%.txt'
        generation = control.request('metrics')['clipboard_generation']

        def layout_ready(slot=1):
            state = files(slot)
            return (state['ui']['generation'] == state['generation'] and not state['busy']
                    and not state['ui']['busy'] and not state['task_busy'])

        def row_point(name, window_id=files_id, slot=1):
            wait(lambda: layout_ready(slot), 'actual Files geometry is current')
            row = wait(lambda: next((r for r in files(slot)['ui']['visibleRows'] if r['name'] == name), None),
                       f'visible Files row {name}')
            return point(window_id, row['geometry'], .4)

        def press_drag(keep_selection=False, shift_after_press=False):
            if not keep_selection:
                desk.send('mousemove', *row_point(folder.name), 'click', 1, 'key', 'End', 'key', 'Up')
                wait(lambda: len(files()['selected_rows']) == 1, 'only the drag source row is selected')
            x, y = row_point(first.name)
            desk.send('mousemove', x, y)
            wait(lambda: control.request('metrics')['pointer_window'] == files_id,
                 'pointer reaches the Files source window before pressing')
            if shift_after_press:
                desk.send('mousedown', 1, 'keydown', 'Shift_L')
            else:
                desk.send('keydown', 'Shift_L', 'mousedown', 1)
            return x, y

        def refresh_while_held(path):
            prior = files()['generation']
            os.utime(path)
            modified = path.stat().st_mtime_ns
            wait(lambda: files()['generation'] > prior and layout_ready() and
                 any(r['name'] == path.name and r['modified'] == modified for r in files()['rows']),
                 'background refresh completes while the original Shift press is held')

        def move_drag(target, ready, keep_selection=False, release_shift=False, shift_after_press=False, single=False,
                      refresh=False):
            x, y = press_drag(keep_selection, shift_after_press)
            if refresh:
                refresh_while_held(folder)
            desk.send('sleep', .07, 'mousemove', x + 25, y)
            desk.send('sleep', .12, 'mousemove', x + 48, y)
            if release_shift:
                desk.send('keyup', 'Shift_L')
            desk.send('sleep', .08, 'mousemove', *target)
            if not single:
                desk.send('sleep', .08, 'mousemove', target[0]+2, target[1])
            wait(ready, 'the drop target enters the expected drag mode')

        def end_move():
            desk.send('mouseup', 1, 'keyup', 'Shift_L')

        def click_button(name):
            box = wait(lambda: (b := files()['ui'][name]) and b['enabled'] and b,
                       f'actual Files {name} button is ready')
            desk.send('mousemove', *point(files_id, box), 'click', 1)

        desk.send('key', 'End', 'key', 'Shift_L+Up')
        wait(lambda: len(files()['selected_rows']) == len(originals), 'Shift selection holds both files')
        assert not files()['open_message'], 'address Return must not open or reject a file in the listing'
        record('address Return leaves the listing focused without attempting to open a file')
        move_drag(row_point(folder.name), lambda: files()['ui'].get('fileDropMode') == 'move',
                  keep_selection=True, release_shift=True)
        if not xwayland and not desk.remote:
            capture(desk.session['display'], desk.session['xauthority'], run.parent/'files-shift-move.png',
                    desk.session['host_window'])
        end_move()
        wait(lambda: layout_ready() and all((folder/name).exists() for name in originals),
             'the original selection moves into the selected directory')
        for name, (inode, data) in originals.items():
            assert not (source/name).exists() and (folder/name).stat().st_ino == inode
            assert (folder/name).read_bytes() == data
        assert control.request('metrics')['clipboard_generation'] == generation
        record('Shift drag moves the whole file selection including a non-UTF-8 name and preserves inode and clipboard')

        for remaining in (1, 0):
            click_button('undoTask')
            wait(lambda: layout_ready() and len(list(folder.iterdir())) == remaining, 'one move is undone')
        assert all((source/name).stat().st_ino == meta[0] for name, meta in originals.items())
        record('the Files Undo buttons restore the two original paths and inodes')

        occupied = folder/first.name
        occupied.write_bytes(b'existing destination')
        move_drag(row_point(folder.name), lambda: files()['ui'].get('fileDropMode') == 'move',
                  shift_after_press=True)
        end_move()
        wait(lambda: files()['ui']['conflictVisible'], 'the move opens the existing conflict dialog')
        click_button('cancelConflict')
        wait(lambda: layout_ready() and not files()['ui']['conflictVisible'], 'the move is cancelled')
        assert first.read_bytes() == originals[first.name][1] and occupied.read_bytes() == b'existing destination'
        record('Shift after the mouse press starts a move and the conflict dialog cancels it without changing either file')
        occupied.unlink()

        if desk.remote:
            prior_batches = {b['id'] for b in files()['batches']}
            move_drag(row_point(folder.name), lambda: files()['ui'].get('fileDropMode') == 'move')
            desk.remote.close(control)
            wait(lambda: not files()['ui'].get('fileDropMode'), 'lease retirement cancels the move gesture')
            assert first.exists() and not list(folder.iterdir()) and {b['id'] for b in files()['batches']} == prior_batches
            desk.remote = RemoteInput(desk.session, run, control)
            activate(files_id)
            record('retiring an RFB lease cancels a held move before any file changes')

        move_drag(gtk_point('file_drop_target'), lambda: gtk_state().get('file_drop_active'), release_shift=True)
        end_move()
        wait(lambda: gtk_state()['file_drops'] == 1, 'the actual foreign toolkit receives the offered URI')
        assert gtk_state()['file_drop_data'].strip() == first.as_uri()
        assert first.stat().st_ino == originals[first.name][0] and not list(folder.iterdir())
        record('a drag started with Shift still offers a copy to a foreign toolkit and retains the original file')

        if not xwayland:
            def enter_once(refresh=False):
                wait(lambda: not gtk_state()['file_drop_active'], 'the old GTK drop has ended')
                move_drag(gtk_point('file_drop_target'), lambda: gtk_state().get('file_drop_ready'),
                          release_shift=True, single=True, refresh=refresh)

            enter_once()
            desk.send('mousemove', *gtk_point('dialog_button'))
            wait(lambda: not gtk_state()['file_drop_active'], 'the non-target rejects the offer')
            end_move()
            wait(lambda: not control.request('metrics')['pointer_grabbed'], 'the rejected drag ends')
            assert gtk_state()['file_drops'] == 1
            record('leaving the GTK target after a single motion does not transfer the file')

            enter_once()
            end_move()
            wait(lambda: gtk_state()['file_drops'] == 2, 'GTK accepts a single cross-window motion')
            assert gtk_state()['file_drop_data'].strip() == first.as_uri()
            assert first.stat().st_ino == originals[first.name][0] and not list(folder.iterdir())
            record('a single cross-window motion negotiates a GTK copy without a pointer nudge')

            enter_once(refresh=True)
            end_move()
            wait(lambda: gtk_state()['file_drops'] == 3, 'GTK accepts after an unrelated folder rescan')
            assert gtk_state()['file_drop_data'].strip() == first.as_uri()
            assert first.stat().st_ino == originals[first.name][0] and not list(folder.iterdir())
            record('a held Shift drag survives an unrelated refresh with the same source identity')

            # Hold the private Files client until the pointer is already at
            # GTK. The source cannot send start_drag before that final motion.
            wait(lambda: not gtk_state()['file_drop_active'], 'the old GTK drop has ended')
            x, y = press_drag()
            cross_before_drag('mousemove', x + 28, y, 'mousemove', *gtk_point('file_drop_target'))
            wait(lambda: gtk_state().get('file_drop_ready'), 'GTK accepts a drag started after arrival')
            end_move()
            wait(lambda: gtk_state()['file_drops'] == 4, 'GTK receives the delayed drag exactly once')
            assert gtk_state()['file_drop_data'].strip() == first.as_uri()
            assert first.stat().st_ino == originals[first.name][0] and not list(folder.iterdir())
            record('GTK accepts a delayed start_drag at a stationary pointer')

            batches = {b['id'] for b in files()['batches']}
            x, y = press_drag()
            try:
                refresh_while_held(first)
                desk.send('mousemove', x + 28, y, 'sleep', .15)
                assert files()['selected_rows'] == [1] and not files()['ui']['fileDragActive']
            finally:
                end_move()
            assert {b['id'] for b in files()['batches']} == batches
            assert first.read_bytes() == originals[first.name][1] and not list(folder.iterdir())
            record('changing a selected file in place prevents a stale Shift drag after refresh')

        other = source.parent/'other-window'
        other.mkdir()
        (other/'Shortcut').symlink_to(folder, target_is_directory=True)
        activate(files_id)
        desk.send('key', 'ctrl+n')
        second = wait(lambda: next((w for w in application.windows(control, application.FILES)
                                    if w['id'] != files_id), None), 'second actual Files window')
        assert second['pid'] == window(files_id)['pid']
        activate(second['id'])
        application.navigate(desk, other, slot=2)
        application.expect_tabs(run, [other], 0, slot=2)
        activate_window_menu(control, run, second['id'], desk.send, operation='tile_right')
        wait(lambda: window(second['id']).get('tile') == 'right' and not window(second['id'])['layout_pending'],
             'second Files window has settled')
        activate(files_id)
        original_batches = {b['id'] for b in files(2)['batches']}
        move_drag(row_point('Shortcut', second['id'], 2), lambda: files(2)['ui'].get('fileDropMode') == 'move')
        prior_generation = files(2)['generation']
        changed = source.parent/'changed-directory'
        changed.mkdir()
        replacement = other/'.replacement'
        replacement.symlink_to(changed, target_is_directory=True)
        replacement.replace(other/'Shortcut')
        wait(lambda: files(2)['generation'] > prior_generation and layout_ready(2), 'Files rescans the changed link')
        end_move()
        wait(lambda: not control.request('metrics')['pointer_grabbed'], 'the rejected move clears the pointer grab')
        assert first.exists() and not list(folder.iterdir()) and not list(changed.iterdir())
        assert {b['id'] for b in files(2)['batches']} == original_batches
        record('retargeting a highlighted directory link refuses the pending move before admitting a batch')

        prior_generation = files(2)['generation']
        replacement.symlink_to(folder, target_is_directory=True)
        replacement.replace(other/'Shortcut')
        wait(lambda: files(2)['generation'] > prior_generation and layout_ready(2), 'Files rescans the original link')
        activate(files_id)
        # Release as soon as the second window highlights the link. No
        # follow-up motion or dwell should be needed to complete the offer.
        target = row_point('Shortcut', second['id'], 2)

        def can_move():
            return files(2)['ui'].get('fileDropMode') == 'move'

        if delayed_window is not None:
            cross_files_windows(press_drag(), target, second['id'], can_move)
        else:
            move_drag(target, can_move, single=True)
        end_move()
        wait(lambda: (folder/first.name).exists() and layout_ready(2), 'move through a link in another Files window')
        assert not first.exists() and (folder/first.name).stat().st_ino == originals[first.name][0]
        assert control.request('metrics')['clipboard_generation'] == generation
        record('another Files window in the same process moves into the original directory link')
        activate(files_id)
        desk.send('key', 'Home', 'key', 'ctrl+Down')
        application.expect_tabs(run, [folder], 0)
        assert not files()['open_message']
        record('a complete Ctrl+Down gesture in the listing still opens the selected directory')
        return

    if folder_row:
        folder, readonly, link = (source/name for name in ('Target', 'Locked', 'Shortcut'))
        link_target, new_link_target = (source.parent/name for name in ('linked-directory', 'other-linked-directory'))
        readonly_link, broken_link = (source/name for name in ('Locked shortcut', 'Broken shortcut'))
        folder.mkdir()
        readonly.mkdir(mode=0o555)
        link_target.mkdir()
        new_link_target.mkdir()
        link.symlink_to(link_target, target_is_directory=True)
        readonly_link.symlink_to(readonly, target_is_directory=True)
        broken_link.symlink_to(source.parent/'nonexistent', target_is_directory=True)
        activate(files_id)
        application.navigate(desk, source)
        application.expect_tabs(run, [source], 0)

        def settled_layout(after=-1):
            state = files()
            ui = state['ui']
            return (state['generation'] > after and ui['generation'] == state['generation']
                    and not state['busy'] and not ui['busy'] and not state['task_busy'])

        def row_info(name):
            return next((row for row in files()['ui']['visibleRows'] if row['name'] == name), None)

        def row_point(name):
            wait(settled_layout, 'file rows reflect the current scanned directory')
            row = wait(lambda: row_info(name), f'visible file row {name}')
            return point(files_id, row['geometry'], .4)

        def highlighted(target):
            row = row_info(target.name)
            return row and row.get('dropTarget')

        def incoming(target, ready=None):
            before = gtk_state()['file_drags_started']
            x, y = gtk_point('file_drag_source')
            origin = (x + (8 if before % 2 else -8), y)
            desk.send('mousemove', *origin)
            wait(lambda: control.request('metrics')['pointer_window'] == gtk_id,
                 'pointer reaches the actual drag source window before pressing')
            # Wait for the XDND source to see the negotiated action as well
            # as the Files highlight before releasing an accepted drop.
            def accepted():
                return ready() and (not xwayland_source or gtk_state()['file_drag_accepted'])

            destination = row_point(target.name)
            try:
                drag(origin, destination, accepted if ready else None, start_count=before)
            except AssertionError as error:
                # Session teardown clears the drag grab and the hovered row.
                # Retain the negotiation state without reading the file payload.
                try:
                    metrics = control.request('metrics')
                    probe = gtk_state()
                    listing = files()
                    ui = listing['ui']
                    row = next((item for item in ui['visibleRows'] if item['name'] == target.name), None)
                    snapshot = dict(
                        target=target.name, origin=origin, requested_destination=destination,
                        files_window=files_id, source_window=gtk_id,
                        pointer={k: v for k, v in metrics.items() if k.startswith(('pointer_', 'file_drag_'))},
                        source={k: v for k, v in probe.items() if k.startswith('file_drag')},
                        generation=listing['generation'], ui_generation=ui['generation'],
                        drop_active=ui['fileDropActive'], drop_mode=ui['fileDropMode'],
                        row=row and dict(geometry=row['geometry'], highlighted=row['dropTarget']))
                    (run.parent/'folder-drag-failure.json').write_text(json.dumps(snapshot, indent=2)+'\n')
                except Exception as diagnostic_error:
                    error.add_note(f'Could not capture folder drag state: {diagnostic_error}')
                raise

        def finish():
            before = gtk_state()['file_drags_finished']
            desk.send('mouseup', 1)
            wait(lambda: gtk_state()['file_drags_finished'] > before, 'GTK finishes the actual drag')
            wait(lambda: not control.request('metrics')['pointer_grabbed'], 'the original pointer grab has ended')
            wait(lambda: not files()['ui']['fileDropActive'] and not files()['task_busy'],
                 'drop and any queued copy finish')

        originals = {item.name: item.read_bytes() for item in external.iterdir()}
        generation = control.request('metrics')['clipboard_generation']
        initial_scan = files()['generation']
        observe_hd_highlight(desk, files_id, highlight, 'before', name=folder.name)
        incoming(folder, lambda: highlighted(folder))
        if assert_x11_drag_icon:
            from x11_test_client import X11Windows

            icon = gtk_state().get('file_drag_icon')
            assert icon is not None, 'the real X11 GTK source reports its mapped drag icon'
            with closing(X11Windows(desk.session['xwayland_display'], desk.session['xwayland_authority'])) as x11:
                assert x11.input_shape_rectangle_count(icon) == 0, 'the X11 drag icon has an empty input shape'
            record('the real X11 drag icon remains mapped with an empty input shape')
        observe_hd_highlight(desk, files_id, highlight, 'held', name=folder.name)
        finish()
        wait(lambda: settled_layout(initial_scan), 'Files refreshes after the first copy')
        assert {item.name: item.read_bytes() for item in folder.iterdir()} == originals
        assert not any((source/name).exists() for name in originals)
        assert control.request('metrics')['clipboard_generation'] == generation
        record('dropping on a folder row copies both original file names and bytes only into that directory')

        initial_scan = files()['generation']
        incoming(link, lambda: highlighted(link))
        finish()
        wait(lambda: settled_layout(initial_scan), 'Files refreshes after copying through the link')
        assert {item.name: item.read_bytes() for item in link_target.iterdir()} == originals
        assert link.is_symlink() and link.resolve() == link_target
        assert not any((source/name).exists() for name in originals)
        record('a drop on a folder link copies into the directory it originally names')

        copies = {b['id'] for b in files()['batches']}
        for blocked in (readonly, readonly_link, broken_link):
            incoming(blocked)
            finish()
            assert {b['id'] for b in files()['batches']} == copies and not list(readonly.iterdir())
        assert {item.name for item in folder.iterdir()} == originals.keys()
        assert not any((source/name).exists() for name in originals)
        record('read-only directories and read-only or broken links refuse a drop without copying into the parent')

        incoming(link, lambda: highlighted(link))
        initial_scan = files()['generation']
        reads = gtk_state()['file_drag_reads']
        replacement_link = source/'.new-shortcut'
        replacement_link.symlink_to(new_link_target, target_is_directory=True)
        replacement_link.replace(link)
        wait(lambda: settled_layout(initial_scan), 'Files rescans the link after its target changes')
        x, y = row_point(link.name)
        desk.send('mousemove', x+3, y, 'sleep', .08, 'mousemove', x+6, y)
        finish()
        if xwayland_source:
            assert gtk_state()['file_drag_reads'] == reads, 'revoked link requested the source payload'
        assert not list(new_link_target.iterdir()) and {b['id'] for b in files()['batches']} == copies
        assert {item.name: item.read_bytes() for item in link_target.iterdir()} == originals
        record('moving within a retargeted link row does not copy to its new directory')

        initial_scan = files()['generation']
        incoming(link, lambda: highlighted(link))
        finish()
        wait(lambda: settled_layout(initial_scan), 'Files refreshes after a new drag to the replacement link')
        assert {item.name: item.read_bytes() for item in new_link_target.iterdir()} == originals
        record('a later drag can copy through the new link')

        copies = {b['id'] for b in files()['batches']}
        incoming(link, lambda: highlighted(link))
        initial_scan = files()['generation']
        previous_target = new_link_target.with_name('kept-link-target')
        new_link_target.rename(previous_target)
        new_link_target.mkdir()
        finish()
        wait(lambda: 'drop destination' in files()['task_message'].lower(), 'Files reports the changed link destination')
        assert {b['id'] for b in files()['batches']} == copies and not list(new_link_target.iterdir())
        assert {item.name: item.read_bytes() for item in previous_target.iterdir()} == originals
        record('an unchanged link cannot send the drop to a replaced directory of the same name')
        wait(lambda: settled_layout(initial_scan), 'the rejected drop refreshes the link in the original list')
        initial_scan = files()['generation']
        incoming(link, lambda: highlighted(link))
        finish()
        wait(lambda: settled_layout(initial_scan), 'Files refreshes after the recovered link drop')
        assert {item.name: item.read_bytes() for item in new_link_target.iterdir()} == originals
        record('a new drag through that same link uses the refreshed directory identity')
        copies = {b['id'] for b in files()['batches']}

        incoming(folder, lambda: highlighted(folder))
        generation = files()['generation']
        target_index = row_info(folder.name)['index']
        original = source.parent/'original-drop-target'
        folder.rename(original)
        folder.mkdir()
        wait(lambda: settled_layout(generation), 'Files rescans the replaced target')
        assert row_info(folder.name)['index'] == target_index
        x, y = row_point(folder.name)
        desk.send('mousemove', x+3, y, 'sleep', .08, 'mousemove', x+6, y)
        rebound = highlighted(folder)
        finish()
        if rebound:
            wait(lambda: all((folder/name).is_file() for name in originals),
                 'the unexpectedly rearmed row writes into the replacement')
        assert not rebound and {b['id'] for b in files()['batches']} == copies and not list(folder.iterdir())
        assert {item.name for item in original.iterdir()} == originals.keys()
        assert not any((source/name).exists() for name in originals)
        record('pointer motion within the original row cannot retarget the drag to a replacement directory')

        incoming(link, lambda: highlighted(link))
        initial_scan = files()['generation']
        (source/'unrelated.txt').write_text('unrelated to the hovered folder')
        wait(lambda: settled_layout(initial_scan), 'an unrelated listing change has been published')
        x, y = row_point(link.name)
        desk.send('mousemove', x+3, y, 'sleep', .08, 'mousemove', x+6, y)
        wait(lambda: highlighted(link), 'an unchanged directory still owns the held drag after a rescan')
        record('an unrelated file creation preserves the hovered directory through a list refresh')
        initial_scan = files()['generation']
        x, y = row_point(folder.name)
        desk.send('mousemove', x, y, 'sleep', .08, 'mousemove', x+2, y)
        wait(lambda: highlighted(folder) and not highlighted(link), 'moving to another directory row selects it')
        finish()
        wait(lambda: settled_layout(initial_scan), 'Files refreshes after the fresh copy')
        assert {item.name: item.read_bytes() for item in folder.iterdir()} == originals
        record('deliberately crossing into a different directory row selects its current target')

        batches = {b['id'] for b in files()['batches']}
        incoming(folder, lambda: highlighted(folder))
        before = gtk_state()['file_drags_finished']
        desk.send('key', 'Escape')
        wait(lambda: gtk_state()['file_drags_finished'] > before and not files()['ui']['fileDropActive'],
             'Escape cancels a highlighted folder drop')
        desk.send('mouseup', 1)
        assert {b['id'] for b in files()['batches']} == batches
        record('Escape cancels the highlighted folder drop without admitting a batch')
        if desk.remote:
            incoming(folder, lambda: highlighted(folder))
            before = gtk_state()['file_drags_finished']
            if direct:
                reads = gtk_state()['file_drag_reads']
            with retire():
                wait(lambda: gtk_state()['file_drags_finished'] > before and not files()['ui']['fileDropActive'],
                     'lease retirement clears the highlighted folder')
                assert {b['id'] for b in files()['batches']} == batches
                if direct:
                    assert gtk_state()['file_drag_reads'] == reads
            activate(files_id)
            transport = 'HD' if direct else 'RFB'
            record(f'retiring the held {transport} gesture leaves the destination and file queue intact')

        def start_local(filename):
            start_x, start_y = row_point(filename)
            desk.send('mousemove', start_x, start_y, 'mousedown', 1)
            wait(lambda: files()['selected_rows'] == [row_info(filename)['index']],
                 'mouse press selects the exact file to drag')
            desk.send('mousemove', start_x + 25, start_y)
            desk.send('sleep', .1, 'mousemove', start_x + 48, start_y)

        def copy_local(target_row, destination):
            filename = 'a #%.txt'
            initial_scan = files()['generation']
            start_local(filename)
            desk.send('sleep', .08, 'mousemove', *row_point(target_row.name))
            wait(lambda: highlighted(target_row), 'same-window drag highlights the destination after leaving its source row')
            desk.send('mouseup', 1)
            wait(lambda: (destination/filename).is_file() and settled_layout(initial_scan),
                 'same Files window completes the copy and refreshes')
            assert (destination/filename).read_bytes() == (source/filename).read_bytes()
            assert (destination/filename).stat().st_ino != (source/filename).stat().st_ino

        def hold_source():
            start_local('unrelated.txt')
            wait(lambda: files()['ui']['fileDragActive'], 'the native source drag starts')
            x, y = row_point('unrelated.txt')
            desk.send('mousemove', x + 52, y)
            index = row_info('unrelated.txt')['index']
            wait(lambda: files()['ui']['fileDragActive'] and files()['ui']['fileDragRow'] == index,
                 'the source drag has entered the selected row')
            assert not files()['ui']['fileDropActive']
            # Let the source-row Wayland reply flush before stalling the
            # client. There is no pause between folder entry and release.
            desk.send('sleep', .15)

        batches = {b['id'] for b in files()['batches']}
        hold_source()
        desk.send('mouseup', 1)
        wait(lambda: not files()['ui']['fileDragActive'], 'same-row release finishes')
        assert {b['id'] for b in files()['batches']} == batches and not files()['task_busy']
        record('releasing over the selected source leaves the queue unchanged')

        # Queue the final motion and release before Files can acknowledge
        # the new destination. The compositor must still forward the drop.
        initial_scan = files()['generation']
        target = row_point(folder.name)
        hold_source()
        with pause_files_for_drag(window(files_id)['pid']):
            desk.send('mousemove', *target, 'mouseup', 1)
            wait(lambda: not control.request('metrics')['pointer_grabbed'], 'release reaches compositor')
        wait(lambda: (folder/'unrelated.txt').is_file() and settled_layout(initial_scan),
             'fast same-window release copies the file despite delayed acceptance')
        assert (folder/'unrelated.txt').read_bytes() == (source/'unrelated.txt').read_bytes()
        record('a quick release over another folder survives a late Wayland acceptance')

        copy_local(folder, folder)
        record('dragging a file into its neighboring directory in the same Files window copies it')
        copy_local(link, new_link_target)
        record('dragging a file onto a directory link in the same window copies into the resolved directory')
        return

    activate(files_id)
    application.navigate(desk, source)
    application.expect_tabs(run, [source], 0)
    desk.send('key', 'ctrl+a')
    wait(lambda: len(files()['selected_rows']) == 2, 'both original Files rows selected')

    def drop_on_gtk():
        origin = list_point(24)
        target = gtk_point('file_drop_target')
        if x11_status is None:
            drag(origin, target, lambda: gtk_state().get('file_drop_active'))
        else:
            destination = [target[0]+2, target[1]]
            report = dict(start_ns=time.monotonic_ns(), destination=destination)
            x11_status['releases'].append(report)

            def ready():
                probe = gtk_state()
                current = (probe['x11_status'] or [{}])[-1]
                report.update(active=probe.get('file_drop_active'), latest=current)
                if not report['active'] or x11_status['mode'] == 'observe':
                    return report['active']
                return confirmed_x11_copy(current, report['start_ns'], destination)

            drag(origin, target, ready)
            report['release_ns'] = time.monotonic_ns()
        desk.send('mouseup', 1)

    def wait_outgoing(check, description, before):
        try:
            wait(check, description)
            if x11_status is not None:
                # Isolate source cleanup in the traced comparison. The default
                # test starts the next gesture as soon as GTK records delivery.
                wait(lambda: not files()['ui']['fileDragActive'],
                     'Files closes the outgoing drag after X11 delivery')
        except AssertionError as error:
            if trace_x11_drop:
                try:
                    # Read existing probe state before teardown. No URI contents or window titles.
                    status = gtk_state()
                    metrics = control.request('metrics')
                    selected = files()
                    visible = desk.state()['windows']
                    snapshot = dict(
                        before=before.get('file_drag_outcome'),
                        after=metrics.get('file_drag_outcome'),
                        pointer={k: metrics.get(k) for k in ('pointer_window', 'pointer_grabbed',
                            'pointer_buttons_pressed', 'pointer_internal_pressed_count', 'file_drag_motion_pending')},
                        source=dict(selected=len(selected['selected_rows']), active=selected['ui']['fileDragActive']),
                        receiver=dict(active=status.get('file_drop_active'), drops=status.get('file_drops'),
                                      bytes=len(status.get('file_drop_data', '').encode('utf-8'))),
                        windows=[{k: w.get(k) for k in ('id', 'backend', 'x', 'y', 'width', 'height',
                                  'tile', 'layout_pending')} for w in visible if w['id'] in (files_id, gtk_id)])
                    (run.parent/'x11-drop-timeout.json').write_text(json.dumps(snapshot, indent=2)+'\n')
                except Exception as diagnostic_error:
                    error.add_note(f'Could not capture outgoing state: {type(diagnostic_error).__name__}')
            raise

    before_drop = control.request('metrics')
    generation = before_drop['clipboard_generation']
    drop_on_gtk()
    wait_outgoing(lambda: gtk_state().get('file_drops') == 1, 'real GTK receives the dropped URI list', before_drop)
    assert set(gtk_state()['file_drop_data'].splitlines()) == {path.as_uri() for path in source.iterdir()}
    assert control.request('metrics')['clipboard_generation'] == generation
    assert len(files()['selected_rows']) == 2
    record('dragging an already selected Files row sends both exact original URIs to GTK and keeps selection and clipboard')

    if xwayland and not xwayland_source:
        drag(list_point(24), gtk_point('file_drop_target'), lambda: gtk_state().get('file_drop_active'))
        desk.send('key', 'Escape')
        wait(lambda: not gtk_state().get('file_drop_active'), 'Escape retracts the X11 offer')
        desk.send('mouseup', 1)
        assert gtk_state()['file_drops'] == 1
        record('Escape retracts the X11 offer without sending the file selection')
        if desk.remote:
            drag(list_point(24), gtk_point('file_drop_target'), lambda: gtk_state().get('file_drop_active'))
            desk.remote.close(control)
            wait(lambda: not gtk_state().get('file_drop_active'), 'retiring the lease retracts the X11 offer')
            assert gtk_state()['file_drops'] == 1
            desk.remote = RemoteInput(desk.session, run, control)
            record('lease retirement retracts the X11 offer before releasing the held button')
        activate(files_id)
        desk.send('key', 'Home')
        if trace_x11_drop:
            before_drop = control.request('metrics')
        drop_on_gtk()
        wait_outgoing(lambda: gtk_state()['file_drops'] == 2, 'a later XDND drop completes', before_drop)
        assert control.request('metrics')['clipboard_generation'] == generation
        record('a fresh XDND drag works after cancellation and leaves CLIPBOARD unchanged')

        drag(list_point(24), gtk_point('file_drop_target'), lambda: gtk_state().get('file_drop_active'))
        desk.send('mousemove', *gtk_point('dialog_button'))
        wait(lambda: not gtk_state().get('file_drop_active'), 'the same X11 window refuses the non-drop region')
        desk.send('mouseup', 1)
        assert gtk_state()['file_drops'] == 2
        record('moving out of the accepting region before release does not deliver the selection')

        large = source.parent/'large'
        large.mkdir()
        for number in range(360):
            (large/f'{number:03d} {"file-"*26}.txt').touch()
        uris = {path.as_uri() for path in large.iterdir()}
        assert sum(len(uri)+2 for uri in uris) > 65536
        activate(files_id)
        application.navigate(desk, large)
        application.expect_tabs(run, [large], 0)
        desk.send('key', 'ctrl+a')
        wait(lambda: len(files()['selected_rows']) == len(uris), 'all large-batch files selected')
        if trace_x11_drop:
            before_drop = control.request('metrics')
        drop_on_gtk()
        wait_outgoing(lambda: gtk_state()['file_drops'] == 3, 'GTK receives the completed INCR transfer',
                      before_drop)
        assert set(gtk_state()['file_drop_data'].splitlines()) == uris
        record('an incremental X11 transfer delivers every URI in a batch above 64 KiB')

        drag(list_point(24), gtk_point('file_drop_target'), lambda: gtk_state().get('file_drop_active'))
        stop_x11_probe()
        desk.send('mouseup', 1)
        wait(lambda: not control.request('metrics')['pointer_grabbed'], 'no drag grab after the target exits')
        assert gtk_state()['file_drops'] == 3 and control.request('metrics')['clipboard_generation'] == generation
        record('the original X11 target can exit during a drag without leaving a grab or another drop')
        return

    def incoming(accepts=True):
        started = gtk_state()['file_drags_started']
        destination_accepts = lambda: files()['ui']['fileDropActive'] and (
            not xwayland_source or gtk_state()['file_drag_accepted'])
        drag(gtk_point('file_drag_source'), list_point(), destination_accepts if accepts else None,
             start_count=started)

    if x11_incremental is not None:
        def select_destination(name):
            destination = source.parent/name
            destination.mkdir()
            activate(files_id)
            application.navigate(desk, destination)
            application.expect_tabs(run, [destination], 0)
            return destination

        def uri_list(paths):
            return ''.join(path.as_uri()+'\r\n' for path in paths).encode('ascii')

        def submit(payload):
            before = gtk_state()
            x11_incremental.write_bytes(payload)
            incoming()
            desk.send('mouseup', 1)
            wait(lambda: gtk_state()['file_drags_finished'] == before['file_drags_finished']+1,
                 'the original GTK incremental drag ends')
            assert gtk_state()['file_drag_reads'] == before['file_drag_reads']+1
            assert control.request('metrics')['clipboard_generation'] == generation

        bulk = external/'bulk'
        bulk.mkdir()
        originals = [bulk/f'{number:04d} {"file-"*38}.txt' for number in range(1000)]
        for number, path in enumerate(originals):
            path.write_bytes(number.to_bytes(4, 'big'))
        payload = uri_list(originals)
        assert 262144 < len(payload) < 4*1024*1024
        destination = select_destination('incremental')
        submit(payload)
        wait(lambda: any(b['state'] == 'completed' and b['counts'] == {'completed': len(originals)}
                         for b in files()['batches']), 'all incremental files are copied', timeout=60)
        assert {path.name for path in destination.iterdir()} == {path.name for path in originals}
        for path in originals:
            assert (destination/path.name).read_bytes() == path.read_bytes()
        record('the real GTK incremental transfer copies every file across multiple X11 chunks')

        batch_ids = {b['id'] for b in files()['batches']}
        destination = select_destination('over-limit')
        small = uri_list(sorted(path for path in external.iterdir() if path.is_file()))
        submit(small + (b'#'+b' '*4093+b'\r\n')*1024)
        wait(lambda: 'did not provide a file list' in files().get('task_message', ''),
             'an over-limit transfer supplies no partial file list')
        assert not list(destination.iterdir()) and {b['id'] for b in files()['batches']} == batch_ids
        record('an incremental transfer over 4 MiB cannot commit its valid URI prefix')

        submit(small)
        wait(lambda: {path.name for path in destination.iterdir()} == {
            path.name for path in external.iterdir() if path.is_file()}, 'the same session accepts a fresh small drop')
        record('the next drag into the same Files window succeeds after refusing an oversized transfer')
        return

    finished = gtk_state()['file_drags_finished']
    incoming()
    desk.send('mouseup', 1)
    wait(lambda: any(b['state'] == 'completed' and b['counts'] == {'completed': 2} for b in files()['batches']),
         'dragging from GTK completes one two-file copy batch')
    for path in external.iterdir():
        assert (source/path.name).read_bytes() == path.read_bytes()
        assert (source/path.name).stat().st_ino != path.stat().st_ino
    if xwayland_source:
        wait(lambda: gtk_state()['file_drags_finished'] == finished + 1, 'GTK completes the original XDND drop')
        assert gtk_state()['file_drag_reads'] == 1 and control.request('metrics')['clipboard_generation'] == generation
    record('a GTK file drop copies both original files through the real Files queue')

    original_batches = {b['id'] for b in files()['batches']}
    finished = gtk_state()['file_drags_finished']
    incoming()
    desk.send('key', 'Escape')
    wait(lambda: not files()['ui']['fileDropActive'], 'Escape cancels negotiated drag before pointer release')
    desk.send('mouseup', 1)
    assert {b['id'] for b in files()['batches']} == original_batches
    if xwayland_source:
        wait(lambda: gtk_state()['file_drags_finished'] == finished + 1, 'GTK cancels the original XDND source')
        assert gtk_state()['file_drag_reads'] == 1
    record('Escape over an accepted target cancels the drag without admitting a copy')

    if desk.remote:
        finished = gtk_state()['file_drags_finished']
        incoming()
        desk.remote.close(control)
        wait(lambda: not files()['ui']['fileDropActive'], 'retiring the RFB lease withdraws the accepted drag')
        assert {b['id'] for b in files()['batches']} == original_batches
        if xwayland_source:
            wait(lambda: gtk_state()['file_drags_finished'] == finished + 1, 'lease retirement releases the original X11 grab')
            assert gtk_state()['file_drag_reads'] == 1
        desk.remote = RemoteInput(desk.session, run, control)
        record('disconnect while the RFB button is held withdraws the offer and admits no copy')

    activate(files_id)
    if xwayland_source:
        fresh = source.parent/'fresh'
        fresh.mkdir()
        application.navigate(desk, fresh)
        application.expect_tabs(run, [fresh], 0)
        finished = gtk_state()['file_drags_finished']
        incoming()
        desk.send('mouseup', 1)
        wait(lambda: all((fresh/path.name).is_file() for path in external.iterdir()), 'new XDND drop after cancellation')
        wait(lambda: gtk_state()['file_drags_finished'] == finished + 1, 'GTK finishes the fresh XDND drop')
        assert all((fresh/path.name).read_bytes() == path.read_bytes() for path in external.iterdir())
        assert gtk_state()['file_drag_reads'] == 2 and control.request('metrics')['clipboard_generation'] == generation
        record('the same GTK and Files windows can complete a new XDND copy after cancellation')
        original_batches = {b['id'] for b in files()['batches']}
        activate(files_id)
        application.navigate(desk, source)
        application.expect_tabs(run, [source], 0)
    wait(lambda: not files()['busy'] and files()['path'] == str(source)
         and files()['ui']['listingFocused'] and files()['ui']['nativeFocused'],
         'the original Files listing regains keyboard focus after cancellation')
    desk.send('key', 'Home')
    drag(list_point(24), gtk_point('file_drop_target'), lambda: gtk_state().get('file_drop_active'))
    desk.send('mouseup', 1)
    wait(lambda: gtk_state().get('file_drops') == 2, 'a fresh file drag ends normally after cancellation')
    assert len(gtk_state()['file_drop_data'].splitlines()) == 1
    assert {b['id'] for b in files()['batches']} == original_batches
    record('a fresh single-file drag works in the same session after cancellation')

    activate(files_id)
    readonly = source.parent/'Readonly'
    readonly.mkdir(mode=0o555)
    application.navigate(desk, readonly)
    wait(lambda: application.expect_tabs(run, [readonly], 0).get('read_only'), 'actual read-only directory')
    finished = gtk_state()['file_drags_finished']
    incoming(accepts=False)
    assert not files()['ui']['fileDropActive']
    desk.send('mouseup', 1)
    wait(lambda: gtk_state()['file_drags_finished'] > finished, 'the rejected GTK drag ends')
    assert {b['id'] for b in files()['batches']} == original_batches and not list(readonly.iterdir())
    record('a read-only Files directory refuses the offer and remains empty')

    activate(files_id)
    application.navigate(desk, source)
    application.expect_tabs(run, [source], 0)
    if xwayland_source:
        incoming()
        stop_x11_probe()
        wait(lambda: not files()['ui']['fileDropActive'], 'the X11 source exit withdraws the native offer')
        desk.send('mouseup', 1)
        wait(lambda: not control.request('metrics')['pointer_grabbed'], 'no drag grab after the X11 source exits')
        assert {b['id'] for b in files()['batches']} == original_batches
        assert control.request('metrics')['clipboard_generation'] == generation
        record('the real X11 source can exit without copying files or leaving a grab')
        activate(files_id)
    desk.send('key', 'ctrl+n')
    second = wait(lambda: next((w for w in application.windows(control, application.FILES)
                                if w['id'] != files_id), None), 'second actual Files window')
    assert second['pid'] == window(files_id)['pid']
    activate(second['id'])
    target = source.parent/'destination'
    target.mkdir()
    application.navigate(desk, target, slot=2)
    application.expect_tabs(run, [target], 0, slot=2)
    activate_window_menu(control, run, second['id'], desk.send, operation='tile_right')
    wait(lambda: window(second['id']).get('tile') == 'right' and not window(second['id'])['layout_pending'],
         'second Files window occupies the right tile')
    activate(files_id)
    desk.send('key', 'Home')
    first = source/'a #%.txt'
    assert files()['rows'][0]['name'] == first.name
    target_point = list_point(window_id=second['id'], slot=2)
    if delayed_window is not None:
        src = list_point(24)
        desk.send('mousemove', *src, 'mousedown', 1)
        cross_files_windows(src, target_point, second['id'], lambda: files(2)['ui']['fileDropActive'])
    else:
        drag(list_point(24), target_point, lambda: files(2)['ui']['fileDropActive'])
    first.rename(source.parent/'moved-original.txt')
    first.write_bytes(b'replacement created during the active drag')
    desk.send('mouseup', 1)
    wait(lambda: 'selected item changed' in files(2).get('task_message', ''), 'same-process drag rejects a later replacement')
    assert not list(target.iterdir()) and (source.parent/'moved-original.txt').is_file()
    record('two Files windows preserve the offered file identity and reject a replacement during the drag')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    transport = parser.add_mutually_exclusive_group()
    transport.add_argument('--remote-input', action='store_true')
    transport.add_argument('--direct-desktop', action='store_true',
                           help='drive --breadcrumb-drop or --folder-row through a Headless HD viewer')
    parser.add_argument('--check-hd-highlight', action='store_true',
                        help='require a visible drop outline in the HD page while dragging')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--folder-row', action='store_true', help='exercise incoming copies onto actual Files directory rows')
    parser.add_argument('--move', action='store_true', help='exercise Files Shift drags and verify move ownership')
    parser.add_argument('--tab-drop', action='store_true', help='copy and move into an inactive Files tab')
    parser.add_argument('--location-drop', action='store_true', help='drop into the Files Locations sidebar')
    parser.add_argument('--favorite-drop', action='store_true', help='drop into a saved Files folder')
    parser.add_argument('--breadcrumb-drop', action='store_true', help='drop onto the Files path bar')
    parser.add_argument('--restored-tab-drop', action='store_true', help='exercise directory tabs restored from a profile')
    parser.add_argument('--hold-tab-probe', action='store_true', help='hold the actual restored-tab metadata reader')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'),
                        help='run the same interaction against a verified installed bundle')
    backend = parser.add_mutually_exclusive_group()
    backend.add_argument('--xwayland', action='store_true', help='exercise Files to XWayland GTK copy drags')
    backend.add_argument('--xwayland-source', action='store_true', help='exercise XWayland GTK to Files copy drags')
    backend.add_argument('--xwayland-incremental', action='store_true', help='exercise large X11 source transfers into Files')
    parser.add_argument('--assert-x11-drag-icon', action='store_true',
                        help='check the actual GTK drag icon input shape during a folder-row copy')
    parser.add_argument('--delay-window-crossing', action='store_true',
                        help='Pause the source and destination Files windows until the final motion arrives')
    parser.add_argument('--delay-tab-entry', action='store_true',
                        help='Pause Files until the held pointer has returned to its own tab strip')
    parser.add_argument('--trace-x11-frames', action='store_true',
                        help='Save frame timing at completed drag checkpoints for comparison with XWM session_us')
    parser.add_argument('--trace-x11-drop', action='store_true',
                        help='Preserve existing drag metrics and probe state on a Files to X11 timeout')
    parser.add_argument('--trace-x11-status', choices=('observe', 'confirmed'),
                        help='Log GTK status or require a synchronized COPY for positive drops')
    parser.add_argument('--trace-x11-source', choices=('immediate', 'entry', 'active', 'both', 'delayed'),
                        help='Trace normal, synchronized or deliberately late Files drag starts')
    args = parser.parse_args(argv)
    if not __debug__:
        parser.error('assertions are required')
    if args.direct_desktop and not (args.breadcrumb_drop or args.folder_row):
        parser.error('--direct-desktop requires --breadcrumb-drop or --folder-row')
    if args.delay_tab_entry and (not args.tab_drop or args.restored_tab_drop):
        parser.error('--delay-tab-entry requires --tab-drop without --restored-tab-drop')
    if args.check_hd_highlight and not args.direct_desktop:
        parser.error('--check-hd-highlight requires --direct-desktop')
    if args.delay_window_crossing and (args.folder_row or args.tab_drop or args.restored_tab_drop
                                       or args.location_drop or args.favorite_drop or args.breadcrumb_drop
                                       or args.xwayland_incremental or (args.xwayland and not args.move)):
        parser.error('--delay-window-crossing requires a two-window Files test')
    if args.trace_x11_frames and not args.trace_x11_drop:
        parser.error('--trace-x11-frames requires --trace-x11-drop')
    if args.trace_x11_source and args.trace_x11_status != 'confirmed':
        parser.error('--trace-x11-source requires --trace-x11-status confirmed')
    if args.trace_x11_status and not args.trace_x11_drop:
        parser.error('--trace-x11-status requires --trace-x11-drop')
    if args.trace_x11_drop and (not args.xwayland or args.move):
        parser.error('--trace-x11-drop requires --xwayland without --move')
    if args.assert_x11_drag_icon and not (args.xwayland_source and args.folder_row):
        parser.error('--assert-x11-drag-icon requires --folder-row and --xwayland-source')
    if args.folder_row and (args.xwayland or args.xwayland_incremental):
        parser.error('--folder-row exercises a regular GTK source; use --xwayland-source for X11')
    if args.move and (args.folder_row or args.xwayland_source or args.xwayland_incremental):
        parser.error('--move uses a Files source; use --xwayland for an X11 comparison target')
    if args.tab_drop and args.restored_tab_drop:
        parser.error('choose whether to create or restore tabs')
    if args.hold_tab_probe and not args.restored_tab_drop:
        parser.error('--hold-tab-probe requires --restored-tab-drop')
    tab_drop = args.tab_drop or args.restored_tab_drop
    if tab_drop and (args.folder_row or args.move or args.xwayland or args.xwayland_incremental):
        parser.error('--tab-drop runs separately, with an optional --xwayland-source')
    if args.location_drop and (tab_drop or args.folder_row or args.move or args.xwayland or args.xwayland_incremental):
        parser.error('--location-drop runs separately, with an optional --xwayland-source')
    if args.breadcrumb_drop and (args.location_drop or tab_drop or args.folder_row or args.move
                                 or args.xwayland or args.xwayland_incremental):
        parser.error('--breadcrumb-drop runs separately, with an optional --xwayland-source')
    if args.favorite_drop and (args.location_drop or args.breadcrumb_drop or tab_drop or args.folder_row
                               or args.move or args.xwayland or args.xwayland_incremental):
        parser.error('--favorite-drop runs separately, with an optional --xwayland-source')
    xwayland_source = args.xwayland_source or args.xwayland_incremental
    xwayland = args.xwayland or xwayland_source
    session_root = ROOT
    flags = ['--with-x11' if xwayland else '--with-gtk']
    if args.direct_desktop:
        flags += ['--direct-desktop', '--remote-fixed-size']
    bundle = None
    launch = helpers.launch
    if args.installed_bundle:
        from releasectl import Releases

        store, bundle_name = args.installed_bundle
        releases = Releases(Path(store))
        session_root, bundle, launch = helpers.installed_launch(store, bundle_name)
        flags += ['--profile', bundle['profile']]
        spec = importlib.util.spec_from_file_location('release_validation', ROOT/'scripts/verify-release-bundle.py')
        release_validation = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(release_validation)
    else:
        flags += ['--profile', args.profile]
    base = verification_root(ROOT)/f'file-drag-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    source, external = home/'selection', home/'external'
    if args.breadcrumb_drop:
        project = home/'Project'
        actual = home/'Project data'
        actual.mkdir()
        project.symlink_to(actual)
        source = project/'Items'
    source.mkdir()
    external.mkdir()
    if args.location_drop:
        (home/'Downloads').mkdir()
        (home/'Linked documents').mkdir()
        (home/'Documents').symlink_to(home/'Linked documents')
    if args.favorite_drop:
        (home/'Saved target').mkdir()
        (home/'Saved data').mkdir()
        (home/'Saved shortcut').symlink_to(home/'Saved data')
    for folder, names in ((source, ['a #%.txt', os.fsdecode(b'b-\xff')]),
                          (external, ['外部.txt', os.fsdecode(b'drag-\xff')])):
        for name in names:
            (folder/name).write_bytes(b'isolated file drop\x00'+os.fsencode(name))
    if args.restored_tab_drop:
        from profile_record import write_private_json
        from session_profile import SessionProfile

        target, locked, missing = (home/name for name in ('Destination', 'Locked', 'Missing'))
        target.mkdir()
        locked.mkdir(mode=0o555)
        tabs = [application.tab_history(path) for path in (source, target, locked, missing)]
        profile = SessionProfile(base/'profile')
        try:
            write_private_json(profile.path/'state/files-tabs.json',
                               application.tab_record(application.tab_window(1, 0, *tabs)))
            write_private_json(profile.path/'state/applications.json',
                               dict(version=1, applications=[application.FILES_ID]))
        finally:
            profile.close()
    payload = ''.join(path.as_uri()+'\r\n' for path in sorted(external.iterdir()))
    x11_incremental = base/'xdnd-uri-list' if args.xwayland_incremental else None
    file_drag_env = ({'LUMA_GTK_FILE_DRAG_PATH': str(x11_incremental)} if x11_incremental
                     else {'LUMA_GTK_FILE_DRAG': payload})
    if not xwayland:
        file_drag_env['LUMA_GTK_REPORT_FILE_PRESSES'] = '1'
    if args.xwayland_source:
        file_drag_env['LUMA_COMPOSITOR_LOG'] = os.environ.get(
            'LUMA_COMPOSITOR_LOG', 'info,smithay::xwayland::xwm::xdnd_import=debug')
    if args.move and not xwayland:
        file_drag_env['LUMA_GTK_CHECK_ENTRY'] = '1'
    file_drag_env['LUMA_GTK_X11_STATUS'] = '1' if args.trace_x11_status else '0'
    if args.assert_x11_drag_icon:
        file_drag_env['LUMA_GTK_REPORT_DRAG_ICON'] = '1'
    probe_gate = None
    if args.hold_tab_probe or args.favorite_drop:
        probe_gate = base/'tab-probe-gate'
        probe_gate.mkdir()
        hook = probe_gate/'sitecustomize.py'
        hook.write_text('''import json
import os
from pathlib import Path
import sys
import time

if sys.argv[0].endswith('/files/scan.py'):
    original = getattr(os, ATTRIBUTE)
    root = Path(GATE)
    entered = False

    def stat(path, *args, **kwargs):
        global entered
        if not entered and str(path) == TARGET and (root/'arm').is_file():
            entered = True
            step = (root/'arm').read_text()
            ticks = Path('/proc/self/stat').read_text().rsplit(') ', 1)[1].split()[19]
            receipt = root/(step+'.tmp')
            receipt.write_text(json.dumps(dict(pid=os.getpid(), start_ticks=ticks)))
            receipt.replace(root/(step+'.json'))
            deadline = time.monotonic() + 20
            while not (root/('release-'+step)).is_file() and time.monotonic() < deadline:
                time.sleep(.01)
        return original(path, *args, **kwargs)

    setattr(os, ATTRIBUTE, stat)
'''.replace('GATE', repr(str(probe_gate)))
   .replace('TARGET', repr(str(home/('Saved target' if args.favorite_drop else 'Destination'))))
   .replace('ATTRIBUTE', repr('lstat' if args.favorite_drop else 'stat')))
        file_drag_env['PYTHONPATH'] = str(probe_gate)
    if bundle:
        file_drag_env.update(LUMA_ENV_ROOT='',
                             LUMA_QT_RUNTIME_PREFIX=str(session_root/'.local/qt-wayland'))
    extras = ('files/favorites.py','files/file_clipboard.py','files/tasks.py','files/file_queue.py',
              'tests/clients/gtk_probe.py','dependencies/smithay/source.json',
              'dependencies/smithay/0014-client-dnd-cancellation.patch',
              'dependencies/smithay/0015-xwayland-file-drag-export.patch',
              'dependencies/smithay/0016-xwayland-file-drag-import.patch')
    checks = ['scripts/validation_dock.py', 'scripts/validation_files.py', str(Path(__file__).relative_to(ROOT))]
    if args.direct_desktop:
        extras += ('remote/viewer.js', 'scripts/run-session.sh')
        checks += ['scripts/browser_fixture.py', 'scripts/display_lease.py', 'scripts/remote_measurement.py',
                   'scripts/verify-remote-input-integration.py', 'scripts/control_client.py', 'scripts/control_frames.py',
                   'scripts/releasectl.py']
        if bundle:
            checks.append('scripts/verify-release-bundle.py')
    if args.check_hd_highlight:
        extras += ('ui/tokens.json',)
    if args.assert_x11_drag_icon:
        checks.append('scripts/x11_test_client.py')
    hashes = application.sources(session_root, product_files=extras, checks=checks)
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    reference_before = [path_identity(path) for path in references]
    result = dict(passed=False,checks=[],source_sha256=hashes,xwayland=xwayland,
                  xwayland_source=xwayland_source, incremental=args.xwayland_incremental,
                  folder_row=args.folder_row, location_drop=args.location_drop, breadcrumb_drop=args.breadcrumb_drop,
                  favorite_drop=args.favorite_drop,
                  move=args.move, tab_drop=tab_drop, restored_tabs=args.restored_tab_drop,
                  input_mode=('Headless HD Chromium' if args.direct_desktop
                              else 'authenticated RFB' if args.remote_input else 'native XTEST'))
    if bundle:
        result['installed_bundle'] = dict(name=bundle_name, commit=bundle['commit'], profile=bundle['profile'])
        result['verifier_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        if args.direct_desktop:
            result['installed_bundle']['payload_sha256'] = bundle['payload']['sha256']
    if args.check_hd_highlight:
        tokens = json.loads((session_root/'ui/tokens.json').read_text())
        colors = [int(palette['focus'][1:], 16) for key in ('colors', 'highContrastColors')
                  for palette in tokens[key].values()]
        result['hd_highlight'] = dict(method='page-clip', observed=False, token_colors=colors)
    if args.delay_window_crossing:
        result['delayed_window'] = {}
    if args.delay_tab_entry:
        result['delayed_tab'] = {}
    if args.trace_x11_status:
        result['x11_status'] = dict(mode=args.trace_x11_status, releases=[])
        if args.trace_x11_source:
            result['x11_status'].update(source_mode=args.trace_x11_source, gestures=[])
    if probe_gate:
        result['private_probe_hook_sha256'] = hashlib.sha256(hook.read_bytes()).hexdigest()

    def record(name):
        result['checks'].append(dict(name=name,passed=True))
        print(name, flush=True)

    seal = check_installation_on_exit(result, releases, (session_root, bundle)) if bundle else nullcontext()
    try:
        with seal, launch(run, home, base/'profile', remote=args.remote_input, demo=False,
                          restore_apps=args.restored_tab_drop, extra_args=flags, extra_env=file_drag_env) as (_, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            if bundle:
                release_validation.verify_compositor(session, session_root, bundle)
            with ControlClient(session['runtime']) as control, drag_input(
                    args, run, session, session_root, bundle, control, result) as (desk, retire):
                def sample_frames():
                    collect_drag_frames(result['drag_frames'], control.request('metrics')['frame_trace'])

                def checkpoint(name):
                    record(name)
                    if args.trace_x11_frames:
                        sample_frames()

                try:
                    if args.trace_x11_frames:
                        result['drag_frames'] = {}
                        assert control.request('trace_frames', enabled=True)['status'] == 'accepted'
                    exercise(desk, source, external, checkpoint, xwayland, xwayland_source, x11_incremental,
                             args.folder_row, args.move, tab_drop, args.restored_tab_drop, probe_gate,
                             args.location_drop, args.breadcrumb_drop, args.favorite_drop, args.assert_x11_drag_icon,
                             args.trace_x11_drop, result.get('x11_status'), result.get('delayed_window'),
                             result.get('delayed_tab'), retire=retire, direct=args.direct_desktop,
                             highlight=result.get('hd_highlight'))
                    if args.direct_desktop:
                        assert 'retired_viewer' in result
                    if args.check_hd_highlight:
                        assert result['hd_highlight']['observed'], 'expected a new visible HD drop outline'
                        record('the same drop target gains two focus-colored borders in the browser')
                    if args.delay_window_crossing:
                        evidence = result['delayed_window']
                        assert evidence['crossed_ns'] < evidence['ready_ns']
                        record('two Files windows negotiate after the held pointer has stopped at the destination')
                    if bundle:
                        files_window = next(iter(application.windows(control, application.FILES)))
                        release_validation.verify_qt(files_window['pid'], session_root, 'files/main.py')
                        record('the live compositor and Files load the installed release and its sealed Qt runtime')
                except AssertionError as error:
                    if args.trace_x11_frames:
                        try:
                            sample_frames()
                        except Exception as diagnostic_error:
                            error.add_note(f'Could not read frame timings: {type(diagnostic_error).__name__}')
                    if args.trace_x11_source:
                        try:
                            # Inspect the original held press before the input lease is retired.
                            state = application.files_state(run)
                            metrics = control.request('metrics')
                            result['x11_status']['at_failure'] = dict(
                                observed_ns=time.monotonic_ns(), selected=len(state['selected_rows']),
                                ui={k: state['ui'].get(k) for k in ('fileDragActive', 'fileDropActive',
                                    'listingFocused', 'rootActive', 'nativeFocused', 'contentY', 'generation', 'fileDragCounts', 'pointerTrace')},
                                pointer={k: metrics.get(k) for k in ('pointer_window', 'pointer_grabbed',
                                    'pointer_buttons_pressed', 'pointer_internal_pressed_count',
                                    'file_drag_motion_pending', 'file_drag_outcome')})
                        except Exception as diagnostic_error:
                            error.add_note(f'Could not observe drag source: {type(diagnostic_error).__name__}')
                    raise
        assert application.sources(session_root, product_files=extras, checks=checks) == hashes
        assert [path_identity(path) for path in references] == reference_before
        record('isolated session stops and leaves the reference display intact')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result,indent=2)+'\n')
        print(base, flush=True)


if __name__=='__main__':
    main()
