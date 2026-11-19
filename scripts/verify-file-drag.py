#!/usr/bin/env python3
"""Drive real pointer file drags between Files and GTK in a private Luma session."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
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


def exercise(desk, source, external, record):
    run, control = desk.run, desk.control

    def files(slot=1):
        return application.files_state(run, slot)

    def gtk_state():
        return helpers.read(run/'gtk-state.json')

    def window(window_id):
        return next(w for w in desk.state()['windows'] if w['id'] == window_id)

    files_id = desk.open_app('Files', application.FILES)['id']
    application.expect_tabs(run, [source.parent], 0)
    gtk_id = wait(lambda: next((w['id'] for w in desk.state()['windows']
                               if w['title'] == 'Luma GTK Probe' and w['buffer']), None), 'GTK mapped')
    gtk_geometry = wait(lambda: helpers.read(run/'gtk-geometry.json') or None, 'actual GTK controls')
    for window_id, slot in ((files_id, 'left'), (gtk_id, 'right')):
        activate_window_menu(control, run, window_id, desk.send, operation='tile_'+slot)
        wait(lambda: window(window_id).get('tile') == slot and not window(window_id)['layout_pending'],
             'actual tiled app in '+slot)

    def activate(window_id):
        activate_window_menu(control, run, window_id, desk.send)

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

    def drag(src, dest, ready):
        desk.send('mousemove', *src, 'mousedown', 1)
        desk.send('sleep', .06, 'mousemove', src[0]+25, src[1])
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

    def incoming():
        activate(gtk_id)
        drag(gtk_point('file_drag_source'), list_point(), lambda: files()['ui']['fileDropActive'])

    incoming()
    desk.send('mouseup', 1)
    wait(lambda: any(b['state'] == 'completed' and b['counts'] == {'completed': 2} for b in files()['batches']),
         'dragging from GTK completes one two-file copy batch')
    for path in external.iterdir():
        assert (source/path.name).read_bytes() == path.read_bytes()
        assert (source/path.name).stat().st_ino != path.stat().st_ino
    record('a GTK file drop copies both original files through the real Files queue')

    original_batches = {b['id'] for b in files()['batches']}
    incoming()
    desk.send('key', 'Escape')
    wait(lambda: not files()['ui']['fileDropActive'], 'Escape cancels negotiated drag before pointer release')
    desk.send('mouseup', 1)
    assert {b['id'] for b in files()['batches']} == original_batches
    record('Escape over an accepted target cancels the drag without admitting a copy')

    if desk.remote:
        incoming()
        desk.remote.close(control)
        wait(lambda: not files()['ui']['fileDropActive'], 'retiring the RFB lease withdraws the accepted drag')
        assert {b['id'] for b in files()['batches']} == original_batches
        desk.remote = RemoteInput(desk.session, run, control)
        record('disconnect while the RFB button is held withdraws the offer and admits no copy')

    activate(files_id)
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
    activate(gtk_id)
    finished = gtk_state()['file_drags_finished']
    drag(gtk_point('file_drag_source'), list_point(), None)
    assert not files()['ui']['fileDropActive']
    desk.send('mouseup', 1)
    wait(lambda: gtk_state()['file_drags_finished'] > finished, 'the rejected GTK drag ends')
    assert {b['id'] for b in files()['batches']} == original_batches and not list(readonly.iterdir())
    record('a read-only Files directory refuses the offer and remains empty')

    activate(files_id)
    application.navigate(desk, source)
    application.expect_tabs(run, [source], 0)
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
    args = parser.parse_args()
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
    extras = ('files/file_clipboard.py','files/tasks.py','files/file_queue.py','scripts/validation_dock.py',
              'tests/clients/gtk_probe.py','dependencies/smithay/source.json',
              'dependencies/smithay/0014-client-dnd-cancellation.patch',str(Path(__file__).relative_to(ROOT)))
    hashes = application.sources() | {name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in extras}
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    reference_before = [path_identity(path) for path in references]
    result = dict(passed=False,checks=[],source_sha256=hashes,
                  input_mode='authenticated RFB' if args.remote_input else 'native XTEST')

    def record(name):
        result['checks'].append(dict(name=name,passed=True))
        print(name, flush=True)

    try:
        with helpers.launch(run, home, base/'profile', remote=args.remote_input, demo=False,
                            extra_args=('--with-gtk',), extra_env={'LUMA_GTK_FILE_DRAG': payload}) as (_, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                desk = helpers.Desktop(run, session, control, remote)
                try:
                    exercise(desk, source, external, record)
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
