#!/usr/bin/env python3
"""Crash Core on both sides of a committed X11 document layout update."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import tempfile

from control_client import ControlClient
from validation import wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
EWMH = runpy.run_path(str(ROOT/'scripts/verify-x11-document-ewmh-recovery.py'))
DOCS, RECOVERY, HELPERS, Fixture = (EWMH[key] for key in ('DOCUMENTS', 'RECOVERY', 'HELPERS', 'Fixture'))
TITLE = 'X11 axis checkpoint'
HORIZONTAL = (True, False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    options, bundle = EWMH['session_options'](args.installed_bundle)
    base = Path(tempfile.mkdtemp(prefix='x11-axis-checkpoint-fault-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, profile = base/'home', base/'profile'
    home.mkdir(mode=0o700)
    file = home/'Sample.txt'
    file.write_text(TITLE+'\n', encoding='utf-8')
    state = profile/'state'
    fallback = state/'window-document-placements.json'
    axes = state/'window-x11-axis-placements.json'
    pending = state/'window-x11-axis-pending.json'
    result = dict(passed=False, checks=[], core_builds=[])
    if bundle:
        result['bundle_commit'] = bundle['commit']

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    def confirm_build(manifest):
        proc = Path(f"/proc/{manifest['compositor_pid']}/exe")
        digest = hashlib.sha256(proc.read_bytes()).hexdigest()
        assert manifest['compositor_build']['sha256'] == digest
        if bundle:
            assert proc.resolve() == options['session_root']/'target'/bundle['profile']/'luma-compositor'
        result['core_builds'].append(digest)

    def stored(control, status):
        return control.state()['state']['window_placement_storage']['status'] == status

    def fire(desk, fixture, fullscreen):
        window = fixture.window(TITLE)
        if window['fullscreen']:
            # The Dock can be absent from the fullscreen scene. Focus the
            # presented client with the real RFB pointer before sending F11.
            desk.click(window, dict(x=window['width']-40, y=window['height']-120, width=4, height=4))
            wait(lambda: (current := fixture.window(TITLE)) and current['active'],
                 'actual fullscreen document receives pointer focus')
        else:
            DOCS['window_action'](desk, window)
        desk.send('key', 'F11')
        fixture.applied(TITLE, HORIZONTAL, fullscreen)

    try:
        run = base/'before-fallback'
        with HELPERS.launch(run, home, profile, **options) as (process, manifest):
            confirm_build(manifest)
            DOCS['install_reader'](base, profile, 'x11', product=options['session_root'])
            with ControlClient(manifest['runtime']) as control:
                desk = HELPERS.Desktop(run, manifest, control)
                fixture = Fixture(control, manifest)
                files = desk.open_app('Files', RECOVERY.FILES)
                DOCS['open_document'](desk, files, file)
                def document():
                    items = DOCS['checkpoint'](state/'document-recovery.json')
                    return items[0] if len(items) == 1 else None
                key = wait(document, 'sole document checkpoint').fingerprint
                fixture.request_axis(TITLE, 'add', 'horizontal')
                horizontal_rect = fixture.applied(TITLE, HORIZONTAL)
                wait(lambda: (entry := DOCS['record_placement'](axes, key)) and not entry['layout']['fullscreen']
                     and stored(control, 'saved'), 'horizontal state durably checkpointed')
                original_fallback, original_axes = fallback.read_bytes(), axes.read_bytes()
                record('real X11 client starts from a saved horizontal layout')
                obstacle = state/'.window-document-placements.json.tmp'
                obstacle.mkdir()
                fire(desk, fixture, fullscreen=True)
                wait(lambda: stored(control, 'write_failed'), 'failed before replacing ordinary layout')
                assert fallback.read_bytes() == original_fallback
                result['first_failure'] = dict(previous_axes_preserved=axes.read_bytes() == original_axes,
                                               pending_exists=pending.is_file())
                RECOVERY.stop_core(process, manifest)
        obstacle.rmdir()

        run = base/'after-fallback'
        with HELPERS.launch(run, home, profile, remote=True, **options) as (process, manifest):
            confirm_build(manifest)
            with ControlClient(manifest['runtime']) as control:
                fixture = Fixture(control, manifest)
                first = wait(lambda: window if (window := fixture.window(TITLE))
                             and window.get('x11_document_root') and not window['layout_pending'] else None,
                             'the verified document finishes startup placement')
                result['first_reopened_axes'] = [first['maximized_horizontal'], first['maximized_vertical']]
                fixture.applied(TITLE, HORIZONTAL, rect=horizontal_rect)
                record('crash after failed fallback write restores the previously committed horizontal state')
                obstacle = state/'.window-x11-axis-placements.json.tmp'
                obstacle.mkdir()
                remote = RemoteInput(manifest, run, control)
                try:
                    desk = HELPERS.Desktop(run, manifest, control, remote)
                    fire(desk, fixture, fullscreen=True)
                    wait(lambda: stored(control, 'write_failed'), 'failed publishing the canonical axes')
                    value = DOCS['record_placement'](fallback, key)
                    assert value['layout'] == {'base':'floating', 'fullscreen':True}
                    assert axes.read_bytes() == original_axes
                    staged = json.loads(pending.read_text())
                    assert staged['axes'][0]['placement']['layout'] == {'base':'maximized_horizontal', 'fullscreen':True}
                    record('second failure leaves the new fallback and pending axes, with the canonical axes intact')
                finally:
                    remote.close(control)
                RECOVERY.stop_core(process, manifest)
        obstacle.rmdir()

        run = base/'recovered'
        with HELPERS.launch(run, home, profile, remote=True, **options) as (_, manifest):
            confirm_build(manifest)
            with ControlClient(manifest['runtime']) as control:
                fixture = Fixture(control, manifest)
                fixture.applied(TITLE, HORIZONTAL, fullscreen=True)
                record('restart pairs the committed fullscreen fallback with its pending horizontal state before input')
                remote = RemoteInput(manifest, run, control)
                try:
                    desk = HELPERS.Desktop(run, manifest, control, remote)
                    fire(desk, fixture, fullscreen=False)
                    fixture.applied(TITLE, HORIZONTAL, rect=horizontal_rect)
                    wait(lambda: stored(control, 'saved') and not pending.exists(), 'a new write finishes the recovered intent')
                    assert fallback.read_bytes() == original_fallback and axes.read_bytes() == original_axes
                    record('next RFB layout edit settles the pending write and saves the original horizontal layout')
                finally:
                    remote.close(control)
        assert len(set(result['core_builds'])) == 1
        result['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
