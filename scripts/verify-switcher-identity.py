#!/usr/bin/env python3
"""Keep the same Notes window selected while the app catalog identifies it."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile

from control_client import ControlClient
from releasectl import Releases
from validation import path_identity, wait
from validation_dock import activate_window
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
NOTES = runpy.run_path(str(ROOT/'scripts/verify-notes-recovery.py'))
SESSION = NOTES['helpers']


def grouping_gate(directory):
    """Delay the private session's normal metadata update, leaving its input live."""
    hold = directory/'hold-grouping'
    (directory/'sitecustomize.py').write_text(f"""
from pathlib import Path
import sys

if (sys.argv[0].endswith('scripts/run-session.py')
        or (sys.argv[0].endswith('scripts/session_entry.py') and sys.argv[1:2] == ['scripts/run-session.py'])):
    from application_model import SessionApplications

    hold = Path({str(hold)!r})
    original_update = SessionApplications.update

    def update(self, control, **kwargs):
        if hold.exists():
            hold.with_suffix('.observed').touch()
            return control.state()['state']
        return original_update(self, control, **kwargs)

    SessionApplications.update = update
""")
    return hold


def exercise(desk, hold, result, record):
    def snapshot():
        return SESSION.read(desk.run/'shell-state.json')

    def state():
        return desk.state()

    def switcher():
        return state()['switcher']

    def active_window():
        return next((w['id'] for w in state()['windows'] if w['active'] and w['role']=='application'), None)

    def window(window_id):
        return next((w for w in state()['windows'] if w['id']==window_id and w['mapped'] and w['buffer']), None)

    def click(name):
        def geometry():
            ui = snapshot().get('switcher_ui', {})
            preview = switcher()
            if any(ui.get(k)!=preview[k] for k in ('active','generation','selected')):
                return None
            box = ui['buttons'][name]
            return box if box['enabled'] and box['visible'] else None

        box = wait(geometry, 'the rendered switcher button '+name)
        dock = next(w for w in state()['windows'] if w['shell_panel']=='dock' and w['visible'])
        desk.click(dock, box)

    def start(button):
        click(button)
        return wait(lambda: preview if (preview:=switcher())['active'] else None, 'the pointer opens the switcher')

    def select(preview, window_id):
        for _ in preview['entries']:
            selected = next(e for e in preview['entries'] if e['id']==preview['selected'])
            if selected['window']==window_id:
                return preview
            click('next')
            preview = wait(lambda: value if (value:=switcher())['selected']!=selected['id'] else None,
                           'Next updates the selected candidate')
        raise AssertionError(f'Window {window_id} is absent from the preview')

    def new_window(original, slot, existing):
        hold.with_suffix('.observed').unlink(missing_ok=True)
        hold.touch()
        wait(hold.with_suffix('.observed').exists, 'the session worker paused metadata publishing')
        NOTES['click_button'](desk, window(original), 'newNoteWindow', slot=slot)

        def created():
            return next((w for w in state()['windows'] if w['id'] not in existing and w['mapped'] and w['buffer']
                         and w['pid']==first['pid'] and w['app_id']==NOTES['APP'] and w['active']), None)

        new = wait(created, 'the new Notes window maps and takes focus')
        group = next(a for a in state()['applications'] if a['id']==new['application'])
        assert group['identity_source']=='window' and group['root_window_ids']==[new['id']], group

        def dock_presented():
            ui = snapshot().get('switcher_ui', {})
            scroll = ui.get('dock_scroll', {})
            return (any(button['application'] == group['id'] for button in ui.get('dock_buttons', []))
                    and not scroll.get('dragging') and not scroll.get('moving'))

        wait(dock_presented, 'the Dock presents and settles its layout for the new application entry')
        return new

    def publish(new, roots):
        hold.unlink()

        def grouped():
            current = state()
            group = next((a for a in current['applications'] if a['id']==canonical['id']), None)
            if group and set(group['root_window_ids'])==roots:
                result['last_grouped_preview'] = current['switcher']
                assert new['id'] in group['root_window_ids'] and group['identity_source']=='session_launch'
                return current['switcher']
            return None

        return wait(grouped, 'the authentic worker groups the same mapped window')

    def same_selection(before, after, target):
        assert (after['active'],after['generation'],after['selected'])==(True,before['generation'],before['selected']), after
        current, = [e for e in after['entries'] if e['id']==after['selected']]
        assert current['window']==target and current['application']==canonical['id'], current

    gtk = wait(lambda: desk.window('gtk_probe.py'), 'the unrelated GTK window is mapped')
    first = desk.open_app('Luma Notes', NOTES['APP'], desktop_id=NOTES['DESKTOP'])

    def bound():
        current = window(first['id'])
        return next((a for a in state()['applications'] if current and a['id']==current['application']
                     and a['desktop_id']==NOTES['DESKTOP']), None)

    canonical = wait(bound, 'the worker publishes the first Notes identity')
    second = new_window(first['id'], 1, {first['id']})
    activate_window(desk.control, desk.run, gtk['id'], desk.send)
    before = select(start('apps'),second['id'])
    result['application_before'] = before
    assert before['mode']=='applications' and active_window()==gtk['id']
    assert {first['id'],second['id']} <= {e['window'] for e in before['entries']}
    after = result['application_after'] = publish(second,{first['id'],second['id']})
    same_selection(before,after,second['id'])
    assert sum(e['application']==canonical['id'] for e in after['entries'])==1, after
    assert [e['id'] for e in after['entries']]==[e['id'] for e in before['entries'] if e['application']!=canonical['id']]
    record('publishing the Notes group preserves the selected app entry and removes only its duplicate')
    click('confirm')
    wait(lambda: not switcher()['active'] and active_window()==second['id'], 'confirmation activates the exact original second window')
    record('the retained app entry still confirms the original Notes window from GTK')

    third = new_window(second['id'], 2, {first['id'],second['id']})
    before = result['windows_before'] = start('windows')
    assert before['mode']=='windows' and [e['window'] for e in before['entries']]==[third['id']], before
    after = result['windows_after'] = publish(third,{first['id'],second['id'],third['id']})
    same_selection(before,after,third['id'])
    assert [e['window'] for e in after['entries']]==[third['id']], after
    click('cancel')
    wait(lambda: not switcher()['active'] and active_window()==third['id'], 'cancel preserves the original Notes focus')
    record('an open window round preserves its original candidate and focus through grouping')

    preview = select(start('windows'), first['id'])
    assert {e['window'] for e in preview['entries']}=={first['id'],second['id'],third['id']}, preview
    click('confirm')
    wait(lambda: not switcher()['active'] and active_window()==first['id'], 'the grouped switcher activates the first Notes window')
    NOTES['click_button'](desk, window(first['id']), 'noteEditor')
    desk.send('type', '--clearmodifiers', '--', 'First Notes window')
    NOTES['note_state'](desk.run, first, 'First Notes window', dirty=True)
    NOTES['note_state'](desk.run, third, '', slot=3)
    record('a new window round offers every grouped Notes window and edits only the chosen original')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE','NAME'))
    args = parser.parse_args()
    root = Path(tempfile.mkdtemp(prefix='switcher-identity-', dir=ROOT/'.local/verification'))
    print(root,flush=True)
    home, run, profile = root/'home',root/'live',root/'profile'
    home.mkdir(mode=0o700)
    hold = grouping_gate(root)
    refs = [Path('/tmp/.X11-unix/X1'),Path('/tmp/.X1-lock')]
    original_refs = [path_identity(path) for path in refs]
    result = dict(passed=False,remote_input=args.remote_input,checks=[])

    def record(name):
        result['checks'].append(name)
        print(name,flush=True)

    try:
        launcher,product = None,ROOT
        if args.installed_bundle:
            store,name = args.installed_bundle
            release = Releases(Path(store))
            product,result['bundle'] = release.validate(name)
            launcher = [sys.executable,'-B',str(ROOT/'scripts/releasectl.py'),'--store',str(release.store),
                        'launch','--bundle',name,'--']
        result['sources'] = {
            str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in
            (Path(__file__).resolve(),ROOT/'crates/luma-compositor/src/switcher.rs',ROOT/'scripts/application_model.py')
        }
        env = {'PYTHONPATH':os.pathsep.join((str(root),str(product/'scripts'))),'LUMA_VERIFY_NOTE_DIGEST':'1'}
        with SESSION.launch(run,home,profile,remote=args.remote_input,demo=False,
                            launcher=launcher,session_root=product,extra_env=env,
                            extra_args=('--profile','release','--with-gtk')) as (process,session):
            result['core'] = session['compositor_build']
            core = Path('/proc',str(session['compositor_pid']),'exe').resolve()
            if args.installed_bundle:
                assert core.is_relative_to(product)
                assert Path('/proc',str(session['shell_pid']),'cwd').resolve()==product
            result['running_core_sha256'] = hashlib.sha256(core.read_bytes()).hexdigest()
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session,run,control) if args.remote_input else None
                try:
                    exercise(SESSION.Desktop(run,session,control,remote),hold,result,record)
                finally:
                    hold.unlink(missing_ok=True)
                    if remote:
                        remote.close(control)
        assert process.returncode==0 and [path_identity(path) for path in refs]==original_refs
        record('the private session exits and leaves the reference display intact')
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (root/'result.json').write_text(json.dumps(result,indent=2)+'\n')


if __name__=='__main__':
    main()
