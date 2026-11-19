#!/usr/bin/env python3
"""Drive real pointer file drags between Files and GTK in a private Luma session."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import time

from control_client import ControlClient
from validation import path_identity, wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('application_validation', ROOT/'scripts/verify-application-recovery.py')
application = importlib.util.module_from_spec(spec)
spec.loader.exec_module(application)
helpers = application.helpers


def exercise(desk, source, external, record, xwayland=False, xwayland_source=False, x11_incremental=None):
    run, control = desk.run, desk.control

    def files(slot=1):
        return application.files_state(run, slot)

    def gtk_state():
        return helpers.read(run/('x11-state.json' if xwayland else 'gtk-state.json'))

    def window(window_id):
        return next(w for w in desk.state()['windows'] if w['id'] == window_id)

    files_id = desk.open_app('Files', application.FILES)['id']
    application.expect_tabs(run, [source.parent], 0)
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

    def drag(src, dest, ready, started=None):
        desk.send('mousemove', *src, 'mousedown', 1)
        desk.send('sleep', .06, 'mousemove', src[0]+25, src[1])
        if started:
            wait(started, 'actual GTK source starts its drag before crossing')
        desk.send('sleep', .1, 'mousemove', *dest)
        desk.send('sleep', .08, 'mousemove', dest[0]+2, dest[1])
        if ready:
            wait(ready, 'actual destination accepts the file drag')

    activate(files_id)
    application.navigate(desk, source)
    application.expect_tabs(run, [source], 0)
    desk.send('key', 'ctrl+a')
    wait(lambda: len(files()['selected_rows']) == 2, 'both original Files rows selected')
    generation = control.request('metrics')['clipboard_generation']
    drag(list_point(24), gtk_point('file_drop_target'), lambda: gtk_state().get('file_drop_active'))
    desk.send('mouseup', 1)
    wait(lambda: gtk_state().get('file_drops') == 1, 'real GTK receives the dropped URI list')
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
        drag(list_point(24), gtk_point('file_drop_target'), lambda: gtk_state().get('file_drop_active'))
        desk.send('mouseup', 1)
        wait(lambda: gtk_state()['file_drops'] == 2, 'a later XDND drop completes')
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
        drag(list_point(24), gtk_point('file_drop_target'), lambda: gtk_state().get('file_drop_active'))
        desk.send('mouseup', 1)
        wait(lambda: gtk_state()['file_drops'] == 3, 'GTK receives the completed INCR transfer')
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
             lambda: gtk_state()['file_drags_started'] > started)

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
    drag(list_point(24), target_point, lambda: files(2)['ui']['fileDropActive'])
    first.rename(source.parent/'moved-original.txt')
    first.write_bytes(b'replacement created during the active drag')
    desk.send('mouseup', 1)
    wait(lambda: 'selected item changed' in files(2).get('task_message', ''), 'same-process drag rejects a later replacement')
    assert not list(target.iterdir()) and (source.parent/'moved-original.txt').is_file()
    record('two Files windows preserve the offered file identity and reject a replacement during the drag')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    backend = parser.add_mutually_exclusive_group()
    backend.add_argument('--xwayland', action='store_true', help='exercise Files to XWayland GTK copy drags')
    backend.add_argument('--xwayland-source', action='store_true', help='exercise XWayland GTK to Files copy drags')
    backend.add_argument('--xwayland-incremental', action='store_true', help='exercise large X11 source transfers into Files')
    args = parser.parse_args()
    xwayland_source = args.xwayland_source or args.xwayland_incremental
    xwayland = args.xwayland or xwayland_source
    base = ROOT/'.local/verification'/f'file-drag-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    source, external = home/'selection', home/'external'
    source.mkdir()
    external.mkdir()
    for folder, names in ((source, ['a #%.txt', os.fsdecode(b'b-\xff')]),
                          (external, ['外部.txt', os.fsdecode(b'drag-\xff')])):
        for name in names:
            (folder/name).write_bytes(b'isolated file drop\x00'+os.fsencode(name))
    payload = ''.join(path.as_uri()+'\r\n' for path in sorted(external.iterdir()))
    x11_incremental = base/'xdnd-uri-list' if args.xwayland_incremental else None
    file_drag_env = ({'LUMA_GTK_FILE_DRAG_PATH': str(x11_incremental)} if x11_incremental
                     else {'LUMA_GTK_FILE_DRAG': payload})
    extras = ('files/file_clipboard.py','files/tasks.py','files/file_queue.py','scripts/validation_dock.py',
              'tests/clients/gtk_probe.py','dependencies/smithay/source.json',
              'dependencies/smithay/0014-client-dnd-cancellation.patch',
              'dependencies/smithay/0015-xwayland-file-drag-export.patch',
              'dependencies/smithay/0016-xwayland-file-drag-import.patch',str(Path(__file__).relative_to(ROOT)))
    hashes = application.sources() | {name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in extras}
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    reference_before = [path_identity(path) for path in references]
    result = dict(passed=False,checks=[],source_sha256=hashes,xwayland=xwayland,
                  xwayland_source=xwayland_source, incremental=args.xwayland_incremental,
                  input_mode='authenticated RFB' if args.remote_input else 'native XTEST')

    def record(name):
        result['checks'].append(dict(name=name,passed=True))
        print(name, flush=True)

    try:
        with helpers.launch(run, home, base/'profile', remote=args.remote_input, demo=False,
                            extra_args=('--with-x11' if xwayland else '--with-gtk',),
                            extra_env=file_drag_env) as (_, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                desk = helpers.Desktop(run, session, control, remote)
                try:
                    exercise(desk, source, external, record, xwayland, xwayland_source, x11_incremental)
                finally:
                    if desk.remote:
                        desk.remote.close(control)
        assert [path_identity(path) for path in references] == reference_before
        record('isolated session stops and leaves the reference display intact')
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result,indent=2)+'\n')
        print(base, flush=True)


if __name__=='__main__':
    main()
