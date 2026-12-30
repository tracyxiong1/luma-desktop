#!/usr/bin/env python3
"""Actual Files UI and temporary files, through original Launcher/worker input."""
import argparse
from contextlib import ExitStack
import array
import fcntl
import hashlib
import json
import os
from pathlib import Path
import runpy
import signal
import shutil
import socket
import statistics
import subprocess
import sys
import termios
import time
import traceback
from urllib.parse import unquote_to_bytes, urlsplit
from uuid import uuid4

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from desktop_catalog import read_entry
from validation import (path_identity, pin_paths, verification_path, verification_root,
                        verifier_session_env, wait, x11_display_paths)
from validation_dock import activate_window_menu
from validation_files import invoke_file_action
from validation_remote import RemoteInput, _transport
from validation_shell_supervision import presented_shell

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--with-ime', action='store_true', help='start the session with Fcitx enabled')
    parser.add_argument('--held-read', action='store_true')
    parser.add_argument('--large-directory', action='store_true')
    parser.add_argument('--directory-size', type=int, default=2500, help='number of entries for --large-directory')
    parser.add_argument('--sort-trials', type=int, default=1, help='sort reversals to measure with --large-directory')
    parser.add_argument('--scan-stability', action='store_true', help='verify file row identity across real directory scans')
    parser.add_argument('--path-replacement', action='store_true', help='verify a watched folder path can change target and recover')
    parser.add_argument('--link-target-refresh', action='store_true', help='verify a listed symlink follows external target changes')
    parser.add_argument('--hardlink-refresh', action='store_true',
                        help='verify changes through another name update the listed hard link')
    parser.add_argument('--permission-recovery', action='store_true', help='verify an open or initially blocked path recovers when access returns')
    parser.add_argument('--history-selection', action='store_true', help='verify selection and focus across directory history')
    parser.add_argument('--list-navigation', action='store_true', help='verify keyboard paging and file selection')
    parser.add_argument('--parent-selection', action='store_true', help='verify Up reveals the folder just visited')
    parser.add_argument('--address-path', action='store_true', help='verify address drafts and literal paths')
    parser.add_argument('--rename-draft', action='store_true', help='verify the Rename editor and raw filename handling')
    parser.add_argument('--publication-replacement', action='store_true',
                        help='verify recovery when another inode takes the name immediately after Rename')
    parser.add_argument('--undo-source-race', action='store_true',
                        help='verify Undo can retry after the result is replaced while the worker records its intent')
    parser.add_argument('--preview-neighbors', action='store_true', help='verify Quick Preview follows its file across listing changes')
    parser.add_argument('--preview-link-target', action='store_true', help='verify live text and invalidated image previews for external symlink targets')
    parser.add_argument('--filename-jump', action='store_true', help='verify keyboard filename prefix navigation')
    parser.add_argument('--favorites', action='store_true', help='verify the sidebar and profile-persisted folder favorites')
    parser.add_argument('--favorite-menu', action='store_true', help='add and remove folders through the real row menu')
    parser.add_argument('--new-folder', action='store_true', help='create and undo folders through the Files dialog and queue')
    parser.add_argument('--context-menu', action='store_true', help='exercise row and background menus with real input')
    parser.add_argument('--context-menu-resize', action='store_true', help='shrink and scroll an open Files row menu')
    parser.add_argument('--duplicate', action='store_true', help='duplicate selected files and folders through real input')
    parser.add_argument('--properties', action='store_true', help='inspect live file properties with keyboard and pointer')
    parser.add_argument('--batch-rename', action='store_true', help='preview, rename and undo real selected items')
    parser.add_argument('--folder-new-tab', action='store_true', help='open a directory from its real row menu in a new tab')
    parser.add_argument('--folder-new-window', action='store_true', help='open a directory from its real row menu in a new window')
    parser.add_argument('--copy-location', action='store_true', help='paste Files path and URL text into the real Notes editor')
    parser.add_argument('--breadcrumb-focus', action='store_true', help='verify keyboard focus reveals clipped path buttons')
    parser.add_argument('--breadcrumb-wheel', action='store_true', help='verify a wheel can reach clipped path buttons')
    parser.add_argument('--tab-accessibility', action='store_true', help='verify keyboard and AT-SPI across sixteen Files tabs')
    parser.add_argument('--tab-context', action='store_true', help='close tabs through their real menus and reopen them')
    parser.add_argument('--tab-search', action='store_true', help='search the open folder tabs and activate an actual matching path')
    parser.add_argument('--recovery', action='store_true')
    parser.add_argument('--contrast', action='store_true', help='exercise high contrast during Files recovery')
    parser.add_argument('--accent', action='store_true', help='exercise the chosen accent on a real Files row')
    parser.add_argument('--close-error', action='store_true')
    parser.add_argument('--tasks', action='store_true')
    parser.add_argument('--startup-history', action='store_true',
                        help='hold the initial journal read while inspecting the first Files window')
    parser.add_argument('--tasks-narrow', action='store_true')
    parser.add_argument('--task-recovery', action='store_true')
    parser.add_argument('--task-review-reader', action='store_true',
                        help='verify read-only task dialogs preserve the current directory scan')
    parser.add_argument('--task-history-pagination', action='store_true',
                        help='recover an interrupted task after more than 100 later receipts')
    parser.add_argument('--orca-runtime', type=Path, help='verify spoken Files tabs, PDF search or file task feedback')
    parser.add_argument('--standard-task-announcements', action='store_true',
                        help='require the reader to consume the standard AT-SPI Announcement signal')
    parser.add_argument('--batch-tasks', action='store_true')
    parser.add_argument('--batch-status', action='store_true', help='verify accessible multi-file task outcomes')
    parser.add_argument('--batch-keyboard-caret', action='store_true',
                        help='verify caret events and batch outcomes while typing the destination with real keys')
    retries = parser.add_mutually_exclusive_group()
    retries.add_argument('--retry-file-item', action='store_true', help='retry one failed item through Queue Details')
    retries.add_argument('--retry-destination-race', action='store_true',
                         help='retry a Copy rejected when the destination appeared just before publication')
    parser.add_argument('--target-parent-race', action='store_true',
                        help='keep the original file when a queued Move finds its destination folder replaced')
    parser.add_argument('--relocated-publication-recovery', action='store_true',
                        help='recover an actual Move after its destination folder is renamed during publication')
    parser.add_argument('--undo-file-batch', action='store_true', help='undo completed items through Queue')
    parser.add_argument('--compact-queue', action='store_true', help='exercise Queue on a 320-pixel primary output')
    parser.add_argument('--preview', action='store_true')
    parser.add_argument('--preview-keyboard', action='store_true', help='verify keyboard and AT-SPI in Quick Preview')
    parser.add_argument('--preview-navigation', action='store_true', help='verify keyboard zoom and panning in Quick Preview')
    parser.add_argument('--preview-anchor', action='store_true', help='verify the preview retains its reading position across zoom and resize')
    parser.add_argument('--preview-wheel', action='store_true', help='verify pointer-anchored Ctrl+wheel zoom in image and PDF previews')
    parser.add_argument('--preview-pan', action='store_true', help='verify left-button drag panning in image and PDF previews')
    parser.add_argument('--preview-pdf-rotate', action='store_true', help='verify PDF view rotation and rotated search highlights')
    parser.add_argument('--preview-pdf-fit', action='store_true', help='verify explicit page and width fit in a regular PDF preview')
    parser.add_argument('--preview-pdf-outline', action='store_true', help='verify the PDF contents panel and worker lifecycle')
    parser.add_argument('--preview-pdf-ocr', action='store_true', help='verify explicit offline OCR of a scanned PDF page')
    parser.add_argument('--preview-page-jump', action='store_true', help='verify direct PDF page entry through keyboard and AT-SPI')
    parser.add_argument('--preview-find', action='store_true', help='verify in-document PDF search and painted match highlights')
    parser.add_argument('--preview-text-find', action='store_true', help='verify in-document text search and selection')
    parser.add_argument('--preview-password', action='store_true', help='verify unlocking a protected PDF and clearing its password')
    parser.add_argument('--preview-pdf-target', action='store_true', help='verify paging and zoom keep the original PDF target')
    parser.add_argument('--preview-animation', action='store_true', help='verify GIF and WebP preview playback and cancellation')
    parser.add_argument('--preview-burst', action='store_true', help='switch rapidly between text, image and PDF previews')
    parser.add_argument('--standard-find-announcements', action='store_true',
                        help='require the PDF search reader to receive the standard AT-SPI Announcement signal')
    parser.add_argument('--preview-layout', action='store_true', help='verify Quick Preview stays within the client during output changes')
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'),
                        help='verify the installed product and its sealed runtime')
    args = parser.parse_args()
    if args.task_history_pagination and not (args.tasks and args.task_recovery):
        parser.error('--task-history-pagination requires --tasks and --task-recovery')
    args.preview_find = args.preview_find or args.preview_password or args.preview_pdf_rotate
    args.preview_pdf_outline = args.preview_pdf_outline or args.preview_pdf_ocr
    if args.directory_size < 2 or args.sort_trials < 1:
        parser.error('--directory-size requires at least two entries and --sort-trials a positive count')
    if not args.large_directory and (args.directory_size != 2500 or args.sort_trials != 1):
        parser.error('--directory-size and --sort-trials require --large-directory')
    if args.orca_runtime and not (args.tab_accessibility or args.preview_find or args.batch_status
                                  or (args.tasks and args.task_recovery)):
        parser.error('--orca-runtime requires --tab-accessibility, --preview-find, --batch-status, or --tasks and --task-recovery')
    if args.standard_find_announcements and not (args.preview_find and args.orca_runtime):
        parser.error('--standard-find-announcements requires --preview-find and --orca-runtime')
    if args.standard_task_announcements and not args.orca_runtime:
        parser.error('--standard-task-announcements requires --orca-runtime')
    if args.batch_keyboard_caret and not args.batch_status:
        parser.error('--batch-keyboard-caret requires --batch-status')
    if args.compact_queue and not (args.retry_file_item or args.undo_file_batch):
        parser.error('--compact-queue requires --retry-file-item or --undo-file-batch')
    args.tasks = args.tasks or args.batch_status
    args.preview_page_jump = args.preview_page_jump or args.preview_find
    args.preview_navigation = args.preview_navigation or args.preview_anchor
    args.preview_layout = args.preview_layout or args.preview_anchor or args.preview_page_jump or args.preview_pdf_fit or args.preview_pdf_outline
    args.preview_keyboard = (args.preview_keyboard or args.preview_navigation or args.preview_page_jump
                             or args.preview_text_find or args.preview_pdf_fit or args.preview_pdf_outline)
    args.preview = (args.preview or args.preview_keyboard or args.preview_layout or args.preview_animation or args.preview_wheel or args.preview_pan
                    or args.preview_burst or args.preview_pdf_target)
    args.batch_tasks = args.batch_tasks or args.batch_status
    args.breadcrumb_focus = args.breadcrumb_focus or args.breadcrumb_wheel
    task_speech = bool(args.orca_runtime and args.task_recovery)
    args.recovery = args.recovery or args.contrast or args.accent
    product_root = ROOT
    bundle = None
    launch = [str(ROOT/'scripts/run-session.sh'), '--profile', args.profile]
    if args.installed_bundle:
        from releasectl import Releases

        store, bundle_name = args.installed_bundle
        releases = Releases(Path(store))
        product_root, bundle = releases.validate(bundle_name)
        release_checks = runpy.run_path(str(ROOT/'scripts/verify-release-bundle.py'))
        launch = [sys.executable, str(ROOT/'scripts/releasectl.py'), '--store', str(releases.store),
                  'launch', '--bundle', bundle_name, '--']
    run = verification_root(ROOT)/f'files-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    sources = [product_root/Path(__file__).relative_to(ROOT), *sorted((product_root/'files').glob('*.*')), *sorted((product_root/'settings').glob('*.*')),
        *sorted((product_root/'shell').glob('*.py')), *sorted((product_root/'shell').glob('*.qml')), product_root/'ui/tokens.json', product_root/'dependencies/fonts/source.json',
        *sorted((product_root/'ui/Luma').glob('*')),
        *[product_root/'scripts'/name for name in ('appearance.py', 'appearance_preferences.py', 'typography.py', 'font_profile.py', 'qt_runtime.py',
          'run-session.py', 'application_model.py', 'application_service.py', 'application_content.py',
          'application_exec_gate.py', 'application_journal.py', 'desktop_catalog.py',
          'validation_remote.py', 'validation_dock.py', 'validation_shell_supervision.py', 'profile_record.py', 'preview_runtime.py',
          'preview_fixtures.py', 'pdf_search_extract.py', 'raster_image.py', 'control_client.py', 'output_observer.py', 'capture.py')]]
    sources.extend((product_root/'dependencies/preview/source.json', product_root/'tests/clients/atspi_probe.py'))
    if args.preview_password:
        sources.append(product_root/'tests/fixtures/preview-protected.pdf')
    if args.orca_runtime:
        sources.append(product_root/'scripts/validation_orca.py')
    qt_inputs = runpy.run_path(str(product_root/'scripts/qt_runtime.py'))['BUILD_INPUTS']
    sources=list(dict.fromkeys([*sources,*(product_root/name for name in qt_inputs),*sorted((product_root/'crates/luma-compositor/src').rglob('*.rs'))]))
    for name in ('filename_jump.py', 'file_locations.py', 'atspi_announcements.py'):
        path = product_root/'scripts'/name
        if path.is_file():
            sources.append(path)
    digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
    result = dict(scope='real Files browsing via original Launcher/worker with private fixture filesystem',
        remote=args.remote_input, favorites=args.favorites, new_folder=args.new_folder, context_menu=args.context_menu,
        copy_location=args.copy_location, duplicate=args.duplicate, properties=args.properties,
        batch_rename=args.batch_rename,
        gpu_validation=False,
        checks=[], sources={str(p.relative_to(product_root)):digest(p)for p in sources},
        held_read=args.held_read,large_directory=args.large_directory,recovery=args.recovery,contrast=args.contrast,accent=args.accent,close_error=args.close_error,
        references=_transport.reference_processes())
    if bundle:
        result['installed_bundle'] = dict(name=bundle_name, commit=bundle['commit'], profile=bundle['profile'])
        result['verifier_sha256'] = digest(Path(__file__))
    process = session = remote = fixture = app_pid = actor = speech = orca = None
    display_pins = ExitStack()
    display_paths = {}
    readers = {};preview_workers = {}
    def read(name):
        path=run/name
        return json.loads(path.read_text())if path.exists()else{}
    def record(name, **values):
        result['checks'].append(dict(name=name, passed=True, **values))
        print(name, flush=True)
    try:
        flags=['--with-remote']if args.remote_input else['--max-output-size','3200x2400']
        if args.with_ime:
            flags.append('--with-ime')
        if args.compact_queue:
            flags.extend(('--with-virtual-dual-output', '--virtual-secondary-scale', '1.25'))
        environment = (dict(os.environ, QT_LINUX_ACCESSIBILITY_ALWAYS_ON='1')
                       if args.orca_runtime or args.scan_stability or args.batch_status or args.breadcrumb_focus
                       or args.preview_keyboard or args.preview_animation or args.new_folder or args.context_menu
                       or args.tab_accessibility or args.folder_new_tab or args.favorites or args.properties else None)
        process=subprocess.Popen([*launch,'--with-demo',*flags,'--output-dir',str(run)], env=verifier_session_env(environment),
            stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
        def ready():
            if process.poll()is not None:raise RuntimeError(process.communicate())
            return read('session.json')
        session=wait(ready,'owned private session',40)
        display_paths = display_pins.enter_context(pin_paths(x11_display_paths(session['display'])))
        result['core'],result['qt']=session['compositor_build'],session['qt_build']
        if bundle:
            release_checks['verify_compositor'](session, product_root, bundle)
        fixture=run/'fixture';fixture.mkdir()
        for name in ('Alpha','Empty','Locked','Readonly','Line\nbreak'): (fixture/name).mkdir()
        (fixture/'Alpha/note.txt').write_text('inside\n')
        (fixture/'Line\nbreak/inside.txt').write_text('line break folder')
        (fixture/'Readonly/read.txt').write_text('readable\n')
        (fixture/'Locked/private.txt').write_text('private fixture')
        (fixture/'Protected link').symlink_to(fixture/'Locked/private.txt')
        (fixture/'a.txt').write_text('abc')
        (fixture/'b.bin').write_bytes(b'x'*2048)
        (fixture/'中文.txt').write_text('中文')
        (fixture/'<b>literal.txt').write_text('literal filename')
        (fixture/'.hidden.txt').write_text('hidden')
        (fixture/'Folder link').symlink_to(fixture/'Alpha')
        (fixture/'Broken link').symlink_to(fixture/'absent')
        raw = os.fsencode(fixture)+b'/raw-\xff'
        os.mkdir(raw)
        fd=os.open(raw+b'/inside.txt',os.O_WRONLY|os.O_CREAT,0o600);os.write(fd,b'raw name child');os.close(fd)
        (fixture/'Locked').chmod(0)
        (fixture/'Readonly').chmod(0o555)
        if args.large_directory:
            (fixture/'Many').mkdir()
            for index in range(args.directory_size):(fixture/'Many'/f'item-{index:04d}.txt').write_text(str(index))
        reader_gates = {}
        if args.held_read or args.favorites:
            gate = run/'reader-gate'
            gate.mkdir()
        if args.held_read:
            (fixture/'Held').mkdir()
            (fixture/'Held/original.txt').write_text('original reader')
            reader_gates[str(fixture/'Held')] = str(gate)
            (gate/'arm').touch()
        if args.favorites:
            favorite_gate = run/'favorite-reader-gate'
            favorite_gate.mkdir()
            reader_gates[str(fixture)] = str(favorite_gate)
        if reader_gates:
            module = gate/'sitecustomize.py'
            module.write_text('''import json, os, sys, time
from pathlib import Path
if sys.argv[0].endswith('/files/scan.py'):
    _original = os.scandir
    _gates = GATES
    _scanned = set()

    def _scan(path):
        if name := _gates.get(str(path)):
            gate = Path(name)
            # Polling watchers revisit scandir in the loaded reader. Only hold
            # the initial scan of a new reader, never its change detection.
            if name in _scanned:
                return _original(path)
            _scanned.add(name)
            if not (gate/'arm').exists():
                return _original(path)
            try:
                fd = os.open(gate/'claimed', os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
                ticks = Path('/proc/self/stat').read_text().rsplit(') ', 1)[1].split()[19]
                signal = gate/'holding.json'
                signal.write_text(json.dumps(dict(pid=os.getpid(), start_ticks=ticks, path=str(path))))
                signal.replace(gate/'held.json')
                deadline = time.monotonic() + 30
                while not (gate/'release').exists() and time.monotonic() < deadline:
                    time.sleep(.01)
        return _original(path)

    os.scandir = _scan
'''.replace('GATES', repr(reader_gates)))
            result['private_sources']={verification_path(ROOT, module):digest(module)}
        task_gate_needed = (args.startup_history or args.task_recovery or args.batch_tasks or args.retry_destination_race
                            or args.rename_draft or args.publication_replacement or args.undo_source_race
                            or args.target_parent_race or args.relocated_publication_recovery or args.new_folder)
        if args.task_recovery or args.batch_tasks:
            assert args.tasks, '--task-recovery and --batch-tasks require --tasks'
        if task_gate_needed:
            if not reader_gates:
                gate=run/'task-gate';gate.mkdir();module=gate/'sitecustomize.py';module.write_text('')
            task_gate=run/'task-gate-control';task_gate.mkdir()
            module.write_text(module.read_text()+"""
import builtins,ctypes,signal,json,os,sys
from pathlib import Path
if sys.argv[0].endswith('/files/task_worker.py'):
    _cdll=ctypes.CDLL
    _task_gate=Path(TASK_GATE)
    def _hold(**paths):
        ticks=Path('/proc/self/stat').read_text().rsplit(') ',1)[1].split()[19]
        info=dict(pid=os.getpid(),parent=os.getppid(),start_ticks=ticks,**paths)
        _held=_task_gate/'holding.json'
        _held.write_text(json.dumps(info))
        _held.replace(_task_gate/'held.json')
        os.kill(os.getpid(),signal.SIGSTOP)
    def _load(*args,**kwargs):
        library=_cdll(*args,**kwargs)
        native=library.renameat2
        def _rename(*values):
            destination = Path(os.fsdecode(values[3]))
            if not destination.is_absolute():
                destination = Path(os.readlink('/proc/self/fd/' + str(values[2]))) / destination
            race = _task_gate/'occupy-destination'
            if race.is_file() and destination == Path(race.read_text()):
                race.unlink()
                with destination.open('xb') as occupant:
                    occupant.write(b'other writer')
            relocate = _task_gate/'relocate-destination'
            if relocate.is_file():
                plan = json.loads(relocate.read_text())
                if destination == Path(plan['destination']):
                    relocate.unlink()
                    destination.parent.rename(plan['retained'])
                    destination.parent.mkdir()
                    (destination.parent/'other.txt').write_text('unchanged')
            result=native(*values)
            if result==0 and (_task_gate/'arm').exists():
                source = Path(os.fsdecode(values[1]))
                if not source.is_absolute():
                    source = Path(os.readlink('/proc/self/fd/' + str(values[0]))) / source
                _hold(source=str(source),destination=str(destination))
            return result
        library.renameat2=_rename
        return library
    ctypes.CDLL=_load
    _replace=os.replace
    def _replace_receipt(source,target,*args,**kwargs):
        result=_replace(source,target,*args,**kwargs)
        path=Path(os.fsdecode(target))
        arm=_task_gate/'arm-undo'
        parent=_task_gate/'arm-parent'
        if (arm.is_file() or parent.is_file()) and path.parent.name=='file-tasks' and path.suffix=='.json':
            receipt=json.loads(path.read_text())
            steps=receipt.get('mutations',[])
            if (arm.is_file() and receipt.get('state')=='undoing' and len(steps)>receipt['undo_start']
                    and steps[-1]['state']=='prepared'):
                arm.unlink()
                _hold(source=steps[-1]['source'],destination=steps[-1]['destination'])
            if (parent.is_file() and receipt.get('state')=='committing' and steps
                    and steps[-1]['state']=='prepared' and steps[-1]['destination']==parent.read_text()):
                parent.unlink()
                _hold(source=steps[-1]['source'],destination=steps[-1]['destination'])
        return result
    os.replace=_replace_receipt
    _open=builtins.open
    def _open_payload(file,mode='r',*args,**kwargs):
        if mode=='xb' and (_task_gate/'arm-copy').exists():
            path=Path(file)
            if path.name=='payload' and path.parent.name.startswith('.luma-task-'):
                _hold(stage=str(path.parent.resolve()))
        return _open(file,mode,*args,**kwargs)
    builtins.open=_open_payload
""".replace('TASK_GATE',repr(str(task_gate))))
            result.setdefault('private_sources',{})[verification_path(ROOT, module)]=digest(module)
        if args.preview:
            from preview_fixtures import PDF_SCAN_TEXT, animated, bookmarked_pdf, create, pdf_page_text_fixture
            preview_folder=fixture/'Preview'
            preview_expected=create(preview_folder, third_page=args.preview_page_jump, search_text=args.preview_find,
                                    protected=args.preview_password)
            pdf_pages = 3 if args.preview_page_jump else 2
            (preview_folder/'11-held.txt').write_text('Actual held preview read')
            (preview_folder/'12-after.txt').write_text('Current selection after held read')
            (preview_folder/'13-late.txt').write_text('Completed old response must stay old')
            (preview_folder/'14-after-late.txt').write_text('Current selection after completed old response')
            held_targets = [str(preview_folder/name) for name in ('03-pages.pdf', '11-held.txt')]
            if args.preview_burst:
                burst_folder = preview_folder/'Rapid'
                burst_folder.mkdir()
                burst_names = ['00-first.txt']
                (burst_folder/burst_names[0]).write_text('This reader is cancelled before the burst.')
                held_targets.append(str(burst_folder/burst_names[0]))
                burst_sources = ('02-image.png', '03-pages.pdf', '01-text.txt')
                for index in range(1, 24):
                    source = preview_folder/burst_sources[(index - 1) % len(burst_sources)]
                    name = f'{index:02d}{source.suffix}'
                    shutil.copyfile(source, burst_folder/name)
                    burst_names.append(name)
                burst_names.append('24-last.txt')
                burst_final_text = 'Only the final selected file belongs in the preview.'
                (burst_folder/burst_names[-1]).write_text(burst_final_text)
                burst_hashes = {name: digest(burst_folder/name) for name in burst_names}
            if args.preview_text_find:
                filler = '正文预览 keeps its original line breaks.\r\n' * 70
                (preview_folder/'00-find.txt').write_bytes(
                    ('🐱 Needle.[X]\r\n' + filler + '🐶 needle.[x]\r\n' + filler + '🐈 NEEDLE.[X]\r\n'
                     + 'many ' * 1100 + 'End of the long line').encode())
            if args.preview_animation:
                animated(preview_folder)
            if args.preview_pdf_outline:
                bookmarked_pdf(preview_folder/'21-outline.pdf')
                shutil.copyfile(preview_folder/'03-pages.pdf', preview_folder/'22-no-outline.pdf')
                bookmarked_pdf(preview_folder/'23-outline-positions.pdf', positioned=True)
                bookmarked_pdf(preview_folder/'24-local-links.pdf', positioned=True, links=True)
                bookmarked_pdf(preview_folder/'25-labelled-pages.pdf', page_label_prefix='#A-')
                pdf_page_text_fixture(preview_folder/'26-page-text.pdf')
            preview_hashes={p.name:digest(p)for p in preview_folder.iterdir()if p.is_file()}
            if not reader_gates and not task_gate_needed:
                gate=run/'preview-gate';gate.mkdir();module=gate/'sitecustomize.py';module.write_text('')
            preview_gate=run/'preview-gate-control';preview_gate.mkdir()
            module.write_text(module.read_text()+"""
import builtins,json,os,signal,sys,time
from pathlib import Path
if sys.argv[0].endswith('/files/main.py'):
    import faulthandler
    faulthandler.register(signal.SIGUSR1,all_threads=True)
if LINKED_PDF_DIRECTORY and sys.argv[0].endswith('/files/scan.py'):
    _scan_loads = json.loads
    _scan_print = builtins.print
    _scan_path = None
    _linked_gate = Path(PREVIEW_GATE)

    def _scan_request(*args, **kwargs):
        global _scan_path
        request = _scan_loads(*args, **kwargs)
        if isinstance(request, dict) and request.get('parent_pid') == os.getppid():
            _scan_path = request.get('path')
        return request

    def _scan_event(*args, **kwargs):
        hold = _linked_gate/'hold-linked-pdf-watch'
        if (_scan_path == LINKED_PDF_DIRECTORY and hold.exists()
                and args == ('{"event": "changed"}',)):
            marker = _linked_gate/'linked-pdf-watch.tmp'
            marker.write_text(json.dumps(dict(pid=os.getpid(), parent=os.getppid())))
            marker.replace(_linked_gate/'linked-pdf-watch.json')
            deadline = time.monotonic() + 40
            while hold.exists() and time.monotonic() < deadline:
                time.sleep(.01)
        return _scan_print(*args, **kwargs)

    json.loads = _scan_request
    builtins.print = _scan_event
if sys.argv[0].endswith('/files/preview_worker.py'):
    _preview_gate=Path(PREVIEW_GATE)
    _read=os.read
    _print=builtins.print
    _loads=json.loads
    _late=False
    _find_target=None
    _animation_target=None
    _outline_target=None
    _page_label_target=None
    _page_text_target=None
    _page_ocr_target=None
    def _preview_loads(*args,**kwargs):
        global _find_target,_animation_target,_outline_target,_page_label_target,_page_text_target,_page_ocr_target
        value=_loads(*args,**kwargs)
        if isinstance(value,dict) and 'query' in value and 'parent_pid' in value:
            _find_target=value.get('path')
        if isinstance(value,dict) and value.get('animation') is True and 'parent_pid' in value:
            _animation_target=value.get('path')
        if isinstance(value,dict) and value.get('outline') is True and 'parent_pid' in value:
            _outline_target=value.get('path')
        if isinstance(value,dict) and 'page_label_query' in value and 'parent_pid' in value:
            _page_label_target=value.get('path')
        if isinstance(value,dict) and value.get('pdf_page_text') is True and 'parent_pid' in value:
            _page_text_target=value.get('path')
            if 'pdf_ocr_rotation' in value:
                _page_ocr_target=value.get('path')
        return value
    def _hold(stage):
        ticks=Path('/proc/self/stat').read_text().rsplit(') ',1)[1].split()[19]
        (_preview_gate/'held.json').write_text(json.dumps(dict(pid=os.getpid(),parent=os.getppid(),start_ticks=ticks,stage=stage)))
        os.kill(os.getpid(),signal.SIGSTOP)
    def _preview_read(fd,size):
        global _late
        data=_read(fd,size)
        if fd>2:
            try:path=os.readlink('/proc/self/fd/'+str(fd))
            except OSError:path=''
            if path in HELD_TARGETS and (_preview_gate/'arm').exists():_hold('after_actual_read')
            if path==LATE_TARGET and (_preview_gate/'arm-late').exists():_late=True
            if path==_find_target and (_preview_gate/'arm-find').exists():_hold('after_find_read')
            if path==_animation_target and (_preview_gate/'arm-animation').exists():_hold('after_animation_read')
            if path==_outline_target and (_preview_gate/'arm-outline').exists():_hold('after_outline_read')
            if path==_page_label_target and (_preview_gate/'arm-page-label').exists():_hold('after_page_label_read')
            if path==_page_text_target and (_preview_gate/'arm-page-text').exists():_hold('after_page_text_read')
            if path==_page_ocr_target and (_preview_gate/'arm-page-ocr').exists():_hold('after_page_ocr_read')
        return data
    def _preview_print(*args,**kwargs):
        result=_print(*args,**kwargs)
        if _late and (_preview_gate/'arm-late').exists():_hold('after_actual_reply')
        return result
    os.read=_preview_read
    builtins.print=_preview_print
    json.loads=_preview_loads
""".replace('PREVIEW_GATE',repr(str(preview_gate))).replace('HELD_TARGETS',repr(held_targets))
                 .replace('LATE_TARGET',repr(str(preview_folder/'13-late.txt')))
                 .replace('LINKED_PDF_DIRECTORY', repr(str(fixture/'Linked preview') if args.preview_pdf_target else None)))
            result.setdefault('private_sources',{})[verification_path(ROOT, module)]=digest(module)
        for i,name in enumerate(('a.txt','b.bin','中文.txt')):os.utime(fixture/name,ns=(1_600_000_000_000_000_000+i*1_000_000_000,)*2)
        with ControlClient(session['runtime'])as control:
            def state():return control.state()['state']
            if args.remote_input:remote=RemoteInput(session,run,control)
            def ev(*values, sensitive=False):
                arguments = ['<redacted password input>'] if sensitive else values
                with (run/'input.jsonl').open('a')as log:log.write(json.dumps(dict(time_ns=time.monotonic_ns(),arguments=arguments))+'\n')
                if remote:remote.input(*values)
                else:subprocess.run(['xdotool',*map(str,values)],check=True,capture_output=True,
                    env=dict(os.environ,DISPLAY=session['display'],XAUTHORITY=session['xauthority']))
            if not remote:
                ev('windowfocus','--sync',session['host_window'])
                wait(lambda:control.request('metrics')['native_host_keys']['focused'],'actual host focus')
            argv=read_entry('org.luma.Files.desktop',run/'data/applications/org.luma.Files.desktop',os.environ).argv(os.environ)
            argv.insert(1,'LUMA_FILES_STATE_LOG='+str(run/'files-state.json'))
            if args.startup_history:
                # Only the first Luma task worker waits. Never block the listing reader.
                module.write_text(module.read_text()+"""
import sys
if sys.argv[0].endswith('/files/task_worker.py'):
    import time
    from pathlib import Path
    release_history = Path(__file__).with_name('history-ready')
    deadline = time.monotonic() + 20
    while not release_history.exists() and time.monotonic() < deadline:
        time.sleep(.02)
""")
                result.setdefault('private_sources', {})[str(module.relative_to(run))] = digest(module)
            if reader_gates or task_gate_needed or args.preview:
                argv.insert(1,'PYTHONPATH='+str(gate))
            argv.extend(['--directory',str(fixture)])
            install_fixture_entry(run/'data','org.luma.Files.desktop','Files',argv,visible=True,app_ids=['org.luma.Files'])
            def open_files():
                def launcher_point():
                    shell = read('shell-state.json')
                    ui = shell.get('switcher_ui', {})
                    button = ui.get('buttons', {}).get('launcher')
                    if not (shell.get('application_service_ready') and button and button['enabled'] and button['visible']):
                        return None
                    current = state()
                    size = ui.get('dock_width'), ui.get('dock_height')
                    dock = next((w for w in current['windows'] if w['shell_panel'] == 'dock' and w['visible']
                                 and w['buffer'] and (w['width'], w['height']) == size), None)
                    if dock:
                        scale = current['outputs'][0]['scale']
                        return (round((dock['x'] + button['x'] + button['width']/2)*scale),
                                round((dock['y'] + button['y'] + button['height']/2)*scale))

                def hover_launcher():
                    point = launcher_point()
                    if not point:
                        return False
                    ev('mousemove', *point)
                    return (read('shell-state.json')['switcher_ui'].get('launcher_hovered')
                            and launcher_point() == point)

                wait(hover_launcher, 'pointer reaches Launcher after the Dock finishes resizing')
                ev('click', 1)
                wait(lambda:(value:=read('shell-state.json')).get('catalog_popup_visible')
                    and value.get('switcher_ui',{}).get('catalog_popup_native_focused'),'real Launcher receives native focus')
                ev('key','ctrl+a')
                ev('type','--clearmodifiers','Files')
                def catalog_result():
                    shell=read('shell-state.json')
                    if shell.get('catalog_query')!='Files': return None
                    rows=shell.get('filtered_catalog',[])
                    return rows if any(r['desktop_id']=='org.luma.Files.desktop'for r in rows)else None
                entries=wait(catalog_result,'Files is a real catalog result')
                index=next(i for i,row in enumerate(entries)if row['desktop_id']=='org.luma.Files.desktop')
                for _ in range(index+1):ev('key','Down')
                ev('key','Return')
            open_files()
            def window():return next((w for w in state()['windows']if w['app_id']=='org.luma.Files'and w['mapped']and w['buffer']),None)
            original=wait(window,'real Files window')
            app_pid=original['pid'];result['original_window']=original
            if bundle:
                release_checks['verify_qt'](app_pid, product_root, 'files/main.py')
                record('the live Files process and compositor come from the installed archive')
            wait(lambda:any(a['id']==window()['application']and a['desktop_id']=='org.luma.Files.desktop'and a['identity_source']=='session_launch'for a in state()['applications']),'original worker claim')
            def files():
                value=read('files-state.json');pid=value.get('worker_pid')
                if pid and pid not in readers:
                    info=_transport.identity(pid)
                    if info:readers[pid]=info
                for pid in value.get('preview', {}).get('workers', ()):
                    if pid and pid not in preview_workers:
                        info=_transport.identity(pid)
                        if info:preview_workers[pid]=info
                return value

            if args.startup_history:
                try:
                    ready = wait(lambda: value if (value := files()).get('task_worker_pid')
                                 and value.get('rows') and 'taskFeedbackVisible' in value.get('ui', {})
                                 else None, 'listing appears while the history worker is held')
                    assert ready['task_busy'] and not ready['ui']['taskFeedbackVisible']
                    assert not ready['ui']['taskProgressVisible'] and not ready['ui']['taskCancelVisible']
                    capture(session['display'], session['xauthority'], run/'history-loading.png', session['host_window'])
                    record('initial history read keeps file actions serialized without showing progress or Cancel')
                finally:
                    (gate/'history-ready').touch()
                wait(lambda: not files()['task_busy'], 'journal read finishes after release')

            def event_mark():
                events = actor.request('events')
                return events[-1]['sequence'] if events else 0

            def announcement_event_types():
                types = actor.request('registered_event_types')
                return [value for value in types if value.casefold().rstrip(':') == 'object:announcement']

            def check_announcement_subscription():
                if args.standard_task_announcements:
                    result['announcement_event_types'] = wait(announcement_event_types,
                                                              'the real reader registers for Announcement')

            def check_task_notice(text, source, *, after=0):
                if not args.standard_task_announcements:
                    assert 'focusable' not in actor.node(text, 'notification')['states']
                    return

                def matching():
                    return [event for event in actor.request('events', after=after)
                            if event['sender'] == source['service'] and event['member'] == 'Announcement'
                            and event['path'] == source['path'] and event['args'][3] == text]

                events = wait(matching, 'the original Files task publishes an AT-SPI Announcement')
                assert len(events) == 1 and events[0]['args'][1] == 1, events
                assert not actor.find(text, 'notification')
                record('Files sends one polite AT-SPI Announcement for the actual task', announcement=text)

            def loaded(path):
                def settled():
                    value=files();ui=value.get('ui',{})
                    return value if(value.get('path')==str(path)and not value.get('busy',True)and ui.get('listing')and
                        ui.get('generation')==value.get('generation')and ui.get('path')==value.get('path')and ui.get('busy')is False)else None
                return wait(settled,'actual loaded folder '+str(path))
            initial=loaded(fixture)
            assert not initial['error']and'.hidden.txt'not in[r['name']for r in initial['rows']]
            assert any(r['name']=='中文.txt'for r in initial['rows'])and any(r['kind']=='Broken link'for r in initial['rows'])
            assert any(r['name']=='Protected link'and r['kind']=='Inaccessible link'and not r['readable']for r in initial['rows'])
            assert any(p['label']=='Filesystem'and p['mount']for p in initial['places'])
            result['initial']=initial
            time.sleep(.12)
            capture(session['display'],session['xauthority'],run/'files-list.png',session['host_window'])
            record('original Files worker lists the real private directory, Unicode, symlinks, hidden filtering and actual mount sidebar')
            def box_point(box, target=None):
                w=target or window();scale=state()['outputs'][0]['scale']
                return (round((w['x']-w['geometry_offset']['x']+box['x']+box['width']/2)*scale),
                        round((w['y']-w['geometry_offset']['y']+box['y']+box['height']/2)*scale))
            def click_box(box):
                ev('mousemove', *box_point(box), 'click', 1)
            def click(name):
                if name in {'hidden', 'copyTask', 'moveTask', 'renameTask', 'trashTask', 'undoTask', 'taskHistory',
                            'newFolderTask', 'copyFiles', 'cutFiles', 'pasteFiles'}:
                    invoke_file_action(name, lambda: files()['ui'], click_box, lambda key: ev('key', key))
                    return
                conflict = name in {'keepBoth', 'replaceTask', 'skipTask', 'cancelConflict', 'closeConflict'}
                item_id = files()['task']['id'] if conflict else None

                def enabled_box():
                    value = files()
                    ui = value.get('ui', {})
                    if conflict:
                        task = value['task']
                        if (task.get('state') != 'waiting_conflict' or task.get('id') != item_id
                                or not ui.get('conflictOpened') or ui.get('conflictItemId') != item_id):
                            return None
                    box = ui.get('chrome', {}).get('close', {}) if name == 'windowClose' else ui.get(name, {})
                    return box if box.get('enabled') else None

                box = wait(enabled_box, 'actual enabled control ' + name)
                click_box(box)
            def list_focus():
                if files()['ui']['listingFocused']and files()['ui']['nativeFocused']: return
                box=files()['ui']['listing'];w=window();scale=state()['outputs'][0]['scale']
                ev('mousemove',round((w['x']-w['geometry_offset']['x']+box['x']+50)*scale),
                    round((w['y']-w['geometry_offset']['y']+box['y']+24)*scale),'click',1)
                wait(lambda:files()['ui']['listingFocused'],'actual file list focus')
            def focused_row_point(index):
                def visible():
                    value = files()
                    if value['selected'] != index:
                        return None
                    ui = value['ui']
                    listing = ui['listing']
                    box = next((row['geometry'] for row in ui['visibleRows'] if row['index'] == index), None)
                    if (box and box['height'] > 0 and listing['y'] <= box['y']
                            and box['y'] + box['height'] <= listing['y'] + listing['height']):
                        return box

                box = wait(visible, 'actual focused row scrolled into viewport')
                w = window()
                scale = state()['outputs'][0]['scale']
                return (round((w['x'] - w['geometry_offset']['x'] + box['x'] + min(60, box['width']/2))*scale),
                        round((w['y'] - w['geometry_offset']['y'] + box['y'] + box['height']/2)*scale))

            def choose(name, open_folder=True):
                rows=files()['rows'];index=next(i for i,r in enumerate(rows)if r['name']==name)
                list_focus();ev('key','Home')
                if speech:
                    wait(lambda: files()['selected'] == 0, 'Home reaches the first file before the next key')
                for step in range(1, index + 1):
                    ev('key', 'Down')
                    if speech:
                        wait(lambda: files()['selected'] == step, 'the previous row selection reached Files')
                wait(lambda:0<=files()['selected']<len(files()['rows']) and files()['rows'][files()['selected']]['name']==name,'actual row selection '+name)
                if open_folder:ev('key','ctrl+Down')
            def reader_view(value):
                return dict(reader=value['worker_pid'], generation=value['generation'],
                            selection=[value['rows'][i]['name'] for i in value['selected_rows']])

            def resize_file_output(width, height, scale):
                # Host resize reaches the short work area while keeping the authenticated input lease.
                subprocess.run(['xdotool', 'windowsize', '--sync', str(session['host_window']),
                                str(round(width*scale)), str(round(height*scale))],
                               env=dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority']),
                               check=True, timeout=5)
                wait(lambda: (output := state()['outputs'][0])['width'] == width and output['height'] == height
                     and output['scale'] == scale and files()['ui']['scale'] == scale
                     and not window()['layout_pending'], f'the original window settles on the {width} × {height} output')

            if args.task_review_reader:
                wait(lambda: not files()['task_busy'], 'original task history settles after launch')
                choose('a.txt', False)
                before = reader_view(loaded(fixture))
                click('taskHistory')
                wait(lambda: files()['ui']['historyVisible'] and not files()['task_busy'],
                     'the History dialog loads its task receipts')
                after = reader_view(loaded(fixture))
                assert after == before and after['reader'] and files()['watching'], (before, after)
                record('reading task History preserves the active reader, generation and selection', **after)
                added = fixture/'while-history-is-open.txt'
                added.touch()
                wait(lambda: any(row['name'] == added.name for row in files()['rows']),
                     'the original watcher observes a real insertion while History is open')
                changed = reader_view(loaded(fixture))
                assert (files()['ui']['historyVisible'] and changed['generation'] > before['generation']
                        and changed['selection'] == ['a.txt'])
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['historyVisible'], 'the original History dialog closes')
                added.unlink()
                wait(lambda: not any(row['name'] == added.name for row in files()['rows']),
                     'the directory watches the fixture removal as well')
                loaded(fixture)
                record('the watcher still updates an open listing while the task History dialog is shown')
            choose('<b>literal.txt',False)
            wait(lambda:any(r['name']=='<b>literal.txt'and r['textFormat']==0 for r in files()['ui']['visibleRows']),'actual file label uses literal plain text')
            time.sleep(.12)
            capture(session['display'],session['xauthority'],run/'filename-literal.png',session['host_window'])
            record('actual filename label retains angle brackets and uses PlainText rendering')
            choose('Alpha');assert[r['name']for r in loaded(fixture/'Alpha')['rows']]==['note.txt']
            ev('key','alt+Left');loaded(fixture)
            ev('key','alt+Right');loaded(fixture/'Alpha')
            ev('key','alt+Up');loaded(fixture)
            record('real keyboard folder entry, Back, Forward and Parent retain the expected path')
            choose('Alpha',False)
            scale = state()['outputs'][0]['scale']
            ev('mousemove', *focused_row_point(files()['selected']), 'mousedown', 1, 'mouseup', 1)
            time.sleep(.06);ev('mousedown',1,'mouseup',1)
            loaded(fixture/'Alpha')
            location=wait(lambda:next((p for p in files()['ui']['visiblePlaces']if p['path']==str(fixture)),None),'actual starting-location delegate')
            box=location['geometry'];w=window()
            ev('mousemove',round((w['x']+box['x']+box['width']/2)*scale),round((w['y']+box['y']+box['height']/2)*scale),'click',1)
            loaded(fixture)
            choose('Alpha');loaded(fixture/'Alpha')
            wait(lambda:not files()['ui'].get('breadcrumbsMoving',True) and files()['ui']['crumbs']and files()['ui']['crumbs'][-1]['label']=='Alpha','actual updated breadcrumb controls')
            crumb=next(c for c in files()['ui']['crumbs']if c['depth']==len(fixture.parts)-1)
            box=crumb['geometry'];w=window()
            ev('mousemove',round((w['x']+box['x']+box['width']/2)*scale),round((w['y']+box['y']+box['height']/2)*scale),'click',1)
            loaded(fixture)
            wait(lambda:files()['ui']['listingFocused']and files()['ui']['nativeFocused'],'breadcrumb navigation returns actual content focus')
            record('actual pointer double-click, sidebar location and breadcrumb buttons navigate the real directory tree')
            if args.breadcrumb_focus:
                if args.breadcrumb_wheel and remote:
                    remote.configure_output(640, 480, 1.5)
                    wait(lambda: files()['ui']['scale'] == 1.5 and window()['width'] <= 640
                         and not window()['layout_pending'], 'the Files window fits the narrow output')
                target = fixture/'Keyboard ancestor'
                long_name = 'long-alpha-' * 16
                deep = target/long_name/('long-beta-' * 7)/'Current folder'
                deep.mkdir(parents=True)
                ev('key', 'ctrl+l')
                ev('type', '--clearmodifiers', str(deep))
                ev('key', 'Return')
                loaded(deep)

                def crumb_geometry(label):
                    return next((c['geometry'] for c in files()['ui']['crumbs'] if c['label'] == label), None)

                def crumb_in_view(label, *, focused=True):
                    ui = files()['ui']
                    viewport = ui['listing']
                    box = next((c['geometry'] for c in ui['crumbs'] if c['label'] == label), None)
                    return box if box and (box['focused'] or not focused) and viewport['x'] - 0.5 <= box['x'] and (
                        box['x'] + box['width'] <= viewport['x'] + viewport['width'] + 0.5) else None

                wait(lambda: crumb_in_view(deep.name, focused=False), 'the last path button starts in view')
                ancestor = crumb_geometry(target.name)
                assert ancestor['x'] + ancestor['width'] <= files()['ui']['listing']['x'], ancestor
                if args.breadcrumb_wheel:
                    ev('mousemove', *box_point(crumb_geometry(deep.name)), 'click', 4)
                    first = wait(lambda: (box := crumb_geometry(target.name))['x'] > ancestor['x'] + 1 and box,
                                 'one upward wheel detent scrolls towards the hidden ancestor')
                    ev('click', 5)
                    wait(lambda: abs(crumb_geometry(target.name)['x'] - ancestor['x']) < 0.5,
                         'one downward detent returns the breadcrumb strip to its end')
                    for _ in range(24):
                        if visible := crumb_in_view(target.name, focused=False):
                            break
                        previous_x = crumb_geometry(target.name)['x']
                        ev('click', 4)
                        wait(lambda: crumb_geometry(target.name)['x'] > previous_x + 1,
                             'each wheel detent moves the path strip')
                    else:
                        visible = wait(lambda: crumb_in_view(target.name, focused=False),
                                       'multiple detents reveal the actual ancestor')
                    assert first['x'] > ancestor['x'] and files()['path'] == str(deep)
                    capture(session['display'], session['xauthority'], run/'breadcrumb-wheel.png', session['host_window'])
                    click_box(visible)
                    loaded(target)
                    wait(lambda: files()['ui']['listingFocused'], 'clicking the revealed ancestor returns list focus')
                    record('real vertical wheel detents expose an off-screen ancestor and a click opens it')
                    ev('key', 'alt+Left')
                    loaded(deep)
                    wait(lambda: crumb_in_view(deep.name, focused=False), 'returning to the deep path reveals its end')
                    ev('mousemove', *box_point(crumb_geometry(deep.name)), 'click', 6)
                    wait(lambda: crumb_geometry(target.name)['x'] > ancestor['x'] + 1
                         and not files()['ui']['breadcrumbsMoving'], 'horizontal wheel input reveals earlier path buttons')
                    ev('click', 7)
                    wait(lambda: abs(crumb_geometry(target.name)['x'] - ancestor['x']) < 0.5
                         and not files()['ui']['breadcrumbsMoving'], 'horizontal wheel input returns to the path end')
                    record('actual horizontal wheel input still scrolls the same path strip in both directions')
                accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
                actor = accessibility(session, run)
                wait(lambda: actor.request('retarget', pid=app_pid), 'Files AT-SPI application')
                sort_node = actor.node('Sort files')
                assert actor.request('focus', path=sort_node['path'])
                actor.node('Sort files', focused=True)
                for component in (deep, deep.parent, deep.parent.parent, target):
                    ev('key', 'shift+Tab')
                    wait(lambda: crumb_in_view(component.name), 'keyboard focus reveals ' + component.name)
                    actor.node(f'Go to {component.name}', focused=True)
                capture(session['display'], session['xauthority'], run/'breadcrumb-focus.png', session['host_window'])
                ev('key', 'Tab')
                long_button = wait(lambda: crumb_in_view(long_name), 'Tab reveals the full width of the long button')
                assert abs(long_button['width'] - files()['ui']['listing']['width']) < 0.5
                actor.node('Go to ' + long_name, focused=True)
                record('the wide path button fits the viewport and keeps its full accessible name')
                ev('key', 'shift+Tab')
                wait(lambda: crumb_in_view(target.name), 'Shift+Tab returns to the revealed ancestor')
                target_name = f'Go to {target.name}'
                ancestor = actor.node(target_name, focused=True)
                ev('key', 'space')
                loaded(target)
                wait(lambda: files()['ui']['listingFocused'], 'keyboard breadcrumb navigation returns to the file list')
                retained = actor.node(target_name)
                result['breadcrumb_ancestor'] = dict(before=ancestor['path'], after=retained['path'])
                assert retained['path'] == ancestor['path'], result['breadcrumb_ancestor']
                assert actor.request('focus', path=retained['path'])
                actor.node(target_name, focused=True)

                def ancestor_pressed():
                    return next(crumb['pressed'] for crumb in files()['ui']['crumbs']
                                if crumb['label'] == target.name)

                ev('keydown', 'space')
                try:
                    wait(ancestor_pressed, 'Space is held on the retained ancestor button')
                    ev('key', 'alt+Left')
                    loaded(deep)
                    assert actor.request('node', path=ancestor['path'])['name'] == target_name
                finally:
                    ev('keyup', 'space')
                wait(lambda: not ancestor_pressed(), 'the original Space press is released')
                assert files()['path'] == str(deep), 'the old release activated the ancestor in the new path'
                ev('key', 'alt+Right')
                loaded(target)
                assert actor.node(target_name)['path'] == ancestor['path']
                record('navigation retains the accessible ancestor and cancels a held press across Back')
                actor.close()
                actor = None
                ev('key', 'alt+Up')
                loaded(fixture)
                if args.breadcrumb_wheel and remote:
                    remote.configure_output(1280, 800, 1.0)
                    wait(lambda: files()['ui']['scale'] == 1.0 and not window()['layout_pending'],
                         'the Files window returns to the regular output')
            choose('Folder link');assert[r['name']for r in loaded(fixture/'Folder link')['rows']]==['note.txt']
            ev('key','alt+Left');loaded(fixture)
            choose('raw-�');assert[r['name']for r in loaded(str(fixture)+'/raw-�')['rows']]==['inside.txt']
            ev('key','alt+Left');loaded(fixture)
            choose('Line\\nbreak');assert[r['name']for r in loaded(str(fixture)+'/Line\\nbreak')['rows']]==['inside.txt']
            ev('key','alt+Left');loaded(fixture)
            record('directory symlink and undecodable Linux directory names keep their original backend paths')
            choose('Locked');denied=loaded(fixture/'Locked');assert denied['error']and not denied['rows']
            result['permission_denied']=denied
            ev('key','alt+Left');loaded(fixture)
            choose('Readonly');readonly=loaded(fixture/'Readonly');assert not readonly['error']and readonly['read_only']
            assert[r['name']for r in readonly['rows']]==['read.txt']
            ev('key','alt+Left');loaded(fixture)
            record('actual permission denial clears stale contents; readable read-only folder remains browsable and Back recovers')
            ev('key','ctrl+h');wait(lambda:files()['hidden']and any(r['name']=='.hidden.txt'for r in files()['rows']),'actual hidden toggle and loaded rows')
            ev('key','ctrl+t');wait(lambda:len(files()['tabs'])==2 and files()['active']==1 and not files()['busy'],'new independent tab')
            assert not files()['hidden']
            choose('Empty');assert loaded(fixture/'Empty')['rows']==[]
            ev('key','ctrl+shift+Tab');wait(lambda:files()['active']==0 and not files()['busy'],'original tab restored')
            assert files()['path']==str(fixture)and files()['hidden']
            ev('key','ctrl+Tab');wait(lambda:files()['active']==1 and not files()['busy'],'second tab restores own path')
            assert files()['path']==str(fixture/'Empty')
            ev('key','ctrl+w');wait(lambda:len(files()['tabs'])==1 and not files()['busy'],'close active tab leaves original window')
            assert window()['id']==original['id']and files()['hidden']
            record('actual New/Switch/Close tab shortcuts retain independent paths and hidden-file preferences')
            if args.tab_search:
                first = fixture/'Alpha Project'/'Shared Name'
                second = fixture/'Beta [Build]'/'Shared Name'
                last = fixture/'Current Folder'
                folders = [fixture, first, second, last]
                for index, folder in enumerate(folders[1:], 1):
                    folder.mkdir(parents=True)
                    (folder/f'Page-{index}.txt').touch()
                    ev('key', 'ctrl+t')
                    wait(lambda: files()['active'] == index and not files()['busy'], 'the new tab has its own reader')
                    ev('key', 'ctrl+l')
                    ev('type', '--clearmodifiers', str(folder))
                    ev('key', 'Return')
                    loaded(folder)

                def matching(term, paths):
                    expected = list(map(str, paths))
                    return wait(lambda: (ui := files()['ui'])['tabMenuOpened'] and ui['tabSearchText'] == term
                                and [entry['path'] for entry in ui['tabChoices']] == expected and ui,
                                f'tab search returns the expected paths for {term!r}')

                before = reader_view(loaded(last))
                click('tabPicker')
                menu = matching('', folders)
                assert menu['tabChoices'][-1]['geometry']['focused']
                ev('key', 'Tab')
                wait(lambda: files()['ui']['tabSearch'].get('focused'), 'Tab reaches the search field')
                ev('type', '--clearmodifiers', 'SHARED name')
                menu = matching('SHARED name', [first, second])
                assert len({entry['name'] for entry in menu['tabChoices']}) == 2
                ev('mousemove', *box_point(menu['tabChoices'][1]['geometry']))
                capture(session['display'], session['xauthority'], run/'matching-tabs.png', session['host_window'])
                assert files()['ui']['tabSearch']['focused']
                assert reader_view(loaded(last)) == before
                ev('key', 'Down')
                wait(lambda: matching('SHARED name', [first, second])['tabChoices'][0]['geometry']['focused'],
                     'Down reaches the first matching tab')
                ev('key', 'Down')
                wait(lambda: matching('SHARED name', [first, second])['tabChoices'][1]['geometry']['focused'],
                     'Down reaches the second matching tab')
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['tabMenuOpened'] and files()['ui']['tabPicker']['focused'],
                     'Escape returns focus to the Tabs button')
                assert reader_view(loaded(last)) == before
                record('case-insensitive search lists same-name paths in tab order and Escape keeps the original reader')

                ev('key', 'ctrl+shift+F' if remote else 'ctrl+shift+f')
                wait(lambda: matching('', folders)['tabSearch']['focused'], 'the search shortcut starts with an empty field')
                ev('type', '--clearmodifiers', 'not present')
                assert matching('not present', [])['tabSearchEmpty']
                ev('key', 'Return')
                assert matching('not present', [])['tabSearch']['focused'] and reader_view(loaded(last)) == before
                ev('key', 'ctrl+a')
                ev('type', '--clearmodifiers', '[build]')
                matching('[build]', [second])
                ev('key', 'Return')
                assert [row['name'] for row in loaded(second)['rows']] == ['Page-2.txt']
                record('the shortcut focuses search, an empty result keeps the menu open and Enter activates a literal parent-path match')

                output = state()['outputs'][0]
                resize_file_output(320, 240, output['scale'])
                wait(lambda: files()['ui']['shortBrowser'], 'Files enters the short layout')
                click('tabPicker')
                menu = matching('', folders)
                assert menu['tabChoices'][2]['checked']
                capture(session['display'], session['xauthority'], run/'short-tabs.png', session['host_window'])
                click_box(menu['tabSearch'])
                wait(lambda: files()['ui']['tabSearch'].get('focused'), 'the short search field accepts pointer focus')
                ev('type', '--clearmodifiers', 'alpha project')
                menu = matching('alpha project', [first])
                field, row, viewport = menu['tabSearch'], menu['tabChoices'][0]['geometry'], menu['tabMenuViewport']
                assert field['y'] + field['height'] <= row['y'] and row['y'] + row['height'] <= viewport['y'] + viewport['height'] + 1
                click_box(row)
                assert [entry['name'] for entry in loaded(first)['rows']] == ['Page-1.txt']
                wait(lambda: files()['ui']['listingFocused'], 'the short layout returns focus to the file list')
                record('the short picker keeps both search and its result reachable through the pointer at 320×240')
                resize_file_output(output['width'], output['height'], output['scale'])
                ev('key', 'ctrl+Tab', 'ctrl+Tab')
                loaded(last)
                for count in range(3, 0, -1):
                    ev('key', 'ctrl+w')
                    wait(lambda: len(files()['tabs']) == count, 'the tab fixture closes its own tabs')
                loaded(fixture)
            if args.tab_context:
                folders = [fixture, fixture/'Empty', fixture/'Readonly', fixture/'Folder link']
                reopen_key = 'ctrl+shift+T' if remote else 'ctrl+shift+t'

                def tab_paths():
                    return [tab['path'] for tab in files()['tabs']]

                def expect_tabs(paths, active):
                    wait(lambda: tab_paths() == list(map(str, paths)), 'the original window settles on the expected tabs')
                    view = loaded(active)
                    assert window()['id'] == original['id']
                    return view

                def tab_target(index):
                    return next(entry['geometry'] for entry in files()['ui']['tabTargets'] if entry['index'] == index)

                def point_at_tab(index):
                    def visible_center():
                        strip = files()['ui']['tabs']
                        box = tab_target(index)
                        center = box['x'] + box['width']/2
                        return box if strip['x'] < center < strip['x'] + strip['width'] else None
                    if not visible_center():
                        strip = files()['ui']['tabs']
                        direction = 4 if tab_target(index)['x'] < strip['x'] else 5
                        ev('mousemove', *box_point(strip), 'click', direction)
                    return box_point(wait(visible_center, 'wheel exposes the target tab without selecting it'))

                def focus_tab(index):
                    wait(lambda: tab_target(index)['focused'], f'keyboard focus returns to tab {index + 1}')

                def context_for(index):
                    identity = files()['tabs'][index]['id']
                    return wait(lambda: (menu := files()['ui']['tabContext'])['opened']
                                and menu['target'] == identity and menu['others']['focused'] and menu,
                                'the context menu identifies the original tab and focuses Close Other Tabs')

                for index, folder in enumerate(folders[1:], start=1):
                    ev('key', 'ctrl+t')
                    wait(lambda: len(files()['tabs']) == index + 1 and files()['active'] == index
                         and not files()['busy'], f'tab {index + 1} starts in the previous folder')
                    ev('key', 'ctrl+l')
                    ev('type', '--clearmodifiers', str(folder))
                    ev('key', 'Return')
                    loaded(folder)
                    if index == 2:
                        ev('key', 'ctrl+f')
                        wait(lambda: files()['ui']['nameFilterOpen'], 'the third tab opens the filename filter')
                        ev('type', '--clearmodifiers', 'read')
                        ev('key', 'Return')
                        wait(lambda: files()['ui']['nameFilterText'] == 'read' and files()['ui']['listingFocused'],
                             'the third tab has its own saved filter')
                        choose('read.txt', False)

                choose('note.txt', False)
                before = expect_tabs(folders, folders[3])
                ev('mousemove', *point_at_tab(2), 'click', 2)
                after = expect_tabs([folders[0], folders[1], folders[3]], folders[3])
                assert [tab['id'] for tab in after['tabs']] == [before['tabs'][i]['id'] for i in (0, 1, 3)]
                assert reader_view(after) == reader_view(before)
                ev('key', reopen_key)
                restored = expect_tabs(folders, folders[2])
                assert restored['ui']['nameFilterText'] == 'read'
                assert [restored['rows'][i]['name'] for i in restored['selected_rows']] == ['read.txt']
                ev('key', 'alt+Left')
                loaded(folders[1])
                ev('key', 'alt+Right')
                loaded(folders[2])
                ev('key', 'ctrl+Tab')
                expect_tabs(folders, folders[3])
                record('a middle click closes the targeted background tab, and reopening restores its index, history and filter')

                before = reader_view(expect_tabs(folders, folders[3]))
                ev('mousemove', *point_at_tab(1), 'click', 3)
                menu = context_for(1)
                ev('mousemove', *box_point(menu['close']))
                wait(lambda: files()['ui']['tabContext']['close']['focused'], 'hover focuses the named tab command')
                assert files()['active'] == 3
                capture(session['display'], session['xauthority'], run/'tab-context.png', session['host_window'])
                click_box(menu['close'])
                assert reader_view(expect_tabs([folders[0], folders[2], folders[3]], folders[3])) == before
                wait(lambda: tab_target(2)['focused'], 'the unchanged active tab receives focus after the menu closes')
                ev('key', reopen_key)
                expect_tabs(folders, folders[1])
                ev('key', 'ctrl+shift+Tab')
                expect_tabs(folders, folders[0])
                ev('key', 'ctrl+shift+Tab')
                expect_tabs(folders, folders[3])
                record('right-click Close Tab retires only the named tab and keeps the original reader and selection')

                output = state()['outputs'][0]
                resize_file_output(320, 240, output['scale'])
                wait(lambda: files()['ui']['shortBrowser'], 'the Files window enters the short layout')
                click('tabPicker')
                wait(lambda: files()['ui']['tabMenuOpened'] and files()['ui']['tabChoices'][-1]['geometry']['focused'],
                     'the compact picker opens with the active tab focused')
                ev('key', 'Tab')
                wait(lambda: files()['ui']['tabSearch']['focused'], 'Tab reaches the compact search field')
                ev('type', '--clearmodifiers', 'Folder link')
                wait(lambda: [choice['path'] for choice in files()['ui']['tabChoices']] == [str(folders[3])],
                     'search filters the list to the active tab')
                ev('key', 'Down')
                wait(lambda: files()['ui']['tabChoices'][0]['geometry']['focused'], 'Down reaches the matching tab')
                ev('key', 'shift+F10')
                context_for(3)
                ev('key', 'Down')
                wait(lambda: files()['ui']['tabContext']['close']['focused'], 'the short menu focuses Close Tab')
                ev('key', 'Return')
                expect_tabs(folders[:3], folders[2])
                wait(lambda: files()['ui']['tabPicker']['focused'], 'the remaining tabs retain keyboard access')
                ev('key', reopen_key)
                expect_tabs(folders, folders[3])
                resize_file_output(output['width'], output['height'], output['scale'])
                wait(lambda: not files()['ui']['shortBrowser'], 'the normal tab strip returns')
                record('the compact picker closes the matched tab by keyboard, picks its neighbor and supports reopening')

                click_box(tab_target(3))
                focus_tab(3)
                ev('key', 'shift+F10')
                assert not context_for(3)['rightEnabled']
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['tabContext']['opened'], 'Escape dismisses the tab menu')
                focus_tab(3)
                expect_tabs(folders, folders[3])
                record('the last tab disables Close Tabs to the Right and Escape returns focus without changing the strip')

                ev('mousemove', *point_at_tab(1), 'click', 3)
                menu = context_for(1)
                assert menu['rightEnabled'] and files()['path'] == str(folders[3])
                click_box(menu['right'])
                expect_tabs(folders[:2], folders[1])
                focus_tab(1)
                record('right-click targets an inactive tab without activating it until Close Tabs to the Right is confirmed')

                ev('key', reopen_key)
                restored = expect_tabs(folders[:3], folders[2])
                assert restored['ui']['nameFilterText'] == 'read'
                assert [restored['rows'][i]['name'] for i in restored['selected_rows']] == ['read.txt']
                ev('key', 'alt+Left')
                loaded(folders[1])
                ev('key', 'alt+Right')
                loaded(folders[2])
                ev('key', reopen_key)
                expect_tabs(folders, folders[3])
                record('reopening recovers both right-side tabs in their original order with filter, selection and history')

                output = state()['outputs'][0]
                resize_file_output(320, 240, output['scale'])
                wait(lambda: files()['ui']['shortBrowser'] and files()['ui']['tabPicker']['y'] < 32,
                     'the Tabs picker moves into the short address toolbar')
                click('tabPicker')
                wait(lambda: files()['ui']['tabMenuOpened'], 'the short Files window shows the Tabs picker')
                ev('key', 'Home')
                ev('key', 'Return')
                before = reader_view(expect_tabs(folders, folders[0]))
                first = files()['tabs'][0]['id']
                click('tabPicker')
                wait(lambda: files()['ui']['tabMenuOpened'] and files()['ui']['tabChoices']
                     and files()['ui']['tabChoices'][0]['geometry']['focused'], 'the compact picker opens on the first tab')
                ev('key', 'shift+F10')
                context_for(0)
                ev('key', 'Return')
                after = expect_tabs(folders[:1], folders[0])
                assert before == reader_view(after) and after['tabs'][0]['id'] == first
                wait(lambda: files()['ui']['listingFocused'], 'the short window returns to the current file list')
                record('the compact picker closes other tabs by keyboard while the retained tab keeps its original reader')
                resize_file_output(output['width'], output['height'], output['scale'])
                wait(lambda: not files()['ui']['shortBrowser'] and files()['ui']['tabs']['height'] > 0,
                     'the regular toolbar and tab strip are visible again')
            if args.tab_accessibility:
                output = state()['outputs'][0]
                if remote:
                    remote.configure_output(640, 480, 1.5)
                    wait(lambda: files()['ui']['scale'] == 1.5 and window()['width'] <= 640
                         and not window()['layout_pending'], 'the tab strip fits the narrow output')
                duplicate = 'Repeated folder name with a long title'
                folders = [fixture/f'Tab parent {i:02}'/(duplicate if i in (0, 15) else f'Folder {i:02}')
                           for i in range(16)]
                for index in (5, 8):
                    folders[index] = folders[index].parent/'Shared parent'/'Shared folder'
                folders[10] = folders[5]
                tab_names = [path.name for path in folders]
                for index in (0, 15):
                    tab_names[index] = f'{duplicate}, in {folders[index].parent.name}'
                tab_names[5] = f'Shared folder, in {folders[5].parent}, tab 6'
                tab_names[8] = f'Shared folder, in {folders[8].parent}'
                tab_names[10] = f'Shared folder, in {folders[10].parent}, tab 11'

                def locate_tab_folder(path):
                    ev('key', 'ctrl+l')
                    ev('type', '--clearmodifiers', str(path))
                    ev('key', 'Return')
                    return loaded(path)

                for index, folder in enumerate(folders):
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder/f'Page-{index:02}.txt').write_text('tab fixture')
                    if index:
                        ev('key', 'ctrl+t')
                        wait(lambda: len(files()['tabs']) == index + 1 and files()['active'] == index,
                             f'new real tab {index + 1}')
                    locate_tab_folder(folder)

                def tab_in_view(index, *, focused=False):
                    ui = files()['ui']
                    viewport = ui['tabs']
                    box = next((tab['geometry'] for tab in ui['tabTargets'] if tab['index'] == index), None)
                    return box if (box and (not focused or box['focused']) and box['x'] >= viewport['x'] - 0.5
                                   and box['x'] + box['width'] <= viewport['x'] + viewport['width'] + 0.5) else None

                accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
                actor = accessibility(session, run)
                wait(lambda: actor.request('retarget', pid=app_pid), 'Files AT-SPI application for tabs')
                snapshot = actor.snapshot()
                tab_list = next((node for node in snapshot if node.get('role') == 'page tab list'), None)
                tab_nodes = [node for node in snapshot if node.get('role') == 'page tab']
                result['tab_accessibility'] = dict(output=state()['outputs'][0], viewport=files()['ui']['tabs'],
                    nodes=tab_nodes, legacy_buttons=[node for node in snapshot if node.get('name', '').startswith('Tab ')])
                assert tab_list and tab_list['name'] == 'Folder tabs' and len(tab_nodes) == 16, result['tab_accessibility']
                assert [node['name'] for node in tab_nodes] == tab_names
                assert [node['description'] for node in tab_nodes] == list(map(str, folders))
                assert all(node['parent'] == [tab_list['service'], tab_list['path']] for node in tab_nodes)
                assert [node['description'] for node in tab_nodes if 'selected' in node['states']] == [str(folders[-1])]
                record('all sixteen tabs expose distinct page-tab names, full folder paths and one selected tab')

                def tab_selection_event(mark, previous, selected):
                    paths = {tab_nodes[index]['path'] for index in (previous, selected)}

                    def changes():
                        events = actor.request('events', after=mark)
                        return [event for event in events if event['sender'] == tab_list['service'] and (
                            (event['path'] in paths and event['member'] == 'StateChanged' and event['args'][0] == 'selected')
                            or (event['path'] == tab_list['path'] and event['member'] == 'SelectionChanged'))]

                    wait(lambda: len(changes()) >= 3, 'tab selection states and their one parent notification')
                    events = changes()
                    assert len(events) == 3 and events[-1]['member'] == 'SelectionChanged', events
                    assert {(event['path'], event['args'][1]) for event in events[:-1]} == {
                        (tab_nodes[previous]['path'], 0), (tab_nodes[selected]['path'], 1)}, events
                    return events

                assert tab_in_view(15) and not tab_in_view(0)
                filter_node = actor.node('Filter folder names')
                assert actor.request('focus', path=filter_node['path'])
                actor.node('Filter folder names', focused=True)
                ev('key', 'Tab')
                wait(lambda: tab_in_view(15, focused=True), 'Tab enters the strip at the selected tab')
                for key, index in (('Left', 14), ('Home', 0), ('Right', 1), ('End', 15), ('Home', 0)):
                    ev('key', key)
                    wait(lambda: tab_in_view(index, focused=True), f'{key} reveals the whole focused tab')
                    node = next(node for node in actor.snapshot() if node['path'] == tab_nodes[index]['path'])
                    assert 'focused' in node['states'] and files()['active'] == 15, node
                ev('key', 'Tab')
                actor.node('New tab', focused=True)
                ev('key', 'shift+Tab')
                wait(lambda: tab_in_view(15, focused=True), 'Shift+Tab returns to the selected tab')
                ev('key', 'Home')
                wait(lambda: tab_in_view(0, focused=True), 'Home exposes the first tab before activation')
                mark = event_mark()
                ev('key', 'Return')
                assert [row['name'] for row in loaded(folders[0])['rows']] == ['Page-00.txt']
                assert files()['active'] == 0
                record('Tab and arrow/Home/End input reveal focused tabs, and Return opens the focused directory')
                record('one tab-list selection event follows both changed tab states',
                       events=tab_selection_event(mark, previous=15, selected=0))

                assert not tab_in_view(15)
                assert actor.request('press', path=tab_nodes[15]['path'])
                assert [row['name'] for row in loaded(folders[15])['rows']] == ['Page-15.txt']
                wait(lambda: tab_in_view(15), 'AT-SPI activation scrolls the selected tab into view')
                selected = [node['path'] for node in actor.snapshot()
                            if node.get('role') == 'page tab' and 'selected' in node['states']]
                assert selected == [tab_nodes[15]['path']]
                ev('key', 'ctrl+Tab')
                loaded(folders[0])
                wait(lambda: tab_in_view(0), 'Ctrl+Tab shows the newly selected tab after wrapping')
                record('AT-SPI activates a clipped tab and Ctrl+Tab wraps to the first full tab')

                ev('mousemove', *box_point(files()['ui']['tabs']), 'click', 5)
                wait(lambda: not tab_in_view(0), 'the vertical wheel scrolls the tabs horizontally')
                assert files()['active'] == 0
                next_tab = wait(lambda: tab_in_view(2), 'wheel exposes the third tab')
                click_box(next_tab)
                assert [row['name'] for row in loaded(folders[2])['rows']] == ['Page-02.txt']
                ev('key', 'Right', 'space')
                assert [row['name'] for row in loaded(folders[3])['rows']] == ['Page-03.txt']
                record('the pointer wheel, click and Space reach and activate tabs without moving the file selection')
                if args.orca_runtime:
                    from validation_orca import OrcaSpeech

                    assert actor.request('press', path=tab_nodes[15]['path'])
                    loaded(folders[15])
                    orca = OrcaSpeech(args.orca_runtime, session, run/'tab-speech')
                    spoken = result['tab_speech'] = dict(startup=orca.start(), focus=[])
                    filter_node = actor.node('Filter folder names')
                    mark = orca.checkpoint()
                    assert actor.request('focus', path=filter_node['path'])
                    orca.hear(mark, 'Filter folder names')
                    mark = orca.checkpoint()
                    ev('key', 'Tab')
                    wait(lambda: tab_in_view(15, focused=True), 'the reader reaches the selected last tab')
                    heard = orca.hear(mark, tab_names[15], timeout=25)
                    spoken['focus'].append(heard)
                    assert 'page tab' in heard['text'].lower(), heard
                    mark = orca.checkpoint()
                    ev('key', 'Home')
                    wait(lambda: tab_in_view(0, focused=True), 'the reader reaches the first tab by Home')
                    spoken['focus'].append(orca.hear(mark, tab_names[0], timeout=25))
                    assert files()['active'] == 15
                    mark = orca.checkpoint()
                    ev('key', 'space')
                    assert [row['name'] for row in loaded(folders[0])['rows']] == ['Page-00.txt']
                    spoken['selection'] = orca.hear(mark, 'selected')
                    assert spoken['selection']['text'].strip().rstrip('.').casefold() == 'selected', spoken['selection']
                    record('Orca distinguishes same-name tabs by parent folder and confirms selection after Space')
                    result['orca_cleanup'] = orca.close(wake=lambda: actor.request('focus', path=filter_node['path']))
                    orca = None

                picker = actor.find('Show folder tabs', 'push button')
                result['tab_picker'] = dict(available=bool(picker), count=len(files()['tabs']),
                    viewport=files()['ui']['tabs'], visible=[i for i in range(16) if tab_in_view(i)])
                assert picker, 'no visible, accessible control to list all folder tabs'

                def tab_choice(index, *, focused=False):
                    ui = files()['ui']
                    if not ui['tabMenuOpened'] or ui['tabMenuMoving'] or len(ui['tabChoices']) != 16:
                        return None
                    viewport = ui['tabMenuViewport']
                    box = ui['tabChoices'][index]['geometry']
                    return box if ((not focused or box['focused']) and box['y'] >= viewport['y'] - .5
                                   and box['y'] + box['height'] <= viewport['y'] + viewport['height'] + .5) else None

                active = files()['active']
                assert not tab_in_view(15)
                click('tabPicker')
                first_menu = wait(lambda: files()['ui'] if tab_choice(active, focused=True) else None,
                                  'pointer opens the menu with focus on the current tab')
                assert [entry['name'] for entry in first_menu['tabChoices']] == tab_names
                assert [i for i, entry in enumerate(first_menu['tabChoices']) if entry['checked']] == [active]
                selected_entry = actor.node(tab_names[active], 'menu item', focused=True)
                assert 'checked' in selected_entry['states'] and selected_entry['description'] == str(folders[active])
                viewport = first_menu['tabMenuViewport']
                if remote:
                    assert not tab_choice(15), 'the narrow menu itself must scroll'
                result['tab_picker'].update(menu_viewport=viewport, selected_name=selected_entry['name'])
                if remote:
                    capture(session['display'], session['xauthority'], run/'tab-picker.png', session['host_window'])
                for _ in range(8):
                    if tab_choice(15):
                        break
                    ev('mousemove', *box_point(viewport), 'click', 5)
                    time.sleep(.10)
                    wait(lambda: not files()['ui']['tabMenuMoving'], 'the popup finishes its wheel scroll')
                tail = wait(lambda: tab_choice(15), 'wheel can expose the last clipped menu entry')
                click_box(tail)
                assert [row['name'] for row in loaded(folders[15])['rows']] == ['Page-15.txt']
                wait(lambda: tab_in_view(15, focused=True), 'pointer choice focuses and reveals its tab')
                record('Tabs lists all sixteen real paths and mouse scrolling and click open the clipped last tab')

                assert actor.request('focus', path=picker['path'])
                ev('key', 'space')
                wait(lambda: tab_choice(15, focused=True), 'Space opens the menu at the current last tab')
                ev('key', 'Home')
                wait(lambda: tab_choice(0, focused=True), 'Home reveals the first choice')
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['tabMenuOpened'] and files()['ui']['tabPicker']['focused'],
                     'Escape closes the menu and returns focus to Tabs')
                assert files()['active'] == 15
                ev('key', 'space')
                wait(lambda: tab_choice(15, focused=True), 'reopen the menu without committing the cancelled choice')
                ev('key', 'Home')
                wait(lambda: tab_choice(0, focused=True), 'keyboard returns to the first same-name tab')
                ev('key', 'Return')
                assert [row['name'] for row in loaded(folders[0])['rows']] == ['Page-00.txt']
                wait(lambda: tab_in_view(0, focused=True), 'keyboard choice focuses the first same-name tab')
                record('Space, Home and Return open the other same-name folder, and Escape preserves the active tab')

                click('tabPicker')
                wait(lambda: tab_choice(0, focused=True), 'real menu opens on the first tab for assistive input')
                accessible_menu = []
                for index, name in enumerate(tab_names):
                    wait(lambda: tab_choice(index, focused=True), f'full menu entry {index + 1} is focused')
                    entry = actor.node(name, 'menu item', focused=True)
                    assert entry['description'] == str(folders[index]) and ('checked' in entry['states']) == (index == 0)
                    accessible_menu.append(dict(name=entry['name'], description=entry['description'], path=entry['path']))
                    if index < len(tab_names) - 1:
                        ev('key', 'Down')
                assert len({entry['path'] for entry in accessible_menu}) == 16
                result['tab_picker']['accessible_entries'] = accessible_menu
                ev('key', 'Home')
                wait(lambda: tab_choice(0, focused=True), 'Home brings the first menu choice back into view')
                ev('key', 'End')
                wait(lambda: tab_choice(15, focused=True), 'End brings the last menu choice into view')
                menu_last = actor.node(tab_names[15], 'menu item', focused=True)
                assert accessible_menu[0]['description'] != menu_last['description']
                assert actor.request('press', path=menu_last['path'])
                loaded(folders[15])
                wait(lambda: tab_in_view(15, focused=True), 'the menu accessibility action opens the last folder')
                record('AT-SPI activates the selected menu item using its distinct directory identity')

                def current_tab_nodes():
                    nodes = {node['path']: node for node in actor.snapshot() if not node.get('error')}
                    children = nodes[tab_list['path']]['children']
                    return [nodes[path] for _, path in children if nodes.get(path, {}).get('role') == 'page tab']

                index = 7
                assert actor.request('press', path=tab_nodes[index]['path'])
                loaded(folders[index])
                renamed = folders[index].with_name('Renamed folder')
                folders[index].rename(renamed)
                locate_tab_folder(renamed)
                after_rename = current_tab_nodes()
                assert after_rename[index]['name'] == renamed.name and after_rename[index]['description'] == str(renamed)
                assert actor.request('press', path=after_rename[index]['path'])
                wait(lambda: tab_in_view(index, focused=True), 'the tab to close has keyboard focus')
                ev('key', 'ctrl+w')
                closed = loaded(folders[index + 1])
                assert len(closed['tabs']) == 15 and closed['active'] == index
                after_close = current_tab_nodes()
                close_focus = bool(tab_in_view(index, focused=True))

                # Run the insertion case even if removal lost focus on the baseline.
                if not close_focus:
                    assert actor.request('focus', path=after_close[index]['path'])
                    wait(lambda: tab_in_view(index, focused=True), 'focus the successor before opening another tab')
                ev('key', 'ctrl+t')
                wait(lambda: len(files()['tabs']) == 16 and files()['active'] == 15, 'new tab at end after removal')
                loaded(folders[index + 1])
                after_open = current_tab_nodes()
                open_focus = bool(tab_in_view(15, focused=True))
                paths = result['tab_lifecycle'] = dict(
                    before=[node['path'] for node in tab_nodes],
                    after_rename=[node['path'] for node in after_rename],
                    after_close=[node['path'] for node in after_close],
                    after_open=[node['path'] for node in after_open],
                    close_keeps_focus=close_focus, open_focuses_new=open_focus)
                assert paths['after_rename'] == paths['before'], paths
                assert paths['after_close'] == paths['before'][:index] + paths['before'][index + 1:], paths
                assert paths['after_open'][:-1] == paths['after_close'] and paths['after_open'][-1] not in paths['before'], paths
                assert close_focus and open_focus, paths
                assert 'focused' in after_close[index]['states'] and 'focused' in after_open[-1]['states']
                record('actual path changes, close and new tab retain surviving AT-SPI objects and keep keyboard navigation in the strip')
                assert actor.request('press', path=tab_nodes[12]['path'])
                assert [row['name'] for row in loaded(folders[12])['rows']] == ['Page-12.txt']
                assert files()['active'] == 11
                wait(lambda: tab_in_view(11, focused=True), 'the surviving AT-SPI action follows its tab after the index changes')
                record('an AT-SPI reference from before removal opens the same directory at its new index')

                actor.close()
                actor = None
                for count in range(15, 0, -1):
                    ev('key', 'ctrl+w')
                    wait(lambda: len(files()['tabs']) == count and not files()['busy'], 'close an overflow tab')
                locate_tab_folder(fixture)
                if remote:
                    remote.configure_output(output['width'], output['height'], output['scale'])
                    wait(lambda: files()['ui']['scale'] == output['scale'] and not window()['layout_pending'],
                         'the Files window returns to the original output')
            click('sort')
            wait(lambda: files()['ui']['sortPopupVisible'], 'the sort menu is visible before keyboard input')
            ev('key', 'Down', 'Return')
            wait(lambda:files()['sort']==1 and not files()['busy'],'actual size sorting')
            regular=[r for r in files()['rows']if not r['directory']];assert[r['size']for r in regular]==sorted(r['size']for r in regular)
            click('descending');wait(lambda:files()['descending']and not files()['busy'],'actual descending order')
            regular=[r for r in files()['rows']if not r['directory']];assert[r['size']for r in regular]==sorted((r['size']for r in regular),reverse=True)
            record('real sort control orders file sizes in both directions with folders first')
            before=files()['generation'];(fixture/'created-live.txt').write_text('created')
            wait(lambda:files()['generation']>before and any(r['name']=='created-live.txt'for r in files()['rows']),'actual filesystem watch notices new file')
            (fixture/'created-live.txt').rename(fixture/'renamed-live.txt')
            wait(lambda:any(r['name']=='renamed-live.txt'for r in files()['rows'])and not any(r['name']=='created-live.txt'for r in files()['rows']),'actual rename refresh')
            record('real filesystem create and rename refresh the same window without UI mutation hooks')
            if args.preview_pdf_target:
                from PIL import Image

                links = fixture/'Linked preview'
                links.mkdir()
                target = run/'preview-pdf-target.pdf'
                alias = links/'Linked PDF.pdf'
                alias.symlink_to(target)

                def replace_pdf(colors):
                    pages = [Image.new('RGB', (180, 120), color) for color in colors]
                    replacement = target.with_name('preview-pdf-replacement.pdf')
                    pages[0].save(replacement, save_all=True, append_images=pages[1:])
                    replacement.replace(target)
                    return target.stat().st_ino

                first = replace_pdf(['red', 'blue'])
                wait(lambda: not files()['busy'] and any(row['name'] == links.name for row in files()['rows']),
                     'the directory reader lists the new linked preview fixture')
                def settled_pdf(after=-1):
                    def rendered():
                        view = files()
                        preview, ui = view['preview'], view['ui']
                        if (preview['name'] == alias.name and preview['generation'] > after
                                and ui['previewOpened'] and not preview['busy']
                                and (preview['status'] == 'error'
                                     or preview['status'] == 'ready' and ui['previewImageStatus'] == 1)):
                            return preview
                    return wait(rendered, 'linked PDF render settles')

                # Hold the notification before opening the listing, including events already
                # waiting to enter Files' refresh debounce when the PDF is replaced.
                hold_watch = preview_gate/'hold-linked-pdf-watch'
                hold_watch.touch()
                try:
                    choose(links.name)
                    listing = loaded(links)
                    choose(alias.name, False)
                    ev('key', 'space')
                    preview = settled_pdf()
                    assert preview['page'] == 1 and preview['pages'] == 2 and preview['target_identity']['ino'] == first
                    second = replace_pdf(['green', 'yellow', 'blue'])
                    assert second != first
                    watch = wait(lambda: read('preview-gate-control/linked-pdf-watch.json'),
                                 'the real listing notice waits before delivery')
                    assert watch == dict(pid=listing['worker_pid'], parent=app_pid), watch
                    click('previewPageNext')
                    refused = settled_pdf(preview['generation'])
                    result['linked_pdf_first_turn'] = {key: refused.get(key) for key in
                                                       ('status', 'page', 'pages', 'message', 'target_identity')}
                    assert refused['status'] == 'error', result['linked_pdf_first_turn']
                    assert 'PDF changed' in refused['message'] and not refused['image_url']
                    click('previewPagePrevious')
                    again = settled_pdf(refused['generation'])
                    assert again['status'] == 'error' and not again['image_url'] and 'PDF changed' in again['message']
                    assert files()['generation'] == listing['generation']
                finally:
                    hold_watch.unlink()
                record('Next and Previous reject a replacement PDF before the listing reader reports it')

                stale = settled_pdf(again['generation'])
                assert stale['target_changed'] and not stale['pages'] and not stale['image_url']
                click('previewRetry')
                preview = settled_pdf(stale['generation'])
                assert preview['status'] == 'ready' and preview['page'] == 1 and preview['pages'] == 3
                assert preview['target_identity']['ino'] == second
                third = replace_pdf(['purple', 'orange'])
                assert third != second
                refused = settled_pdf(preview['generation'])
                assert refused['target_changed'] and not refused['image_url']
                wait(lambda: not (ui := files()['ui'])['previewZoomIn']['enabled']
                     and not ui['previewPageNext']['enabled'] and ui['previewImageStatus'] != 1,
                     'the stale PDF view clears its image, page and zoom controls')
                click('previewRetry')
                preview = settled_pdf(refused['generation'])
                assert preview['status'] == 'ready' and preview['page'] == 1 and preview['pages'] == 2
                assert preview['target_identity']['ino'] == third
                record('the changed link clears PDF rendering and disables page and zoom actions until Retry opens page one')
                click('previewClose')
                wait(lambda: not files()['ui']['previewVisible'], 'close linked PDF preview')
                ev('key', 'alt+Left')
                loaded(fixture)
            if args.preview_link_target:
                from PIL import Image

                links = fixture/'Preview links'
                links.mkdir()
                text_target = run/'linked-content.txt'
                image_target = run/'linked-image.png'
                text_link = links/'Linked text.txt'
                image_link = links/'Linked image.png'
                text_link.symlink_to(text_target)
                image_link.symlink_to(image_target)
                text_target.write_text('original')
                Image.new('RGB', (160, 100), 'red').save(image_target)

                def rendered_link(link, after=-1, *, text=None, status='ready'):
                    def rendered():
                        view = files()
                        preview, ui = view['preview'], view['ui']
                        if (view['busy'] or not ui['previewOpened'] or preview['name'] != link.name
                                or preview['generation'] <= after or preview['status'] != status):
                            return None
                        if text is not None and ui['previewTextPrefix'] != text:
                            return None
                        if status == 'ready' and text is None and ui['previewImageStatus'] != 1:
                            return None
                        assert [view['rows'][i]['name'] for i in view['selected_rows']] == [link.name]
                        return view
                    return wait(rendered, f'the original {link.name} preview shows {text or status}')

                wait(lambda: not files()['busy'] and any(row['name'] == links.name for row in files()['rows']),
                     'the directory reader lists the linked preview fixtures')
                choose(links.name)
                loaded(links)
                choose(text_link.name, False)
                ev('key', 'space')
                original_text = rendered_link(text_link, text='original')
                stat_before = text_target.stat()
                replacement = run/'linked-replacement'
                replacement.write_text('new text')
                os.utime(replacement, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))
                replacement.replace(text_target)
                assert text_target.stat().st_size == stat_before.st_size
                assert text_target.stat().st_mtime_ns == stat_before.st_mtime_ns
                changed = rendered_link(text_link, original_text['preview']['generation'], text='new text')
                record('an open text preview follows external inode replacement with unchanged size and mtime',
                       old_inode=stat_before.st_ino, new_inode=changed['preview']['target_identity']['ino'])
                text_target.unlink()
                missing = rendered_link(text_link, changed['preview']['generation'], status='error')
                assert not missing['preview']['image_url']
                wait(lambda: not files()['ui']['previewTextPrefix'], 'the painted preview clears the missing text')
                text_target.write_text('returned')
                rendered_link(text_link, missing['preview']['generation'], text='returned')
                record('a missing external text target clears stale content and renders again when restored')
                click('previewClose')
                wait(lambda: not files()['ui']['previewVisible'], 'close the linked text preview')

                choose(image_link.name, False)
                ev('key', 'space')
                preview = rendered_link(image_link)
                assert preview['ui']['previewCopyImage']['enabled']
                old_inode = preview['preview']['target_identity']['ino']
                Image.new('RGB', (160, 100), 'blue').save(replacement, format='PNG')
                replacement.replace(image_target)
                stale = rendered_link(image_link, preview['preview']['generation'], status='error')
                assert not stale['preview']['image_url']
                wait(lambda: not (ui := files()['ui'])['previewCopyImage']['enabled'] and ui['previewImageStatus'] != 1,
                     'the stale image clears its paint and disables Copy Image')
                assert 'Retry' in stale['preview']['message']
                click('previewRetry')
                reopened = rendered_link(image_link, stale['preview']['generation'])
                new_inode = reopened['preview']['target_identity']['ino']
                assert new_inode != old_inode and new_inode == image_target.stat().st_ino
                record('an external image replacement clears the old render and disables copying until Retry',
                       old_inode=old_inode, new_inode=new_inode)
                click('previewClose')
                wait(lambda: not files()['ui']['previewVisible'], 'close the linked image preview')
                ev('key', 'alt+Left')
                loaded(fixture)
            if args.parent_selection:
                parent = fixture/'Parent selection'
                child_name = 'zz-child-�'
                child = parent/os.fsdecode(b'zz-child-\xff')
                child.mkdir(parents=True)
                (child/'original.txt').touch()
                for index in range(32):
                    (parent/f'Folder {index:02}').mkdir()
                alias = parent/'zz-alias'
                target = fixture/'Readonly parent selection target'
                target.mkdir()
                (target/'target.txt').touch()
                target.chmod(0o555)
                alias.symlink_to(target, target_is_directory=True)

                def parent_selection(view):
                    rows = view['rows']
                    return [rows[index]['name'] for index in view['selected_rows']]

                def revealed(name):
                    ui = files()['ui']
                    viewport = ui['listing']
                    return any(row['name'] == name and row['geometry']['y'] >= viewport['y']
                               and row['geometry']['y'] + row['geometry']['height'] <= viewport['y'] + viewport['height']
                               for row in ui['visibleRows'])

                click('sort')
                wait(lambda: files()['ui']['sortPopupVisible'], 'the sort menu is visible')
                ev('key', 'Up', 'Return')
                wait(lambda: files()['sort'] == 0 and not files()['busy'], 'sort the parent by name')
                click('descending')
                wait(lambda: not files()['descending'] and not files()['busy'], 'sort the parent in ascending order')
                choose(parent.name)
                loaded(parent)
                choose(child_name)
                assert [row['name'] for row in loaded(parent/child_name)['rows']] == ['original.txt']
                ev('key', 'alt+Up')
                view = loaded(parent)
                result['parent_selection'] = parent_selection(view)
                assert result['parent_selection'] == [child_name], result['parent_selection']
                assert view['rows'][view['selected']]['name'] == child_name
                wait(lambda: revealed(child_name), 'Up scrolls the just-visited folder into the real viewport')
                record('Alt+Up selects and reveals the original folder with raw filename bytes')

                choose(alias.name)
                assert [row['name'] for row in loaded(alias)['rows']] == ['target.txt']
                click('up')
                assert parent_selection(loaded(parent)) == [alias.name]
                record('the Parent folder button selects the original directory link when its target is read-only')

                choose(alias.name)
                view = loaded(alias)
                reader = next(e['pid'] for e in reversed(view['events'])
                              if e['event'] == 'reader_started' and e['generation'] == view['generation'])
                stat = Path('/proc', str(reader), 'stat')
                identity = _transport.identity(reader)
                fd = os.pidfd_open(reader)
                try:
                    assert int(stat.read_text().rsplit(') ', 1)[1].split()[1]) == app_pid
                    assert _transport.identity(reader) == identity
                    signal.pidfd_send_signal(fd, signal.SIGSTOP)
                    wait(lambda: stat.read_text().rsplit(') ', 1)[1].startswith('T '), 'hold the old directory reader')
                    moved_alias = parent/'renamed-alias'
                    alias.rename(moved_alias)
                    alias.symlink_to(target, target_is_directory=True)
                    assert alias.lstat().st_ino != moved_alias.lstat().st_ino
                    ev('key', 'alt+Up')
                    view = loaded(parent)
                    result['parent_replacement'] = parent_selection(view)
                    assert result['parent_replacement'] == [], result['parent_replacement']
                    assert any(row['name'] == alias.name for row in view['rows'])
                finally:
                    try:
                        signal.pidfd_send_signal(fd, signal.SIGCONT)
                    except ProcessLookupError:
                        pass
                    os.close(fd)
                record('Up leaves a recreated directory link unselected even when it points to the same target')
                target.chmod(0o755)
                ev('key', 'alt+Up')
                loaded(fixture)
                click('sort')
                wait(lambda: files()['ui']['sortPopupVisible'], 'restore the general verification sort')
                ev('key', 'Down', 'Return')
                wait(lambda: files()['sort'] == 1 and not files()['busy'], 'restore size sorting')
                click('descending')
                wait(lambda: files()['descending'] and not files()['busy'], 'restore descending order')
            if args.address_path:
                path_fixture = fixture/'Address paths'
                raw = path_fixture/os.fsdecode(b'raw-\xff')
                literal = path_fixture/'raw-�'
                plain = path_fixture/'Plain'
                raw.mkdir(parents=True)
                plain.mkdir()
                (raw/'original.txt').touch()

                def address_submit(value=None):
                    ev('key', 'ctrl+l')
                    wait(lambda: files()['ui']['address']['focused'], 'the actual path editor has focus')
                    if value is not None:
                        ev('key', 'ctrl+a')
                        ev('type', '--clearmodifiers', str(value))
                        wait(lambda: files()['ui']['addressText'] == str(value), 'the path editor holds the typed path')
                    ev('key', 'Return')

                def new_listing(previous, path):
                    wait(lambda: files()['generation'] > previous, 'the request starts a new directory read')
                    return loaded(path)

                address_submit(path_fixture)
                loaded(path_fixture)
                choose(literal.name)
                before = loaded(literal)
                assert [row['name'] for row in before['rows']] == ['original.txt']
                address_submit()
                after = new_listing(before['generation'], literal)
                assert [row['name'] for row in after['rows']] == ['original.txt']

                literal.mkdir()
                (literal/'literal.txt').touch()
                ev('key', 'ctrl+l')
                wait(lambda: files()['ui']['address']['focused'], 'the displayed path is available for copying')
                ev('key', 'ctrl+a', 'ctrl+c', 'BackSpace')
                wait(lambda: files()['ui']['addressText'] == '', 'clear the address before pasting')
                ev('key', 'ctrl+v')
                wait(lambda: files()['ui']['addressText'] == str(literal), 'paste the literal Unicode path as a new draft')
                ev('key', 'Return')
                after = new_listing(after['generation'], literal)
                aliased_rows = [row['name'] for row in after['rows']]
                result['address_literal_rows'] = aliased_rows

                address_submit(plain)
                loaded(plain)
                ev('key', 'ctrl+l')
                ev('type', '--clearmodifiers', 'discard this draft')
                wait(lambda: files()['ui']['addressText'] == 'discard this draft', 'the address contains a draft')
                ev('key', 'Escape')
                wait(lambda: files()['ui']['addressText'] == str(plain) and files()['ui']['listingFocused'],
                     'Escape discards the path draft and returns to the list')
                ev('key', 'alt+Left')
                back = loaded(literal)
                result['address_after_escape'] = back['ui']['addressText']
                assert aliased_rows == ['literal.txt'], aliased_rows
                assert back['ui']['addressText'] == str(literal), back['ui']['addressText']
                record('submitting unchanged text keeps the raw directory; typing the literal path opens its distinct sibling')
                record('Escape leaves the address synchronized when actual Back changes the folder')

                address_submit(plain)
                before = loaded(plain)
                address_submit('.')
                after = new_listing(before['generation'], plain)
                assert after['ui']['addressText'] == str(plain)
                ev('key', 'alt+Left')
                loaded(literal)
                record('submitting an equivalent relative path refreshes once and preserves the Back destination')
                address_submit(fixture)
                loaded(fixture)
            if args.history_selection:
                history = fixture/'Navigation history'
                first, second, branch = (history/name for name in ('First', 'Second', 'Branch'))
                for path in (first, second, branch):
                    path.mkdir(parents=True)
                names = [f'entry-{i:02d}.txt' for i in range(24)]
                for name in names:
                    (first/name).write_text('same size')
                (second/'a.txt').write_text('original')
                (second/'b.txt').write_text('original')
                (branch/'branch.txt').write_text('branch')

                def navigate_history(path):
                    ev('key', 'ctrl+l', 'ctrl+a')
                    ev('type', '--clearmodifiers', str(path))
                    ev('key', 'Return')
                    return loaded(path)

                def history_selection(view):
                    rows = view['rows']
                    focus = rows[view['selected']]['name'] if view['selected'] >= 0 else None
                    return dict(selection=[rows[index]['name'] for index in view['selected_rows']], focus=focus)

                click('descending')
                wait(lambda: not files()['descending'], 'use stable ascending order for the history fixtures')
                navigate_history(first)
                list_focus()
                ev('key', 'End', 'shift+Up')
                expected = dict(selection=names[-2:], focus=names[-2])
                wait(lambda: history_selection(files()) == expected, 'choose two rows at the end of the real list')
                navigate_history(second)
                choose('b.txt', False)
                ev('key', 'alt+Left')
                returned = loaded(first)
                result['navigation_history_back'] = history_selection(returned)
                assert result['navigation_history_back'] == expected, result['navigation_history_back']

                def focus_in_view():
                    ui = files()['ui']
                    viewport = ui['listing']
                    for row in ui['visibleRows']:
                        if row['name'] == expected['focus']:
                            box = row['geometry']
                            return viewport['y'] <= box['y'] and box['y'] + box['height'] <= viewport['y'] + viewport['height']
                    return False

                wait(focus_in_view, 'Back reveals the previously focused row in the actual scrolling view')
                record('Back restores the two selected files and reveals the original keyboard focus')

                list_focus()
                ev('key', 'Escape')
                empty = dict(selection=[], focus=expected['focus'])
                wait(lambda: history_selection(files()) == empty, 'clear selection independently of keyboard focus')
                click('forward')
                assert history_selection(loaded(second)) == dict(selection=['b.txt'], focus='b.txt')
                ev('key', 'alt+Left')
                assert history_selection(loaded(first)) == empty
                record('Forward restores the other directory and Back remembers an explicitly empty selection')

                replacement = history/'replacement'
                replacement.write_text('new entry at the same path')
                assert replacement.stat().st_ino != (second/'b.txt').stat().st_ino
                replacement.replace(second/'b.txt')
                ev('key', 'alt+Right')
                assert history_selection(loaded(second))['selection'] == []
                record('Forward leaves a same-name replacement unselected')

                navigate_history(first)
                choose(names[4], False)
                ev('key', 'alt+Left')
                loaded(second)
                ev('key', 'alt+Left')
                assert history_selection(loaded(first)) == empty
                navigate_history(branch)
                assert not files()['ui']['forward']['enabled']
                choose('branch.txt', False)
                ev('key', 'alt+Left')
                assert history_selection(loaded(first)) == empty
                ev('key', 'alt+Right')
                assert history_selection(loaded(branch)) == dict(selection=['branch.txt'], focus='branch.txt')
                record('repeat visits have independent selections and a new branch replaces the old forward history')
                navigate_history(fixture)
            if args.list_navigation:
                directory = fixture/'Keyboard paging'
                directory.mkdir()
                for index in range(64):
                    (directory/f'file-{index:02}.txt').touch()
                (directory/'file-00.txt').chmod(0o444)

                def navigate_list(path):
                    ev('key', 'ctrl+l', 'ctrl+a')
                    ev('type', '--clearmodifiers', '--', str(path))
                    ev('key', 'Return')
                    loaded(path)
                    list_focus()

                def expect_list(index, selected):
                    def presented():
                        value = files()
                        ui = value.get('ui', {})
                        if (value['selected'] != index or value['selected_rows'] != selected
                                or not ui.get('listingFocused') or ui.get('selectedRows') != selected):
                            return None
                        viewport = ui['listing']
                        for row in ui['visibleRows']:
                            bounds = row['geometry']
                            if (row['index'] == index and viewport['y'] <= bounds['y']
                                    and bounds['y'] + bounds['height'] <= viewport['y'] + viewport['height'] + .5):
                                return ui
                    return wait(presented, f'visible row {index} with selection {selected}', 5)

                navigate_list(directory)
                ev('key', 'Home')
                ui = expect_list(0, [0])
                summary = ui['listingStatus']
                detail = ui['listingStatusDetail']
                assert summary.startswith('1 of 64 selected · Read-only'), summary
                assert detail.startswith('file-00.txt · ') and ' · Read-only' in detail, detail
                page = int(ui['listing']['height'] // ui['rowHeight'])
                assert 3 <= page < 32
                ev('key', 'Page_Down')
                expect_list(page, [page])
                ev('key', 'Page_Up')
                expect_list(0, [0])
                record('Page Down and Page Up select and reveal one visible page of files', rows_per_page=page)

                ev('key', 'shift+Page_Down')
                selected = list(range(page + 1))
                expect_list(page, selected)
                ev('key', 'shift+Page_Down')
                expect_list(page * 2, list(range(page * 2 + 1)))
                ev('key', 'shift+Page_Up')
                expect_list(page, selected)
                record('Shift paging extends and contracts the original range across multiple pages')

                ev('key', 'ctrl+End')
                expect_list(63, selected)
                ev('key', 'ctrl+Page_Up')
                expect_list(63 - page, selected)
                ev('key', 'ctrl+Page_Down')
                expect_list(63, selected)
                ev('key', 'ctrl+Home')
                expect_list(0, selected)
                record('Ctrl with Page Up, Page Down, Home and End moves focus without changing selection')

                ev('key', 'Home', 'ctrl+End')
                moved = expect_list(63, [0])
                assert (moved['listingStatus'], moved['listingStatusDetail']) == (summary, detail)
                record('the status and accessible detail describe the selected read-only file after Ctrl+End',
                       summary=summary, detail=detail)
                ev('key', 'ctrl+space')
                expect_list(63, [0, 63])
                ev('key', 'ctrl+k', 'ctrl+space')
                expect_list(62, [0, 62, 63])
                ev('key', 'ctrl+j', 'ctrl+space')
                ui = expect_list(63, [0, 62])
                assert not ui['previewOpened']
                ev('key', 'ctrl+shift+Up')
                expect_list(62, [0, 62, 63])
                record('Ctrl+Space toggles the focused file and supplies the next range anchor without opening Preview')

                ev('key', 'Home')
                expect_list(0, [0])

                ev('key', 'shift+End')
                expect_list(63, list(range(64)))
                ev('key', 'shift+Home')
                ui = expect_list(0, [0])
                row = next(row for row in ui['visibleRows'] if row['index'] == 2)
                ev('keydown', 'Control_L')
                try:
                    click_box(row['geometry'])
                finally:
                    ev('keyup', 'Control_L')
                expect_list(2, [0, 2])
                ev('key', 'ctrl+shift+Page_Down')
                expect_list(page + 2, [0, *range(2, page + 3)])
                record('Shift Home and End keep the range anchor, and Ctrl+Shift paging adds to a disjoint selection')

                for edge, index, wheel_button, page_key in (
                        ('Home', 0, 5, 'Page_Up'), ('End', 63, 4, 'Page_Down')):
                    ev('key', edge)
                    ui = expect_list(index, [index])
                    ev('mousemove', *box_point(ui['listing']))
                    for _ in range(6):
                        ev('click', wheel_button)
                        time.sleep(.07)

                    def scrolled_away():
                        value = files()
                        if abs(value['ui']['contentY'] - ui['contentY']) > ui['rowHeight'] * 2:
                            return value

                    away = wait(scrolled_away, 'mouse wheel scrolls away from the focused edge')
                    assert away['selected'] == index and away['selected_rows'] == [index]
                    ev('key', page_key)
                    expect_list(index, [index])
                record('paging at either boundary reveals the focused row after mouse scrolling')

                def list_output(width, height, scale):
                    if remote:
                        reply = remote.configure_output(width, height, scale)
                    else:
                        reply = control.request('configure_output', width=width, height=height, scale=scale)
                    assert reply['status'] == 'accepted', reply
                    wait(lambda: state()['outputs'][0]['configuration_id'] == reply['configuration_id']
                         and files()['ui']['scale'] == scale and not window()['layout_pending'],
                         'Files is presented after the output change')

                output = state()['outputs'][0]
                list_output(640, 480, 1.5)
                ev('key', 'Home')
                narrow = expect_list(0, [0])
                narrow_page = max(1, int(narrow['listing']['height'] // narrow['rowHeight']))
                assert narrow_page < page, (page, narrow_page)
                ev('key', 'Page_Down')
                expect_list(narrow_page, [narrow_page])
                record('paging uses the shorter list viewport at 640 by 480 and 1.5x', rows_per_page=narrow_page)
                list_output(output['width'], output['height'], output['scale'])
                navigate_list(fixture)
            if args.rename_draft:
                rename_folder = fixture/'Rename draft'
                rename_folder.mkdir()
                ordinary = rename_folder/'report-😀.tar.gz'
                hidden_name = rename_folder/'.profile'
                directory = rename_folder/'Planning.v2'
                raw = rename_folder/os.fsdecode(b'raw-\xff.txt')
                control_name = rename_folder/'line\nbreak.txt'
                directory.mkdir()
                for path in (ordinary, hidden_name, raw, control_name):
                    path.write_bytes(b'original bytes')

                def show_path(path):
                    ev('key', 'ctrl+l', 'ctrl+a')
                    ev('type', '--clearmodifiers', str(path))
                    ev('key', 'Return')
                    return loaded(path)

                def open_rename(display_name, keyboard='F2'):
                    choose(display_name, False)
                    opening = files()['ui']['operationOpening']
                    if keyboard:
                        ev('key', keyboard)
                    else:
                        click('renameTask')
                    value = wait(lambda: ui if (ui := files()['ui'])['operationVisible']
                                 and ui['operationOpening'] > opening and ui['destination']['focused'] else None,
                                 'the actual Rename editor is focused')
                    return dict(text=value['destinationText'], selection=value['destinationSelection'],
                                accepts=value['operationAccept']['enabled'])

                def cancel_rename():
                    ev('key', 'Escape')
                    wait(lambda: not files()['ui']['operationVisible'], 'the Rename editor cancels')

                def rename_and_undo(original, typed, renamed):
                    identity = original.stat().st_ino
                    ev('type', '--clearmodifiers', typed)
                    wait(lambda: files()['ui']['destinationText'] == renamed.name
                         and files()['ui']['operationAccept']['enabled'], 'the typed name is eligible')
                    ev('key', 'Return')
                    wait(lambda: renamed.exists() and not files()['task_busy']
                         and not files()['ui']['operationVisible'], 'the queued Rename completes')
                    assert not original.exists() and renamed.stat().st_ino == identity and renamed.read_bytes() == b'original bytes'
                    view = loaded(rename_folder)
                    selection = [view['rows'][i]['name'] for i in view['selected_rows']]
                    focused = view['rows'][view['selected']]['name'] if view['selected'] >= 0 else ''
                    assert (selection, focused) == ([renamed.name], renamed.name), (selection, focused)
                    click('undoTask')
                    wait(lambda: original.exists() and not files()['task_busy'], 'Undo restores the original entry')
                    assert not renamed.exists() and original.stat().st_ino == identity
                    loaded(rename_folder)

                show_path(rename_folder)
                result['rename_editor'] = dict(ordinary=open_rename(ordinary.name, keyboard='Return'))
                assert files()['ui']['inlineRename']
                cancel_rename()
                result['rename_editor']['raw'] = open_rename('raw-�.txt', keyboard=False)
                cancel_rename()
                assert result['rename_editor']['ordinary'] == dict(text=ordinary.name, selection='report-😀.tar', accepts=False)
                assert result['rename_editor']['raw'] == dict(text='', selection='', accepts=False)

                open_rename(ordinary.name)
                ev('key', 'Return')
                wait(lambda: files()['ui']['operationVisible'] and not files()['ui']['operationAccept']['enabled'],
                     'an unchanged name leaves the Rename editor open')
                rename_and_undo(ordinary, 'updated', rename_folder/'updated.gz')
                record('F2 preserves the suffix and keeps the renamed inode selected and focused before Undo')

                for path in (directory, hidden_name):
                    assert open_rename(path.name) == dict(text=path.name, selection=path.name, accepts=False)
                    cancel_rename()
                record('a dotted folder and a leading-dot filename select the full name')

                for path, display_name in ((raw, 'raw-�.txt'), (control_name, r'line\nbreak.txt')):
                    assert open_rename(display_name, keyboard=False) == dict(text='', selection='', accepts=False)
                    previous = files()['task_history']
                    ev('key', 'Return')
                    wait(lambda: files()['ui']['operationVisible'] and not files()['ui']['operationAccept']['enabled'],
                         'the raw name requires an explicit destination')
                    assert path.exists() and files()['task_history'] == previous
                    rename_and_undo(path, 'safe.txt', rename_folder/'safe.txt')
                record('lossy display names open a blank field and only an explicit new name starts a reversible task')

                def rename_during_navigation(source, target, steer):
                    source.write_text('original while the worker is held')
                    wait(lambda: not files()['busy'] and any(row['name'] == source.name for row in files()['rows']),
                         'the original folder lists the new rename fixture')
                    open_rename(source.name)
                    ev('type', '--clearmodifiers', target.stem)
                    wait(lambda: files()['ui']['destinationText'] == target.name, 'the actual Rename draft has the target name')
                    arm, notice = (task_gate/name for name in ('arm', 'held.json'))
                    notice.unlink(missing_ok=True)
                    arm.touch()
                    ev('key', 'Return')
                    holder = wait(lambda: read('task-gate-control/held.json'), 'the worker pauses after renaming the real file')
                    held = _transport.identity(holder['pid'])
                    assert held['start_ticks'] == holder['start_ticks'] and holder['parent'] == app_pid
                    with os.fdopen(os.pidfd_open(holder['pid']), 'rb') as pidfd:
                        try:
                            assert not source.exists() and target.is_file()
                            wait(lambda: not files()['ui']['operationVisible'], 'the rename modal has closed')
                            steer()
                        finally:
                            arm.unlink()
                            signal.pidfd_send_signal(pidfd.fileno(), signal.SIGCONT)
                    wait(lambda: not files()['task_busy'] and files()['task']['state'] == 'completed',
                         'the original held rename finishes')

                def selected_in(path):
                    view = loaded(path)
                    return [view['rows'][index]['name'] for index in view['selected_rows']]

                rename_during_navigation(rename_folder/'hold-selection.txt', rename_folder/'finished-selection.txt',
                                         lambda: choose(ordinary.name, False))
                assert selected_in(rename_folder) == [ordinary.name]
                record('a late rename completion preserves a newer selection in the same folder')

                def switch_directory():
                    show_path(fixture/'Alpha')
                    choose('note.txt', False)

                rename_during_navigation(rename_folder/'hold-navigation.txt', rename_folder/'finished-navigation.txt',
                                         switch_directory)
                assert selected_in(fixture/'Alpha') == ['note.txt']
                record('a late rename completion preserves the newly opened folder and selection')
                show_path(fixture)
            if args.publication_replacement:
                folder = fixture/'Publication'
                folder.mkdir()
                source, target = folder/'before.txt', folder/'after.txt'
                source.write_bytes(b'identical bytes in two inodes')
                original_inode = source.stat().st_ino
                ev('key', 'ctrl+l', 'ctrl+a')
                ev('type', '--clearmodifiers', str(folder))
                ev('key', 'Return')
                loaded(folder)
                choose(source.name, False)
                ev('key', 'F2')
                wait(lambda: files()['ui']['destination']['focused'], 'the actual Rename editor is focused')
                ev('type', '--clearmodifiers', target.stem)
                wait(lambda: files()['ui']['destinationText'] == target.name, 'the Rename editor holds the requested name')
                arm = task_gate/'arm'
                (task_gate/'held.json').unlink(missing_ok=True)
                arm.touch()
                ev('key', 'Return')
                held = wait(lambda: read('task-gate-control/held.json'), 'the real worker pauses after publishing the rename')
                assert held['parent'] == app_pid and _transport.identity(held['pid'])['start_ticks'] == held['start_ticks']
                pidfd = os.pidfd_open(held['pid'])
                displaced = fixture/'retained-original.txt'
                try:
                    assert not source.exists() and target.stat().st_ino == original_inode
                    target.rename(displaced)
                    shutil.copy2(displaced, target)
                    replacement_inode = target.stat().st_ino
                    assert replacement_inode != original_inode and target.read_bytes() == displaced.read_bytes()
                finally:
                    arm.unlink()
                    try:
                        signal.pidfd_send_signal(pidfd, signal.SIGCONT)
                    finally:
                        os.close(pidfd)
                task = wait(lambda: value['task'] if not (value := files())['task_busy']
                            and value['task'].get('state') == 'needs_attention' else None,
                            'the replaced publication is available for review')
                view = loaded(folder)
                assert not view['selected_rows'] and not task.get('undo_available')
                assert task['mutations'][-1]['state'] == 'prepared'
                click('taskHistory')
                review = wait(lambda: next((item for item in files()['ui']['recoveryButtons']
                                            if item['id'] == task['id'] and item['geometry']['enabled']), None),
                              'the interrupted rename can be reviewed in History')
                click_box(review['geometry'])
                wait(lambda: files()['ui']['recoveryVisible'], 'the real recovery dialog opens')
                assert not files()['ui']['recoveryPlan']['can_apply']
                assert not source.exists() and displaced.stat().st_ino == original_inode
                assert target.stat().st_ino == replacement_inode
                record('Rename records the occupied publication for review without selecting or moving the replacement')
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['recoveryVisible'], 'the recovery dialog closes')
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['historyVisible'], 'History closes')
                ev('key', 'alt+Left')
                loaded(fixture)
            if args.undo_source_race:
                folder = fixture/'Undo source'
                folder.mkdir()
                source, output = folder/'before.txt', folder/'after.txt'
                source.write_bytes(b'the same bytes in a different inode')
                original_inode = source.stat().st_ino
                ev('key', 'ctrl+l', 'ctrl+a')
                ev('type', '--clearmodifiers', str(folder))
                ev('key', 'Return')
                loaded(folder)
                choose(source.name, False)
                ev('key', 'F2')
                wait(lambda: files()['ui']['destination']['focused'], 'the real Rename dialog accepts input')
                ev('type', '--clearmodifiers', output.stem)
                wait(lambda: files()['ui']['destinationText'] == output.name, 'the real Rename draft holds the new name')
                ev('key', 'Return')
                wait(lambda: output.exists() and not files()['task_busy'], 'the rename completes normally')
                task = files()['task']
                assert task['state'] == 'completed' and output.stat().st_ino == original_inode
                (task_gate/'held.json').unlink(missing_ok=True)
                (task_gate/'arm-undo').touch()
                click('undoTask')
                held = wait(lambda: read('task-gate-control/held.json'), 'Undo pauses after writing its original move intent')
                assert held['parent'] == app_pid and _transport.identity(held['pid'])['start_ticks'] == held['start_ticks']
                pidfd = os.pidfd_open(held['pid'])
                genuine, substitute = (fixture/name for name in ('genuine-result.txt', 'kept-replacement.txt'))
                try:
                    assert not source.exists() and output.stat().st_ino == original_inode
                    output.rename(genuine)
                    shutil.copy2(genuine, output)
                    replacement_inode = output.stat().st_ino
                finally:
                    try:
                        signal.pidfd_send_signal(pidfd, signal.SIGCONT)
                    finally:
                        os.close(pidfd)
                wait(lambda: not files()['task_busy'] and 'verified item changed' in files()['task_message'],
                     'Files reports that Undo stopped before moving the changed result')
                assert files()['task']['id'] == task['id'] and files()['task']['state'] == 'completed'
                assert files()['task']['undo_available'] and files()['task']['mutations'] == task['mutations']
                assert not source.exists() and output.stat().st_ino == replacement_inode
                assert genuine.stat().st_ino == original_inode != replacement_inode
                record('the real Undo rejects a replacement introduced after recording the move intent')
                output.rename(substitute)
                genuine.rename(output)
                click('undoTask')
                wait(lambda: source.exists() and not files()['task_busy'] and files()['task']['state'] == 'undone',
                     'Undo retries with the original inode restored')
                assert source.stat().st_ino == original_inode and not output.exists()
                assert substitute.stat().st_ino == replacement_inode
                record('the original Undo becomes usable again after the verified inode returns')
                ev('key', 'alt+Left')
                loaded(fixture)
            if args.target_parent_race:
                for operation, arm_name in (('move', 'arm-parent'), ('copy', 'arm-copy')):
                    directory = fixture/'Target folder'
                    directory.mkdir()
                    retained = fixture/'Original target folder'
                    source, target = fixture/'a.txt', directory/f'dispatched-{operation}.txt'
                    original_inode = source.stat().st_ino
                    (task_gate/'held.json').unlink(missing_ok=True)
                    arm = task_gate/arm_name
                    arm.write_text(str(target))
                    choose(source.name, False)
                    click(operation+'Task')
                    wait(lambda: files()['ui']['operationVisible'], f'actual {operation} confirmation opens')
                    click('destination')
                    ev('key', 'ctrl+a')
                    ev('type', '--clearmodifiers', str(target))
                    ev('key', 'Return')
                    held = wait(lambda: read('task-gate-control/held.json'),
                                f'the real {operation} worker reaches its directory-change test point')
                    assert held['parent'] == app_pid and _transport.identity(held['pid'])['start_ticks'] == held['start_ticks']
                    pidfd = os.pidfd_open(held['pid'])
                    try:
                        if operation == 'copy':
                            stage = Path(held['stage'])
                            assert stage.parent == directory and stage.is_dir()
                            arm.unlink()
                        directory.rename(retained)
                        directory.mkdir()
                        (directory/'other.txt').write_text('unchanged')
                    finally:
                        try:
                            signal.pidfd_send_signal(pidfd, signal.SIGCONT)
                        finally:
                            os.close(pidfd)
                    task = wait(lambda: value['task'] if not (value := files())['task_busy']
                                and value['task'].get('destination') == str(target) else None,
                                f'the real {operation} publishes its terminal receipt')
                    assert task['state'] == 'failed' and 'destination folder changed' in task['message'], task
                    assert not task['mutations'] and not task['undo_available']
                    assert source.stat().st_ino == original_inode and source.read_text() == 'abc'
                    assert not list(retained.iterdir()) and list(directory.iterdir()) == [directory/'other.txt']
                    assert (directory/'other.txt').read_text() == 'unchanged'
                    if operation == 'copy':
                        assert task['bytes_done'] == source.stat().st_size and task['stage_removed']
                        record('a real Copy rejects the replacement folder and removes its stage from the original folder')
                    else:
                        record('a real queued Move rejects a same-name replacement folder after journaling its intent')
                    (directory/'other.txt').unlink()
                    directory.rmdir()
                    retained.rmdir()
                    wait(lambda: all(row['name'] not in (directory.name, retained.name) for row in files()['rows']),
                         'Files refreshes after removing the disposable directory fixture')
            if args.relocated_publication_recovery:
                directory, retained = fixture/'Selected folder', fixture/'Relocated folder'
                directory.mkdir()
                source, target = fixture/'a.txt', directory/'moved.txt'
                original_inode = source.stat().st_ino
                (task_gate/'relocate-destination').write_text(json.dumps(dict(destination=str(target), retained=str(retained))))
                wait(lambda: any(row['name'] == directory.name for row in files()['rows']),
                     'Files lists the newly selected destination folder')
                choose(source.name, False)
                click('moveTask')
                wait(lambda: files()['ui']['operationVisible'], 'the actual Move confirmation opens')
                click('destination')
                ev('key', 'ctrl+a')
                ev('type', '--clearmodifiers', str(target))
                ev('key', 'Return')
                task = wait(lambda: value['task'] if not (value := files())['task_busy']
                            and value['task'].get('state') == 'needs_attention'
                            and value['task'].get('destination') == str(target) else None,
                            'the published Move is available for review')
                published = retained/target.name
                assert published.stat().st_ino == original_inode and not source.exists() and not target.exists()
                click('taskHistory')
                review = wait(lambda: next((item for item in files()['ui']['recoveryButtons']
                                            if item['id'] == task['id'] and item['geometry']['enabled']), None),
                              'the relocated Move can be reviewed in History')
                click_box(review['geometry'])
                plan = wait(lambda: value['recoveryPlan'] if (value := files()['ui'])['recoveryVisible']
                            and value['recoveryPlan']['target_id'] == task['id'] else None,
                            'the actual review shows the recovery plan')
                assert plan['can_apply'] and str(published) in plan['actions'][0], plan
                click('recoveryAccept')
                wait(lambda: source.exists() and not files()['task_busy'] and files()['task']['state'] == 'recovered',
                     'confirming the real review returns the original file')
                assert source.stat().st_ino == original_inode and source.read_text() == 'abc'
                assert not list(retained.iterdir()) and (directory/'other.txt').read_text() == 'unchanged'
                record('Files reviews the relocated inode, then returns it without changing the replacement directory')
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['historyVisible'], 'History closes after recovering the move')
                (directory/'other.txt').unlink()
                directory.rmdir()
                retained.rmdir()
                wait(lambda: all(row['name'] not in (directory.name, retained.name) for row in files()['rows']),
                     'Files refreshes after removing the disposable directory fixture')
            if args.preview_neighbors:
                neighbors = fixture/'Preview neighbors'
                neighbors.mkdir()
                folder = neighbors/'Folder'
                folder.mkdir()
                (neighbors/'Folder link').symlink_to(folder, target_is_directory=True)
                names = ['a.txt', 'b.txt', 'c.txt', 'd.txt']
                for name in names:
                    (neighbors/name).write_text(f'text for {name}')

                def preview_file(name):
                    return wait(lambda: value if (value := files())['ui']['previewOpened']
                                and value['preview']['name'] == name and value['preview']['status'] == 'ready'
                                else None, f'Quick Preview renders {name}')

                def close_preview():
                    ev('key', 'Escape')
                    wait(lambda: not files()['ui']['previewVisible'] and files()['ui']['listingFocused'],
                         'close Quick Preview and return focus to the list')

                click('descending')
                wait(lambda: not files()['descending'], 'ascending order for the preview fixture')
                ev('key', 'ctrl+l', 'ctrl+a')
                ev('type', '--clearmodifiers', str(neighbors))
                ev('key', 'Return')
                loaded(neighbors)
                choose('a.txt', False)
                # Compare the first panel creation with reopening the same
                # selection. Include input delivery and state publication.
                result['preview_open_ms'] = []
                for attempt in range(3):
                    start_ns = time.monotonic_ns()
                    ev('key', 'space')
                    view = wait(lambda: value if (value := files())['ui']['previewOpened']
                                and value['preview']['status'] == 'ready' and value['preview']['name'] == 'a.txt'
                                and value['ui']['previewTextPrefix'] == 'text for a.txt' else None,
                                'Quick Preview text control contains the selected file')
                    result['preview_open_ms'].append(round((time.monotonic_ns()-start_ns)/1e6))
                    if attempt == 0:
                        result['preview_first_has_previous'] = view['ui']['previewPrevious']['enabled']
                    assert view['ui']['previewTextLength'] == len('text for a.txt')
                    close_preview()
                record(f"Quick Preview opens and reopens a.txt in {result['preview_open_ms']} ms")

                choose('b.txt', False)
                ev('key', 'ctrl+j')
                wait(lambda: (value := files())['rows'][value['selected']]['name'] == 'c.txt'
                     and [value['rows'][index]['name'] for index in value['selected_rows']] == ['b.txt'],
                     'move keyboard focus independently of the selected file')
                ev('key', 'space')
                preview_file('b.txt')
                click('previewNext')
                next_view = wait(lambda: value if (value := files())['preview']['status'] == 'ready'
                                 and value['preview']['name'] != 'b.txt' else None,
                                 'the actual Next file button renders a different file')
                result['preview_next_from_unfocused_selection'] = next_view['preview']['name']
                assert result['preview_next_from_unfocused_selection'] == 'c.txt', result['preview_next_from_unfocused_selection']
                assert not result['preview_first_has_previous']
                click('previewNext')
                assert not preview_file('d.txt')['ui']['previewNext']['enabled']
                click('previewPrevious')
                after = preview_file('c.txt')
                assert [after['rows'][index]['name'] for index in after['selected_rows']] == ['c.txt']
                close_preview()
                record('Quick Preview navigates from the displayed file and stops at the file bounds without selecting folders')

                choose('a.txt', False)
                ev('key', 'ctrl+j', 'ctrl+j', 'ctrl+space')
                def pair_selected():
                    value = files()
                    return [value['rows'][i]['name'] for i in value['selected_rows']] == ['a.txt', 'c.txt']
                wait(pair_selected, 'select two nonadjacent documents')
                ev('key', 'space')
                last = preview_file('c.txt')['ui']
                assert not last['previewNext']['enabled'] and last['previewPosition'] == '2 / 2'
                time.sleep(0.25)  # Allow the selected document to paint before saving the screenshot.
                capture(session['display'], session['xauthority'], run/'preview-selected.png', session['host_window'])
                ev('key', 'Left')
                first_pair = preview_file('a.txt')['ui']
                assert not first_pair['previewPrevious']['enabled'] and first_pair['previewPosition'] == '1 / 2'
                ev('key', 'Right')
                preview_file('c.txt')
                click('previewPrevious')
                preview_file('a.txt')
                click('previewNext')
                preview_file('c.txt')
                close_preview()
                assert pair_selected()
                record('arrow keys and buttons visit only selected documents and preserve both selections')

                choose('Folder link', False)
                ev('key', 'shift+Down', 'ctrl+k')
                wait(lambda: (value := files())['rows'][value['selected']]['name'] == 'Folder link'
                     and len(value['selected_rows']) == 2, 'select a folder link and a text file with the folder focused')
                ev('key', 'space')
                first = preview_file('a.txt')
                assert not first['ui']['previewPrevious']['enabled']
                inserted = neighbors/'0.txt'
                inserted.write_text('text for 0.txt')
                wait(lambda: (value := files())['generation'] > first['generation']
                     and value['ui']['previewPrevious']['enabled'] and value['preview']['name'] == 'a.txt',
                     'the watcher enables Previous after a real file insertion')
                click('previewPrevious')
                assert not preview_file(inserted.name)['ui']['previewPrevious']['enabled']
                close_preview()
                record('mixed selection previews only its file and a live insert updates its navigation')

                from PIL import Image
                for name, color in [('e.png', 'blue'), ('f.png', 'green')]:
                    Image.new('RGB', (200, 100), color).save(neighbors/name)
                wait(lambda: not files()['busy'] and files()['rows'][-1]['name'] == 'f.png',
                     'the watcher adds the two images')
                choose('e.png', False)
                ev('key', 'space')
                preview_file('e.png')
                ev('key', 'Right')
                preview_file('f.png')
                ev('key', 'Left')
                preview_file('e.png')
                close_preview()
                record('Left and Right navigate adjacent images while the picture fits')
                ev('key', 'alt+Left')
                loaded(fixture)
            if (args.context_menu or args.context_menu_resize or args.copy_location or args.folder_new_tab or args.duplicate
                    or args.properties or args.batch_rename or args.favorite_menu or args.folder_new_window):
                def selected_names():
                    value = files()
                    return {value['rows'][i]['name'] for i in value['selected_rows']}

                def file_row(name):
                    def in_view():
                        ui = files()['ui']
                        viewport = ui['listing']
                        for row in ui['visibleRows']:
                            if row['name'] != name:
                                continue
                            box = row['geometry']
                            top = max(box['y'], viewport['y'])
                            bottom = min(box['y'] + box['height'], viewport['y'] + viewport['height'])
                            if bottom - top > 6:
                                return dict(row, geometry=dict(box, y=top, height=bottom - top))
                    return wait(in_view, 'the named row is visible: '+name)

                def show_row_menu(name):
                    wait(lambda: (ui := files()['ui'])['listingFocused'] and not ui['contextVisible']
                         and not files()['busy'] and files()['generation'] == ui['generation'],
                         'the previous menu is closed and the current listing has focus')
                    row = file_row(name)
                    ev('mousemove', *box_point(row['geometry']), 'click', 3)
                    wait(lambda: (ui := files()['ui'])['contextEntries'] and ui['contextRow'] == row['index'],
                         'the right click opens the intended row menu')

                def show_background_menu():
                    ui = files()['ui']
                    box = ui['listing']
                    blank = dict(box, y=box['y'] + box['height'] - 12, height=8)
                    ev('mousemove', *box_point(blank), 'click', 3)
                    wait(lambda: (ui := files()['ui'])['contextEntries'] and ui['contextRow'] == -1,
                         'the right click opens the empty-space menu')

                def menu_item(text):
                    previous = None
                    changed_at = time.monotonic()

                    def settled():
                        nonlocal previous, changed_at
                        ui = files()['ui']
                        entries = ui['contextEntries']
                        outer = ui['contextGeometry']
                        if entries != previous:
                            previous = entries
                            changed_at = time.monotonic()
                        if not entries or not outer or time.monotonic() - changed_at < .1:
                            return None
                        boxes = [item['geometry'] for item in entries]
                        if any(first['y'] + first['height'] > second['y'] for first, second in zip(boxes, boxes[1:])):
                            return None
                        return next((item['geometry'] for item in entries if item['text'] == text), None)

                    return wait(settled, 'the actual menu item '+text)

                def choose_menu_item(text):
                    item = menu_item(text)
                    assert item['enabled']
                    click_box(item)

                def focus_menu_item(text):
                    for _ in files()['ui']['contextEntries']:
                        item = menu_item(text)
                        assert item['enabled']
                        if item['focused']:
                            return
                        ev('key', 'Down')
                    wait(lambda: menu_item(text)['focused'], 'keyboard focus reaches '+text)

                def show_folder(path):
                    ev('key', 'ctrl+l')
                    ev('type', '--clearmodifiers', str(path))
                    ev('key', 'Return')
                    loaded(path)

            if args.favorite_menu:
                parent = fixture/'Favorites menu'
                raw = parent/os.fsdecode(b'raw-\xff')
                raw.mkdir(parents=True)
                link = parent/'Read-only folder link'
                link.symlink_to(fixture/'Readonly', target_is_directory=True)
                document = parent/'Not a folder.txt'
                document.touch()
                record_name = 'state/luma/files-favorites.json'
                add = 'Add to Favorites'
                remove = 'Remove from Favorites'

                def favorite_menu_paths(paths):
                    expected = [str(path) for path in paths]
                    wait(lambda: read(record_name).get('paths') == expected
                         and [row['key'] for row in files()['favorites']]
                         == [os.fsencode(path).hex() for path in paths],
                         'Favorites stores the exact path bytes and updates the sidebar')

                def raw_favorite():
                    return wait(lambda: next((entry for entry in files()['ui']['favoriteRows']
                                              if entry['path'] == str(parent/'raw-�')), None),
                                'the added favorite has a visible sidebar button')

                def press_favorite_action(text):
                    wait(lambda: files()['ui']['listingFocused'] and not files()['ui']['contextVisible'],
                         'the original listing has focus before opening the keyboard menu')
                    ev('key', 'shift+F10')
                    current = menu_item('Open Folder')
                    assert current['focused']
                    focus_menu_item(text)
                    ev('key', 'Return')

                show_folder(parent)
                show_row_menu('raw-�')
                choose_menu_item(add)
                favorite_menu_paths([raw])
                assert files()['path'] == str(parent) and selected_names() == {'raw-�'}
                click_box(raw_favorite()['open'])
                loaded(parent/'raw-�')
                ev('key', 'alt+Left')
                loaded(parent)
                record('the folder row saves a raw Linux filename, opens it from the sidebar, and keeps the parent in Back history')

                choose(link.name, False)
                press_favorite_action(add)
                favorite_menu_paths([raw, link])
                assert files()['path'] == str(parent) and selected_names() == {link.name}
                press_favorite_action(remove)
                favorite_menu_paths([raw])
                assert files()['path'] == str(parent)
                record('keyboard commands add and remove the read-only folder link without navigating the listing')

                show_row_menu('raw-�')
                choose_menu_item(remove)
                favorite_menu_paths([])
                show_row_menu('raw-�')
                choose_menu_item(add)
                favorite_menu_paths([raw])
                show_row_menu('raw-�')
                point = box_point(menu_item(remove))
                renamed = parent/'Renamed folder'
                ev('mousemove', *point, 'mousedown', 1)
                try:
                    generation = files()['generation']
                    raw.rename(renamed)
                    wait(lambda: (value := files())['generation'] > generation and not value['ui']['contextVisible'],
                         'renaming the source folder dismisses its old menu')
                finally:
                    ev('mouseup', 1)
                favorite_menu_paths([raw])
                click_box(raw_favorite()['remove'])
                favorite_menu_paths([])
                list_focus()
                record('the row action removes the raw-byte favorite and a stale menu press leaves the saved entry intact')

                show_row_menu(document.name)
                assert not {add, remove}.intersection(entry['text'] for entry in files()['ui']['contextEntries'])
                ev('key', 'Escape')
                wait(lambda: files()['ui']['listingFocused'], 'the regular file list regains focus')
                show_folder(fixture)
                record('the regular-file context menu leaves the folder-only favorite actions hidden')

            if args.context_menu_resize:
                source = fixture/'Short context menu'
                source.mkdir()
                item = source/'Inspect me.txt'
                item.write_text('Original Properties target\n')
                show_folder(source)
                original_output = state()['outputs'][0]

                def context_focus():
                    return next((row['text'] for row in files()['ui']['contextEntries']
                                 if row['geometry']['focused']), None)

                def properties_in_view(*, focused):
                    ui = files()['ui']
                    outer = ui['contextGeometry']
                    if not ui['contextVisible'] or not outer or outer['y'] < 0:
                        return None
                    if outer['y'] + outer['height'] > window()['height'] + 1:
                        return None
                    viewport = ui.get('contextViewport') or outer
                    return next((row['geometry'] for row in ui['contextEntries'] if row['text'] == 'Properties'
                                 and (not focused or row['geometry']['focused'])
                                 and row['geometry']['y'] >= viewport['y']
                                 and row['geometry']['y'] + row['geometry']['height'] <= viewport['y'] + viewport['height']), None)

                def check_properties():
                    properties = wait(lambda: (ui := files()['ui'])['propertiesVisible'] and ui['properties'],
                                      'Properties opens for the original selected file')
                    assert properties['name'] == item.name
                    ev('key', 'Escape')
                    wait(lambda: not files()['ui']['propertiesVisible'] and files()['ui']['listingFocused'],
                         'Properties closes back to the same file list')

                choose(item.name, False)
                ev('key', 'shift+F10')
                wait(context_focus, 'the context menu starts with a focused command')
                for _ in range(18):
                    current = context_focus()
                    if current == 'Properties':
                        break
                    ev('key', 'Down')
                    wait(lambda: (name := context_focus()) and name != current, 'focus moves to another menu command')
                assert context_focus() == 'Properties'
                resize_file_output(320, 240, original_output['scale'])
                wait(lambda: properties_in_view(focused=True), 'shrinking the desktop keeps the focused menu action in view')
                ev('key', 'Return')
                check_properties()
                record('shrinking an open row menu keeps the focused Properties visible and activates the original file')

                show_row_menu(item.name)
                outer = wait(lambda: files()['ui']['contextGeometry'], 'the short row menu has visible bounds')
                ev('mousemove', *box_point(outer))
                for _ in range(12):
                    if properties_in_view(focused=False):
                        break
                    first_y = files()['ui']['contextEntries'][0]['geometry']['y']
                    ev('click', 5)
                    wait(lambda: files()['ui']['contextEntries'][0]['geometry']['y'] != first_y,
                         'the delivered wheel step scrolls the menu')
                    menu_item('Properties')
                menu_item('Properties')
                click_box(wait(lambda: not files()['ui'].get('contextMoving') and properties_in_view(focused=False),
                               'wheel scrolling settles with the last action fully in view'))
                check_properties()
                record('the wheel scrolls the short menu to a clickable final action')
                resize_file_output(original_output['width'], original_output['height'], original_output['scale'])
                show_folder(fixture)

            if args.batch_rename:
                source = fixture/'Batch rename'
                source.mkdir()
                names = ('Draft a.txt', 'Draft b.txt', 'Draft folder')
                (source/names[0]).write_bytes(b'shared content')
                os.link(source/names[0], source/names[1])
                (source/names[2]).mkdir()
                (source/names[2]/'note').write_bytes(b'nested file')
                (source/'Occupied a.txt').write_bytes(b'keep this file')
                (source/'.hidden a.txt').write_bytes(b'keep hidden file')
                before_paths = {name: (source/name).stat().st_ino for name in names}
                show_folder(source)
                if files()['hidden']:
                    click('hidden')
                    wait(lambda: not files()['hidden']
                         and all(row['name'] != '.hidden a.txt' for row in files()['rows']),
                         'the collision fixture is hidden in the original listing')
                    loaded(source)
                def select_all_files():
                    click_box(file_row(names[0])['geometry'])
                    wait(lambda: files()['ui']['listingFocused'] and not files()['busy'],
                         'the real listing is ready for selection')
                    ev('key', 'ctrl+a')
                    wait(lambda: selected_names() == {*names, 'Occupied a.txt'}, 'the complete visible selection')

                def rename_input(element, value):
                    click_box(files()['ui'][element])
                    ev('key', 'ctrl+a')
                    if value:
                        ev('type', '--clearmodifiers', value)
                    else:
                        ev('key', 'BackSpace')

                def preview():
                    ui = files()['ui']
                    return ui['batchRenamePreview'] if ui.get('batchRenameVisible') else {}

                def confirm():
                    click_box(wait(lambda: (button := files()['ui']['batchRenameAccept']).get('enabled') and button,
                                   'the preview can be submitted'))

                select_all_files()
                show_row_menu(names[0])
                choose_menu_item('Batch Rename…')
                wait(lambda: files()['ui']['batchRenameVisible'], 'the row menu opens the batch preview')
                assert not files()['ui']['batchRenameAccept']['enabled']
                rename_input('batchRenameFind', 'Draft')
                rename_input('batchRenameReplacement', 'Occupied')
                wait(lambda: 'would conflict' in preview().get('error', ''), 'the visible collision disables Rename')
                assert not files()['ui']['batchRenameAccept']['enabled']
                assert all((source/name).exists() for name in names)

                rename_input('batchRenameReplacement', 'Final')
                expected = {name: name.replace('Draft', 'Final') for name in names}
                proposal = wait(lambda: value if (value := preview()).get('items')
                                and {item['before']: item['after'] for item in value['items']} == expected else None,
                                'the actual preview lists the three planned renames')
                assert proposal['unchanged'] == 1
                prior_batches = {entry['id'] for entry in files()['batches']}
                confirm()
                batch = wait(lambda: next((entry for entry in files()['batches'] if entry['id'] not in prior_batches
                                           and entry['state'] in ('completed', 'partial', 'failed')), None),
                             'the batch rename settles')
                assert batch['counts'] == {'completed': 3}, batch
                assert all(not (source/name).exists() and (source/expected[name]).stat().st_ino == inode
                           for name, inode in before_paths.items())
                assert (source/'Final folder/note').read_bytes() == b'nested file'
                assert (source/'Occupied a.txt').read_bytes() == b'keep this file'
                record('the preview rejects a collision and renames two hard-linked names and a folder in place',
                       proposed=proposal, counts=batch['counts'])

                wait(lambda: not files()['task_busy'], 'the rename worker retires')
                click('queueButton')
                button = wait(lambda: next((item['geometry'] for item in files()['ui']['batchButtons']
                                            if item['name'] == 'undo-batch-'+batch['id']), None),
                              'the actual batch Undo button')
                click_box(button)
                wait(lambda: not files()['task_busy'] and any(entry['id'] == batch['id'] and entry['counts'] == {'undone': 3}
                                                              for entry in files()['batches']), 'the whole rename is undone')
                assert all((source/name).stat().st_ino == inode for name, inode in before_paths.items())
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['queueVisible'], 'the queue closes after Undo')
                loaded(source)
                record('one Queue Undo restores all original names and inodes')

                select_all_files()
                ev('key', 'F2')
                wait(lambda: files()['ui']['batchRenameVisible'], 'F2 opens the original multi-selection preview')
                rename_input('batchRenameFind', 'Draft')
                rename_input('batchRenameReplacement', '.hidden')
                before = {entry['id'] for entry in files()['batches']}
                confirm()
                wait(lambda: 'would conflict' in files()['task_message'] and not files()['task_busy'],
                     'the worker rejects a hidden filename collision before admitting the batch')
                assert {entry['id'] for entry in files()['batches']} == before
                assert all((source/name).stat().st_ino == inode for name, inode in before_paths.items())
                assert (source/'.hidden a.txt').read_bytes() == b'keep hidden file'
                record('admission rejects an occupied hidden name without renaming any selected file')

                select_all_files()
                ev('key', 'F2')
                wait(lambda: files()['ui']['batchRenameVisible'], 'the next preview binds the original identities')
                rename_input('batchRenameFind', 'Draft')
                rename_input('batchRenameReplacement', 'Later')
                changed = source/names[0]
                changed.write_bytes(b'external edit after preview')
                confirm()
                wait(lambda: 'selected item changed' in files()['task_message'] and not files()['task_busy'],
                     'admission rejects a changed source after preview')
                assert all((source/name).exists() and not (source/expected[name]).exists() for name in names)
                assert changed.read_bytes() == b'external edit after preview'
                record('changing a selected source after preview rejects the entire batch before any rename')
                show_folder(fixture)

            if args.properties:
                parent = fixture/'File details'
                parent.mkdir()
                inspected = parent/'<report & notes>.txt'
                inspected.write_bytes(b'read this report\n')
                inspected.chmod(0o444)
                dangling = parent/'Unavailable link'
                dangling.symlink_to('missing file')
                show_folder(parent)

                def properties():
                    ui = files()['ui']
                    return ui.get('properties') if ui.get('propertiesVisible') else None

                show_row_menu(inspected.name)
                choose_menu_item('Properties')
                original_properties = wait(properties, 'the actual context item opens Properties')
                assert original_properties['name'] == inspected.name
                assert original_properties['kind'] == 'File' and original_properties['location'] == str(parent)
                assert original_properties['size'] == '17 B' and original_properties['permissions'] == '-r--r--r--'
                assert original_properties['readable'] and not original_properties['writable']
                accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
                actor = accessibility(session, run)
                wait(lambda: actor.request('retarget', pid=app_pid), 'Files AT-SPI application')
                actor.node('17 B', 'label')
                actor.node('Read only', 'label')
                record('Properties shows the original file metadata and exposes size and access to AT-SPI')

                inspected.chmod(0o644)
                inspected.write_bytes(b'x'*43)
                updated = wait(lambda: value if (value := properties()) and value['size'] == '43 B'
                               and value['writable'] else None, 'the scanner refreshes the open panel')
                assert updated['key'] == original_properties['key'] and updated['permissions'] == '-rw-r--r--'
                actor.node('43 B', 'label')
                record('writing and changing permissions refreshes Properties for the same selected inode')
                actor.close()
                actor = None

                replacement = parent/'new contents'
                replacement.write_bytes(b'different file')
                replacement.replace(inspected)
                wait(lambda: not properties() and files()['ui']['listingFocused'],
                     'a replacement inode dismisses the panel and restores file list focus')
                record('a same-name replacement cannot take over another file’s Properties panel')

                sibling = parent/'More bytes.txt'
                sibling.write_bytes(b'x'*9)
                folder = parent/'Subfolder'
                folder.mkdir()
                (folder/'nested.bin').write_bytes(b'x'*4000)
                expected_names = {inspected.name, sibling.name, folder.name, dangling.name}
                wait(lambda: not files()['busy'] and {row['name'] for row in files()['rows']} == expected_names,
                     'the directory scan includes each real item for multi-selection')
                list_focus()
                ev('key', 'ctrl+a')
                wait(lambda: selected_names() == expected_names, 'Control+A selects the four items')
                show_row_menu(inspected.name)
                focus_menu_item('Properties')
                ev('key', 'Return')
                summary = wait(properties, 'the row menu opens Properties for the entire selection')
                assert summary['items'] == 4 and summary['counts'] == {'files': 2, 'folders': 1, 'links': 1, 'other': 0}
                assert summary['location'] == str(parent) and summary['size'] == '23 B', summary
                actor = accessibility(session, run)
                wait(lambda: actor.request('retarget', pid=app_pid), 'Files AT-SPI application')
                for label in ('Items', 'Folders', 'Links', 'Total file size', '23 B'):
                    actor.node(label, 'label')
                capture(session['display'], session['xauthority'], run/'properties-selection.png', session['host_window'])
                record('Properties reports selected file, folder and link counts and the non-recursive file total',
                       summary=summary)

                sibling.write_bytes(b'x'*31)
                refreshed = wait(lambda: value if (value := properties()) and value['size'] == '45 B' else None,
                                 'the selected file total refreshes in place')
                assert refreshed['key'] == summary['key']
                actor.node('45 B', 'label')
                actor.close()
                actor = None
                replacement = fixture/'multi-selection replacement.txt'
                replacement.write_bytes(b'replacement')
                replacement.replace(sibling)
                wait(lambda: not properties() and files()['ui']['listingFocused'],
                     'replacing one selected inode retires the aggregate Properties panel')
                record('the total updates for the same files and a new inode closes the original selection summary')

                choose(dangling.name, False)
                ev('key', 'alt+Return')
                link = wait(properties, 'Alt+Return opens the selected link Properties')
                assert link['kind'] == 'Broken link' and link['link'] and not link['available'] and not link['size']
                record('the keyboard shortcut reports an unavailable symlink target without opening it')

                if remote:
                    remote.configure_output(640, 480, 1.5)
                    wait(lambda: state()['outputs'][0]['scale'] == 1.5 and not window()['layout_pending']
                         and properties(), 'the original panel survives the fractional-scale output change')
                    ev('key', 'Escape')
                    wait(lambda: not properties() and files()['ui']['listingFocused'],
                         'the original selection is ready for a compact window')
                    frame = files()['ui']['resizeFrame']
                    corner = next(handle for handle in frame['handles'] if handle['name'] == 'bottomRight')
                    x, y = box_point(dict(x=frame['origin']['x'] + corner['x'],
                                          y=frame['origin']['y'] + corner['y'],
                                          width=corner['w'], height=corner['h']))
                    ev('mousemove', x, y, 'mousedown', 1)
                    try:
                        wait(lambda: files()['ui']['resizeFrame']['lastRequest']
                             == {'edges': corner['edges'], 'sent': True}, 'the actual Files resize begins')
                        ev('mousemove', x - round((frame['width'] - 304) * 1.5),
                           y - round((frame['height'] - 284) * 1.5))
                        wait(lambda: files()['ui']['compactWidth'] and window()['width'] == 320,
                             'the real Files window reaches its compact width')
                    finally:
                        ev('mouseup', 1)
                    wait(lambda: files()['ui']['listingFocused'] and not window()['layout_pending'],
                         'the compact list receives keyboard input')
                    ev('key', 'alt+Return')
                    assert wait(properties, 'Properties reopens in the compact client')['key'] == link['key']
                    wait(lambda: files()['ui']['propertiesClose']['height'] > 0
                         and files()['ui']['propertiesClose']['y'] < window()['height'],
                         'Close remains on screen at the smaller size')
                    capture(session['display'], session['xauthority'], run/'properties-compact.png', session['host_window'])
                    record('the compact remote panel keeps the same item and its Close control at 1.5 scale')
                ev('key', 'Escape')
                wait(lambda: not properties() and files()['ui']['listingFocused'], 'Escape returns focus to the same file selection')
                assert selected_names() == {dangling.name}
                if remote:
                    ev('key', 'ctrl+a', 'alt+Return')
                    compact_summary = wait(properties, 'the keyboard opens the aggregate properties at compact width')
                    assert compact_summary['items'] == 4 and compact_summary['size'] == '25 B', compact_summary
                    wait(lambda: files()['ui']['propertiesClose']['height'] > 0
                         and files()['ui']['propertiesClose']['y'] < window()['height'],
                         'Close remains available for the compact selection summary')
                    ev('key', 'Escape')
                    wait(lambda: not properties() and files()['ui']['listingFocused'],
                         'closing the compact summary returns to the selected items')
                    assert selected_names() == expected_names
                    record('the compact fractional-scale selection summary preserves all four items and the close action')
                show_folder(fixture)

            if args.duplicate:
                source = fixture/'Duplicate inputs'
                source.mkdir()
                original_file = source/'报告.txt'
                original_file.write_bytes(b'original bytes')
                occupied = source/'报告 copy.txt'
                occupied.write_bytes(b'keep existing bytes')
                broken = source/'报告 copy (2).txt'
                broken.symlink_to('missing target')
                folder = source/'Items'
                folder.mkdir()
                (folder/'child.txt').write_bytes(b'nested bytes')
                show_folder(source)
                originals = {path: path.lstat().st_ino for path in (original_file, occupied, broken, folder)}
                shortcut = 'ctrl+shift+D' if remote else 'ctrl+shift+d'

                def batch_ids():
                    return {batch['id'] for batch in files()['batches']}

                def completed_copy(previous, count):
                    batch = wait(lambda: next((item for item in files()['batches'] if item['id'] not in previous
                                               and item['state'] in ('completed', 'failed', 'partial')), None),
                                 'the queued Duplicate has settled')
                    assert batch['operation'] == 'copy' and batch['counts'] == {'completed': count}, batch
                    wait(lambda: not files()['task_busy'], 'the duplicate worker is finished')

                show_row_menu(original_file.name)
                first = batch_ids()
                choose_menu_item('Duplicate')
                completed_copy(first, 1)
                copy = source/'报告 copy (3).txt'
                assert copy.read_bytes() == original_file.read_bytes() and copy.stat().st_ino != originals[original_file]
                assert occupied.read_bytes() == b'keep existing bytes' and broken.readlink() == Path('missing target')
                record('Duplicate creates the next numbered copy through the queue without overwriting files or symlinks')

                click('undoTask')
                wait(lambda: not files()['task_busy'] and not copy.exists(), 'Undo retires only the new duplicate')
                assert all(path.lstat().st_ino == inode for path, inode in originals.items())
                record('Undo removes the duplicate and preserves the original inodes')

                click_box(file_row(folder.name)['geometry'])
                ev('keydown', 'Control_L')
                try:
                    click_box(file_row(original_file.name)['geometry'])
                finally:
                    ev('keyup', 'Control_L')
                wait(lambda: selected_names() == {folder.name, original_file.name}, 'the file and folder are selected together')
                ev('key', 'ctrl+c')
                wait(lambda: files()['task_message'] == 'Copied 2 items.', 'an existing file clipboard offer')
                previous_clipboard = control.request('metrics')['clipboard_generation']
                second = batch_ids()
                ev('key', shortcut)
                completed_copy(second, 2)
                assert copy.read_bytes() == original_file.read_bytes()
                assert (source/'Items copy/child.txt').read_bytes() == b'nested bytes'
                assert control.request('metrics')['clipboard_generation'] == previous_clipboard
                record('the Duplicate shortcut queues a file and a directory together and leaves the clipboard alone')

                show_folder(fixture/'Readonly')
                show_row_menu('read.txt')
                assert not menu_item('Duplicate')['enabled']
                ev('key', 'Escape')
                wait(lambda: files()['ui']['listingFocused'] and not files()['ui']['contextVisible'],
                     'the read-only list regains focus')
                before = batch_ids()
                ev('key', shortcut)
                assert before == batch_ids() and not (fixture/'Readonly/read copy.txt').exists()
                record('the context action and shortcut cannot duplicate into a read-only folder')
                show_folder(fixture)

            if args.folder_new_window:
                parent = fixture/'Folder windows'
                raw = parent/os.fsdecode(b'raw-window-\xff')
                raw.mkdir(parents=True)
                (raw/'raw-child.txt').touch()
                link = parent/'Read-only window'
                link.symlink_to(fixture/'Readonly', target_is_directory=True)
                show_folder(parent)
                ev('key', 'ctrl+t')
                wait(lambda: files()['active'] == 1 and len(files()['tabs']) == 2, 'the parent window has two tabs')
                show_folder(fixture/'Alpha')
                ev('key', 'ctrl+shift+Tab')
                primary_tabs = loaded(parent)['tabs']
                label = 'Open in New Window'

                def secondary_window():
                    return next((w for w in state()['windows'] if w['app_id'] == 'org.luma.Files' and w['mapped']
                                 and w['buffer'] and w['id'] != original['id']), None)

                def finish_folder_window(path, filename, *, read_only, selection):
                    child = wait(lambda: (w := secondary_window()) and w['active'] and w,
                                 'the new Files window maps and receives focus')
                    assert child['pid'] == app_pid
                    wait(lambda: any(app['desktop_id'] == 'org.luma.Files.desktop'
                                     and app['identity_source'] == 'session_launch'
                                     and {original['id'], child['id']} <= set(app['window_ids'])
                                     for app in state()['applications']),
                         'the application service groups the original and new Files windows')

                    def ready():
                        value = read('files-state-2.json')
                        return value if (value.get('path') == str(path) and not value.get('busy')
                                         and value.get('ui', {}).get('nativeFocused')) else None

                    opened = wait(ready, 'the new window lists the selected directory')
                    assert len(opened['tabs']) == 1 and opened['read_only'] == read_only
                    assert [row['name'] for row in opened['rows']] == [filename]
                    assert files()['path'] == str(parent) and files()['tabs'] == primary_tabs
                    assert selected_names() == {selection}
                    button = opened['ui']['chrome']['close']
                    ev('mousemove', *box_point(button, target=child), 'click', 1)
                    wait(lambda: secondary_window() is None and files()['ui']['nativeFocused'],
                         'closing the child returns focus to the original window')
                    assert files()['path'] == str(parent) and files()['tabs'] == primary_tabs
                    return child['id']

                show_row_menu('raw-window-�')
                choose_menu_item(label)
                first_window = finish_folder_window(parent/'raw-window-�', 'raw-child.txt', read_only=False,
                                                    selection='raw-window-�')
                record('the selected raw-byte folder opens in a new native window without changing either original tab',
                       window=first_window)

                choose(link.name, False)
                ev('key', 'shift+F10')
                wait(lambda: menu_item('Open Folder')['focused'], 'the folder menu starts at Open Folder')
                focus_menu_item(label)
                ev('key', 'Return')
                second_window = finish_folder_window(link, 'read.txt', read_only=True, selection=link.name)
                assert second_window != first_window
                record('the keyboard opens the read-only folder link in a distinct window on the original application',
                       window=second_window)

                show_row_menu(link.name)
                ev('mousemove', *box_point(menu_item(label)), 'mousedown', 1)
                try:
                    generation = files()['generation']
                    link.rename(parent/'Moved link')
                    wait(lambda: (value := files())['generation'] > generation and not value['ui']['contextVisible'],
                         'the changed source dismisses the original menu')
                finally:
                    ev('mouseup', 1)
                assert secondary_window() is None and files()['path'] == str(parent)
                ev('key', 'ctrl+w')
                wait(lambda: files()['path'] == str(fixture/'Alpha') and len(files()['tabs']) == 1,
                     'the remaining tab still contains its original directory')
                show_folder(fixture)
                record('an invalidated folder menu release opens no window and leaves the original tab history usable')

            if args.folder_new_tab:
                parent = fixture/'Folder tab source'
                raw = parent/os.fsdecode(b'raw-\xff')
                raw.mkdir(parents=True)
                (raw/'from-raw.txt').touch()
                link = parent/'Directory link'
                link.symlink_to(fixture/'Readonly', target_is_directory=True)
                show_folder(parent)
                if remote:
                    original_output = state()['outputs'][0]
                    remote.configure_output(640, 480, 1.5)
                    wait(lambda: files()['ui']['scale'] == 1.5 and not window()['layout_pending'],
                         'the folder menu will open on the narrow fractional output')

                background_tab = 'Open in Background Tab'

                def background_opened(path, before):
                    def added():
                        value = files()
                        if (value['path'] == str(parent) and value['active'] == 0 and len(value['tabs']) == 2
                                and value['tabs'][-1]['path'] == str(path) and value['ui']['listingFocused']):
                            return value
                    after = wait(added, 'the new tab appears while the original listing retains focus')
                    assert reader_view(after) == before and after['watching'] and before['reader']
                    assert window()['id'] == original['id'] and window()['active']
                    return after

                ev('key', 'ctrl+f')
                wait(lambda: files()['ui'].get('nameFilterInput', {}).get('focused'),
                     'the parent filter receives keyboard focus')
                ev('type', '--clearmodifiers', '--', 'raw')
                ev('key', 'Return')
                wait(lambda: files()['ui']['nameFilterText'] == 'raw' and files()['ui']['listingFocused'],
                     'the original listing keeps the typed name filter')
                show_row_menu('raw-�')
                before = reader_view(loaded(parent))
                choose_menu_item(background_tab)
                after = background_opened(parent/'raw-�', before)
                assert after['ui']['nameFilterText'] == 'raw' and selected_names() == {'raw-�'}
                witness = parent/'raw-watcher.txt'
                witness.touch()
                refreshed = wait(lambda: (value := files())['generation'] > before['generation'] and value['watching']
                                 and not value['busy'] and any(row['name'] == witness.name for row in value['rows'])
                                 and value, 'the parent watcher still refreshes the original filtered listing')
                assert refreshed['active'] == 0 and selected_names() == {'raw-�'}
                ev('key', 'ctrl+Tab')
                opened = loaded(parent/'raw-�')
                assert opened['active'] == 1 and [row['name'] for row in opened['rows']] == ['from-raw.txt']
                ev('key', 'ctrl+w')
                assert loaded(parent)['ui']['nameFilterText'] == 'raw' and selected_names() == {'raw-�'}
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['nameFilterOpen'], 'the full directory list returns')
                record('a background tab keeps the filtered parent reader and selection active until the new tab is selected',
                       **before, refreshed_generation=refreshed['generation'])

                background_output = state()['outputs'][0]
                resize_file_output(320, 240, background_output['scale'])
                choose(link.name, False)
                ev('key', 'shift+F10')
                wait(lambda: menu_item('Open Folder')['focused'], 'the short folder menu initially focuses Open Folder')
                before = reader_view(loaded(parent))
                focus_menu_item(background_tab)
                ev('key', 'Return')
                background_opened(link, before)
                ev('key', 'ctrl+Tab')
                opened = loaded(link)
                assert opened['read_only'] and [row['name'] for row in opened['rows']] == ['read.txt']
                ev('key', 'ctrl+w')
                assert loaded(parent)['active'] == 0 and selected_names() == {link.name}
                resize_file_output(background_output['width'], background_output['height'], background_output['scale'])
                record('keyboard input on a 320 by 240 display opens a link in the background and keeps its target read-only')

                show_row_menu('raw-�')
                result['folder_tab_initial_menu'] = [entry['text'] for entry in files()['ui']['contextEntries']]
                assert 'Open in New Tab' in result['folder_tab_initial_menu'], result['folder_tab_initial_menu']
                choose_menu_item('Open in New Tab')
                opened = loaded(parent/'raw-�')
                assert len(opened['tabs']) == 2 and opened['active'] == 1
                assert [row['name'] for row in opened['rows']] == ['from-raw.txt']
                ev('key', 'ctrl+shift+Tab')
                assert loaded(parent)['active'] == 0 and selected_names() == {'raw-�'}
                record('the row menu opens the raw-byte directory in a new tab and retains the parent selection')

                choose(link.name, False)
                ev('key', 'shift+F10')
                wait(lambda: menu_item('Open Folder')['focused'], 'the ordinary folder entry keeps its keyboard position')
                accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
                actor = accessibility(session, run)
                wait(lambda: actor.request('retarget', pid=app_pid), 'Files AT-SPI application for folder actions')
                ev('key', 'Down')
                actor.node('Open in New Tab', 'menu item', focused=True)
                ev('key', 'Return')
                opened = loaded(link)
                assert len(opened['tabs']) == 3 and opened['active'] == 2 and opened['read_only']
                assert [row['name'] for row in opened['rows']] == ['read.txt']
                actor.close()
                actor = None
                ev('key', 'ctrl+w')
                loaded(parent/'raw-�')
                ev('key', 'ctrl+w')
                loaded(parent)
                record('keyboard and AT-SPI reach the new-tab action for a link to a read-only directory')

                show_row_menu('raw-�')
                focus_menu_item(background_tab)
                ev('mousemove', *box_point(menu_item(background_tab)), 'mousedown', 1)
                try:
                    generation = files()['generation']
                    (parent/'observer.txt').touch()
                    wait(lambda: (value := files())['generation'] > generation and not value['ui']['contextVisible'],
                         'the held background action loses its menu after a real directory refresh')
                finally:
                    ev('mouseup', 1)
                assert len(loaded(parent)['tabs']) == 1

                def select_pair(first, second):
                    choose(first, False)
                    ev('keydown', 'Control_L')
                    try:
                        click_box(file_row(second)['geometry'])
                    finally:
                        ev('keyup', 'Control_L')
                    wait(lambda: selected_names() == {first, second}, 'the original two rows are selected together')

                def select_folder_pair():
                    folders = {link.name, 'raw-�'}
                    first_two = [row['name'] for row in files()['rows'][:2]]
                    assert set(first_two) == folders
                    choose(first_two[0], False)
                    ev('key', 'shift+Down')
                    wait(lambda: selected_names() == folders, 'keyboard range selection reaches both folders')

                select_pair('raw-�', witness.name)
                show_row_menu(witness.name)
                commands = {row['text'] for row in files()['ui']['contextEntries']}
                assert {background_tab, 'Open in Background Tabs'}.isdisjoint(commands)
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['contextVisible'] and files()['ui']['listingFocused'],
                     'the mixed selection returns to the listing')

                resize_file_output(320, 240, background_output['scale'])
                select_folder_pair()
                ev('key', 'shift+F10')
                batch = 'Open in Background Tabs'
                focus_menu_item(batch)
                before = loaded(parent)
                selection = reader_view(before)
                ordered = selection['selection']
                ev('key', 'Return')
                added = wait(lambda: (value := files())['active'] == 0 and len(value['tabs']) == 3
                             and value['ui']['listingFocused'] and value,
                             'one action appends both folders without leaving the original listing')
                assert [tab['path'] for tab in added['tabs']] == [str(parent), *(str(parent/name) for name in ordered)]
                assert len({tab['id'] for tab in added['tabs']}) == 3 and reader_view(added) == selection
                for index, name in enumerate(ordered, 1):
                    ev('key', 'ctrl+Tab')
                    opened = loaded(parent/name)
                    assert opened['active'] == index and opened['read_only'] == (name == link.name)
                    assert [row['name'] for row in opened['rows']] == ['read.txt' if name == link.name else 'from-raw.txt']
                ev('key', 'ctrl+w')
                loaded(parent/ordered[0])
                ev('key', 'ctrl+w')
                assert len(loaded(parent)['tabs']) == 1 and selected_names() == {link.name, 'raw-�'}
                resize_file_output(background_output['width'], background_output['height'], background_output['scale'])
                record('a compact keyboard action appends all selected folders in list order while mixed entries offer no batch action',
                       ordered=ordered, **selection)

                for count in range(2, 16):
                    ev('key', 'ctrl+t')
                    wait(lambda: len(files()['tabs']) == count and not files()['busy'], 'open another actual tab')
                select_folder_pair()
                show_row_menu(link.name)
                assert not menu_item(batch)['enabled']
                click_box(menu_item(batch))
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['contextVisible'], 'the disabled batch menu closes')
                before = loaded(parent)
                assert len(before['tabs']) == 15 and before['active'] == 14 and selected_names() == {link.name, 'raw-�'}
                choose('raw-�', False)
                show_row_menu('raw-�')
                assert menu_item(background_tab)['enabled']
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['contextVisible'], 'one available slot still accepts a single folder')
                ev('key', 'ctrl+t')
                wait(lambda: len(files()['tabs']) == 16 and not files()['busy'], 'open the last available tab')
                show_row_menu('raw-�')
                assert not menu_item('Open in New Tab')['enabled'] and not menu_item(background_tab)['enabled']
                assert menu_item('Open Folder')['enabled']
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['contextVisible'], 'close the menu at the tab limit')
                for count in range(15, 0, -1):
                    ev('key', 'ctrl+w')
                    wait(lambda: len(files()['tabs']) == count and not files()['busy'], 'close an extra actual tab')
                select_folder_pair()
                show_row_menu('raw-�')
                assert menu_item(batch)['enabled']
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['contextVisible'], 'freeing two slots restores batch opening')
                choose('raw-�', False)
                show_row_menu('raw-�')
                assert menu_item('Open in New Tab')['enabled'] and menu_item(background_tab)['enabled']
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['contextVisible'], 'close the restored menu')
                record('a stale held action opens nothing and the capacity limit never opens a partial folder batch')
                if remote:
                    remote.configure_output(original_output['width'], original_output['height'], original_output['scale'])
                    wait(lambda: (output := state()['outputs'][0])['width'] == original_output['width']
                         and output['height'] == original_output['height'] and output['scale'] == original_output['scale']
                         and files()['ui']['scale'] == original_output['scale'] and not window()['layout_pending'],
                         'the folder menu suite restores the original output before the next scenario')
                show_folder(fixture)
            if args.context_menu:
                source = fixture/'Context menu'
                target = source/'Destination'
                target.mkdir(parents=True)
                contents = {'a.txt': b'first selected file', 'b.txt': b'second selected file',
                            'c.txt': b'actual context preview'}
                for name, data in contents.items():
                    (source/name).write_bytes(data)
                show_folder(source)

                def compact_menu_items():
                    ui = files()['ui']
                    outer = ui['contextGeometry']
                    items = [item['geometry'] for item in ui['contextEntries']]
                    assert items and outer['height'] > 0
                    assert 0 <= items[0]['y'] - outer['y'] <= 8
                    assert 0 <= outer['y'] + outer['height'] - items[-1]['y'] - items[-1]['height'] <= 8

                # Start with two selected files using a real modifier click.
                click_box(file_row('a.txt')['geometry'])
                ev('keydown', 'Control_L')
                try:
                    click_box(file_row('b.txt')['geometry'])
                finally:
                    ev('keyup', 'Control_L')
                wait(lambda: selected_names() == {'a.txt', 'b.txt'}, 'two actual file rows are selected')
                show_row_menu('b.txt')
                assert selected_names() == {'a.txt', 'b.txt'}
                assert menu_item('Batch Rename…')['enabled']
                assert menu_item('Open With…')['enabled']
                compact_menu_items()
                copy_box = menu_item('Copy')
                ev('mousemove', *box_point(copy_box))
                wait(lambda: any(item['text'] == 'Copy' and item['geometry']['focused']
                                 for item in files()['ui']['contextEntries']), 'pointer selects Copy')
                scale = state()['outputs'][0]['scale']
                cx, cy = box_point(copy_box)
                right = cx + round(copy_box['width'] * scale / 2)
                def painted_copy():
                    frame = capture(session['display'], session['xauthority'], None, session['host_window'])
                    # The right column contains the shortcut, clear of the short Copy label and rim.
                    hint = frame.crop((right-round(65*scale), cy-round(9*scale),
                                       right-round(6*scale), cy+round(9*scale))).convert('L')
                    low, high = hint.getextrema()
                    if high - low > 60:
                        return frame
                wait(painted_copy, 'Copy shortcut is visible').save(run/'context-menu.png')
                choose_menu_item('Copy')
                wait(lambda: files()['task_message'] == 'Copied 2 items.' and not files()['ui']['contextVisible'],
                     'the row menu copies exactly the original selection')
                record('right-clicking a selected row keeps both files and Copy uses the full selection')

                show_row_menu('c.txt')
                assert selected_names() == {'c.txt'}
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['contextVisible'] and files()['ui']['listingFocused'],
                     'Escape closes the menu and restores list focus')
                assert selected_names() == {'c.txt'}
                ev('key', 'shift+F10')
                wait(lambda: files()['ui']['contextVisible'] and menu_item('Open')['focused'],
                     'Shift+F10 focuses the first action for a file')
                ev('key', 'Down')
                wait(lambda: files()['ui']['contextVisible'] and menu_item('Quick Preview')['focused'],
                     'keyboard navigation focuses Quick Preview for the same file')
                accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
                actor = accessibility(session, run)
                wait(lambda: actor.request('retarget', pid=app_pid), 'Files AT-SPI application for the context menu')
                actor.node('Quick Preview', 'menu item', focused=True)
                ev('key', 'Return')
                wait(lambda: files()['ui']['previewOpened'] and files()['preview'].get('name') == 'c.txt'
                     and files()['ui']['previewTextPrefix'] == 'actual context preview', 'the actual context preview opens')
                ev('key', 'Escape')
                wait(lambda: files()['ui']['listingFocused'] and not files()['ui']['previewVisible'],
                     'closing the context preview returns to the list')
                actor.close()
                actor = None
                record('an unselected row becomes the sole selection, and the keyboard menu previews that exact file')

                show_row_menu('Destination')
                choose_menu_item('Open Folder')
                assert loaded(target)['rows'] == []
                show_background_menu()
                entries = {item['text'] for item in files()['ui']['contextEntries']}
                assert entries - {'Open in Terminal'} == {
                    'New Folder…', 'Paste', 'Refresh', 'Copy Folder Path', 'Copy Folder URL'}
                compact_menu_items()
                choose_menu_item('Paste')
                wait(lambda: not files()['task_busy'] and all((target/name).is_file() for name in ('a.txt', 'b.txt')),
                     'the background menu pastes both original files')
                assert {p.name: p.read_bytes() for p in target.iterdir()} == {name: contents[name] for name in ('a.txt', 'b.txt')}
                record('Open Folder enters the original row and the empty-space menu pastes the two copied files')

                show_row_menu('b.txt')
                opening = files()['ui']['operationOpening']
                before = files()['generation']
                (target/'external-change.txt').touch()
                wait(lambda: files()['generation'] > before and not files()['ui']['contextVisible'],
                     'a real filesystem refresh dismisses the stale menu')
                assert files()['ui']['operationOpening'] == opening
                assert (target/'b.txt').read_bytes() == contents['b.txt']
                loaded(target)
                record('a live directory change dismisses the original menu before its actions can run')

                show_row_menu('a.txt')
                choose_menu_item('Rename…')
                wait(lambda: (ui := files()['ui'])['operationVisible'] and ui['operationKind'] == 'rename'
                     and ui['destinationText'] == 'a.txt' and ui['destination']['focused'], 'the original row opens Rename')
                ev('key', 'ctrl+a')
                ev('type', '--clearmodifiers', 'renamed.txt')
                ev('key', 'Return')
                wait(lambda: not files()['task_busy'] and (target/'renamed.txt').exists(), 'the queued rename completes')
                assert not (target/'a.txt').exists() and (target/'renamed.txt').read_bytes() == contents['a.txt']
                show_row_menu('renamed.txt')
                choose_menu_item('Move to Trash…')
                wait(lambda: (ui := files()['ui'])['operationVisible'] and ui['operationKind'] == 'trash',
                     'the row offers the existing Trash confirmation')
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['operationVisible'], 'the Trash confirmation can be discarded')
                assert (target/'renamed.txt').read_bytes() == contents['a.txt']
                record('Rename uses the normal queue and cancelling the context Trash confirmation leaves the item')

                show_background_menu()
                choose_menu_item('New Folder…')
                wait(lambda: (ui := files()['ui'])['operationVisible'] and ui['operationKind'] == 'mkdir'
                     and ui['destination']['focused'], 'empty-space action opens New Folder')
                ev('key', 'Return')
                wait(lambda: not files()['task_busy'] and (target/'New Folder').is_dir(), 'the background action creates the folder')
                record('the empty-space menu invokes the original New Folder dialog and task')
                ev('key', 'alt+Left')
                loaded(source)
                show_row_menu('c.txt')
                choose_menu_item('Cut')
                wait(lambda: files()['task_message'] == 'Cut 1 item.', 'Cut uses the context row')
                show_row_menu('Destination')
                choose_menu_item('Open Folder')
                loaded(target)
                show_background_menu()
                choose_menu_item('Paste')
                wait(lambda: not files()['task_busy'] and (target/'c.txt').exists() and not (source/'c.txt').exists(),
                     'the same paste action completes the original cut')
                assert (target/'c.txt').read_bytes() == contents['c.txt']
                record('context Cut and Paste move the original file through the file queue')

                direct = fixture/'Direct folder paste'
                direct.mkdir()
                outside = fixture/'Paste outside'
                outside.mkdir()
                alias = direct/'Linked folder'
                alias.symlink_to(outside, target_is_directory=True)
                locked = direct/'Locked folder'
                locked.mkdir(mode=0o555)
                raw = direct/os.fsdecode(b'raw-\xff.txt')
                payload = b'preserve a raw filename\0'
                raw.write_bytes(payload)
                show_folder(direct)
                show_row_menu('Linked folder')
                assert not menu_item('Paste Into Folder')['enabled']
                ev('key', 'Escape')
                show_row_menu('raw-�.txt')
                choose_menu_item('Copy')
                wait(lambda: files()['task_message'] == 'Copied 1 item.' and files()['ui']['pasteFiles']['enabled'],
                     'the source is ready to paste')
                show_row_menu('Locked folder')
                assert not menu_item('Paste Into Folder')['enabled']
                ev('key', 'Escape')
                show_row_menu('Linked folder')
                choose_menu_item('Paste Into Folder')
                wait(lambda: not files()['task_busy'] and (outside/raw.name).exists(), 'paste into the linked folder')
                assert (outside/raw.name).read_bytes() == payload and raw.read_bytes() == payload
                assert files()['path'] == str(direct) and selected_names() == {'Linked folder'}
                record('Paste Into Folder copies raw filename bytes through a linked folder without leaving the listing')

                inode = raw.stat().st_ino
                show_row_menu('raw-�.txt')
                choose_menu_item('Cut')
                wait(lambda: files()['task_message'] == 'Cut 1 item.', 'the original item is cut')
                show_row_menu('Linked folder')
                action = menu_item('Paste Into Folder')
                assert action['enabled']
                before = {batch['id'] for batch in files()['batches']}
                displaced = outside.with_name('Displaced paste folder')
                outside.rename(displaced)
                outside.mkdir()
                click_box(action)
                wait(lambda: 'paste destination folder changed' in files()['task_message'].lower()
                     and not files()['task_busy'] and not files()['busy'] and files()['ui']['pasteFiles']['enabled'],
                     'the replaced folder is refused while the cut remains available')
                assert {batch['id'] for batch in files()['batches']} == before
                assert raw.stat().st_ino == inode and not list(outside.iterdir())
                assert (displaced/raw.name).read_bytes() == payload
                record('a linked folder replaced after its menu opens receives nothing and the original cut is retained')

                show_row_menu('Linked folder')
                choose_menu_item('Paste Into Folder')
                wait(lambda: not files()['task_busy'] and not raw.exists() and (outside/raw.name).exists(),
                     'a fresh menu moves the original cut after checking the new folder')
                assert (outside/raw.name).stat().st_ino == inode and not files()['ui']['pasteFiles']['enabled']
                undo = wait(lambda: (button := files()['ui']['undoTask'])['enabled'] and button, 'Undo is enabled')
                click_box(undo)
                wait(lambda: not files()['task_busy'] and raw.exists() and not (outside/raw.name).exists(),
                     'Undo restores the moved item')
                assert raw.stat().st_ino == inode
                record('a fresh Paste Into Folder consumes the cut and its move can be undone')
                show_folder(fixture)
            if args.copy_location:
                source = fixture/'Path with spaces'
                source.mkdir()
                ordinary = source/'中文 #100%.txt'
                second = source/'second file.txt'
                line = source/'line\nbreak'
                raw = source/os.fsdecode(b'raw-\xff')
                for path in (ordinary, second, raw):
                    path.touch()
                line.mkdir()
                show_folder(source)

                def copy_location(action, message):
                    choose_menu_item(action)
                    wait(lambda: files()['task_message'] == message and not files()['ui']['contextVisible'],
                         f'Files reports {message} after {action}')

                def activate(app_id):
                    def mapped():
                        return next((w for w in state()['windows'] if w['app_id'] == app_id and w['mapped']), None)
                    target_window = wait(mapped, f'{app_id} is mapped')
                    if not target_window['active']:
                        activate_window_menu(control, run, target_window['id'], ev)
                    return wait(lambda: w if (w := mapped()) and w['active'] else None, f'{app_id} is active')

                def paste_in_notes(expected):
                    notes = activate('org.luma.Probe')
                    editor = dict(x=110, y=180, width=0, height=0)
                    ev('mousemove', *box_point(editor, notes), 'click', 1)
                    wait(lambda: read('qt-ime.json').get('focused'), 'real Notes editor has focus')
                    log = run/'input.txt'

                    def input_text():
                        return log.read_text() if log.exists() else ''

                    ev('key', 'ctrl+a', 'key', 'BackSpace')
                    wait(lambda: input_text() == '', 'Notes is ready to receive the clipboard')
                    ev('key', 'ctrl+v')
                    wait(lambda: input_text() == expected, 'exact text pasted into Notes')
                    activate('org.luma.Files')

                def verify_urls(paths):
                    urls = [path.as_uri() for path in paths]
                    for url, path in zip(urls, paths):
                        parts = urlsplit(url)
                        assert (parts.scheme, parts.netloc, parts.query, parts.fragment) == ('file', '', '', '')
                        assert unquote_to_bytes(parts.path) == os.fsencode(path)
                    paste_in_notes('\n'.join(urls))

                show_row_menu(ordinary.name)
                choose_menu_item('Copy')
                wait(lambda: files()['ui']['pasteFiles']['enabled'], 'regular Copy offers actual files')
                show_row_menu(ordinary.name)
                capture(session['display'], session['xauthority'], run/'copy-location.png', session['host_window'])
                copy_location('Copy Path', 'Copied 1 path.')
                wait(lambda: not files()['ui']['pasteFiles']['enabled'], 'the copied path is plain text')
                paste_in_notes(str(ordinary))
                show_row_menu(ordinary.name)
                copy_location('Copy File URL', 'Copied 1 URL.')
                verify_urls([ordinary])
                record('Files replaces a file offer with plain-text path or escaped URL that pastes into Notes')

                error = 'Copy the URL for paths with line breaks or non-UTF-8 bytes.'
                for name in ('raw-�', 'line\\nbreak'):
                    show_row_menu(name)
                    copy_location('Copy Path', error)
                    verify_urls([ordinary])
                paths = {ordinary.name: ordinary, second.name: second, 'raw-�': raw, 'line\\nbreak': line}
                displayed = [row['name'] for row in loaded(source)['rows']]
                regular = [name for name in displayed if paths[name] in (ordinary, second)]
                click_box(file_row(regular[1])['geometry'])
                ev('keydown', 'Control_L')
                try:
                    click_box(file_row(regular[0])['geometry'])
                finally:
                    ev('keyup', 'Control_L')
                wait(lambda: selected_names() == set(regular), 'two regular paths are selected')
                show_row_menu(regular[1])
                copy_location('Copy Path', 'Copied 2 paths.')
                expected_paths = '\n'.join(str(paths[name]) for name in regular)
                paste_in_notes(expected_paths)
                record('multiple plain paths paste one per line in display order, after a reversed selection')

                ev('key', 'ctrl+a')
                wait(lambda: selected_names() == set(paths), 'all actual rows are selected')
                show_row_menu(ordinary.name)
                copy_location('Copy Path', error)
                paste_in_notes(expected_paths)
                show_row_menu(ordinary.name)
                copy_location('Copy File URL', 'Copied 4 URLs.')
                verify_urls([paths[name] for name in displayed])
                record('multiselect URLs keep display order and round-trip newline and non-UTF-8 filename bytes')

                show_background_menu()
                assert selected_names() == set(paths)
                copy_location('Copy Folder Path', 'Copied 1 path.')
                paste_in_notes(str(source))
                show_background_menu()
                copy_location('Copy Folder URL', 'Copied 1 URL.')
                verify_urls([source])
                choose('line\\nbreak')
                loaded(str(source/'line\\nbreak'))
                show_background_menu()
                copy_location('Copy Folder Path', error)
                verify_urls([source])
                show_background_menu()
                copy_location('Copy Folder URL', 'Copied 1 URL.')
                verify_urls([line])
                record('empty-space actions copy the real current folder, including an escaped newline in its URL')

                show_folder(source)
                copy_path_key = 'ctrl+shift+' + ('C' if remote else 'c')
                copy_url_key = 'ctrl+alt+c'
                choose(ordinary.name, False)
                ev('key', copy_path_key)
                wait(lambda: files()['task_message'] == 'Copied 1 path.', 'the path shortcut reports the copied path')
                paste_in_notes(str(ordinary))
                choose('raw-�', False)
                ev('key', copy_url_key)
                wait(lambda: files()['task_message'] == 'Copied 1 URL.', 'the URL shortcut reports the copied URL')
                verify_urls([raw])
                record('listing shortcuts paste an exact Unicode path and a URL preserving raw filename bytes')

                list_focus()
                ev('key', 'ctrl+a')
                wait(lambda: selected_names() == set(paths), 'select all four entries for copying')
                ev('key', copy_path_key)
                wait(lambda: files()['task_message'] == error, 'plain path rejects the mixed raw and newline selection')
                verify_urls([raw])
                wait(lambda: files()['ui']['nativeFocused'] and files()['ui']['listingFocused'],
                     'the original list regains keyboard focus after switching back from Notes')
                assert selected_names() == set(paths), 'the clipboard round trip preserves the selection'
                ev('key', copy_url_key)
                wait(lambda: files()['task_message'] == 'Copied 4 URLs.', 'the URL shortcut copies the full selection')
                verify_urls([paths[name] for name in displayed])
                list_focus()
                ev('key', 'Escape')
                wait(lambda: not selected_names(), 'clear the file selection')
                ev('key', copy_path_key)
                wait(lambda: files()['task_message'] == 'Copied 1 path.', 'the cleared selection copies the current folder')
                paste_in_notes(str(source))
                record('keyboard copying preserves display order and clipboard on failure, and uses the current directory when selection is empty')

                choose(ordinary.name, False)
                ev('key', 'ctrl+l')
                ev('type', '--clearmodifiers', 'address draft')
                wait(lambda: files()['ui']['addressText'] == 'address draft' and files()['ui']['address']['focused'],
                     'the actual address editor owns keyboard focus')
                ev('key', copy_url_key)
                assert files()['ui']['addressText'] == 'address draft'
                paste_in_notes(str(source))
                choose(ordinary.name, False)
                ev('key', 'space')
                wait(lambda: files()['ui']['previewOpened'] and not files()['ui']['listingFocused'],
                     'the preview owns keyboard focus')
                ev('key', copy_url_key)
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['previewVisible'], 'close the preview after the shortcut')
                paste_in_notes(str(source))
                record('address and preview focus leave the prior clipboard text intact')
                show_folder(fixture)
            if args.context_menu and remote:
                previous_path = files()['path']
                show_folder(fixture/'Context menu/Destination')
                output = state()['outputs'][0]
                remote.configure_output(640, 480, 1.5)
                wait(lambda: files()['ui']['scale'] == 1.5 and not window()['layout_pending'],
                     'the context menu is exercised in the compact session')
                choose('c.txt', False)
                show_row_menu('c.txt')
                ui = files()['ui']
                viewport = ui.get('contextViewport')
                if viewport:
                    bounds = [ui['contextGeometry'], viewport]
                    ev('key', 'End')
                    def focused_end():
                        view = files()['ui']
                        area = view.get('contextViewport', {})
                        return next((box for entry in view['contextEntries']
                                     if entry['text'] == 'Properties' and (box := entry['geometry'])['focused']
                                     and area['y'] <= box['y']
                                     and box['y'] + box['height'] <= area['y'] + area['height']), None)
                    wait(focused_end, 'End scrolls the final action into the compact viewport')
                else:
                    bounds = [item['geometry'] for item in ui['contextEntries']]
                assert all(0 <= box['x'] and box['x'] + box['width'] <= window()['width'] + 1
                           and 0 <= box['y'] and box['y'] + box['height'] <= window()['height'] + 1
                           for box in bounds), bounds
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['contextVisible'] and files()['ui']['listingFocused'],
                     'the compact menu closes to its original file list')
                remote.configure_output(output['width'], output['height'], output['scale'])
                wait(lambda: files()['ui']['scale'] == output['scale'] and not window()['layout_pending'],
                     'the original output is restored')
                record('the real context menu fits the compact client at 1.5x')
                ev('key', 'alt+Left')
                loaded(previous_path)
                if previous_path != str(fixture):
                    show_folder(fixture)
            if args.new_folder:
                create_shortcut = 'ctrl+shift+N' if remote else 'ctrl+shift+n'
                read_only = fixture/'Readonly'
                choose(read_only.name)
                loaded(read_only)
                assert not files()['ui']['newFolderTask']['enabled']
                ev('key', create_shortcut)
                assert not files()['ui']['operationVisible']
                ev('key', 'alt+Left')
                loaded(fixture)
                record('a read-only folder disables New Folder and its shortcut')

                parent = fixture/'Empty'
                choose(parent.name)
                assert loaded(parent)['rows'] == []
                output = state()['outputs'][0]
                if remote:
                    remote.configure_output(640, 480, 1.5)
                    wait(lambda: files()['ui']['scale'] == 1.5 and not window()['layout_pending'],
                         'New Folder is tested in the narrow 1.5x session')
                accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
                actor = accessibility(session, run)
                wait(lambda: actor.request('retarget', pid=app_pid), 'Files AT-SPI application for New Folder')

                def open_mkdir(*, shortcut=False):
                    before = files()['ui']['operationOpening']
                    if shortcut:
                        ev('key', create_shortcut)
                    else:
                        click('newFolderTask')
                    wait(lambda: (ui := files()['ui'])['operationVisible'] and ui['operationKind'] == 'mkdir'
                         and ui['operationOpening'] > before and ui['destination']['focused'], 'actual New Folder dialog')
                    return actor.node('Folder name', 'text', focused=True)['path']

                def set_name(field, name):
                    assert actor.request('set_text', path=field, text=name)
                    wait(lambda: files()['ui']['destinationText'] == name, 'the actual name field contains '+name)

                def task_finished(state, target, previous):
                    def finished():
                        value = files()
                        task = value.get('task', {})
                        return task if (not value['task_busy'] and task.get('id') != previous and
                                        task.get('operation') == 'mkdir' and task.get('state') == state
                                        and task.get('destination') == str(target)) else None
                    return wait(finished, 'the New Folder queue item reaches '+state)

                field = open_mkdir(shortcut=True)
                ev('key', 'ctrl+a')
                ev('type', '--clearmodifiers', '../outside')
                wait(lambda: files()['ui']['destinationText'] == '../outside'
                     and not files()['ui']['operationAccept']['enabled'], 'the invalid name disables submission')
                ev('key', 'Return')
                assert files()['ui']['operationVisible'] and not (fixture/'outside').exists()
                folder = parent/'资料 # %'
                set_name(field, folder.name)
                wait(lambda: files()['ui']['operationAccept']['enabled'], 'a Unicode folder name enables submission')
                capture(session['display'], session['xauthority'], run/'new-folder.png', session['host_window'])
                ev('key', 'Return')
                created = task_finished('completed', folder, None)
                assert folder.is_dir() and not list(folder.iterdir()) and created['undo_available']
                wait(lambda: any(row['name'] == folder.name for row in loaded(parent)['rows']), 'the new folder is visible')
                assert any(batch['operation'] == 'mkdir' and batch['counts'] == {'completed': 1}
                           for batch in files()['batches'])
                record('the shortcut and accessible name field create a Unicode directory as a durable queue item')

                inside = folder/'keep.txt'
                inside.write_bytes(b'keep original directory')
                original_inode = folder.stat().st_ino
                set_name(open_mkdir(), folder.name)
                click('operationAccept')
                refused = task_finished('failed', folder, created['id'])
                assert 'already exists' in refused['message'] and not refused['mutations']
                assert folder.stat().st_ino == original_inode and inside.read_bytes() == b'keep original directory'
                click('undoTask')
                wait(lambda: not files()['task_busy'] and 'changed since the task completed' in files()['task_message'],
                     'Undo refuses a new folder that has been populated')
                assert inside.read_bytes() == b'keep original directory'
                record('a duplicate name and Undo after adding content preserve the existing directory and its file')

                empty = parent/'Undo empty folder'
                set_name(open_mkdir(), empty.name)
                click('operationAccept')
                empty_task = task_finished('completed', empty, refused['id'])
                click('undoTask')
                wait(lambda: not files()['task_busy'] and any(task['state'] == 'undone' and task['id'] == empty_task['id']
                     for task in files()['task_history']), 'Undo settles the actual empty directory creation')
                assert not empty.exists() and folder.exists()
                record('Undo moves the unchanged empty folder to Trash and reconciles its receipt')

                saved_batches = {batch['id'] for batch in files()['batches']}
                set_name(open_mkdir(), 'Stale creation')
                displaced = fixture/'Original Empty'
                parent.rename(displaced)
                parent.mkdir()
                click('operationAccept')
                wait(lambda: not files()['task_busy'] and 'parent folder changed' in files()['task_message'],
                     'admission refuses the replacement of the captured parent folder')
                assert not (parent/'Stale creation').exists() and not (displaced/'Stale creation').exists()
                assert {batch['id'] for batch in files()['batches']} == saved_batches
                parent.rmdir()
                displaced.rename(parent)
                record('replacing the parent while the dialog is open cannot enqueue creation in either location')

                target = parent/'Created during relocation'
                (task_gate/'relocate-destination').write_text(json.dumps(dict(destination=str(target), retained=str(displaced))))
                set_name(open_mkdir(), target.name)
                click('operationAccept')
                moved_task = task_finished('needs_attention', target, empty_task['id'])
                published = displaced/target.name
                inode = published.stat().st_ino
                assert moved_task['stage_removed'] and not list(displaced.glob('.luma-task-*'))
                assert list(parent.iterdir()) == [parent/'other.txt']
                click('taskHistory')
                review = wait(lambda: next((item for item in files()['ui']['recoveryButtons']
                                            if item['id'] == moved_task['id'] and item['geometry']['enabled']), None),
                              'the relocated directory creation is offered for review')
                click_box(review['geometry'])
                plan = wait(lambda: ui['recoveryPlan'] if (ui := files()['ui'])['recoveryVisible']
                            and ui['recoveryPlan']['target_id'] == moved_task['id'] else None,
                            'the real New Folder recovery plan opens')
                assert plan['can_apply'] and str(published) in plan['actions'][0], plan
                click('recoveryAccept')
                recovered = wait(lambda: task if not (value := files())['task_busy']
                                 and (task := value['task']).get('state') == 'recovered'
                                 and task.get('id') == moved_task['id'] else None,
                                 'the actual recovery preserves the original new folder')
                assert Path(recovered['recovery_saved_0']['path']).stat().st_ino == inode
                assert not published.exists() and not target.exists() and (parent/'other.txt').read_text() == 'unchanged'
                assert (displaced/folder.name/inside.name).read_bytes() == b'keep original directory'
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['historyVisible'], 'History closes after New Folder recovery')
                (parent/'other.txt').unlink()
                parent.rmdir()
                displaced.rename(parent)
                record('History reviews the relocated New Folder and keeps its original inode in Trash')

                actor.close()
                actor = None
                if remote:
                    remote.configure_output(output['width'], output['height'], output['scale'])
                    wait(lambda: files()['ui']['scale'] == output['scale'] and not window()['layout_pending'],
                         'New Folder restores the original output for later checks')
                ev('key', 'alt+Left')
                loaded(fixture)
            if args.favorites:
                alpha, empty = fixture/'Alpha', fixture/'Empty'
                saved = run/'state/luma/files-favorites.json'
                def favorite_paths(value):
                    return [row['path'] for row in value.get('favorites', [])]
                def favorite_row(path):
                    return wait(lambda: next((row for row in files()['ui'].get('favoriteRows', [])
                                               if row['path'] == str(path)), None), f'visible favorite {path.name}')

                choose('Alpha')
                loaded(alpha)
                list_focus()
                ev('key', 'ctrl+d')
                wait(lambda: files().get('current_favorite'), 'keyboard adds the loaded folder')
                assert read('state/luma/files-favorites.json') == dict(version=1, paths=[str(alpha)])
                assert saved.stat().st_mode & 0o777 == 0o600
                ev('key', 'alt+Up')
                loaded(fixture)
                click_box(favorite_row(alpha)['open'])
                loaded(alpha)
                ev('key', 'alt+Left')
                loaded(fixture)
                record('the real keyboard adds a private favorite and sidebar navigation participates in Back')

                ev('key', 'ctrl+n')
                def second_window():
                    return next((item for item in state()['windows'] if item['id'] != original['id']
                                 and item['app_id'] == 'org.luma.Files' and item['mapped'] and item['buffer']), None)
                second = wait(second_window, 'independent Files window for the same profile')
                wait(lambda: read('files-state-2.json').get('ui', {}).get('nativeFocused'), 'focus reaches the second window')
                assert favorite_paths(read('files-state-2.json')) == [str(alpha)]
                ev('key', 'ctrl+l')
                ev('type', '--clearmodifiers', str(empty))
                ev('key', 'Return')
                def second_toggle():
                    value = read('files-state-2.json')
                    box = value.get('ui', {}).get('favoriteToggle', {})
                    return box if value.get('path') == str(empty) and not value.get('busy') and box.get('enabled') else None
                box = wait(second_toggle, 'second window has a loaded folder and an enabled star')
                scale = state()['outputs'][0]['scale']
                ev('mousemove', round((second['x'] - second['geometry_offset']['x'] + box['x'] + box['width']/2)*scale),
                    round((second['y'] - second['geometry_offset']['y'] + box['y'] + box['height']/2)*scale), 'click', 1)
                wait(lambda: favorite_paths(files()) == [str(alpha), str(empty)], 'the first window receives the second pin')
                record('the real toolbar star adds a folder in a second window and the first stays synchronized')

                def second_view():
                    return read('files-state-2.json')

                def second_alpha():
                    return next((row['open'] for row in second_view().get('ui', {}).get('favoriteRows', [])
                                 if row['path'] == str(alpha)), None)

                def ordered(paths):
                    keys = list(map(str, paths))
                    wait(lambda: favorite_paths(files()) == keys and favorite_paths(second_view()) == keys,
                         'both Files windows receive the same favorite order')
                    assert read('state/luma/files-favorites.json')['paths'] == keys

                reader = reader_view(second_view())
                target = wait(second_alpha, 'the second sidebar exposes Alpha')
                ev('mousemove', *box_point(target, second_window()), 'click', 3)
                menu = wait(lambda: (menu := second_view()['ui']['favoriteOrderMenu'])['opened'] and menu['down']['focused'] and menu,
                            'the first favorite offers Move Down')
                assert not menu['up']['enabled']
                ev('mousemove', *box_point(menu['down'], second_window()), 'click', 1)
                ordered([empty, alpha])
                wait(lambda: second_alpha() and second_alpha()['focused'], 'the moved favorite retains focus by identity')
                ev('key', 'ctrl+shift+Up')
                ordered([alpha, empty])
                assert second_view()['path'] == str(empty) and reader_view(second_view()) == reader
                if not args.installed_bundle:
                    from PIL import Image
                    star_center = box_point(second_view()['ui']['favoriteToggle'], second_window())
                    def filled_star():
                        path = run/'favorites-sidebar.png'
                        capture(session['display'], session['xauthority'], path, session['host_window'])
                        with Image.open(path) as frame:
                            red, _, blue = frame.getpixel(star_center)[:3]
                            return blue - red > 70
                    wait(filled_star, 'the saved folder paints a filled accent star')
                    grip = next(row['handle'] for row in second_view()['ui']['favoriteRows']
                                if row['path'] == str(alpha))
                    gx, gy = box_point(grip, second_window())
                    def grip_ink(filename, folder):
                        path = run/filename
                        capture(session['display'], session['xauthority'], path, session['host_window'])
                        with Image.open(path) as frame:
                            part = frame.crop((gx-10, gy-10, gx+11, gy+10)).convert('RGB')
                            pixels = part.getcolors(part.width * part.height)
                            blue = sum(n for n, (r, g, b) in pixels if b-r > 90)
                            ink = sum(n for n, (r, g, b) in pixels if max(r, g, b) < 165)
                            return blue >= 20 if folder else blue == 0 and ink >= 6
                    ev('mousemove', *star_center)
                    wait(lambda: grip_ink('favorites-folders.png', True), 'favorite shows its folder symbol')
                    ev('mousemove', gx, gy)
                    wait(lambda: grip_ink('favorites-grip.png', False), 'hover reveals a neutral reorder handle')
                    ev('mousemove', *star_center)
                    wait(lambda: grip_ink('favorites-restored.png', True), 'folder symbol returns after leaving')
                    record('favorite folder symbols yield to the drag handle only on hover')
                    previous = second_view()['ui']
                    ev('mousemove', *box_point(previous['favoriteDisclosure'], second_window()), 'click', 1)
                    def folded():
                        ui = second_view()['ui']
                        return (ui['favoritesCollapsed'] and not ui['favoriteRows']
                                and ui['places']['height'] > previous['places']['height'])
                    wait(folded, 'collapsing Favorites releases the space to Locations')
                    assert not files()['ui']['favoritesCollapsed'] and len(files()['ui']['favoriteRows']) == 2
                    capture(session['display'], session['xauthority'], run/'favorites-collapsed.png', session['host_window'])
                    ev('mousemove', *box_point(previous['favoriteDisclosure'], second_window()), 'click', 1)
                    wait(second_alpha, 'the same disclosure restores both favorites')
                    ev('mousemove', *box_point(second_alpha(), second_window()), 'click', 3)
                    wait(lambda: second_view()['ui']['favoriteOrderMenu']['opened'], 'favorite receives menu focus')
                    ev('key', 'Escape')
                    wait(lambda: second_alpha()['focused'], 'keyboard returns to Alpha')
                    ev('key', 'Left')
                    wait(lambda: folded() and second_view()['ui']['favoriteDisclosure']['focused'],
                         'Left collapses Favorites and focuses the disclosure')
                    ev('key', 'Right')
                    wait(lambda: second_alpha() and second_alpha()['focused'], 'Right restores Alpha focus')
                    ordered([alpha, empty])
                    assert second_view()['path'] == str(empty) and reader_view(second_view()) == reader
                    record('Favorites folds in one window and restores keyboard focus without changing the folder')
                record('pointer and keyboard reorder the favorites in both open windows without replacing the folder reader')
                ev('key', 'ctrl+w')
                wait(lambda: second_window() is None, 'only the second Files window closed')
                wait(lambda: files()['ui'].get('nativeFocused'), 'the first Files window receives focus')

                from profile_record import write_private_json
                ev('mousemove', *box_point(favorite_row(alpha)['open']), 'click', 3)
                menu = wait(lambda: (menu := files()['ui']['favoriteOrderMenu'])['opened'] and menu['down']['focused'] and menu,
                            'the first window opens Move Down on Alpha')
                ev('mousemove', *box_point(menu['down']), 'mousedown', 1)
                try:
                    write_private_json(saved, dict(version=1, paths=list(map(str, [empty, alpha]))))
                    wait(lambda: not files()['ui']['favoriteOrderMenu']['opened']
                         and favorite_paths(files()) == list(map(str, [empty, alpha])), 'external order invalidates the held menu')
                finally:
                    ev('mouseup', 1)
                assert read('state/luma/files-favorites.json')['paths'] == list(map(str, [empty, alpha]))
                record('an external order change cancels a held menu action without overwriting the new record')

                previous_output = state()['outputs'][0]
                resize_file_output(320, 240, previous_output['scale'])
                wait(lambda: files()['ui']['compactWidth'], 'Files enters the short sidebar layout')
                click('compactPlacesButton')
                wait(lambda: files()['ui']['compactPlacesOpen'] and files()['ui']['favoriteToggle']['focused'],
                     'the compact Places drawer opens with its normal keyboard focus')
                ev('key', 'Tab')
                wait(lambda: favorite_row(empty)['open']['focused'], 'the first favorite receives keyboard focus')
                ev('key', 'shift+F10')
                wait(lambda: files()['ui']['favoriteOrderMenu']['down']['focused'], 'the compact favorite menu focuses Move Down')
                ev('key', 'Escape')
                wait(lambda: files()['ui']['compactPlacesOpen'] and not files()['ui']['favoriteOrderMenu']['opened']
                     and favorite_row(empty)['open']['focused'], 'Escape returns to the favorite inside the drawer')
                ev('key', 'shift+F10')
                wait(lambda: files()['ui']['favoriteOrderMenu']['down']['focused'], 'keyboard reopens the same favorite menu')
                ev('key', 'Return')
                wait(lambda: favorite_paths(files()) == list(map(str, [alpha, empty]))
                     and favorite_row(empty)['open']['focused'], 'the compact keyboard menu moves the same favorite down')
                handle = favorite_row(empty)['handle']
                first = favorite_row(alpha)['open']
                viewport = files()['ui']['favoriteList']
                first_position = {**handle, 'y': max(first['y'] + 2, viewport['y'] + 1), 'height': 0}
                ev('mousemove', *box_point(handle), 'mousedown', 1)
                try:
                    ev('mousemove', *box_point(first_position))
                    wait(lambda: (drag := files()['ui']['favoriteReorder'])['active'] and drag['insertion'] == 0
                         and drag['marker'], 'the compact drag marks an insertion before Alpha')
                finally:
                    ev('mouseup', 1)
                wait(lambda: favorite_paths(files()) == list(map(str, [empty, alpha]))
                     and favorite_row(empty)['open']['focused'], 'pointer reordering keeps the moved compact favorite focused')
                assert read('state/luma/files-favorites.json')['paths'] == list(map(str, [empty, alpha]))

                wait(lambda: favorite_row(empty)['open']['y'] < favorite_row(alpha)['open']['y'],
                     'the moved delegates settle in their displayed order')
                first, last = favorite_row(empty)['handle'], favorite_row(alpha)['open']
                viewport = files()['ui']['favoriteList']
                last_position = {**first, 'y': min(last['y'] + last['height'] - 2, viewport['y'] + viewport['height'] - 1),
                                 'height': 0}
                ev('mousemove', *box_point(first), 'mousedown', 1)
                try:
                    ev('mousemove', *box_point(last_position))
                    wait(lambda: files()['ui']['favoriteReorder']['insertion'] == 2, 'a second compact drag marks a valid destination')
                    ev('key', 'Escape')
                    wait(lambda: files()['ui']['compactPlacesOpen'] and not files()['ui']['favoriteReorder']['active'],
                         'Escape cancels the drag without dismissing Places')
                finally:
                    ev('mouseup', 1)
                assert read('state/luma/files-favorites.json')['paths'] == list(map(str, [empty, alpha]))
                ev('key', 'ctrl+shift+Down')
                wait(lambda: favorite_paths(files()) == list(map(str, [alpha, empty])), 'keyboard ordering still works after cancelling a drag')
                record('compact pointer ordering shows an insertion line, saves the new order and cancels cleanly with Escape')
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['compactPlacesOpen'] and files()['ui']['listingFocused'],
                     'closing the drawer returns to the original file listing')
                resize_file_output(previous_output['width'], previous_output['height'], previous_output['scale'])
                record('the 320×240 Places drawer supports ordering and returns focus in two steps')

                readonly = fixture/'Readonly'
                accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
                favorite_probe = run/'favorite-atspi'
                favorite_probe.mkdir()
                actor = accessibility(session, favorite_probe)
                try:
                    wait(lambda: actor.request('retarget', pid=app_pid), 'Files AT-SPI application for Favorites')
                    star = actor.node('Add current folder to favorites')
                    assert actor.request('focus', path=star['path'])
                    wait(lambda: files()['ui']['favoriteToggle']['focused'], 'the sidebar star has focus')
                    ev('key', 'Tab')
                    name = 'Open favorite Alpha'
                    original_favorite = actor.node(name, focused=True)
                    updates = result['favorite_updates'] = []
                    for order in ([readonly, alpha, empty], [empty, alpha, readonly],
                                  [empty, alpha], [alpha, empty, readonly]):
                        paths = list(map(str, order))
                        before = actor.request('events')[-1]['sequence']
                        write_private_json(saved, dict(version=1, paths=paths))
                        wait(lambda: favorite_paths(files()) == paths, 'Files reads the replaced profile record')
                        favorite = actor.node(name)
                        events = [event for event in actor.request('events', after=before)
                                  if event['sender'] == original_favorite['service']]
                        focus_changes = [event['args'][1] for event in events
                                         if event['path'] == original_favorite['path']
                                         and event['member'] == 'StateChanged' and event['args'][0] == 'focused']
                        updates.append(dict(paths=paths, accessible_object=favorite['path'],
                                            focused='focused' in favorite['states'],
                                            events=len(events), focus_changes=focus_changes))
                        assert favorite['path'] == original_favorite['path'], (favorite, original_favorite)
                        assert 'focused' in favorite['states'], favorite
                        assert not focus_changes, focus_changes
                    ev('key', 'Return')
                    loaded(alpha)
                    ev('key', 'alt+Left')
                    loaded(fixture)
                finally:
                    actor.close()
                record('external favorite insertion, removal and reorder retain the original accessible button and keyboard target',
                       accessible_object=original_favorite['path'])
                saved_before = saved.read_bytes()
                with saved.with_suffix('.lock').open('rb+') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    click_box(favorite_row(alpha)['remove'])
                    wait(lambda: 'being updated' in files()['favorite_warning'], 'a concurrent update produces an explicit retry message')
                    assert saved.read_bytes() == saved_before
                record('atomic profile replacements refresh the live sidebar and a held writer lock leaves the record intact')

                renamed = fixture/'Renamed Alpha'
                alpha.rename(renamed)
                click_box(favorite_row(alpha)['open'])
                assert loaded(alpha)['error']
                click_box(favorite_row(alpha)['remove'])
                wait(lambda: favorite_paths(files()) == [str(empty), str(readonly)], 'a missing favorite is removable')
                wait(lambda: not files()['ui']['favoriteToggle']['enabled'], 'a missing folder cannot be added again before it is read')
                ev('key', 'alt+Left')
                assert not loaded(fixture)['error']
                renamed.rename(alpha)
                wait(lambda: not files()['busy'] and any(row['name'] == alpha.name for row in files()['rows']),
                     'the restored folder is visible following its watcher refresh')
                record('an unavailable favorite reports the folder error, is removable and preserves navigation history')

                settled_paths = [str(empty), str(readonly)]
                ev('key', 'ctrl+t')
                wait(lambda: files()['active'] == 1, 'the real second tab is active')
                loaded(fixture)
                choose('Empty')
                loaded(empty)
                ev('key', 'ctrl+shift+Tab')
                wait(lambda: files()['active'] == 0, 'the real first tab is active again')
                loaded(fixture)
                old_star = files()['ui']['favoriteToggle']
                ev('mousemove', *box_point(old_star), 'mousedown', 1)
                try:
                    wait(lambda: files()['ui'].get('favoriteTogglePressed'), 'the first tab has a pressed star')
                    ev('key', 'ctrl+Tab')
                    wait(lambda: files()['active'] == 1, 'the second tab becomes active before button release')
                    loaded(empty)
                    assert files()['current_favorite'] and files()['ui']['favoriteToggle']['enabled']
                finally:
                    ev('mouseup', 1)
                wait(lambda: not files()['ui']['favoriteTogglePressed'], 'the actual button release settles in the second tab')
                assert read('state/luma/files-favorites.json')['paths'] == settled_paths, 'an old press changed the new tab folder'
                ev('key', 'ctrl+w')
                loaded(fixture)
                record('a star press from a prior tab cannot remove the newly visible folder from favorites')

                last = run/'中文收藏'
                last.mkdir()
                full_paths = [*settled_paths, *(str(run/f'Saved folder {i:02d}') for i in range(29)), str(last)]
                write_private_json(saved, dict(version=1, paths=full_paths))
                wait(lambda: favorite_paths(files()) == full_paths, 'the full list is reloaded')
                output = state()['outputs'][0]
                if remote:
                    remote.configure_output(640, 480, 1.5)
                    wait(lambda: files()['ui']['scale'] == 1.5 and not window()['layout_pending'], 'the sidebar fits the narrow output')
                places_height = files()['ui']['places']['height']
                assert places_height >= 28, 'standard locations remain usable with a full favorites list'
                star = files()['ui']['favoriteToggle']
                assert star['enabled']
                try:
                    ev('mousemove', *box_point(star), 'mousedown', 1)
                    try:
                        wait(lambda: files()['ui'].get('favoriteTogglePressed'), 'the star receives the actual press')
                        (favorite_gate/'arm').touch()
                        (fixture/'favorite-rescan.txt').touch()
                        held = wait(lambda: read('favorite-reader-gate/held.json'), 'watcher starts an actually held reread')

                        def during_reread():
                            observed = files()
                            return observed if (observed['busy'] and observed['worker_pid'] == held['pid']
                                                and observed['ui'].get('busy')) else None
                        observed = wait(during_reread, 'Files publishes the held reader and shows Loading')
                        assert _transport.identity(held['pid'])['start_ticks'] == held['start_ticks']
                        view = observed['ui']
                        result['favorite_rescan'] = dict(reader=held, generation=observed['generation'],
                            pressed=view['favoriteTogglePressed'], enabled=view['favoriteToggle']['enabled'])
                    finally:
                        ev('mouseup', 1)
                    wait(lambda: during_reread() and '32 favorite folders' in files()['favorite_warning'],
                         'the original release produces a full-list warning before the reread completes', 3)
                    assert result['favorite_rescan']['pressed'] and result['favorite_rescan']['enabled']
                finally:
                    (favorite_gate/'release').touch()
                loaded(fixture)
                assert read('state/luma/files-favorites.json')['paths'] == full_paths
                record('a watcher reread during a held star press preserves the original click and its full-list feedback')
                viewport = files()['ui']['favoriteList']
                start_offset = files()['ui']['favoriteReorder']['offset']
                handle = favorite_row(empty)['handle']
                # Drop beyond the initially visible rows after letting the edge scroll.
                ev('mousemove', *box_point(handle), 'mousedown', 1)
                try:
                    edge = {**viewport, 'y': viewport['y'] + viewport['height'] - 6, 'height': 4}
                    ev('mousemove', *box_point(edge))
                    wait(lambda: (drag := files()['ui']['favoriteReorder'])['active']
                         and drag['offset'] > start_offset + viewport['height'], 'the favorite edge scrolls beyond the first view')
                    ev('mousemove', *box_point(viewport))
                    insertion = wait(lambda: (drag := files()['ui']['favoriteReorder'])['active']
                                     and abs(drag['pointX'] - viewport['width'] / 2) < 1.5
                                     and abs(drag['pointY'] - viewport['height'] / 2) < 1.5
                                     and drag['marker'] and drag['insertion'] >= 4 and drag['insertion'],
                                     'the stationary pointer marks a destination beyond the first view')
                finally:
                    ev('mouseup', 1)
                moved_paths = [*full_paths[1:insertion], full_paths[0], *full_paths[insertion:]]
                wait(lambda: favorite_paths(files()) == moved_paths, 'the offscreen insertion persists the expected order')
                assert read('state/luma/files-favorites.json')['paths'] == moved_paths
                write_private_json(saved, dict(version=1, paths=full_paths))
                wait(lambda: favorite_paths(files()) == full_paths, 'the original full-list fixture is restored')
                record('a drag auto-scrolls the full Favorites list and drops at the intended offscreen position')
                ev('key', 'Tab')
                wait(lambda: files()['ui']['focusItem'] == 'open-favorite-0', 'Tab reaches the first favorite')
                ev('key', 'End')
                wait(lambda: files()['ui']['focusItem'] == 'open-favorite-31', 'End focuses the last favorite')
                last_geometry = favorite_row(last)['open']
                view = files()['ui']['favoriteList']
                assert view['y'] <= last_geometry['y'] and last_geometry['y']+last_geometry['height'] <= view['y']+view['height']+.5
                ev('key', 'Home')
                wait(lambda: files()['ui']['focusItem'] == 'open-favorite-0', 'Home scrolls back to the first favorite')
                ev('key', 'End')
                wait(lambda: files()['ui']['focusItem'] == 'open-favorite-31', 'End can revisit the last favorite')
                ev('key', 'Return')
                assert not loaded(last)['error']
                ev('key', 'ctrl+d')
                wait(lambda: favorite_paths(files()) == full_paths[:-1], 'the same shortcut unpins the current folder')
                if remote:
                    remote.configure_output(output['width'], output['height'], output['scale'])
                    wait(lambda: files()['ui']['scale'] == output['scale'] and not window()['layout_pending'], 'the original output is restored')
                write_private_json(saved, dict(version=1, paths=settled_paths))
                wait(lambda: favorite_paths(files()) == settled_paths, 'restore the two earlier favorites')
                ev('key', 'alt+Left')
                loaded(fixture)
                result['favorites_keyboard'] = dict(last_row=last_geometry, viewport=view, full_count=len(full_paths),
                                                    places_height=places_height, scale=1.5 if remote else output['scale'])
                record('a full list reports its limit, and Tab, Home, End and Return reach a favorite outside the viewport')
            if args.filename_jump:
                directory = run/'filename-jump'
                directory.mkdir()
                for name in ('00-start.txt', 'Amber.txt', 'apricot.txt', 'Azalea.txt', 'Straße.txt', 'Zulu target.txt'):
                    (directory/name).touch()
                for index in range(2500):
                    (directory/f'mid-{index:04}.txt').touch()
                output = state()['outputs'][0]
                if remote:
                    remote.configure_output(640, 480, 1.5)
                    wait(lambda: files()['ui']['scale'] == 1.5 and not window()['layout_pending'],
                         'actual narrow output for filename navigation')

                def chosen(name):
                    def check():
                        value = files()
                        index = value['selected']
                        if 0 <= index < len(value['rows']) and value['rows'][index]['name'] == name:
                            return value
                    return wait(check, 'filename navigation selects '+name, 5)

                def first_row():
                    ev('key', 'Home')
                    chosen('00-start.txt')

                ev('key', 'ctrl+l', 'ctrl+a')
                ev('type', '--clearmodifiers', '--', str(directory))
                ev('key', 'Return')
                loaded(directory)
                if files()['sort'] != 0:
                    click('sort')
                    wait(lambda: files()['ui'].get('sortPopupVisible'), 'the real sort menu opens')
                    ev('key', 'Home', 'Return')
                    wait(lambda: not files()['busy'] and files()['sort'] == 0, 'name order applied')
                if files()['descending']:
                    click('descending')
                    wait(lambda: not files()['busy'] and not files()['descending'], 'ascending order applied')
                list_focus()
                first_row()
                ev('key', 'a')
                chosen('Amber.txt')
                ev('key', 'p')
                chosen('apricot.txt')
                record('successive printable keys extend the filename prefix in the real list')

                first_row()
                ev('key', 'a', 'a')
                chosen('apricot.txt')
                ev('key', 'a')
                chosen('Azalea.txt')
                ev('key', 'a')
                chosen('Amber.txt')
                record('repeating a single key cycles and wraps in current name order')

                first_row()
                ev('key', 'a')
                chosen('Amber.txt')
                time.sleep(1.15)
                ev('type', '--clearmodifiers', '--', 'STRASSE')
                chosen('Straße.txt')
                record('the typing prefix expires and the next query uses Unicode case folding')

                first_row()
                ev('key', 'a')
                chosen('Amber.txt')
                ev('key', 'ctrl+l', 'ctrl+a')
                ev('type', '--clearmodifiers', '--', 'z')
                wait(lambda: files()['ui']['addressText'] == 'z', 'the address keeps its own typed input')
                chosen('Amber.txt')
                ev('key', 'Escape')
                wait(lambda: files()['ui']['listingFocused'], 'Escape restores list focus')
                ev('key', 'z')
                zulu = chosen('Zulu target.txt')
                assert zulu['selected_rows'] == [zulu['selected']]
                def revealed():
                    ui = files()['ui']
                    if ui['selectedRows'] != [zulu['selected']]:
                        return None
                    view = ui['listing']
                    for row in ui['visibleRows']:
                        box = row['geometry']
                        if (row['name'] == 'Zulu target.txt' and box['y'] >= view['y']
                                and box['y'] + box['height'] <= view['y'] + view['height'] + 1):
                            return dict(row=row, listing=view, content_y=ui['contentY'])

                result['filename_jump_visible'] = wait(revealed, 'the off-screen row is scrolled fully into view')
                result['filename_jump_visible']['total_rows'] = len(zulu['rows'])
                result['filename_jump_visible']['scale'] = files()['ui']['scale']
                assert len(zulu['rows']) == 2506 and result['filename_jump_visible']['content_y'] > 0
                capture(session['display'], session['xauthority'], run/'filename-jump.png', session['host_window'])
                record('address input leaves selection untouched and returning to Files reveals a match beyond 2500 rows')

                ev('key', 'ctrl+a')
                wait(lambda: len(files()['ui']['selectedRows']) == 2506, 'Select All retains its original shortcut')
                first_row()
                ev('key', 'x')
                ev('key', 'a')
                chosen('Amber.txt')
                ev('key', 'space')
                wait(lambda: files()['ui']['previewOpened'] and files()['preview']['name'] == 'Amber.txt',
                     'Space still opens Quick Preview for the selected row')
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['previewVisible'] and files()['ui']['listingFocused'],
                     'Escape closes Quick Preview and returns focus')
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['selectedRows'], 'Escape still clears the file selection')
                record('prefix navigation coexists with Select All, Quick Preview and clearing the selection')

                for name in ('Release draft.txt', 'Release notes.txt'):
                    (directory/name).write_text(name)
                wait(lambda: not files()['busy'] and any(row['name'] == 'Release notes.txt' for row in files()['rows']),
                     'the watched folder lists both new names')
                ev('type', '--clearmodifiers', '--', 'release')
                chosen('Release draft.txt')
                ev('key', 'space', 'n')
                matched = chosen('Release notes.txt')
                assert not matched['ui']['previewVisible']
                record('a space continues a filename prefix instead of opening Quick Preview')

                time.sleep(1.15)
                ev('key', 'space')
                wait(lambda: files()['ui']['previewOpened'] and files()['preview']['name'] == 'Release notes.txt',
                     'Space previews the located file once the prefix has expired')
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['previewVisible'] and files()['ui']['listingFocused'],
                     'the opened preview returns focus to the original list')
                record('Space opens Quick Preview after a filename prefix expires')

                child = directory/'Keyboard folder'
                child.mkdir()
                (child/'00-first.txt').touch()
                (child/'Zen.txt').touch()
                wait(lambda: not files()['busy'] and any(row['name'] == child.name for row in files()['rows']),
                     'real directory watch lists the new folder')
                ev('key', 'k')
                chosen(child.name)
                ev('key', 'ctrl+o')
                loaded(child)
                wait(lambda: files()['ui']['listingFocused'], 'opening a typed folder restores list focus')
                ev('key', 'z')
                chosen('Zen.txt')
                record('Ctrl+O opens the folder selected by typing and the new directory accepts a fresh prefix')

                ev('key', 'ctrl+l', 'ctrl+a')
                ev('type', '--clearmodifiers', '--', str(fixture))
                ev('key', 'Return')
                loaded(fixture)
                if remote:
                    remote.configure_output(output['width'], output['height'], output['scale'])
                    wait(lambda: files()['ui']['scale'] == output['scale'] and not window()['layout_pending'],
                         'the Files window returns to the original output')
            if args.path_replacement:
                origin = files()['path']
                former, current = (fixture/name for name in ('Former folder', 'Current folder'))
                former.mkdir()
                current.mkdir()
                (former/'former.txt').touch()
                (former/'shared.txt').write_text('original file')
                (current/'current.txt').touch()
                (current/'shared.txt').write_text('different file')
                alias = fixture/'Workspace link'
                alias.symlink_to(former)
                ev('key', 'ctrl+l')
                ev('type', '--clearmodifiers', str(alias))
                ev('key', 'Return')
                loaded(alias)
                choose('shared.txt', False)
                generation = files()['generation']

                replacement = fixture/'replace-link'
                replacement.symlink_to(current)
                replacement.replace(alias)

                def listing(names):
                    value = files()
                    if (value['path'] == str(alias) and not value['busy'] and not value['error']
                            and value['generation'] > generation and value['watching']
                            and {row['name'] for row in value['rows']} == set(names)):
                        return value

                updated = wait(lambda: listing(('current.txt', 'shared.txt')),
                               'a retargeted directory link refreshes the open listing automatically')
                assert not updated['selected_rows'] and window()['id'] == original['id']
                record('retargeting the open directory link replaces stale rows and clears the old selection',
                       generation=updated['generation'])

                generation = updated['generation']
                replacement.write_text('temporarily a file')
                replacement.replace(alias)
                # Polling can report the error from the original reader.
                missing = wait(lambda: value if (value := files())['path'] == str(alias)
                               and not value['busy'] and value['generation'] >= generation
                               and value['error'] and not value['rows'] else None,
                               'the original open tab reports when the directory path becomes a file')
                generation = missing['generation']
                replacement.symlink_to(former)
                replacement.replace(alias)
                restored = wait(lambda: listing(('former.txt', 'shared.txt')),
                                'the original tab recovers when the directory path becomes usable again')
                assert not restored['selected_rows'] and window()['id'] == original['id']
                choose('former.txt', False)
                assert files()['rows'][files()['selected']]['name'] == 'former.txt'
                record('restoring a usable directory automatically recovers the same tab and real list input',
                       unavailable_generation=generation, recovered_generation=restored['generation'])

                generation = restored['generation']
                replacement.symlink_to(former)
                replacement.replace(alias)
                same_target = wait(lambda: listing(('former.txt', 'shared.txt')),
                                   'a new link inode to the same directory refreshes the open path')
                assert [same_target['rows'][i]['name'] for i in same_target['selected_rows']] == ['former.txt']
                record('replacing only the link preserves the selection in the original directory',
                       generation=same_target['generation'])

                generation = same_target['generation']
                alias.unlink()
                wait(lambda: files()['error'] and not files()['rows'], 'removing the current link clears its rows')
                alias.symlink_to(current)
                reappeared = wait(lambda: listing(('current.txt', 'shared.txt')),
                                  'recreating the missing link automatically refreshes the original tab')
                assert reappeared['path'] == str(alias) and not reappeared['selected_rows']
                record('a missing directory link recovers its listing when recreated without refreshing manually',
                       generation=reappeared['generation'])
                ev('key', 'alt+Left')
                loaded(origin)
            if args.hardlink_refresh:
                origin = files()['path']
                directory, outside = fixture/'Hard link listing', fixture/'External hard link'
                directory.mkdir()
                outside.mkdir()
                alias = outside/'alias.txt'
                alias.write_bytes(b'original')
                listed = directory/'listed.txt'
                os.link(alias, listed)
                parent = directory.stat()
                inode = listed.stat().st_ino
                ev('key', 'ctrl+l', 'ctrl+a')
                ev('type', '--clearmodifiers', str(directory))
                ev('key', 'Return')
                view = loaded(directory)
                assert any(event.get('watch_mode') == 'inotify' and event.get('generation') == view['generation']
                           for event in view['events'])
                choose(listed.name, False)

                def wait_for_update(previous, size, read_only):
                    def updated():
                        current = files()
                        if (current['busy'] or current['generation'] <= previous or
                                len(current['rows']) != 1 or not current['watching']):
                            return None
                        row = current['rows'][0]
                        return current if (row['name'], row['size'], row['read_only']) == (
                            listed.name, size, read_only) else None
                    current = wait(updated, 'a write through an external hard link updates the actual listing', 8)
                    assert current['selected_rows'] == [0] and window()['id'] == original['id']
                    assert (directory.stat().st_mtime_ns, directory.stat().st_ctime_ns) == (
                        parent.st_mtime_ns, parent.st_ctime_ns)
                    return current

                alias.write_bytes(b'a larger file from the other name')
                view = wait_for_update(view['generation'], alias.stat().st_size, False)
                assert listed.stat().st_ino == alias.stat().st_ino == inode
                record('writing through an external hard link updates the same selected row',
                       bytes=view['rows'][0]['size'])
                alias.chmod(0o444)
                view = wait_for_update(view['generation'], alias.stat().st_size, True)
                alias.chmod(0o600)
                view = wait_for_update(view['generation'], alias.stat().st_size, False)
                record('permission changes through the other hard link update the same row in both directions')
                alias.unlink()
                wait_for_update(view['generation'], listed.stat().st_size, False)
                assert listed.stat().st_nlink == 1
                record('removing the external name refreshes metadata without deselecting the surviving file')
                ev('key', 'alt+Left')
                loaded(origin)
            if args.link_target_refresh:
                origin = files()['path']
                listing_path = fixture/'Link listing'
                outside = fixture/'External target'
                listing_path.mkdir()
                outside.mkdir()
                target = outside/'target'
                target.write_text('original')
                bridge = outside/'bridge'
                bridge.symlink_to(target.name)
                link = listing_path/'Document link'
                link.symlink_to(Path('..')/outside.name/bridge.name)
                marker = listing_path/'Selection.txt'
                marker.touch()
                original_link = link.lstat()
                original_listing = listing_path.stat()
                ev('key', 'ctrl+l')
                ev('type', '--clearmodifiers', str(listing_path))
                ev('key', 'Return')
                start = loaded(listing_path)
                choose(marker.name, False)
                generation = start['generation']

                def link_row(view):
                    return next(row for row in view['rows'] if row['name'] == link.name)

                result['link_target_refresh'] = dict(initial=link_row(start), scan=next(
                    event for event in reversed(start['events'])
                    if event['event'] == 'loaded' and event['generation'] == start['generation']))

                def expect_link(kind, **attributes):
                    nonlocal generation
                    def updated():
                        view = files()
                        if (view['path'] != str(listing_path) or view['busy']
                                or not view['watching'] or view['generation'] <= generation):
                            return None
                        row = link_row(view)
                        if row['kind'] == kind and all(row[key] == value for key, value in attributes.items()):
                            return view

                    view = wait(updated, f'external target updates the existing link to {kind} {attributes}')
                    assert window()['id'] == original['id']
                    assert [view['rows'][i]['name'] for i in view['selected_rows']] == [marker.name]
                    generation = view['generation']
                    record(f'external target updates {kind} without touching the listed link',
                           generation=generation, row=link_row(view))

                assert link_row(start)['kind'] == 'File link'
                target.write_text('new content from the external file')
                expect_link('File link', size=target.stat().st_size)
                target.chmod(0o400)
                expect_link('File link', read_only=True)
                target.rename(outside/'retired')
                expect_link('Broken link', unavailable=True)
                target.mkdir()
                (target/'external-child.txt').touch()
                expect_link('Folder link', directory=True)
                outside.chmod(0)
                try:
                    expect_link('Inaccessible link', unavailable=True, readable=False)
                finally:
                    outside.chmod(0o700)
                expect_link('Folder link', directory=True)
                assert link.lstat().st_ctime_ns == original_link.st_ctime_ns
                latest_listing = listing_path.stat()
                assert (latest_listing.st_mtime_ns, latest_listing.st_ctime_ns) == (
                    original_listing.st_mtime_ns, original_listing.st_ctime_ns)
                choose(link.name)
                opened = loaded(link)
                assert [row['name'] for row in opened['rows']] == ['external-child.txt']
                record('the original link opens the new external folder through actual list input')
                ev('key', 'ctrl+l')
                ev('type', '--clearmodifiers', str(origin))
                ev('key', 'Return')
                loaded(origin)
            if args.permission_recovery:
                origin = files()['path']
                parent = fixture/'Permission parent'
                folder = parent/'Permission folder'
                folder.mkdir(parents=True)
                (folder/'accessible.txt').touch()

                def visit(path):
                    ev('key', 'ctrl+l')
                    ev('type', '--clearmodifiers', str(path))
                    ev('key', 'Return')

                def view(*, denied=False):
                    value = files()
                    if value['path'] != str(folder) or value['busy']:
                        return None
                    if denied:
                        return value if value['error'] and not value['rows'] else None
                    if not value['error'] and value['watching'] and [row['name'] for row in value['rows']] == ['accessible.txt']:
                        return value

                try:
                    visit(folder)
                    opened = wait(view, 'the window lists the real nested folder')
                    choose('accessible.txt', False)
                    parent.chmod(0o600)
                    blocked = wait(lambda: view(denied=True), 'revoking search on an ancestor clears the current listing')
                    assert blocked['places'] and not blocked['selected_rows']
                    # Leave the permission error in place across a recovery poll.
                    time.sleep(2.2)
                    still_blocked = view(denied=True)
                    assert still_blocked and still_blocked['generation'] == blocked['generation']
                    parent.chmod(0o700)
                    recovered = wait(view, 'returning ancestor search permission restores the original tab automatically')
                    assert recovered['generation'] > blocked['generation'] >= opened['generation']
                    assert blocked['worker_pid'] and recovered['worker_pid'] != blocked['worker_pid']
                    assert window()['id'] == original['id'] and recovered['active'] == opened['active']
                    assert not recovered['selected_rows']
                    choose('accessible.txt', False)
                    record('restoring real ancestor permissions recovers the same open tab without Refresh',
                           denied_generation=blocked['generation'], recovered_generation=recovered['generation'],
                           denied_reader=blocked['worker_pid'])

                    visit(origin)
                    loaded(origin)
                    folder.chmod(0o600)
                    visit(folder)
                    cold_error = wait(lambda: view(denied=True), 'a readable directory without search permission shows an access error')
                    assert cold_error['places'] and not cold_error['selected_rows']
                    folder.chmod(0o500)
                    readable = wait(view, 'granting read and search recovers the initially inaccessible directory')
                    assert readable['generation'] > cold_error['generation'] and readable['read_only']
                    assert window()['id'] == original['id'] and readable['active'] == opened['active']
                    choose('accessible.txt', False)
                    record('an initially inaccessible directory becomes a usable read-only listing without Refresh',
                           denied_generation=cold_error['generation'], recovered_generation=readable['generation'])
                finally:
                    parent.chmod(0o700)
                    folder.chmod(0o700)
                visit(origin)
                loaded(origin)
            if args.scan_stability:
                scan = fixture/'Scan'
                scan.mkdir()
                for name in ('b.txt', 'm.txt', 'y.txt'):
                    (scan/name).write_text('old')
                ev('key', 'ctrl+l')
                ev('type', '--clearmodifiers', str(scan))
                ev('key', 'Return')
                loaded(scan)
                click('sort')
                wait(lambda: files()['ui']['sortPopupVisible'], 'sorting menu opens')
                ev('key', 'Home', 'Return')
                wait(lambda: files()['sort'] == 0 and not files()['ui']['sortPopupVisible'], 'sort by Name')
                loaded(scan)
                if files()['descending']:
                    click('descending')
                    wait(lambda: not files()['descending'], 'sort ascending')
                    loaded(scan)
                choose('m.txt', False)
                accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
                actor = accessibility(session, run)
                wait(lambda: actor.request('retarget', pid=app_pid), 'Files AT-SPI application')

                def scan_label(name, size=3):
                    # These .txt fixtures have a known MIME type, as in verify-files-kinds.
                    return f'{name}, plain text document, {size} B'

                def object_path(name, size=3):
                    return actor.node(scan_label(name, size))['path']

                def refreshed(previous, matches):
                    def observed():
                        view = files()
                        if (view['generation'] <= previous or view['busy']
                                or view['ui']['generation'] != view['generation'] or view['ui']['busy']):
                            return None
                        return view if matches(view['rows']) else None
                    view = wait(observed, 'real scan publishes the expected rows')
                    assert [view['rows'][i]['name'] for i in view['selected_rows']] == ['m.txt']

                original_paths = {name: object_path(name) for name in ('b.txt', 'm.txt', 'y.txt')}
                before = files()['generation']
                ev('key', 'ctrl+r')
                refreshed(before, lambda rows: len(rows) == 3)
                actual = {name: object_path(name) for name in original_paths}
                assert actual == original_paths, (original_paths, actual)
                record('Ctrl+R with no directory changes keeps existing accessible row objects', objects=actual)

                before = files()['generation']
                inserted = scan/'aa.txt'
                inserted.write_text('new')
                refreshed(before, lambda rows: [row['name'] for row in rows] == ['aa.txt', *original_paths])
                assert {name: object_path(name) for name in original_paths} == original_paths
                inserted_path = object_path(inserted.name)
                assert inserted_path not in original_paths.values()
                record('watcher inserts a file before the selection and keeps the original accessible rows')

                before = files()['generation']
                (scan/'m.txt').write_text('updated')
                refreshed(before, lambda rows: any(row['name'] == 'm.txt' and row['size'] == 7 for row in rows))
                assert object_path('m.txt', 7) == original_paths['m.txt']
                record('watcher updates the size on the same selected accessible row')

                def removal_failure(stale):
                    # The first visible match already failed. Compare an event-discovered
                    # object with the list's actual GetChildren reply in that same snapshot.
                    paths = {inserted_path, stale['path'], *original_paths.values()}

                    def rows(nodes):
                        return [n for n in nodes if n['path'] in paths or n.get('name') == 'Files in this folder']

                    evidence = result['scan_removal_failure'] = dict(
                        inserted=inserted_path, original=original_paths, first=rows(actor.last))
                    try:
                        evidence['first_snapshot_after_event'] = actor.request('snapshot_after')
                        evidence['direct'] = actor.request('node', path=stale['path'])
                        evidence['second'] = rows(actor.snapshot())
                        evidence['second_snapshot_after_event'] = actor.request('snapshot_after')
                        evidence['events'] = [e for e in actor.request('events') if e['sender'] == stale['service']
                                              and (e['path'] in paths or e['member'] == 'ChildrenChanged')]
                    except Exception as error:
                        evidence['diagnostic_error'] = str(error)
                    return stale

                before = files()['generation']
                inserted.unlink()
                refreshed(before, lambda rows: [row['name'] for row in rows] == list(original_paths))
                assert not (stale := actor.find(scan_label('aa.txt'))), removal_failure(stale)
                assert {name: object_path(name, 7 if name == 'm.txt' else 3)
                        for name in original_paths} == original_paths
                record('watcher removes a row and preserves the original accessible objects')

                accessible_names = {name: scan_label(name, 7 if name == 'm.txt' else 3)
                                    for name in original_paths}
                initial_nodes = {name: actor.node(label) for name, label in accessible_names.items()}
                assert {node['role'] for node in initial_nodes.values()} == {'list item'}
                initial_states = {name: node['states'] for name, node in initial_nodes.items()}
                assert {name for name, states in initial_states.items() if 'selected' in states} == {'m.txt'}, initial_states
                list_path = actor.node('Files in this folder', 'list')['path']

                def accessible_selection(selected, focused):
                    def settled():
                        found = {node['path']: node for node in actor.snapshot() if not node.get('error')}
                        if not all(path in found for path in original_paths.values()):
                            return None
                        states = {name: found[path]['states'] for name, path in original_paths.items()}
                        if ({name for name, value in states.items() if 'selected' in value} != selected
                                or {name for name, value in states.items() if 'focused' in value} != {focused}):
                            return None
                        assert all('selectable' in value for value in states.values())
                        return states

                    states = wait(settled, 'AT-SPI exposes the exact selected rows and keyboard focus')
                    value = files()
                    assert {value['rows'][i]['name'] for i in value['selected_rows']} == selected
                    assert value['rows'][value['selected']]['name'] == focused
                    return states

                names_by_path = {path: name for name, path in original_paths.items()}

                def selection_events(after):
                    return [(names_by_path[event['path']], event['args'][1])
                            for event in actor.request('events', after=after)
                            if event['path'] in names_by_path and event['member'] == 'StateChanged'
                            and event['args'][0] == 'selected']

                def expect_selection_events(after, expected):
                    actual = wait(lambda: events if len(events := selection_events(after)) >= len(expected) else None,
                                  'AT-SPI reports the changed selection states')
                    assert sorted(actual) == sorted(expected), (actual, expected)
                    return actual

                accessible_selection({'m.txt'}, 'm.txt')
                mark = event_mark()
                ev('key', 'ctrl+j')
                accessible_selection({'m.txt'}, 'y.txt')
                assert not selection_events(mark)
                ev('key', 'shift+Home')
                accessible_selection({'b.txt', 'm.txt'}, 'b.txt')
                events = expect_selection_events(mark, [('b.txt', 1)])
                record('AT-SPI distinguishes focus-only navigation and the anchored keyboard selection', events=events)

                ev('key', 'ctrl+End')
                accessible_selection({'b.txt', 'm.txt'}, 'y.txt')
                mark = event_mark()
                ev('keydown', 'Control_L', 'keydown', 'space')
                try:
                    accessible_selection(set(original_paths), 'y.txt')
                    time.sleep(.8)
                    assert len(files()['selected_rows']) == 3 and not files()['ui']['previewOpened']
                finally:
                    ev('keyup', 'space', 'keyup', 'Control_L')
                added = expect_selection_events(mark, [('y.txt', 1)])
                mark = event_mark()
                ev('key', 'ctrl+space')
                accessible_selection({'b.txt', 'm.txt'}, 'y.txt')
                removed = expect_selection_events(mark, [('y.txt', 0)])
                ev('key', 'ctrl+Home')
                accessible_selection({'b.txt', 'm.txt'}, 'b.txt')
                record('AT-SPI reports one selection change per Ctrl+Space press, including a held key',
                       added=added, removed=removed)

                mark = event_mark()
                ev('key', 'ctrl+a')
                accessible_selection(set(original_paths), 'b.txt')
                chosen = expect_selection_events(mark, [('y.txt', 1)])
                mark = event_mark()
                ev('key', 'Escape')
                accessible_selection(set(), 'b.txt')
                removed = expect_selection_events(mark, [(name, 0) for name in original_paths])
                def clear_events():
                    events = actor.request('events', after=mark)
                    changes = [event for event in events if event['path'] == list_path
                               and event['member'] == 'SelectionChanged']
                    return events if changes else None

                cleared = wait(clear_events, 'AT-SPI reports the list selection change after clearing')
                parent = [event['sequence'] for event in cleared if event['path'] == list_path
                          and event['member'] == 'SelectionChanged']
                children = [event['sequence'] for event in cleared if event['path'] in names_by_path
                            and event['member'] == 'StateChanged' and event['args'][0] == 'selected']
                result['clear_selection_events'] = dict(list=parent, rows=children)
                assert len(parent) == 1 and len(children) == 3 and max(children) < parent[0], (parent, children)
                mark = event_mark()
                actor.press(accessible_names['y.txt'], 'list item')
                accessible_selection({'y.txt'}, 'y.txt')
                pressed = expect_selection_events(mark, [('y.txt', 1)])
                assert files()['path'] == str(scan) and window()['id'] == original['id']
                record('AT-SPI reflects Select All, Escape and single-item Press on the original rows',
                       select_all=chosen, clear=removed, press=pressed)

                click('copyTask')
                wait(lambda: files()['ui']['operationVisible'], 'the real Copy dialog opens')
                mark = event_mark()
                actor.press(accessible_names['b.txt'], 'list item')
                active_selection = {names_by_path[node['path']] for node in actor.snapshot()
                                    if node['path'] in names_by_path and 'selected' in node.get('states', [])}
                assert active_selection == {'y.txt'}
                assert files()['ui']['operationVisible']
                assert files()['selected_rows'] == [2]
                assert not selection_events(mark)
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['operationVisible'], 'the original Copy dialog closes')
                record('Press on an underlying file row keeps the modal Copy selection intact')

                choose('m.txt', False)
                before = files()['generation']
                click('descending')
                refreshed(before, lambda rows: [row['name'] for row in rows] == ['y.txt', 'm.txt', 'b.txt'])
                actual = {name: object_path(name, 7 if name == 'm.txt' else 3) for name in original_paths}
                assert actual == original_paths, (original_paths, actual)
                record('reversing the sort keeps existing accessible row objects and selection')

                click('sort')
                wait(lambda: files()['ui']['sortPopupVisible'], 'sorting menu opens for Size')
                ev('key', 'Home', 'Down', 'Return')
                wait(lambda: files()['sort'] == 1 and not files()['ui']['sortPopupVisible'], 'sort by Size')
                loaded(scan)
                assert {name: object_path(name, 7 if name == 'm.txt' else 3)
                        for name in original_paths} == original_paths
                choose('m.txt', False)
                before = files()['generation']
                (scan/'b.txt').write_text('latest size')
                (scan/'a.txt').write_text('tiny')
                refreshed(before, lambda rows: [row['name'] for row in rows] == ['b.txt', 'm.txt', 'a.txt', 'y.txt'])
                assert {name: object_path(name, {'b.txt': 11, 'm.txt': 7, 'y.txt': 3}[name])
                        for name in original_paths} == original_paths
                accessible_selection({'m.txt'}, 'm.txt')
                ev('key', 'Down')
                wait(lambda: files()['rows'][files()['selected']]['name'] == 'a.txt',
                     'the next keyboard action follows the new sort order')
                record('a watcher reorder with an insertion keeps original accessible rows and keyboard focus')

                choose('m.txt', False)
                ev('key', 'ctrl+shift+Home')
                accessible_selection({'b.txt', 'm.txt'}, 'b.txt')
                replaced = scan/'m.txt'
                original_inode = replaced.stat().st_ino
                replacement = fixture/'new-m.txt'
                replacement.write_text('different document')
                new_inode, new_size = replacement.stat().st_ino, replacement.stat().st_size
                assert new_inode != original_inode
                generation = files()['generation']
                replacement.replace(replaced)

                def replaced_listing():
                    value = files()
                    if (value['generation'] <= generation or value['busy']
                            or value['ui']['generation'] != value['generation'] or value['ui']['busy']):
                        return None
                    return value if any(row['name'] == 'm.txt' and row['size'] == new_size for row in value['rows']) else None

                after = wait(replaced_listing, 'the watcher reloads the real same-name replacement')
                selected = [after['rows'][i]['name'] for i in after['selected_rows']]
                result['selection_after_replacement'] = dict(previous_inode=original_inode, replacement_inode=new_inode,
                                                             selected=selected, generation=after['generation'])
                assert selected == ['b.txt'], selected
                new_label = scan_label('m.txt', new_size)
                wait(lambda: (item := actor.find(new_label, 'list item')) and 'selected' not in item['states'],
                     'AT-SPI does not select the replacement file')
                assert 'selected' in actor.node(scan_label('b.txt', 11), 'list item')['states']
                choose('m.txt', False)
                value = files()
                assert [value['rows'][i]['name'] for i in value['selected_rows']] == ['m.txt']
                record('same-name replacement clears only that file from selection and allows an explicit new selection')
                actor.close()
                actor = None
                ev('key', 'alt+Left')
                loaded(fixture)
            if args.compact_queue:
                subprocess.run(['xdotool', 'windowsize', '--sync', str(session['host_window']), '640', '480'],
                               env=dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority']),
                               check=True, timeout=5)
                area = wait(lambda: output['work_area'] if (output := state()['outputs'][0])['width'] == 320
                            and output['height'] == 480 else None, 'the primary output shrinks to 320 by 480')
                geometry = ('x', 'y', 'width', 'height')
                compact = wait(lambda: w if (w := window()) and not w['layout_pending']
                               and all(w[key] == area[key] for key in geometry)
                               and files()['ui']['compactWidth'] else None, 'the Files window fits the narrow primary')
                assert compact['id'] == original['id'] and compact['pid'] == app_pid
                record('the original Files fits the primary before the actual queue operations',
                       window={key: compact[key] for key in geometry})
            if args.undo_file_batch:
                source, output = (fixture/name for name in ('Undo input', 'Undo output'))
                source.mkdir()
                output.mkdir()
                items = ['01-one.txt', '02-two.txt', '03-three.txt']
                for name in items:
                    (source/name).write_text(name)
                skipped = output/items[1]
                skipped.write_text('original destination')
                ev('key', 'ctrl+l')
                ev('type', '--clearmodifiers', str(source))
                ev('key', 'Return')
                loaded(source)
                list_focus()
                ev('key', 'ctrl+a')
                wait(lambda: len(files()['selected_rows'])==3, 'all three sources are selected')
                click('copyTask')
                wait(lambda: files()['ui']['operationVisible'], 'actual batch Copy confirmation opens')
                click('destination')
                ev('key', 'ctrl+a')
                ev('type', '--clearmodifiers', str(output))
                ev('key', 'Return')
                wait(lambda: files()['ui']['conflictVisible'], 'original existing destination opens conflict dialog')
                click('skipTask')
                completed = wait(lambda: next((b for b in files()['batches'] if b['counts']=={'completed': 2, 'skipped': 1}), None)
                                 if not files()['task_busy'] else None, 'real contents settle after one skip')
                assert all((output/name).exists() for name in items)
                click('queueButton')
                wait(lambda: files()['ui']['queueVisible'], 'actual Queue opens')
                button = wait(lambda: next((b['geometry'] for b in files()['ui']['batchButtons']
                                            if b['name']=='undo-batch-'+completed['id']), None), 'actual Undo completed button')
                capture(session['display'],session['xauthority'],run/'file-batch-undo.png',session['host_window'])
                click_box(button)
                wait(lambda: not files()['task_busy'] and any(b['id']==completed['id'] and b['counts']=={'skipped': 1, 'undone': 2}
                     for b in files()['batches']), 'real batch Undo settles with the skipped result intact')
                assert all((source/name).read_text()==name for name in items)
                assert list(output.iterdir())==[skipped] and skipped.read_text()=='original destination'
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['queueVisible'], 'close Queue after batch Undo')
                ev('key', 'alt+Left')
                loaded(fixture)
                record('the actual Queue action undoes both completed items and preserves the skipped destination')
            if args.retry_file_item or args.retry_destination_race:
                directory = fixture if args.retry_destination_race else fixture/'Readonly'
                target = directory/'retry-result.txt'
                source = fixture/'a.txt'
                before = {b['id'] for b in files()['batches']}
                if args.retry_destination_race:
                    (task_gate/'occupy-destination').write_text(str(target))
                choose(source.name, False)
                click('copyTask')
                wait(lambda: files()['ui']['operationVisible'], 'actual Copy confirmation opens')
                click('destination')
                ev('key', 'ctrl+a')
                ev('type', '--clearmodifiers', str(target))
                ev('key', 'Return')
                failed = wait(lambda: next((b for b in files()['batches'] if b['id'] not in before and b['state']=='failed'), None)
                              if not files()['task_busy'] else None, 'the real worker reports the write failure')
                first = files()['task_history'][0]
                assert first['state']=='failed' and first['destination']==str(target)
                if args.retry_destination_race:
                    assert 'destination became occupied' in first['message'] and target.read_bytes() == b'other writer'
                    occupant = directory/'preserved-competing-file.txt'
                    target.rename(occupant)
                else:
                    assert not target.exists()
                    directory.chmod(0o700)
                click('queueButton')
                wait(lambda: files()['ui']['queueVisible'], 'real Queue opens')
                details = wait(lambda: next((b['geometry'] for b in files()['ui']['batchButtons']
                                             if b['name']=='details-batch-'+failed['id']), None), 'the failed batch Details control')
                click_box(details)

                def review_filter(active):
                    ui = files()['ui']
                    data = ui.get('batchResultFilter') or {}
                    return data['button'] if (ui.get('batchDetailsId') == failed['id'] and ui.get('batchDetailsOpened') and data.get('ready')
                                              and data.get('reviewOnly') == active) else None

                click_box(wait(lambda: review_filter(False), 'the failed batch opens its review filter'))
                wait(lambda: review_filter(True), 'the failure is available in Needs review')
                retry = wait(lambda: next((b['geometry'] for b in files()['ui'].get('retryButtons', []) if b['id']==first['id']), None),
                             'the eligible item displays an enabled Retry button')
                capture(session['display'],session['xauthority'],run/'file-item-retry.png',session['host_window'])
                click_box(retry)
                retried = wait(lambda: next((b for b in files()['batches'] if b.get('retry_of')==first['id'] and b['state']=='completed'), None)
                               if not files()['task_busy'] else None, 'Retry completes a new single-item batch')
                assert retried['id']!=failed['id'] and retried['total']==1 and target.read_bytes()==source.read_bytes()
                assert any(t['id']==first['id'] and t['state']=='failed' for t in files()['task_history'])
                wait(lambda: not files()['ui']['batchDetailsVisible'], 'the original Details closes after retry admission')
                details = wait(lambda: next((b['geometry'] for b in files()['ui']['batchButtons']
                                             if b['name']=='details-batch-'+failed['id']), None), 'the original failed batch remains visible')
                click_box(details)
                wait(lambda: files()['ui']['batchDetailsVisible'] and not files()['task_busy'], 'original Details reloads after retry')
                assert not files()['ui']['retryButtons']
                click_box(wait(lambda: review_filter(False), 'the original batch can be filtered again'))
                wait(lambda: review_filter(True), 'the original failure remains in Needs review')
                link = wait(lambda: next((row for row in files()['ui'].get('retryLinks', []) if row['id']==first['id']), None),
                            'the original failed item offers a direct retry link')
                assert link['retry'] == retried['id']
                click_box(link['geometry'])

                def retry_origin():
                    ui = files()['ui']
                    button = ui.get('retryOriginButton')
                    if ui.get('batchDetailsId') == retried['id'] and ui.get('batchDetailsOpened') and button and button['enabled']:
                        return ui

                retry_details = wait(retry_origin, 'the link opens the exact completed retry without leaving Queue')
                assert retry_details['queueVisible'] and retry_details['batchDetailsCount'] == 1
                assert [row['destination'] for row in retry_details['resultButtons']] == [str(target)]
                capture(session['display'], session['xauthority'], run/'file-retry-origin.png', session['host_window'])
                click_box(retry_details['retryOriginButton'])

                def original_in_view(filtered):
                    ui = files()['ui']
                    position = ui.get('batchDetailsReadingPosition') or {}
                    return (review_filter(filtered) and ui.get('batchDetailsScroll', {}).get('focused')
                            and position.get('id') == first['id'])

                wait(lambda: original_in_view(True), 'returning restores Needs review and focuses the original item')
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['batchDetailsVisible'] and files()['ui']['queueVisible'],
                     'the original queue stays open after leaving the linked details')
                details = wait(lambda: next((b['geometry'] for b in files()['ui']['batchButtons']
                                             if b['name']=='details-batch-'+retried['id']), None), 'Queue has the completed retry')
                click_box(details)
                retry_details = wait(retry_origin, 'the persisted original link also appears when opening Retry directly')
                click_box(retry_details['retryOriginButton'])
                wait(lambda: original_in_view(False), 'a retry opened from Queue returns to the full original list')
                record('the exact retry result is reachable from its original failure and the durable link returns to the same item')
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['batchDetailsVisible'], 'close original Details')
                ev('key', 'Escape')
                wait(lambda: not files()['ui']['queueVisible'], 'close Queue before Undo')
                click('undoTask')
                wait(lambda: not files()['task_busy'] and any(b['id']==retried['id'] and b['counts'].get('undone')==1
                     for b in files()['batches']), 'Undo affects the retried output')
                assert source.read_text()=='abc' and not target.exists()
                loaded(fixture)
                if args.retry_destination_race:
                    assert occupant.read_bytes() == b'other writer'
                    record('Queue Details retries a Copy rejected by a competing writer, and Undo leaves the competing file intact')
                else:
                    record('Queue Details retries a failed item after permissions are restored and Undo removes only the retry output')
            if args.tasks:
                if args.tasks_narrow:
                    assert remote, '--tasks-narrow requires --remote-input'
                    remote.configure_output(640,480,1.5)
                    wait(lambda:files()['ui']['scale']==1.5 and window()['width']<=640 and window()['height']<=state()['outputs'][0]['work_area']['height'] and not window()['layout_pending'],'actual narrow task work area')
                    loaded(fixture)
                wait(lambda:not files().get('task_busy',True),'initial task history worker settles')
                if task_speech:
                    from validation_orca import OrcaSpeech

                    accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
                    actor = accessibility(session, run)
                    wait(lambda: actor.request('retarget', pid=app_pid), 'Files AT-SPI application')
                    speech = orca = OrcaSpeech(args.orca_runtime, session, run)
                    record('Orca and the private synthesizer are running', speech=speech.start())
                    check_announcement_subscription()
                earlier_tasks={task['id'] for task in files().get('task_history',[])}
                def fill_task_destination(destination_path):
                    if speech:
                        field = actor.node('Task destination', 'text', focused=True)
                        assert actor.request('set_text', path=field['path'], text=str(destination_path))
                        wait(lambda: files()['ui']['destinationText'] == str(destination_path),
                             'the accessible edit reaches the actual task destination field')
                    else:
                        click('destination');ev('key','ctrl+a');ev('type','--clearmodifiers',str(destination_path))
                    ev('key','Return')

                def task_start(operation,name,destination_path=None):
                    loaded(fixture)
                    choose(name,False)
                    opening=files()['ui'].get('operationOpening',0)
                    click(operation+'Task')
                    wait(lambda:files()['ui'].get('operationVisible') and files()['ui'].get('operationKind')==operation and files()['ui'].get('operationOpening',0)>opening,'actual new file task dialog')
                    if destination_path is not None:
                        fill_task_destination(destination_path)
                    else:
                        wait(lambda:files()['ui'].get('operationAccept',{}).get('width',0)>0,'actual task confirmation button')
                        click('operationAccept')
                def task_done(destination_path,operation):
                    def done():
                        value=files();task=value.get('task',{})
                        if value.get('task_message'):raise AssertionError(value['task_message'])
                        return value if not value.get('task_busy',True) and task.get('state')=='completed' and task.get('operation')==operation and task.get('destination')==str(destination_path) else None
                    value=wait(done,'actual '+operation+' completion')
                    loaded(fixture)
                    return value['task']
                def undone(task_id):
                    wait(lambda:not files().get('task_busy',True) and any(t['id']==task_id and t['state']=='undone'for t in files().get('task_history',[])),'actual Undo completes')
                    loaded(fixture)
                def cancel_staged_copy():
                    nonlocal actor, speech, orca
                    arm_copy = task_gate/'arm-copy'
                    cancelled_target = fixture/'cancelled-before-publish.txt'
                    source = fixture/'a.txt'
                    source_inode = source.stat().st_ino
                    source_bytes = source.read_bytes()
                    arm_copy.touch()
                    task_start('copy', source.name, cancelled_target)
                    held = wait(lambda: read('task-gate-control/held.json'), 'actual worker held before copying payload')
                    assert held['parent'] == app_pid
                    fd = os.pidfd_open(held['pid'])
                    try:
                        assert _transport.identity(held['pid'])['start_ticks'] == held['start_ticks']
                        worker_stat = Path('/proc')/str(held['pid'])/'stat'
                        wait(lambda: worker_stat.read_text().rsplit(') ', 1)[1].split()[0] == 'T',
                             'the original worker is stopped')
                        active = wait(lambda: value if (
                            (value := files())['task_worker_pid'] == held['pid']
                            and value['task']['state'] == 'running' and value['ui']['taskFeedbackVisible']
                            and value['ui']['cancelTask']['enabled']
                            and not value['ui']['operationVisible']) else None,
                            'actual footer shows an available Cancel for the staged copy')
                        if args.startup_history:
                            assert active['ui']['taskProgressVisible'] and active['ui']['taskCancelVisible']
                            capture(session['display'], session['xauthority'], run/'active-copy.png', session['host_window'])
                        stage = Path(held['stage'])
                        assert stage.is_dir() and not cancelled_target.exists()
                        if speech:
                            progress = actor.node('File task progress', 'progress bar')
                            assert progress['description'] == 'Copy in progress.'
                            notice = actor.node('Copy in progress.', 'notification')
                            assert 'focusable' not in notice['states']
                            progress_mark = speech.checkpoint()
                            assert actor.request('focus', path=progress['path'])
                            actor.node('File task progress', 'progress bar', focused=True)
                            record('Orca reads the active progress value when the progress bar receives focus',
                                   speech=speech.hear(progress_mark, 'percent', timeout=20))
                        button, listing = (active['ui'][name] for name in ('cancelTask', 'listing'))
                        assert button['y'] >= listing['y'] + listing['height']
                        if args.tasks_narrow:
                            original_viewport = listing
                            row_height = active['ui']['rowHeight']
                            assert listing['height'] >= row_height, (listing, row_height)
                            frame = active['ui']['resizeFrame']
                            corner = next(handle for handle in frame['handles'] if handle['name'] == 'bottomRight')
                            x, y = box_point(dict(x=frame['origin']['x'] + corner['x'],
                                                  y=frame['origin']['y'] + corner['y'],
                                                  width=corner['w'], height=corner['h']))
                            scale = state()['outputs'][0]['scale']
                            ev('mousemove', x, y, 'mousedown', 1)
                            try:
                                request = {'edges': corner['edges'], 'sent': True}
                                wait(lambda: files()['ui']['resizeFrame']['lastRequest'] == request,
                                     'actual Files client sends the bottom-right Wayland resize request')
                                ev('mousemove', x - round((frame['width'] - 320 + 16) * scale),
                                   y - round((frame['height'] - 300) * scale))
                                wait(lambda: (files()['ui']['resizeFrame']['width'],
                                              files()['ui']['resizeFrame']['height']) == (320, 300),
                                     'actual Files client follows the resize to 320 by 300')
                            finally:
                                ev('mouseup', 1)

                            def minimum_height_layout():
                                w = window()
                                value = files()
                                ui = value['ui']
                                client = ui['resizeFrame']
                                if (w['layout_pending'] or (w['width'], w['height']) != (320, 300)
                                        or (client['width'], client['height']) != (320, 300)
                                        or value['task']['id'] != active['task']['id']):
                                    return None
                                return ui

                            minimum = wait(minimum_height_layout, 'the same copy is active at 320 by 300')
                            button, listing = (minimum[name] for name in ('cancelTask', 'listing'))
                            assert button['enabled'] and button['y'] >= listing['y'] + listing['height']
                            assert listing['height'] >= row_height, (listing, row_height)
                            list_focus()
                            ev('key', 'Home')
                            wait(lambda: files()['selected'] == 0, 'keyboard reaches the first file during the copy')
                            ev('key', 'Down')

                            def visible_selected_row():
                                value = files()
                                if value['selected'] != 1:
                                    return None
                                view = value['ui']['listing']
                                return next((row for row in value['ui']['visibleRows']
                                             if row['index'] == 1 and row['geometry']['y'] >= view['y']
                                             and row['geometry']['y'] + row['geometry']['height']
                                             <= view['y'] + view['height']), None)

                            visible_row = wait(visible_selected_row, 'keyboard selection remains fully visible during the copy')
                            record('compact Files shows the full keyboard-selected row while copying',
                                   selected_row=visible_row['geometry'], listing=listing, window=window(),
                                   listing_before_resize=original_viewport)
                        capture(session['display'], session['xauthority'], run/'task-footer-cancel.png',
                                session['host_window'])
                        cancel_events = event_mark() if args.standard_task_announcements else 0
                        with (worker_stat.parent/'fd/0').open('rb', buffering=0) as command_pipe:
                            def pending_command_bytes():
                                count = array.array('i', [0])
                                fcntl.ioctl(command_pipe, termios.FIONREAD, count, True)
                                return count[0]
                            assert pending_command_bytes() == 0
                            if speech:
                                actor.node('Cancel file task', 'push button')
                            if actor and not args.remote_input:
                                actor.press('Cancel file task', 'push button')
                            else:
                                click('cancelTask')
                            wait(pending_command_bytes, 'the footer sends a command to the stopped copy worker')
                    finally:
                        arm_copy.unlink(missing_ok=True)
                        signal.pidfd_send_signal(fd, signal.SIGCONT)
                        os.close(fd)
                    active_id = active['task']['id']
                    wait(lambda: not files()['task_busy'] and any(
                        task['id'] == active_id and task['state'] == 'cancelled'
                        for task in files()['task_history']), 'actual footer Cancel settles without publishing')
                    assert source.stat().st_ino == source_inode and source.read_bytes() == source_bytes
                    assert not stage.exists() and not cancelled_target.exists()
                    (task_gate/'held.json').unlink()
                    record('actual footer Cancel preserves the source, removes staging and publishes no copy',
                           task_id=active_id, footer_button=button, listing=listing)
                    if speech:
                        status = actor.node('Copy cancelled.', 'label')
                        assert 'focusable' in status['states']
                        check_task_notice('Copy cancelled.', status, after=cancel_events)
                        cancel_mark = speech.checkpoint()
                        assert actor.request('focus', path=status['path'])
                        actor.node('Copy cancelled.', 'label', focused=True)
                        record('Orca reads cancellation of the exact task after its worker settles',
                               speech=speech.hear(cancel_mark, 'Copy cancelled', timeout=20))
                        assert not actor.find('File task progress', 'progress bar')
                        assert not actor.find('Cancel file task', 'push button')
                        if not args.batch_status:
                            queue_button = actor.node('Queue', 'push button')
                            # Wake Orca's AT-SPI event loop after SIGTERM while the desktop is still alive.
                            result['orca_cleanup'] = orca.close(
                                wake=lambda: actor.request('focus', path=queue_button['path']))
                            orca = None
                        actor.close()
                        actor = None
                        speech = None

                copied=fixture/'task-copy.txt'
                if speech:
                    completion_mark = speech.checkpoint()
                    completion_events = event_mark() if args.standard_task_announcements else 0
                task_start('copy','a.txt',copied);copy_result=task_done(copied,'copy')
                assert copied.read_bytes()==(fixture/'a.txt').read_bytes()
                record('actual Copy dialog publishes original selected bytes through independent task worker')
                if speech:
                    status = actor.node('Copy completed.', 'label') if args.standard_task_announcements else None
                    check_task_notice('Copy completed.', status, after=completion_events)
                    record('Orca speaks actual copy completion', speech=speech.hear(completion_mark, 'Copy completed'))
                    cancel_staged_copy()
                wait(lambda:any(r['name']=='task-copy.txt'for r in files()['rows']),'copied item appears in actual listing')
                task_start('rename','task-copy.txt','task-renamed.txt');renamed=fixture/'task-renamed.txt';task_done(renamed,'rename')
                assert renamed.exists() and not copied.exists()
                record('actual Rename dialog changes the selected item and updates the original listing')
                wait(lambda:any(r['name']=='task-renamed.txt'for r in files()['rows']),'renamed item appears')
                moved=fixture/'Empty/task-moved.txt'
                task_start('move','task-renamed.txt',moved);move_result=task_done(moved,'move')
                assert moved.exists() and not renamed.exists()
                click('undoTask');undone(move_result['id'])
                assert renamed.read_text()=='abc' and not moved.exists()
                record('actual Move and Undo restore the original selected item across directories')
                conflict=fixture/'conflict.txt';conflict.write_text('previous destination')
                wait(lambda:any(r['name']=='conflict.txt'for r in files()['rows']),'real conflict fixture is listed')
                task_start('copy','a.txt',conflict)
                wait(lambda:files()['ui'].get('conflictVisible'),'actual conflict choice dialog')
                capture(session['display'],session['xauthority'],run/'task-conflict.png',session['host_window'])
                click('replaceTask');replacement=task_done(conflict,'copy')
                assert conflict.read_text()=='abc'
                click('undoTask');undone(replacement['id'])
                assert conflict.read_text()=='previous destination'
                record('actual conflict Replace retains old destination and real Undo restores its bytes')
                wait(lambda:any(r['name']=='task-renamed.txt'for r in files()['rows']),'item ready for Trash')
                # Trash confirmation is accepted via its real standard button.
                task_start('trash','task-renamed.txt')
                wait(lambda:not files().get('task_busy',True) and files().get('task',{}).get('operation')=='trash' and files().get('task',{}).get('state')=='completed','actual Trash completion')
                trash_result=files()['task'];assert not renamed.exists()
                info = Path(trash_result['trash']['info'])
                original_info = info.read_bytes()
                changed_info = original_info + b'Edited=true\n'
                info.write_bytes(changed_info)
                click('undoTask')
                wait(lambda:not files()['task_busy'] and 'required item in Trash changed' in files()['task_message'],
                     'the real Undo shows that the Trash entry changed')
                assert not renamed.exists() and info.read_bytes() == changed_info
                assert Path(trash_result['trash']['path']).read_text() == 'abc'
                assert any(task['id'] == trash_result['id'] and task['state'] == 'completed' and task['undo']
                           for task in files()['task_history'])
                info.write_bytes(original_info)
                click('undoTask');undone(trash_result['id']);assert renamed.read_text()=='abc'
                record('actual Trash Undo reports changed metadata, preserves the archived file, and succeeds after repair')
                task_start('copy','a.txt',conflict)
                wait(lambda:files()['ui'].get('conflictVisible'),'second original conflict')
                click('cancelConflict')
                wait(lambda:not files().get('task_busy',True) and files().get('task',{}).get('state')=='cancelled','real conflict Cancel settles')
                assert conflict.read_text()=='previous destination' and (fixture/'a.txt').read_text()=='abc'
                record('real conflict Cancel preserves both original items')
                # The dialog retains the original selected identity, even if
                # another process changes that item before the user submits.
                loaded(fixture);choose('a.txt',False);click('copyTask')
                wait(lambda:files()['ui'].get('operationVisible'),'original selection captured in actual dialog')
                (fixture/'a.txt').write_text('later edit')
                refused=fixture/'stale-selection.txt'
                fill_task_destination(refused)
                wait(lambda:not files().get('task_busy',True) and files().get('task',{}).get('state')=='failed' and 'selected item changed' in files().get('task_message',''),'actual stale selection failure')
                assert not refused.exists() and (fixture/'a.txt').read_text()=='later edit'
                record('actual dialog refuses a changed original selection and preserves later file edits')
                click('taskHistory')
                wait(lambda:files()['ui'].get('historyVisible')
                     and files()['ui'].get('historyCount',0)==len(earlier_tasks)+7+task_speech==len(files().get('task_history',[]))
                     and not files().get('task_busy',True),'actual persisted task history rows')
                ev('key','Escape');wait(lambda:not files()['ui'].get('historyVisible'),'actual History close')
                record('actual History displays persisted completed, undone, cancelled and failed tasks')
                ancestor_source = fixture/'a.txt'
                source_before = ancestor_source.stat().st_ino, ancestor_source.read_bytes()
                task_start('copy', ancestor_source.name, fixture)
                wait(lambda: files()['ui'].get('conflictOpened'), 'ancestor conflict prompt is fully open')
                ui = files()['ui']
                result['ancestor_conflict_replace_enabled'] = ui['replaceTask']['enabled']
                assert not ui['replaceTask']['enabled'], 'Replace is enabled even though the destination contains the source'
                assert ui['keepBoth']['enabled'] and ui['skipTask']['enabled']
                click('skipTask')
                wait(lambda: not files()['task_busy'] and files()['task'].get('state') == 'skipped',
                     'Skip settles the ancestor conflict')
                assert (ancestor_source.stat().st_ino, ancestor_source.read_bytes()) == source_before
                record('the ancestor conflict disables Replace and allows Skip without touching the original file')
                result['file_tasks']=files()
                if (args.task_recovery or args.startup_history) and not args.orca_runtime:
                    cancel_staged_copy()
                if args.task_recovery:
                    # The real conflict prompt has an explicit close entry.
                    task_start('copy','a.txt',conflict)
                    wait(lambda:files()['ui'].get('conflictVisible'),'original task awaits real conflict choice')
                    chrome = files()['ui']['chrome']
                    assert chrome['blocked'] and not any(chrome[b]['enabled'] for b in ('close', 'minimize', 'fullscreen'))
                    active_id=files()['task']['id'];old_pid=app_pid;old_window=dict(original)
                    click('closeConflict');wait(lambda:files()['ui'].get('closeTaskVisible'),'actual active-task close confirmation')
                    click('closeTaskNo');wait(lambda:not files()['ui'].get('closeTaskVisible'),'actual No keeps Files open')
                    assert window()['pid']==old_pid and files()['task_busy'] and files()['task']['id']==active_id
                    assert conflict.read_text()=='previous destination' and (fixture/'a.txt').read_text()=='later edit'
                    click('closeConflict');wait(lambda:files()['ui'].get('closeTaskVisible'),'second actual close confirmation')
                    click('closeTaskYes');wait(lambda:window() is None,'actual close waits for task cancellation and reader retirement')
                    wait(lambda:any(v.get('pid')==old_pid and v.get('exit_code')==0 for v in read('application-service-state.json')['launches']),'original app worker observes normal close after cancellation')
                    journal=run/'state/luma/file-tasks'/(active_id+'.json')
                    assert json.loads(journal.read_text())['state']=='cancelled'
                    result['retired_files_pids']=[old_pid]
                    record('real active-task close No preserves conflict; Yes cancels and closes through original worker with exit zero')
                    open_files()
                    original=wait(lambda:w if (w:=window()) and w['pid']!=old_pid else None,'new real Files instance')
                    app_pid=original['pid']
                    wait(lambda:0<files().get('generation',0)<=2 and not files().get('task_busy',True) and any(t['id']==active_id and t['state']=='cancelled'for t in files().get('task_history',[])),'new Files loads durable task history')
                    loaded(fixture)
                    result['files_relaunch']=dict(before=old_window,after=original,history=files()['task_history'])
                    click('undoTask')
                    wait(lambda:not files()['task_busy'] and (fixture/'task-copy.txt').exists() and not (fixture/'task-renamed.txt').exists(),'actual undo of prior instance rename')
                    loaded(fixture);click('undoTask')
                    wait(lambda:not files()['task_busy'] and not (fixture/'task-copy.txt').exists(),'actual subsequent undo of prior instance copy')
                    assert (fixture/'a.txt').read_text()=='later edit'
                    record('real Files relaunch reloads original history and two successive Undo actions preserve later source edits')
                    (task_gate/'arm').write_text('hold after actual native rename')
                    task_start('rename','a.txt','interrupted-ui.txt')
                    held=wait(lambda:read('task-gate-control/held.json'),'original task worker held after actual native rename')
                    assert held['parent']==app_pid and files()['task_busy'] and held['pid']==files()['task_worker_pid']
                    info=_transport.identity(held['pid']);assert info['start_ticks']==held['start_ticks']
                    assert str(product_root/'files/task_worker.py').encode()in Path('/proc',str(held['pid']),'cmdline').read_bytes()
                    wait(lambda:files().get('task',{}).get('id') and files().get('task_worker_pid')==held['pid'],'actual child receipt from held batch runner')
                    interrupted_id=files()['task']['id'];(task_gate/'arm').unlink()
                    fd=os.pidfd_open(held['pid'])
                    try:signal.pidfd_send_signal(fd,signal.SIGKILL)
                    finally:os.close(fd)
                    wait(lambda:not files().get('task_busy',True) and any(t['id']==interrupted_id and t['state']=='needs_attention'for t in files().get('task_history',[])),'real task worker death and durable interrupted history')
                    assert window()['pid']==app_pid and (fixture/'interrupted-ui.txt').read_text()=='later edit' and not (fixture/'a.txt').exists()
                    if args.task_history_pagination:
                        journals = run/'state/luma/file-tasks'
                        interrupted = journals/(interrupted_id+'.json')
                        # Place valid, settled receipts after the real interrupted rename.
                        stamp = max(time.time_ns(), interrupted.stat().st_mtime_ns) + 1
                        for position in range(102):
                            receipt_id = str(uuid4())
                            path = journals/(receipt_id+'.json')
                            path.write_text(json.dumps(dict(id=receipt_id, operation='copy', state='completed',
                                                           source=f'Completed fixture {position}')))
                            os.utime(path, ns=(stamp+position, stamp+position))
                    click('taskHistory')
                    if args.task_history_pagination:
                        def history_page(page, size=None):
                            value = files()
                            ui = value['ui']
                            return (ui['historyVisible'] and ui['historyPage'] == page
                                    and ui['historyPages'] == 2 and not value['task_busy']
                                    and (size is None or ui['historyCount'] == size))

                        wait(lambda: history_page(0, 100), 'latest History page shows the bounded recent receipts')
                        assert all(row['id'] != interrupted_id for row in files()['task_history'])
                        close = files()['ui']['historyClose']
                        height = window()['height']
                        assert close['enabled'] and close['height'] > 0
                        assert 0 <= close['y'] and close['y'] + close['height'] <= height - 6, (close, height)
                        def focus_history_receipts():
                            for _ in range(8):
                                if files()['ui']['focusItem'] == 'history-receipts':
                                    return
                                ev('key', 'Tab')
                                time.sleep(.12)
                            wait(lambda: files()['ui']['focusItem'] == 'history-receipts',
                                 'Tab reaches the receipts even when no visible item has an action')

                        focus_history_receipts()

                        def history_scroll():
                            return files()['ui']['historyScroll']

                        assert history_scroll()['atBeginning']
                        ev('key', 'Down')
                        first = wait(lambda: scroll if (scroll := history_scroll())['y'] > 0 else None,
                                     'Down scrolls the receipt viewport')
                        ev('key', 'Page_Down')
                        lower = wait(lambda: scroll if (scroll := history_scroll())['y'] > first['y'] else None,
                                     'Page Down exposes later receipts on the current page')
                        capture(session['display'], session['xauthority'], run/'history-keyboard-page-down.png',
                                session['host_window'])
                        ev('key', 'Page_Up')
                        higher = wait(lambda: scroll if (scroll := history_scroll())['y'] < lower['y'] else None,
                                      'Page Up exposes earlier receipts on the current page')
                        ev('key', 'Up')
                        wait(lambda: history_scroll()['atBeginning'], 'Up returns to the start')
                        ev('key', 'End')
                        wait(lambda: history_scroll()['atEnd'], 'End reaches the last receipt on the current page')
                        ev('key', 'Home')
                        wait(lambda: history_scroll()['atBeginning'], 'Home reaches the first receipt again')
                        assert higher['y'] > 0 and history_page(0, 100)
                        record('keyboard focus and scrolling reach settled task receipts without activating them',
                               down=first, page_down=lower, page_up=higher, close=close, window_height=height)
                        click('historyOlder')
                        wait(lambda: history_page(1), 'actual Older control opens earlier receipts')
                        click('historyNewer')
                        wait(lambda: history_page(0, 100), 'actual Newer control restores the recent receipts')
                        click('historyOlder')
                        wait(lambda: history_page(1), 'older receipts can be reopened before review')
                        record('the original interrupted task remains reachable after 102 later History receipts',
                               task_id=interrupted_id, visible_pages=files()['ui']['historyPages'])
                    def history_review_button():
                        return next((item['geometry'] for item in files()['ui'].get('recoveryButtons', [])
                                     if item['id'] == interrupted_id), None)

                    def click_history_review():
                        review = wait(history_review_button, 'real interrupted task review button')
                        if args.task_history_pagination and args.tasks_narrow:
                            bottom = files()['ui']['historyClose']['y'] - 12
                            if review['y'] + review['height'] > bottom:
                                focus_history_receipts()
                                ev('key', 'Down')
                                review = wait(lambda: item if (item := history_review_button())
                                              and item['y'] + item['height'] <= bottom else None,
                                              'keyboard scroll brings the recovery button into the view')
                        click_box(review)

                    if args.task_review_reader:
                        wait(lambda: not files()['task_busy'], 'History finishes before the first recovery inspection')
                        inspection_reader = reader_view(loaded(fixture))
                    click_history_review()
                    wait(lambda:files()['ui'].get('recoveryVisible') and files()['ui'].get('recoveryPlan',{}).get('can_apply'),'actual read-only recovery review')
                    if args.task_review_reader:
                        actual_reader = reader_view(loaded(fixture))
                        assert actual_reader == inspection_reader and actual_reader['reader'], (inspection_reader, actual_reader)
                        record('inspecting an actual interrupted rename keeps the active directory reader', **actual_reader)
                    result['task_interruption']=dict(original_worker=held,review=files())
                    capture(session['display'],session['xauthority'],run/'task-recovery-review.png',session['host_window'])
                    assert (fixture/'interrupted-ui.txt').exists() and not (fixture/'a.txt').exists()
                    click('recoveryReject')
                    wait(lambda:not files()['ui'].get('recoveryVisible'),'actual recovery review Cancel')
                    assert (fixture/'interrupted-ui.txt').read_text()=='later edit' and not (fixture/'a.txt').exists()
                    record('real recovery review Cancel leaves actual files unchanged')
                    click_history_review()
                    wait(lambda:files()['ui'].get('recoveryVisible') and files()['ui'].get('recoveryPlan',{}).get('can_apply'),'fresh actual recovery review after Cancel')
                    click('recoveryAccept')
                    wait(lambda:not files().get('task_busy',True) and files().get('task',{}).get('state')=='recovered','actual confirmed recovery completes')
                    assert (fixture/'a.txt').read_text()=='later edit' and not (fixture/'interrupted-ui.txt').exists()
                    ev('key','Escape');wait(lambda:not files()['ui'].get('historyVisible'),'close actual History after recovery')
                    loaded(fixture)
                    record('actual original task worker SIGKILL preserves Files; real History review and confirmation restore previous locations')
                    result['recovered_files']=files()
                linked=fixture/'Linked folder';nested=linked/'Nested';nested.mkdir(parents=True)
                original_link=linked/'one.bin'
                logical_size = 8 * 1024**3
                samples = {
                    4096: b'linked content',
                    512 * 1024 + 17: b'next extent in the same block',
                    1024 * 1024 - 4: b'across a block boundary',
                    logical_size // 2 + 37: b'after the hole',
                }
                with original_link.open('wb') as writer:
                    for offset, content in samples.items():
                        writer.seek(offset)
                        writer.write(content)
                    writer.truncate(logical_size)
                os.setxattr(original_link,'user.luma.fixture',b'copy comment')
                os.link(original_link,nested/'alias.txt')
                wait(lambda:any(row['name']==linked.name for row in files()['rows']),'hard-linked folder is listed')
                link_copy=fixture/'Linked folder copy'
                task_start('copy',linked.name,link_copy);copied_links=task_done(link_copy,'copy')
                copy_file=link_copy/'one.bin'
                assert copy_file.samefile(link_copy/'Nested'/'alias.txt') and not copy_file.samefile(original_link)
                with copy_file.open('rb') as reader:
                    for offset, content in samples.items():
                        reader.seek(offset)
                        assert reader.read(len(content)) == content
                    for offset in (0, logical_size // 4, logical_size - 32):
                        reader.seek(offset)
                        assert reader.read(32) == bytes(32)
                assert copy_file.stat().st_size == logical_size
                assert 0 < copy_file.stat().st_blocks <= original_link.stat().st_blocks
                assert os.getxattr(copy_file,'user.luma.fixture')==b'copy comment'
                click('undoTask');undone(copied_links['id'])
                assert not link_copy.exists() and original_link.samefile(nested/'alias.txt')
                record('actual Copy dialog and Undo preserve attributes, hard links and 8 GiB sparse files')

            if args.batch_tasks:
                batch_folder=fixture/'Batch';batch_folder.mkdir()
                out=batch_folder/'Out';out.mkdir()
                for i,name in enumerate(('01-one.txt','02-two.txt','03-three.txt')):(batch_folder/name).write_text('batch original '+str(i))
                ev('key','ctrl+l');ev('key','ctrl+a');ev('type','--clearmodifiers',str(batch_folder));ev('key','Return');loaded(batch_folder)
                if files()['sort']!=0:
                    click('sort');wait(lambda:files()['ui'].get('sortPopupVisible'),'actual sort popup before choosing Name')
                    ev('key','Home');ev('key','Return')
                    wait(lambda:files()['sort']==0 and not files()['ui'].get('sortPopupVisible'),'actual Name choice closes popup')
                if files()['descending']:
                    click('descending');wait(lambda:not files()['descending'],'actual ascending batch order')
                loaded(batch_folder)
                wait(lambda:files()['sort']==0 and not files()['descending'] and not files()['busy'] and not files()['ui'].get('sortPopupVisible'),'actual batch name order')
                def selected_names():return [files()['rows'][i]['name']for i in files().get('selected_rows',[])]
                choose('01-one.txt',False);ev('key','shift+Down')
                wait(lambda:selected_names()==['01-one.txt','02-two.txt'],'actual Shift range selection')
                def row_click(name,modifier=None):
                    value=files();index=next(i for i,r in enumerate(value['rows'])if r['name']==name)
                    distance=index-value['selected']
                    for _ in range(abs(distance)):ev('key','ctrl+j'if distance>0 else'ctrl+k')
                    point = focused_row_point(index)
                    if modifier: ev('keydown', modifier)
                    try:
                        ev('mousemove', *point, 'click', 1)
                    finally:
                        if modifier: ev('keyup', modifier)
                row_click('03-three.txt','Control_L');wait(lambda:len(files()['selected_rows'])==3,'real Ctrl-click adds disjoint item')
                row_click('02-two.txt','Control_L');wait(lambda:selected_names()==['01-one.txt','03-three.txt'],'real Ctrl-click toggles middle item')
                ev('key','ctrl+a');wait(lambda:len(files()['selected_rows'])==len(files()['rows']),'real Select All')
                ev('key','Escape');wait(lambda:not files()['selected_rows'],'real selection clear')
                record('actual Shift range, Ctrl-click add/toggle, Select All and Escape update the original file selection')
                names=['01-one.txt','02-two.txt','03-three.txt']
                def select_three():
                    wait(lambda:all(any(r['name']==n for r in files()['rows'])for n in names),'actual restored batch source rows')
                    loaded(batch_folder);choose('01-one.txt',False);ev('key','shift+End')
                    wait(lambda:selected_names()==names,'original three selected items')

                def type_batch_destination(text):
                    click('destination')
                    ev('key', 'ctrl+a')
                    sample = args.batch_keyboard_caret and 'batch_destination_caret' not in result
                    if sample:
                        field = actor.node('Task destination', 'text', focused=True)
                        events = actor.request('events')
                        mark = events[-1]['sequence'] if events else 0
                    ev('type', '--clearmodifiers', text)
                    if not sample:
                        return
                    wait(lambda: files()['ui']['destinationText'] == text, 'real keys fill the exact destination')
                    ev('key', 'Left', 'Right', 'Left', 'Right', 'Home', 'End')

                    def caret_offsets():
                        offsets = [event['args'][1] for event in actor.request('events', after=mark)
                                   if event['path'] == field['path'] and event['member'] == 'TextCaretMoved']
                        return offsets if 0 in offsets and offsets[-1] == len(text) else None

                    wait(caret_offsets, 'AT-SPI receives the caret after the final End key')
                    actor.node('Task destination', 'text', focused=True)
                    actual = caret_offsets()
                    end = len(text)
                    expected = list(range(1, end + 1)) + [end - 1, end, end - 1, end, 0, end]
                    result['batch_destination_caret'] = dict(expected=expected, actual=actual)
                    assert actual == expected, 'AT-SPI must send one caret event per typed character or movement'
                    record('real destination typing and repeated Left, Right, Home and End publish each caret movement once',
                           characters=end, caret_events=len(actual))

                def submit_batch(operation,destination_path=None):
                    opening=files()['ui'].get('operationOpening',0)
                    click(operation+'Task');wait(lambda:files()['ui'].get('operationVisible') and files()['ui'].get('operationKind')==operation and files()['ui'].get('operationOpening',0)>opening,'real new batch confirmation')
                    if destination_path is None:
                        click('operationAccept')
                    else:
                        if orca and not args.batch_keyboard_caret:
                            field = actor.node('Task destination', 'text', focused=True)
                            assert actor.request('set_text', path=field['path'], text=str(destination_path))
                            wait(lambda: files()['ui']['destinationText'] == str(destination_path),
                                 'the accessible edit supplies the batch destination')
                        else:
                            type_batch_destination(str(destination_path))
                        ev('key','Return')
                def batch_settled(total=3,state_name='completed'):
                    return wait(lambda:files() if not files()['task_busy'] and any(b['total']==total and b['state']==state_name for b in files()['batches']) else None,'real batch settles with individual results')
                if args.batch_status:
                    accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
                    actor = accessibility(session, run)
                    wait(lambda: actor.request('retarget', pid=app_pid), 'Files AT-SPI application for batch results')
                select_three();submit_batch('copy',out);batch_settled()
                assert all((out/n).read_bytes()==(batch_folder/n).read_bytes()for n in names)
                if args.batch_status:
                    assert 'focusable' in actor.node('Copy batch. 3 completed.', 'label')['states']
                    if args.standard_task_announcements and not orca:
                        assert not announcement_event_types()
                        assert 'focusable' not in actor.node('Copy batch. 3 completed.', 'notification')['states']
                        record('the existing Files process uses the legacy notification before Orca starts')
                copied_batch=next(b for b in files()['batches']if b['total']==3 and b['state']=='completed')
                click('queueButton');wait(lambda:files()['ui'].get('queueVisible'),'actual queue view')
                def batch_button(prefix,batch_id):
                    button=wait(lambda:next((x for x in files()['ui']['batchButtons']if x['name']==prefix+batch_id),None),'actual queue button '+prefix)
                    box=button['geometry'];w=window();scale=state()['outputs'][0]['scale']
                    ev('mousemove',round((w['x']-w['geometry_offset']['x']+box['x']+box['width']/2)*scale),round((w['y']-w['geometry_offset']['y']+box['y']+box['height']/2)*scale),'click',1)
                batch_button('details-batch-',copied_batch['id'])
                wait(lambda:files()['ui'].get('batchDetailsVisible') and files()['ui'].get('batchDetailsCount')==3,'actual per-item results')
                capture(session['display'],session['xauthority'],run/'batch-items.png',session['host_window'])
                ev('key','Escape');wait(lambda:not files()['ui'].get('batchDetailsVisible'),'actual batch detail close')
                ev('key','Escape');wait(lambda:not files()['ui'].get('queueVisible'),'actual queue close')
                record('actual three-item Copy preserves all source bytes and Queue Details displays all original item results')
                copied = {n: ((out/n).read_bytes(), (out/n).stat().st_ino) for n in names}
                def undo_copies():
                    click('undoTask')
                    wait(lambda: not files()['task_busy'] and not any((out/n).exists() for n in names),
                         'one Undo removes all three copies')
                undo_copies()
                list_focus()
                ev('key', 'ctrl+shift+z')
                wait(lambda: not files()['task_busy'] and all((out/n).exists() for n in names),
                     'one Redo restores all three copies')
                assert copied == {n: ((out/n).read_bytes(), (out/n).stat().st_ino) for n in names}
                undo_copies()
                record('one Undo and Redo restores three copies with the same contents and inodes')
                assert all((batch_folder/n).exists()for n in names)
                select_three();submit_batch('move',out);batch_settled()
                assert all((out/n).exists() and not(batch_folder/n).exists()for n in names)
                click('undoTask')
                wait(lambda: not files()['task_busy'] and all((batch_folder/n).exists() and not (out/n).exists()
                                                               for n in names), 'Undo moves all items back')
                select_three();submit_batch('trash');batch_settled()
                assert all(not(batch_folder/n).exists()for n in names)
                click('undoTask')
                wait(lambda: not files()['task_busy'] and all((batch_folder/n).exists() for n in names),
                     'Undo restores all trashed files')
                assert all((batch_folder/n).read_bytes() == copied[n][0] for n in names)
                record('three-item Move and Trash each restore every original in one Undo')
                (out/names[0]).write_text('old first');(out/names[2]).write_text('old third')
                if args.batch_status and args.orca_runtime and not orca:
                    from validation_orca import OrcaSpeech
                    orca = OrcaSpeech(args.orca_runtime, session, run)
                    record('Orca and the private synthesizer are running for batch results', speech=orca.start())
                    check_announcement_subscription()
                batch_events = event_mark() if orca and args.batch_status and args.standard_task_announcements else 0
                select_three();submit_batch('copy',out)
                wait(lambda:files()['ui'].get('conflictVisible') and files()['task'].get('conflict',{}).get('name')==names[0],'original first conflict');click('keepBoth')
                wait(lambda:files()['ui'].get('conflictVisible') and files()['task'].get('conflict',{}).get('name')==names[2],'original later conflict')
                if args.batch_status:
                    progress = actor.node('File task progress', 'progress bar')
                    assert progress['description'] == 'Copy batch. 2 of 3 processed.', progress
                    record('the progress bar exposes the actual number of processed batch items')
                automatic_mark = orca.checkpoint() if orca and args.batch_status else None
                automatic_events = event_mark() if orca and args.batch_status and args.standard_task_announcements else 0
                click('skipTask')
                wait(lambda:not files()['task_busy'] and any(b['total']==3 and b['counts'].get('completed')==2 and b['counts'].get('skipped')==1 for b in files()['batches']),'actual mixed batch results')
                assert(out/'01-one (2).txt').read_text()=='batch original 0'and(out/names[0]).read_text()=='old first'and(out/names[2]).read_text()=='old third'
                record('real per-item Keep both and Skip preserve original conflicts and later batch items')
                if args.batch_status:
                    outcome = 'Copy batch. 2 completed, 1 skipped.'
                    if orca:
                        record('Orca announces the actual batch result without moving focus to the result',
                               speech=orca.hear(automatic_mark, '2 completed, 1 skipped', timeout=20))
                    nodes = actor.snapshot()
                    result['batch_accessible_before_check'] = [
                        node['name'] for node in nodes if node.get('role') in ('label', 'notification')
                        and node.get('name', '').startswith(('Copy batch.', 'Some batch items'))]
                    summary = actor.node(outcome, 'label')
                    assert 'focusable' in summary['states']
                    assert 'focused' not in summary['states']
                    capture(session['display'], session['xauthority'], run/'batch-result.png', session['host_window'])
                    if orca:
                        check_task_notice(outcome, summary, after=automatic_events)
                        if args.standard_task_announcements:
                            assert [event['args'][3] for event in actor.request('events', after=batch_events)
                                    if event['sender'] == summary['service'] and event['member'] == 'Announcement'
                                    and event['args'][3].startswith('Copy batch.')] == [outcome]
                            record('only the final batch result uses Announcement during the mixed copy')
                        queue = actor.node('Queue', 'push button')
                        queue_mark = orca.checkpoint()
                        assert actor.request('focus', path=queue['path'])
                        # Confirm that the reader has followed focus before asking it to read the status.
                        orca.hear(queue_mark, 'Queue', timeout=20)
                    mark = orca.checkpoint() if orca else None
                    assert actor.request('focus', path=summary['path'])
                    actor.node(outcome, 'label', focused=True)
                    if orca:
                        record('Orca reads both the completed and skipped counts from the actual batch',
                               speech=orca.hear(mark, '2 completed, 1 skipped', timeout=20))
                    else:
                        record('the focusable Files result gives both completed and skipped counts')
                    for button, visible in (('queueButton', 'queueVisible'), ('taskHistory', 'historyVisible')):
                        click(button)
                        wait(lambda: files()['ui'][visible] and not files()['task_busy'],
                             'the real task review dialog loads its receipts')
                        ev('key', 'Escape')
                        wait(lambda: not files()['ui'][visible], 'the real task review dialog closes')
                        assert 'focusable' in actor.node(outcome, 'label')['states']
                    record('Queue and History preserve the focusable result of the last batch')
                    previous_ids = {batch['id'] for batch in files()['batches']}
                    previous_files = {name: (out/name).read_bytes() for name in names}
                    select_three();submit_batch('copy',out)
                    for name in names:
                        wait(lambda: files()['ui']['conflictVisible']
                             and files()['task'].get('conflict', {}).get('name') == name,
                             'the original destination conflicts before Skip')
                        click('skipTask')
                    wait(lambda: not files()['task_busy'] and any(
                        batch['id'] not in previous_ids and batch['state'] == 'skipped'
                        and batch['counts'].get('skipped') == 3 for batch in files()['batches']),
                        'all three original items are skipped')
                    assert {name: (out/name).read_bytes() for name in names} == previous_files
                    assert 'focusable' in actor.node('Copy batch. 3 skipped.', 'label')['states']
                    record('the all-skipped batch exposes its outcome and keeps all destinations')
                    if orca:
                        result['orca_cleanup'] = orca.close(
                            wake=lambda: actor.request('focus', path=queue['path']))
                        orca = None
                    if args.standard_task_announcements:
                        wait(lambda: not announcement_event_types(), 'the real reader deregisters Announcement on exit')
                        fallback = out/'AfterReader'
                        fallback.mkdir()
                        select_three();submit_batch('copy', fallback)
                        wait(lambda: not files()['task_busy'] and all((fallback/name).is_file() for name in names),
                             'a new batch completes in the same Files process after the reader exits')
                        assert 'focusable' not in actor.node('Copy batch. 3 completed.', 'notification')['states']
                        assert window()['pid'] == app_pid
                        record('the same Files process restores the legacy notification after Orca exits')
                    actor.close()
                    actor = None
                for cancel_queued in (True,False):
                    (task_gate/'held.json').unlink(missing_ok=True);(task_gate/'arm').write_text('hold native publish')
                    loaded(batch_folder);choose(names[0],False)
                    active_target=out/('held-cancel.txt' if cancel_queued else 'held-fifo.txt')
                    submit_batch('copy',active_target)
                    held=wait(lambda:read('task-gate-control/held.json'),'actual first batch held after native publish')
                    wait(lambda:files().get('task',{}).get('id') and files().get('task_worker_pid')==held['pid'],'held original child receipt')
                    assert held['parent']==app_pid and _transport.identity(held['pid'])['start_ticks']==held['start_ticks']
                    loaded(batch_folder);choose(names[1],False)
                    queued_target=out/('cancelled-queued.txt'if cancel_queued else 'after-fifo.txt')
                    submit_batch('copy',queued_target)
                    queued=wait(lambda:next((b for b in files()['batches']if b['state']=='queued'),None),'second real batch durably queued during held mutation')
                    assert not queued_target.exists()and _transport.identity(held['pid'])['start_ticks']==held['start_ticks']
                    if cancel_queued:
                        click('queueButton');wait(lambda:files()['ui'].get('queueVisible'),'real Queue cancel view')
                        batch_button('cancel-batch-',queued['id'])
                        wait(lambda:any(b['id']==queued['id']and b['state']=='cancelled'for b in files()['batches']),'real queued batch cancellation')
                        ev('key','Escape');wait(lambda:not files()['ui'].get('queueVisible'),'close queue after cancel')
                    (task_gate/'arm').unlink();fd=os.pidfd_open(held['pid'])
                    try:signal.pidfd_send_signal(fd,signal.SIGCONT)
                    finally:os.close(fd)
                    wait(lambda:not files()['task_busy'],'real queue drains after releasing original native syscall')
                    assert active_target.read_text()=='batch original 0'
                    if cancel_queued:assert not queued_target.exists()
                    else:assert queued_target.read_text()=='batch original 1'and any(b['id']==queued['id']and b['state']=='completed'for b in files()['batches'])
                    result.setdefault('queue_held_workers',[]).append(held)
                record('real admission while original worker is held supports queued cancellation and automatic FIFO execution without replay')
                resume_out=batch_folder/'Resume';resume_out.mkdir()
                wait(lambda:not files()['busy'] and any(r['name']=='Resume'for r in files()['rows']),'actual directory watch includes new Resume folder before selecting rows')
                loaded(batch_folder)
                (task_gate/'held.json').unlink(missing_ok=True);(task_gate/'arm').write_text('hold first original batch publication')
                select_three();submit_batch('copy',resume_out)
                held=wait(lambda:read('task-gate-control/held.json'),'first original item held before batch interruption')
                wait(lambda:files().get('task',{}).get('id') and files().get('task_worker_pid')==held['pid'],'original child receipt before batch interruption')
                assert held['parent']==app_pid and _transport.identity(held['pid'])['start_ticks']==held['start_ticks']
                interrupted_batch=next(b for b in files()['batches']if b['state']=='running'and b['total']==3)
                (task_gate/'arm').unlink();fd=os.pidfd_open(held['pid'])
                try:signal.pidfd_send_signal(fd,signal.SIGKILL)
                finally:os.close(fd)
                wait(lambda:not files()['task_busy'] and any(b['id']==interrupted_batch['id']and b['state']=='needs_attention'for b in files()['batches']),'actual interrupted batch and unstarted remainder')
                assert(resume_out/names[0]).exists()and not(resume_out/names[1]).exists()and not(resume_out/names[2]).exists()
                click('queueButton');wait(lambda:files()['ui'].get('queueVisible') and not files()['task_busy'],'real queue after interrupted runner')
                batch_button('resume-batch-',interrupted_batch['id'])
                wait(lambda:not files()['task_busy'] and any(b['id']==interrupted_batch['id']and b['counts'].get('completed')==2 and b['counts'].get('needs_attention')==1 for b in files()['batches']),'actual Resume unstarted completes only remaining original items')
                assert all((resume_out/n).read_bytes()==(batch_folder/n).read_bytes()for n in names)
                ev('key','Escape');wait(lambda:not files()['ui'].get('queueVisible'),'real queue closes after explicit resume')
                record('real batch runner SIGKILL and Queue Resume unstarted preserve interrupted first item and execute only remaining items')
                loaded(batch_folder);choose(names[0],False);submit_batch('copy',out/names[0])
                wait(lambda:files()['ui'].get('conflictVisible'),'real conflict before original runner death')
                victim=files()['task_worker_pid'];birth=_transport.identity(victim)
                fields=Path('/proc',str(victim),'stat').read_text().rsplit(') ',1)[1].split();assert int(fields[1])==app_pid
                fd=os.pidfd_open(victim)
                try:signal.pidfd_send_signal(fd,signal.SIGKILL)
                finally:os.close(fd)
                wait(lambda:not files()['task_busy'] and not files()['ui'].get('conflictVisible') and any(t['state']=='needs_attention' for t in files()['task_history']),'dead conflict runner is not replaced by stale prompt during history reload')
                assert(out/names[0]).read_text()=='old first'and(batch_folder/names[0]).read_text()=='batch original 0'
                result['dead_conflict_worker']=birth
                record('actual conflict worker SIGKILL clears its old prompt and preserves original source and destination')
                result['batch_tasks']=files()
                ev('key','ctrl+l');ev('key','ctrl+a');ev('type','--clearmodifiers',str(fixture));ev('key','Return');loaded(fixture)
            if args.preview:
                def preview_output(width, height, scale):
                    if remote:
                        response = remote.configure_output(width, height, scale)
                    else:
                        response = control.request('configure_output', width=width, height=height, scale=scale)
                    assert response['status'] == 'accepted', response

                    def applied():
                        output = state()['outputs'][0]
                        w = window()
                        ui = files()['ui']
                        frame = ui['resizeFrame']
                        return (output['configuration_id'] == response['configuration_id']
                                and tuple(output[k] for k in ('width', 'height', 'scale')) == (width, height, scale)
                                and ui['scale'] == scale and not w['layout_pending']
                                and (frame['width'], frame['height']) == (w['width'], w['height'])
                                and w['height'] <= max(300, output['work_area']['height']))

                    wait(applied, 'actual narrow preview output')

                if args.preview_layout:
                    preview_output(800, 600, 1.25)
                elif remote:
                    remote.configure_output(640,480,1.5)
                    wait(lambda:files()['ui']['scale']==1.5 and window()['height']<=state()['outputs'][0]['work_area']['height']and not window()['layout_pending'],'actual narrow preview output')
                ev('key','ctrl+l');ev('key','ctrl+a');ev('type','--clearmodifiers',str(preview_folder));ev('key','Return');loaded(preview_folder)
                if files()['sort']!=0:
                    click('sort');wait(lambda:files()['ui'].get('sortPopupVisible'),'actual preview Name popup');ev('key','Home');ev('key','Return')
                    wait(lambda:files()['sort']==0 and not files()['ui'].get('sortPopupVisible'),'actual preview name order')
                if files()['descending']:click('descending');wait(lambda:not files()['descending'],'actual preview ascending order')
                loaded(preview_folder)
                if args.preview_keyboard:
                    accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
                    actor = accessibility(session, run)
                    wait(lambda: actor.request('retarget', pid=app_pid), 'Files AT-SPI application')
                def preview_ready(name,kind=None,status='ready'):
                    def coherent():
                        value=files();preview=value.get('preview',{});ui=value['ui']
                        if preview.get('name')!=name or preview.get('busy') or preview.get('status')!=status or not ui.get('previewOpened'):return None
                        if kind is not None and preview.get('kind')!=kind:return None
                        # Backend completion precedes QML bindings and the next UI observation.
                        # Assert actual displayed text, rather than accepting the old control.
                        if preview.get('kind') == 'text':
                            prefix = preview['text_prefix'].replace('\r\n', '\n').replace('\r', '\n')
                            if not ui.get('previewTextPrefix', '').startswith(prefix[:128]):
                                return None
                        return value
                    return wait(coherent,'actual preview '+name,25)
                if args.preview_pdf_outline:
                    def held_pdf_job(stage):
                        hold = read('preview-gate-control/held.json')
                        if hold.get('stage') != stage or hold.get('parent') != app_pid:
                            return None
                        child = _transport.identity(hold['pid'])
                        return hold if child and child['start_ticks'] == hold['start_ticks'] else None

                    choose('21-outline.pdf', False)
                    ev('key', 'space')
                    pdf = preview_ready('21-outline.pdf', 'pdf')
                    assert not pdf['preview']['pdf_outline_worker'] and not pdf['preview']['pdf_outline']['entries']
                    actor.node('21-outline.pdf, page 1 of 3', 'graphic', focused=True)
                    (preview_gate/'arm-outline').touch()
                    click('previewContents')

                    def held_outline():
                        hold = read('preview-gate-control/held.json')
                        if (hold.get('stage') == 'after_outline_read'
                                and hold['pid'] == files()['preview']['pdf_outline_worker']):
                            return hold

                    hold = wait(held_outline, 'Contents lazily starts its own PDF worker')
                    assert hold['parent'] == app_pid and files()['ui']['previewOutline']['focused']
                    click('previewNext')
                    other = preview_ready('22-no-outline.pdf', 'pdf')
                    assert not other['ui']['previewOutlineOpen'] and not other['preview']['pdf_outline']['entries']
                    wait(lambda: not (proc := _transport.identity(hold['pid'])) or proc['start_ticks'] != hold['start_ticks'],
                         'switching files retires the stopped contents worker')
                    (preview_gate/'arm-outline').unlink()
                    wait(lambda: files()['ui']['previewImageStatus'] == 1, 'the page without bookmarks is painted')
                    click('previewContents')
                    wait(lambda: (ui := files()['ui'])['previewOutlineOpen'] and ui['previewOutlineStatus'] == 'No page bookmarks.',
                         'a PDF without bookmarks has a usable empty panel')
                    ev('key', 'Escape')
                    wait(lambda: not files()['ui']['previewOutlineOpen'] and files()['ui']['previewOpened'],
                         'Escape closes only the contents panel')
                    record('Contents is read on demand, retires its stopped worker on file switch and handles an empty PDF outline')

                    click('previewPrevious')
                    preview_ready('21-outline.pdf', 'pdf')
                    wait(lambda: files()['ui']['previewImageStatus'] == 1, 'the bookmarked page is painted again')
                    click('previewContents')
                    expected = [('Introduction', 0, 1), ('中文章节', 1, 2), ('Appendix', 0, 3)]
                    contents = wait(lambda: entries if (entries := files()['preview']['pdf_outline']['entries']) else None,
                                    'PDF bookmarks present their title, depth and page')
                    assert [(row['title'], row['level'], row['page']) for row in contents] == expected
                    actor.node('PDF contents', 'list', focused=True)
                    ev('key', 'Down')
                    wait(lambda: files()['ui']['previewOutlineIndex'] == 1, 'Down selects the nested chapter')
                    actor.node('中文章节, page 2', 'list item')
                    capture(session['display'], session['xauthority'], run/'preview-pdf-outline.png', session['host_window'])
                    ev('key', 'Return')
                    wait(lambda: not files()['ui']['previewOutlineOpen'] and files()['preview']['page'] == 2,
                         'Enter changes to the nested PDF destination')
                    preview_ready('21-outline.pdf', 'pdf')
                    actor.node('21-outline.pdf, page 2 of 3', 'graphic', focused=True)
                    click('previewContents')
                    wait(lambda: files()['ui']['previewOutlineIndex'] == 1, 'reopening Contents selects the current page')
                    ev('key', 'End')
                    wait(lambda: files()['ui']['previewOutlineIndex'] == 2, 'End selects the last local bookmark')
                    click('previewOutlineEntry')
                    wait(lambda: not files()['ui']['previewOutlineOpen'] and files()['preview']['page'] == 3,
                         'a real click opens the last local destination')
                    assert digest(preview_folder/'21-outline.pdf') == preview_hashes['21-outline.pdf']
                    result['pdf_outline'] = dict(entries=contents, final_page=3, cancelled_worker=hold)
                    record('localized nested bookmarks navigate by keyboard and pointer, while external destinations are absent')
                    ev('key', 'Escape')
                    wait(lambda: not files()['ui']['previewVisible'] and files()['ui']['listingFocused'],
                         'the file list regains focus after closing the outline fixture')

                    choose('23-outline-positions.pdf', False)
                    ev('key', 'space')
                    preview_ready('23-outline-positions.pdf', 'pdf')
                    click('previewPdfFit')
                    wait(lambda: files()['ui']['previewPdfFitMode'] == 'width' and not files()['preview']['busy'],
                         'the positioned bookmark fixture already uses the chosen width fit')

                    def follow_bookmark(index):
                        click('previewContents')
                        wait(lambda: len(files()['preview']['pdf_outline']['entries']) == 5
                             and files()['ui']['previewOutline']['focused'], 'the positioned bookmarks are ready')
                        ev('key', 'Home')
                        for _ in range(index):
                            ev('key', 'Down')
                        wait(lambda: files()['ui']['previewOutlineIndex'] == index, f'bookmark {index} is selected')
                        ev('key', 'Return')
                        wait(lambda: not files()['ui']['previewOutlineOpen'], 'the original PDF viewport returns after the jump')

                    def anchored_bookmark(page, *, x=None, y=None, fixed=None, zoom=1, rotation=0):
                        def observed():
                            value = files()
                            info, ui = value['preview'], value['ui']
                            if (info['page'] != page or info['status'] != 'ready' or ui['previewImageStatus'] != 1
                                    or ui['previewPdfRotation'] != rotation or ui['previewZoom'] != zoom):
                                return None
                            painted, scroll, view = (ui[key] for key in
                                ('previewImagePainted', 'previewImageScroll', 'previewViewport'))
                            sizes = ('height', 'width') if rotation % 180 else ('width', 'height')
                            expected = dict(fixed or {})
                            for axis, size, displayed, fraction in zip(('x', 'y'), ('width', 'height'), sizes, (x, y)):
                                if fraction is not None:
                                    offset = (scroll[size] - painted[displayed]) / 2 + painted[displayed] * fraction
                                    expected[axis] = max(0, min(scroll[size] - view[size], offset))
                            if all(abs(scroll[axis] - offset) <= 2 for axis, offset in expected.items()):
                                return dict(page=page, expected=expected, offset={axis: scroll[axis] for axis in ('x', 'y')},
                                            generation=info['generation'], zoom=zoom, rotation=rotation)
                        return wait(observed, f'positioned bookmark scrolls page {page} to its anchor')

                    def chapter_pixels(rgb, name):
                        def visible():
                            center = box_point(files()['ui']['previewViewport'])
                            image = capture(session['display'], session['xauthority'], run/name, session['host_window'])
                            return image.getpixel(center)[:3] == rgb
                        wait(visible, 'the requested section reaches the viewport in the rendered PDF pixels')

                    follow_bookmark(1)
                    intro = anchored_bookmark(2, y=.45)
                    chapter_pixels((255, 0, 0), 'preview-pdf-bookmark-chapter.png')
                    follow_bookmark(2)
                    later = anchored_bookmark(2, y=.7375)
                    chapter_pixels((255, 255, 0), 'preview-pdf-bookmark-later.png')
                    assert later['generation'] == intro['generation'], (intro, later)
                    record('XYZ and FitH bookmarks reveal distinct visible sections without rerendering the same page')

                    ev('key', 'ctrl+equal')
                    enlarged = anchored_bookmark(2, zoom=1.5)
                    follow_bookmark(3)
                    column = anchored_bookmark(2, x=.35, fixed={'y': enlarged['offset']['y']}, zoom=1.5)
                    click('previewRotate')
                    before_rotated = anchored_bookmark(2, zoom=1.5, rotation=90)
                    follow_bookmark(1)
                    sideways = anchored_bookmark(2, x=.55, fixed={'y': before_rotated['offset']['y']},
                                                 zoom=1.5, rotation=90)
                    for _ in range(3):
                        click('previewRotate')
                    anchored_bookmark(2, zoom=1.5)
                    follow_bookmark(4)
                    region = anchored_bookmark(3, x=52/240, y=.3, zoom=1.5)
                    assert files()['ui']['previewPdfFitMode'] == 'width'
                    assert digest(preview_folder/'23-outline-positions.pdf') == preview_hashes['23-outline-positions.pdf']
                    result['pdf_outline_positions'] = [intro, later, column, sideways, region]
                    record('FitV, rotated XYZ and a cropped and rotated PDFium FitR destination use the correct axes and preserve manual zoom and fit')
                    ev('key', 'Escape')
                    wait(lambda: not files()['ui']['previewVisible'] and files()['ui']['listingFocused'],
                         'closing the positioned fixture restores the file list')

                    link_name = '24-local-links.pdf'
                    choose(link_name, False)
                    ev('key', 'space')
                    preview_ready(link_name, 'pdf')
                    click('previewPdfFit')
                    wait(lambda: files()['ui']['previewPdfFitMode'] == 'width' and not files()['preview']['busy'],
                         'the local links fixture uses width fit')
                    click('previewPageNext')
                    anchored_bookmark(2)
                    click('previewPagePrevious')
                    anchored_bookmark(1, y=0)
                    def visible_link():
                        ui = files()['ui']
                        link, view = (ui[key] for key in ('previewPdfLink', 'previewViewport'))
                        if link.get('enabled') and all(view[axis] <= link[axis] + link[size] / 2 < view[axis] + view[size]
                                                       for axis, size in (('x', 'width'), ('y', 'height'))):
                            return link
                    actor.node('Go to PDF page 2', 'link')
                    if not visible_link():
                        click_box(files()['ui']['previewViewport'])
                        ev('key', 'Down', 'Down')
                    link_x, link_y = box_point(wait(visible_link, 'the first PDF link center is visible'))
                    start_scroll = files()['ui']['previewImageScroll']['y']
                    ev('mousemove', link_x, link_y, 'mousedown', 1)
                    ev('mousemove', link_x, link_y - 64, 'mouseup', 1)
                    wait(lambda: files()['preview']['page'] == 1 and files()['ui']['previewImageScroll']['y'] > start_scroll + 30
                         and not files()['ui']['previewImageScroll']['pointerPanning'],
                         'starting a drag over a link pans the page without following it')
                    source_scroll = files()['ui']['previewImageScroll']['y']
                    click_box(wait(visible_link, 'the first PDF link center is visible'))
                    linked_chapter = anchored_bookmark(2, y=.125)
                    actor.node(link_name + ', page 2 of 3', 'graphic', focused=True)
                    ev('key', 'Tab')
                    actor.node('Go to PDF page 2', 'link', focused=True)
                    ev('key', 'Return')
                    linked_section = anchored_bookmark(2, y=.7375)
                    assert linked_section['generation'] == linked_chapter['generation']
                    chapter_pixels((255, 255, 0), 'preview-pdf-local-link-section.png')
                    record('a physical click jumps to a PDF link and keyboard activation follows a same-page link without rendering again')

                    click('previewPdfBack')
                    same_page = anchored_bookmark(2, y=.125)
                    assert same_page['generation'] == linked_chapter['generation']
                    ev('key', 'alt+Left')
                    previous_page = anchored_bookmark(1, fixed={'y': source_scroll})
                    assert not files()['ui']['previewPdfBack']['enabled']
                    ev('key', 'alt+Right')
                    anchored_bookmark(2, y=.125)
                    click('previewPdfForward')
                    forward = anchored_bookmark(2, y=.7375)
                    click('previewPdfBack')
                    anchored_bookmark(2, y=.125)
                    click_box(wait(visible_link, 'the second PDF link is visible after going back'))
                    branched = anchored_bookmark(2, y=.7375)
                    wait(lambda: not files()['ui']['previewPdfForward']['enabled'],
                         'following another PDF link clears the forward list')
                    result['pdf_page_history'] = [same_page, previous_page, forward, branched]
                    record('PDF back and forward restore scrolling across pages and within the same page, and new jumps replace the forward route')

                    click('previewPageNext')
                    anchored_bookmark(3)
                    click('previewRotate')
                    anchored_bookmark(3, rotation=90)
                    if not visible_link():
                        view = files()['ui']['previewViewport']
                        click_box(dict(view, width=10))
                        ev('key', 'Tab')
                        actor.node('Go to PDF page 1', 'link', focused=True)
                    rotated_link = wait(visible_link, 'the rotated PDF link center is visible')
                    rotated_source = anchored_bookmark(3, rotation=90)
                    click_box(rotated_link)
                    linked_return = anchored_bookmark(1, rotation=90)
                    assert files()['ui']['previewPdfFitMode'] == 'width'
                    assert digest(preview_folder/link_name) == preview_hashes[link_name]
                    result['pdf_local_links'] = [linked_chapter, linked_section, linked_return]
                    record('a PDF link remains clickable after both crop and rotation and preserves the viewer orientation')
                    click('previewPdfBack')
                    restored_rotated = anchored_bookmark(3, fixed=rotated_source['offset'], rotation=90)
                    click('previewPrevious')
                    preview_ready('23-outline-positions.pdf', 'pdf')
                    wait(lambda: not any(files()['ui'][key]['enabled'] for key in ('previewPdfBack', 'previewPdfForward')),
                         'changing documents clears the history of the previous PDF')
                    result['pdf_page_history'].append(restored_rotated)
                    record('PDF history restores a cropped, rotated page and belongs to the current previewed document')
                    ev('key', 'Escape')
                    wait(lambda: not files()['ui']['previewVisible'] and files()['ui']['listingFocused'],
                         'closing the local links fixture restores the file list')
                    choose(link_name, False)
                    ev('key', 'space')
                    preview_ready(link_name, 'pdf')
                    wait(lambda: not any(files()['ui'][key]['enabled'] for key in ('previewPdfBack', 'previewPdfForward')),
                         'reopening a PDF starts with empty reading history')
                    ev('key', 'Escape')
                    wait(lambda: not files()['ui']['previewVisible'] and files()['ui']['listingFocused'],
                         'closing the reopened PDF restores the list')

                    labelled_name = '25-labelled-pages.pdf'
                    choose(labelled_name, False)
                    ev('key', 'space')
                    preview_ready(labelled_name, 'pdf')

                    def page_label_ready(page, label, field):
                        view = preview_ready(labelled_name, 'pdf')
                        return view if (view['preview']['page'] == page and view['preview']['page_label'] == label
                                        and view['ui']['previewPageNumberText'] == field) else None

                    def enter_page_label(value):
                        click('previewPageNumber')
                        actor.node('PDF page number', 'text', focused=True)
                        ev('key', 'ctrl+a')
                        ev('type', '--clearmodifiers', value)
                        ev('key', 'Return')

                    wait(lambda: page_label_ready(1, 'i', 'i'), 'the Roman page label appears with the actual page index')
                    enter_page_label('1')
                    wait(lambda: page_label_ready(2, '1', '1'), 'a numeric document label selects page two')
                    chapter_pixels((0, 0, 255), 'preview-pdf-numbered-label.png')
                    enter_page_label('absent')
                    wait(lambda: files()['ui']['previewPageNumberError'] == 'Page label not found.'
                         and files()['preview']['page'] == 2, 'the missing label leaves the current page intact')
                    enter_page_label('#3')
                    wait(lambda: page_label_ready(3, '#A-7', '##A-7'), 'a physical index reaches the appendix')
                    enter_page_label('i')
                    wait(lambda: page_label_ready(1, 'i', 'i'), 'Roman numerals select the front matter')
                    enter_page_label('##A-7')
                    wait(lambda: page_label_ready(3, '#A-7', '##A-7'), 'a literal hash prefix reaches its labelled page')
                    chapter_pixels((0, 255, 0), 'preview-pdf-appendix-label.png')
                    assert digest(preview_folder/labelled_name) == preview_hashes[labelled_name]
                    record('PDF page entry distinguishes printed numeric labels, physical indexes and prefixed appendix labels')

                    (preview_gate/'arm-page-label').touch()
                    enter_page_label('i')
                    held = wait(lambda: held_pdf_job('after_page_label_read'),
                                'the real label worker is paused after reading the source')
                    click('previewPrevious')
                    changed = preview_ready('24-local-links.pdf', 'pdf')
                    assert not changed['preview']['has_page_labels'] and not changed['preview']['pdf_page_label_worker']
                    wait(lambda: not Path(f"/proc/{held['pid']}").exists(), 'changing document retires the held label worker')
                    (preview_gate/'arm-page-label').unlink()
                    result['pdf_page_labels'] = dict(labels=['i', '1', '#A-7'], cancelled_worker=held)
                    ev('key', 'Escape')
                    wait(lambda: not files()['ui']['previewVisible'] and files()['ui']['listingFocused'],
                         'closing the page label fixture restores the file list')
                    record('a stopped lookup is retired on file switch and cannot publish into the next PDF')

                    page_text_name = '26-page-text.pdf'
                    choose(page_text_name, False)
                    ev('key', 'space')
                    preview_ready(page_text_name, 'pdf')
                    click('previewPdfFit')
                    wait(lambda: (value := files())['ui']['previewPdfFitMode'] == 'width'
                         and not value['preview']['busy'] and value['ui']['previewImageStatus'] == 1
                         and abs(value['ui']['previewImagePainted']['width'] - value['ui']['previewViewport']['width']) < 2,
                         'the PDF page text source is painted at the width fit')
                    before_pan = files()['ui']['previewImageScroll']['y']
                    click_box(files()['ui']['previewViewport'])
                    ev('key', 'Down')
                    source = wait(lambda: view if (view := files()['ui']['previewImageScroll'])['y'] > before_pan + 30 else None,
                                  'the visual PDF page has a scrolled reading position')
                    click('previewPdfPageText')
                    def page_text_ready(page, expected):
                        value = files()
                        ui, info = value['ui'], value['preview']
                        return (ui['previewPdfPageTextOpen'] and info['page'] == page
                                and ui['previewTextLength'] == len(expected) and not info['pdf_page_text_worker'])
                    visible_text = 'Visible page <text>'
                    wait(lambda: page_text_ready(1, visible_text), 'the page text view contains only text inside the crop')
                    actor.node('PDF page text', 'text', focused=True)
                    assert files()['ui']['previewReadOnly'] and not files()['ui']['previewTextPrefix']
                    before_copy = control.request('metrics')['clipboard_generation']
                    ev('key', 'ctrl+a', 'ctrl+c')
                    wait(lambda: control.request('metrics')['clipboard_generation'] > before_copy, 'the selected PDF text reaches the clipboard')
                    capture(session['display'], session['xauthority'], run/'preview-pdf-page-text.png', session['host_window'])
                    ev('key', 'Escape')
                    wait(lambda: not files()['ui']['previewPdfPageTextOpen'] and files()['preview']['page'] == 1
                         and abs(files()['ui']['previewImageScroll']['y'] - source['y']) <= 2,
                         'closing the page text returns to the original raster and reading position')
                    ev('key', 'Escape')
                    wait(lambda: files()['ui']['listingFocused'], 'the file list returns after dismissing the PDF')
                    ev('key', 'ctrl+l', 'ctrl+a', 'ctrl+v')
                    wait(lambda: files()['ui']['addressText'] == visible_text,
                         'the copied crop text, including literal angle brackets, pastes exactly')
                    ev('key', 'Escape')
                    wait(lambda: files()['ui']['listingFocused'], 'the address field returns focus to Files')
                    record('PDF Page Text is read-only and accessible, copies exact visible text, and restores the original reading position')

                    def page_text_is_selected():
                        value = files()
                        return (0 <= value['selected'] < len(value['rows'])
                                and value['rows'][value['selected']]['name'] == page_text_name)
                    wait(page_text_is_selected, 'the clipboard check leaves the PDF selected')
                    ev('key', 'space')
                    preview_ready(page_text_name, 'pdf')
                    (preview_gate/'arm-page-text').touch()
                    click('previewPdfPageText')
                    held_text = wait(lambda: held_pdf_job('after_page_text_read'),
                                     'the active PDF text reader pauses after reading the first page file')
                    (preview_gate/'arm-page-text').unlink()
                    click('previewPageNext')
                    wait(lambda: page_text_ready(2, 'Second page line'), 'page two gets its own text')
                    wait(lambda: not Path(f"/proc/{held_text['pid']}").exists(), 'the obsolete page text worker has been retired')
                    click('previewPdfCopyText')
                    click('previewPageNext')
                    wait(lambda: page_text_ready(3, '') and
                         files()['ui']['previewPdfPageTextMessage'] == 'This page has no selectable text.',
                         'an image-only page clears the previous selectable text')
                    assert not files()['ui']['previewPdfCopyText']['enabled']
                    ev('key', 'Escape')
                    wait(lambda: not files()['ui']['previewPdfPageTextOpen'] and files()['preview']['page'] == 3,
                         'Escape returns to the image-only page')
                    ev('key', 'Escape')
                    wait(lambda: files()['ui']['listingFocused'], 'the file list returns after page text')
                    ev('key', 'ctrl+l', 'ctrl+a', 'ctrl+v')
                    wait(lambda: files()['ui']['addressText'] == 'Second page line',
                         'Copy Text copies the whole current page and the empty page leaves that clipboard alone')
                    ev('key', 'Escape')
                    wait(lambda: files()['ui']['listingFocused'], 'the address field returns to the list after the second copy')
                    assert digest(preview_folder/page_text_name) == preview_hashes[page_text_name]
                    result['pdf_page_text'] = dict(copied=[visible_text, 'Second page line'], cancelled_worker=held_text,
                                                   empty_page=3, restored_offset=source['y'])
                    record('PDF page text retires stale readers, copies the current page and clears selectable text on an image-only page')
                    if args.preview_pdf_ocr:
                        wait(page_text_is_selected, 'the scanned PDF remains selected')
                        ev('key', 'space')
                        preview_ready(page_text_name, 'pdf')
                        for page in (2, 3):
                            click('previewPageNext')
                            wait(lambda: (value := files())['preview']['page'] == page
                                 and value['preview']['status'] == 'ready' and value['ui']['previewImageStatus'] == 1,
                                 f'page {page} is painted before opening OCR')
                        click('previewPdfPageText')
                        wait(lambda: page_text_ready(3, '') and files()['ui']['previewPdfRecognize'].get('enabled'),
                             'OCR is available after the text-layer reader has returned no text')
                        assert not files()['ui']['previewPdfTextRecognized']
                        (preview_gate/'arm-page-ocr').touch()
                        click('previewPdfRecognize')
                        held_ocr = wait(lambda: held_pdf_job('after_page_ocr_read'),
                                        'explicit OCR starts its own worker for the current page')
                        (preview_gate/'arm-page-ocr').unlink()
                        click('previewPagePrevious')
                        wait(lambda: page_text_ready(2, 'Second page line'), 'leaving the scan displays the new page text')
                        wait(lambda: not Path(f"/proc/{held_ocr['pid']}").exists(), 'leaving the scan retires the held OCR worker')
                        assert not files()['ui']['previewPdfRecognize']
                        click('previewPageNext')
                        wait(lambda: page_text_ready(3, '') and files()['ui']['previewPdfRecognize'].get('enabled'),
                             'returning to the scan requires a fresh OCR action')
                        click('previewPdfRecognize')
                        wait(lambda: page_text_ready(3, PDF_SCAN_TEXT) and files()['ui']['previewPdfTextRecognized'],
                             'the real OCR recognizes only the visible scanned text')
                        capture(session['display'], session['xauthority'], run/'preview-pdf-page-ocr.png', session['host_window'])
                        click('previewPdfCopyText')
                        ev('key', 'Escape')
                        wait(lambda: not files()['ui']['previewPdfPageTextOpen'], 'closing Page Text restores the scanned page')
                        ev('key', 'Escape')
                        wait(lambda: files()['ui']['listingFocused'], 'closing the scanned page restores the file list')
                        ev('key', 'ctrl+l', 'ctrl+a', 'ctrl+v')
                        wait(lambda: files()['ui']['addressText'] == PDF_SCAN_TEXT,
                             'recognized PDF text can be copied and pasted')
                        ev('key', 'Escape')
                        wait(lambda: files()['ui']['listingFocused'], 'the clipboard check returns focus to the listing')
                        assert digest(preview_folder/page_text_name) == preview_hashes[page_text_name]
                        result['pdf_page_ocr'] = dict(text=PDF_SCAN_TEXT, page=3, cancelled_worker=held_ocr)
                        record('explicit OCR recognizes a cropped and rotated scanned page, cancels on page switch and copies plain text')
                if args.preview_text_find:
                    def last_event():
                        events = actor.request('events')
                        return events[-1]['sequence'] if events else 0

                    def search_name_changes(after, service, names):
                        return [event['args'][3] for event in actor.request('events', after=after)
                                if event['sender'] == service and event['member'] == 'PropertyChange'
                                and event['args'][0] == 'accessible-name' and event['args'][3] in names]

                    choose('00-find.txt', False)
                    before_open = last_event()
                    ev('key', 'space')
                    preview_ready('00-find.txt', 'text')
                    text_node = actor.node('File preview text', 'text', focused=True)
                    actor.node('Find in text', 'push button')
                    text_names = {'Text search', 'Previous text match', 'Next text match', 'Close text search'}
                    renamed = result['preview_open_hidden_find_names'] = search_name_changes(
                        before_open, text_node['service'], text_names)
                    assert not renamed, renamed
                    record('opening a text preview names its Find button and emits no hidden search bar names')
                    document = (preview_folder/'00-find.txt').read_text().encode('utf-16-le')
                    ev('key', 'ctrl+f')
                    wait(lambda: files()['ui'].get('previewFindOpen'), 'Ctrl+F opens text search', 8)
                    search_node = actor.node('Text search', 'text', focused=True)

                    def text_search(query):
                        ev('key', 'ctrl+a', 'BackSpace')
                        ev('type', '--clearmodifiers', '--', query)
                        ev('key', 'Return')

                    def selection_text(match):
                        return document[match['start']*2:match['end']*2].decode('utf-16-le')

                    def text_match(index, selected):
                        label = f'{index} of 3 matches'
                        def selected_match():
                            ui = files()['ui']
                            match = ui.get('previewTextMatch', {})
                            if (ui.get('previewFindStatus') == label and match and selection_text(match) == selected
                                    and match['scrollY'] <= match['y'] < match['scrollY'] + ui['previewViewport']['height']):
                                return match

                        match = wait(selected_match, 'actual visible text match '+label)
                        actor.node(label, 'label')
                        assert actor.node('Text search', 'text', focused=True)['path'] == search_node['path']
                        return match

                    text_search('nEeDlE.[x]')
                    first = text_match(1, 'Needle.[X]')
                    assert first['start'] == 3
                    ev('key', 'F3')
                    second = text_match(2, 'needle.[x]')
                    ev('key', 'F3')
                    third = text_match(3, 'NEEDLE.[X]')
                    assert 0 <= first['scrollY'] < second['scrollY'] < third['scrollY']
                    assert first['start'] < second['start'] < third['start']
                    result['text_find_matches'] = [first, second, third]
                    capture(session['display'], session['xauthority'], run/'preview-text-find.png', session['host_window'])
                    record('literal case-insensitive text search selects the actual UTF-16 ranges and scrolls to later matches')

                    ev('key', 'F3')
                    text_match(1, 'Needle.[X]')
                    ev('key', 'shift+F3')
                    text_match(3, 'NEEDLE.[X]')
                    ev('key', 'shift+F3')
                    text_match(2, 'needle.[x]')
                    record('F3 and Shift+F3 wrap both ways while the same accessible text search keeps focus')

                    assert actor.request('set_text', path=search_node['path'], text='正文预览')
                    wait(lambda: not files()['ui']['previewFindStatus'], 'editing the accessible query clears its old results')
                    ev('key', 'Return')
                    actor.node('1 of 140 matches', 'label')
                    wait(lambda: selection_text(files()['ui']['previewTextMatch']) == '正文预览',
                         'the Chinese query selects an exact visible match')
                    record('editing the query through AT-SPI finds the exact Chinese text and clears the previous results')

                    text_search('missing literal')
                    actor.node('No matches.', 'label')
                    wait(lambda: not selection_text(files()['ui']['previewTextMatch']), 'no text highlight for a missed query')
                    text_search('many')
                    actor.node('1 of 1000 matches found within the search limit', 'label')
                    wait(lambda: selection_text(files()['ui']['previewTextMatch']) == 'many', 'limited result is selected')
                    record('a missed query clears the previous highlight and a repetitive query reports the 1000-match limit')

                    ev('key', 'Escape')
                    wait(lambda: not files()['ui']['previewFindOpen'] and files()['ui']['previewOpened'],
                         'Escape closes Find and leaves Quick Preview open')
                    assert actor.node('File preview text', 'text', focused=True)['path'] == text_node['path']
                    assert 'checked' in actor.node('Wrap text', 'check box')['states']
                    click('previewWrap')
                    wait(lambda: not (ui := files()['ui'])['previewTextWrapped']
                         and ui['previewTextContentWidth'] > 2 * ui['previewViewport']['width'],
                         'unwrapped text expands the horizontally scrollable preview')
                    assert 'checked' not in actor.node('Wrap text', 'check box')['states']
                    click('previewFind')
                    text_search('End of the long line')
                    def visible_long_line_match():
                        ui = files()['ui']
                        match = ui['previewTextMatch']
                        return match if (selection_text(match) == 'End of the long line' and match['scrollX'] > 0
                                         and 0 <= match['x'] - match['scrollX'] < ui['previewViewport']['width']
                                         and 0 <= match['y'] - match['scrollY'] < ui['previewViewport']['height']) else None
                    result['text_unwrapped_match'] = wait(visible_long_line_match, 'find scrolls horizontally and vertically to the long line match')
                    assert actor.node('Text search', 'text', focused=True)['path'] == search_node['path']
                    record('unwrapped text scrolls horizontally and Find reveals a far-right match without moving query focus')
                    ev('key', 'Escape')
                    click('previewWrap')
                    wait(lambda: (ui := files()['ui'])['previewTextWrapped'] and ui['previewTextMatch']['scrollX'] == 0,
                         'wrapping the text restores the left edge')
                    assert 'checked' in actor.node('Wrap text', 'check box')['states']
                    record('wrapping text again removes the horizontal offset and exposes the checked state to AT-SPI')
                    click('previewFind')
                    actor.node('Text search', 'text', focused=True)
                    text_search('needle.[x]')
                    actor.node('1 of 3 matches', 'label')
                    click('previewNext')
                    preview_ready('01-text.txt', 'text')
                    wait(lambda: not files()['ui']['previewFindOpen'] and not selection_text(files()['ui']['previewTextMatch']),
                         'changing files clears the previous search and highlight')
                    assert digest(preview_folder/'00-find.txt') == preview_hashes['00-find.txt']
                    before_close = last_event()
                    ev('key', 'Escape')
                    wait(lambda: not files()['ui']['previewVisible'] and files()['ui']['listingFocused'],
                         'closing the replacement preview restores list focus')
                    selection = files()
                    assert selection['rows'][selection['selected']]['name'] == '01-text.txt'
                    record('Escape restores the original text focus and switching files discards search state without editing the source')
                    actor.node('Files in this folder', 'list', focused=True)
                    pdf_names = {'Find in PDF', 'PDF search text', 'Previous PDF match', 'Next PDF match', 'Close PDF search'}
                    renamed = result['preview_close_pdf_names'] = search_name_changes(
                        before_close, text_node['service'], pdf_names)
                    assert not renamed, renamed
                    record('closing a text preview preserves the search labels without reporting PDF controls')
                else:
                    choose('01-text.txt', False)
                ev('key', 'space')
                value = preview_ready('01-text.txt', 'text')
                wait(lambda:files()['ui'].get('previewTextPrefix')==preview_expected and files()['ui'].get('previewReadOnly')and files()['ui'].get('previewTextFormat')==0,'actual plaintext read-only control')
                if args.preview_keyboard:
                    text = actor.node('File preview text', 'text', focused=True)
                    assert 'read-only' in text['states'] and text['text'].replace('\u2029', '\n') == preview_expected
                    result['preview_text_accessibility'] = text
                    ev('key', 'Escape')
                    wait(lambda: not files()['ui'].get('previewVisible') and files()['ui']['listingFocused'],
                         'Escape from the read-only text returns to the file list')
                    ev('key', 'space')
                    preview_ready('01-text.txt', 'text')
                    actor.node('File preview text', 'text', focused=True)
                    ev('key', 'space')
                    wait(lambda: not files()['ui'].get('previewVisible') and files()['ui']['listingFocused'],
                         'Space from the read-only text returns to the file list')
                    ev('key', 'space')
                    preview_ready('01-text.txt', 'text')
                    record('text preview focuses the original read-only AT-SPI content and Escape and Space return to the list')
                click('previewViewport');ev('type','--clearmodifiers','NOCHANGE')
                assert files()['ui']['previewTextPrefix']==preview_expected and digest(preview_folder/'01-text.txt')==preview_hashes['01-text.txt']
                time.sleep(.15);capture(session['display'],session['xauthority'],run/'preview-text.png',session['host_window'])
                record('real Space opens read-only native plaintext, literal HTML and mixed Unicode without changing source bytes')
                click('previewNext');preview_ready('02-image.png','image');wait(lambda:files()['ui'].get('previewImageStatus')==1,'actual image provider is Ready')
                def preview_pixel(fraction_x,fraction_y,expected,filename):
                    def observed():
                        value=files();ui=value['ui'];box=ui['previewViewport'];painted=ui['previewImagePainted'];w=window();scale=state()['outputs'][0]['scale']
                        x=(w['x']-w['geometry_offset']['x']+box['x']+(box['width']-painted['width'])/2+painted['width']*fraction_x)*scale
                        y=(w['y']-w['geometry_offset']['y']+box['y']+(box['height']-painted['height'])/2+painted['height']*fraction_y)*scale
                        shot=capture(session['display'],session['xauthority'],run/filename,session['host_window'])
                        actual=shot.getpixel((round(x),round(y)))[:3]
                        return dict(actual=actual,expected=expected,x=x,y=y)if expected is None or actual==expected else None
                    return wait(observed,'actual rendered preview pixels '+filename,15)

                if args.preview_pdf_rotate:
                    def rotated_pdf(page, angle):
                        def rotated():
                            current = files()
                            return current if (current['preview']['page'] == page and current['preview']['status'] == 'ready'
                                and current['ui']['previewImageStatus'] == 1 and current['ui']['previewPdfRotation'] == angle) else None

                        return wait(rotated, f'PDF page {page} is rendered at {angle} degrees')

                    def rotated_marker(page, color, angle, name):
                        def observed():
                            value = rotated_pdf(page, angle)
                            view, scroll, painted = (value['ui'][key] for key in
                                ('previewViewport', 'previewImageScroll', 'previewImagePainted'))
                            fx, fy = {90: (.9, .2), 180: (.8, .9), 270: (.1, .8)}[angle]
                            w, h = painted['width'], painted['height']
                            if angle % 180:
                                w, h = h, w
                            window_point = box_point(dict(x=view['x'] + (scroll['width'] - w) / 2 - scroll['x'] + w * fx,
                                                          y=view['y'] + (scroll['height'] - h) / 2 - scroll['y'] + h * fy,
                                                          width=0, height=0))
                            shot = capture(session['display'], session['xauthority'], run/name, session['host_window'])
                            return dict(angle=angle, point=window_point, color=color) if shot.getpixel(window_point)[:3] == color else None

                        return wait(observed, f'the real PDF marker is painted clockwise at {angle} degrees')

                image_red=preview_pixel(.25,.5,(255,0,0),'preview-image.png');image_blue=preview_pixel(.75,.5,(0,0,255),'preview-image.png')
                result['preview_image_pixels']=[image_red,image_blue]
                record('actual native image pixels match both original PNG color regions through the bounded provider')
                if args.preview_pan:
                    def check_pointer_pan(name, kind):
                        def settled(zoom):
                            def ready():
                                value = files()
                                ui = value['ui']
                                if (ui['previewZoom'] == zoom and ui['previewImageStatus'] == 1
                                        and value['preview']['status'] == 'ready'):
                                    return ui
                            return wait(ready, f'{kind} pan at zoom {zoom} is rendered')

                        zoom = 1
                        for _ in range(4):
                            zoom *= 1.5
                            ev('key', 'ctrl+equal')
                            enlarged = settled(zoom)
                        box = enlarged['previewViewport']
                        scale = state()['outputs'][0]['scale']
                        x, y = box_point(box)
                        step_x, step_y = round(48 * scale), round(36 * scale)
                        start_x, start_y = x - round(16 * scale), y - round(16 * scale)
                        origin = enlarged['previewImageScroll']

                        def expected_position(dx, dy):
                            return [min(origin['width'] - box['width'], origin['x'] + dx / scale),
                                    min(origin['height'] - box['height'], origin['y'] + dy / scale)]

                        first = expected_position(x - start_x, y - start_y)
                        expected = expected_position(x - start_x + step_x, y - start_y + step_y)
                        assert origin['pointerPannable'] and expected[1] - first[1] > 10, (origin, box)
                        ev('mousemove', x, y, 'mousedown', 1)
                        try:
                            ev('mousemove', start_x, start_y)
                            wait(lambda: (view := files()['ui']['previewImageScroll'])['pointerPanning']
                                 and abs(view['x'] - first[0]) <= 2 and abs(view['y'] - first[1]) <= 2,
                                 f'{kind} follows the first motion of a mouse drag')
                            ev('mousemove', start_x - step_x, start_y - step_y)
                            end = wait(lambda: view
                                       if abs((view := files()['ui']['previewImageScroll'])['x'] - expected[0]) <= 2
                                       and abs(view['y'] - expected[1]) <= 2
                                       else None, f'{kind} follows the pointer within the scroll bounds')
                        finally:
                            ev('mouseup', 1)
                        wait(lambda: not files()['ui']['previewImageScroll']['pointerPanning'], 'pointer grab is released')
                        time.sleep(.2)
                        released = files()['ui']['previewImageScroll']
                        assert (released['x'], released['y']) == (end['x'], end['y']) and not released['moving']
                        assert files()['ui']['previewZoom'] == zoom
                        record(f'{kind} follows a held mouse drag within the scroll bounds and stops exactly where released')

                        ev('mousemove', x, y, 'mousedown', 1)
                        try:
                            ev('mousemove', start_x, start_y)
                            wait(lambda: files()['ui']['previewImageScroll']['pointerPanning'], 'second pointer grab begins')
                            ev('key', 'Escape')
                            wait(lambda: not files()['ui']['previewVisible'] and files()['ui']['listingFocused'],
                                 'Escape dismisses the panning preview and restores file list focus')
                            ev('mousemove', start_x - step_x, start_y - step_y)
                        finally:
                            ev('mouseup', 1)
                        ev('key', 'space')
                        preview_ready(name, kind)
                        reset = settled(1)['previewImageScroll']
                        assert reset['x'] == reset['y'] == 0 and not reset['pointerPanning']
                        result.setdefault('preview_pointer_pan', {})[kind] = dict(
                            expected=expected, released=[released['x'], released['y']], reset=[reset['x'], reset['y']])
                        record(f'Escape cancels a held {kind} drag and reopening starts at Fit with no retained grab')

                    check_pointer_pan('02-image.png', 'image')
                if args.preview_wheel:
                    def check_wheel_zoom(kind):
                        def settled(zoom):
                            def ready():
                                value = files()
                                ui = value['ui']
                                if (ui['previewZoom'] == zoom and ui['previewImageStatus'] == 1
                                        and value['preview']['status'] == 'ready'):
                                    return ui
                            return wait(ready, f'{kind} wheel zoom {zoom} is rendered', 12)

                        def wheel(up, control=True):
                            if control:
                                ev('keydown', 'ctrl')
                            try:
                                ev('click', 4 if up else 5)
                            finally:
                                if control:
                                    ev('keyup', 'ctrl')

                        def anchored_zoom(initial, expected):
                            before = settled(initial)
                            box = before['previewViewport']
                            target = window()
                            scale = state()['outputs'][0]['scale']
                            pointer = box_point(dict(x=box['x'] + box['width'] * .69, y=box['y'] + box['height'] * .62,
                                                     width=0, height=0), target)
                            dx = pointer[0] / scale - (target['x'] - target['geometry_offset']['x'] + box['x'])
                            dy = pointer[1] / scale - (target['y'] - target['geometry_offset']['y'] + box['y'])
                            ev('mousemove', *pointer)
                            wheel(expected > initial)
                            after = settled(expected)
                            comparisons = []
                            for axis, size, offset in (('x', 'width', dx), ('y', 'height', dy)):
                                scroll, paint = before['previewImageScroll'], before['previewImagePainted'][size]
                                point = (scroll[axis] + offset - (scroll[size] - paint) / 2) / paint
                                updated, raster = after['previewImageScroll'], after['previewImagePainted'][size]
                                intended = point * raster + (updated[size] - raster) / 2 - offset
                                expected_offset = max(0, min(updated[size] - box[size], intended))
                                assert abs(updated[axis] - expected_offset) <= 2, (kind, axis, updated[axis], expected_offset)
                                comparisons.append(dict(axis=axis, point=point, intended=expected_offset, actual=updated[axis]))
                            return comparisons

                        # Start above Fit so that both axes can scroll in the enlarged viewport.
                        ev('key', 'ctrl+equal')
                        settled(1.5)
                        ev('key', 'ctrl+equal')
                        zoomed = settled(2.25)
                        assert zoomed['previewImageScroll']['height'] > zoomed['previewViewport']['height'] + 16
                        original_point = anchored_zoom(2.25, 3.375)
                        assert any(at['intended'] > 10 for at in original_point)
                        before_scroll = files()['ui']['previewImageScroll']['y']
                        wheel(False, control=False)
                        wait(lambda: (view := files()['ui'])['previewZoom'] == 3.375
                             and view['previewImageScroll']['y'] > before_scroll + 1 and not view['previewImageScroll']['moving'],
                             f'an unmodified wheel scrolls the zoomed {kind}')
                        zoomed_out = anchored_zoom(3.375, 2.25)
                        ev('key', 'ctrl+0')
                        fitted = settled(1)
                        assert fitted['previewImageScroll']['x'] == fitted['previewImageScroll']['y'] == 0
                        result.setdefault('preview_wheel', {})[kind] = dict(zoom_in=original_point, zoom_out=zoomed_out)
                        record(f'{kind} Ctrl+wheel keeps the pointer over the same content while a plain wheel still scrolls')

                    check_wheel_zoom('image')
                if args.preview_navigation:
                    def preview_zoom(key, expected):
                        previous = files()['preview']['generation']
                        ev('key', key)

                        def settled():
                            value = files()
                            preview, ui = value['preview'], value['ui']
                            if (ui['previewZoom'] == expected and ui['previewImageStatus'] == 1
                                    and preview['generation'] > previous and preview['status'] == 'ready'):
                                return ui
                        return wait(settled, f'actual keyboard preview zoom {expected}', 8)

                    def pan_to_edge(key, axis, far):
                        ui = files()['ui']
                        size = 'width' if axis == 'x' else 'height'
                        span = ui['previewImageScroll'][size] - ui['previewViewport'][size]
                        assert span > 10, ui['previewImageScroll']
                        ev('key', *([key] * (int(span / 40) + 3)))
                        target = span if far else 0
                        wait(lambda: abs(files()['ui']['previewImageScroll'][axis] - target) < 1,
                             f'keyboard pans the preview to the {key} edge')
                        return files()['ui']['previewImageScroll'][axis]

                    def viewport_color(expected, name):
                        x, y = box_point(files()['ui']['previewViewport'])
                        path = run/name

                        def painted():
                            frame = capture(session['display'],session['xauthority'],path,session['host_window'])
                            return frame.getpixel((x,y))[:3] == expected
                        wait(painted, 'actual image pixels change with keyboard pan')
                        return dict(x=x, y=y, rgb=list(expected))

                    ev('key', 'Escape')
                    wait(lambda: not files()['ui'].get('previewVisible') and files()['ui']['listingFocused'],
                         'return to the selected image before keyboard navigation')
                    ev('key', 'space')
                    preview_ready('02-image.png','image')
                    image_node = actor.node('02-image.png', 'graphic', focused=True)
                    for zoom in (1.5, 2.25, 3.375, 5.0625, 7.59375):
                        ui = preview_zoom('ctrl+equal', zoom)
                        if all(ui['previewImageScroll'][size] > ui['previewViewport'][size] + 10
                               for size in ('width', 'height')):
                            break
                    left = pan_to_edge('Left', 'x', False)
                    red = viewport_color((255,0,0),'preview-pan-left.png')
                    right = pan_to_edge('Right', 'x', True)
                    blue = viewport_color((0,0,255),'preview-pan-right.png')
                    bottom = pan_to_edge('Down', 'y', True)
                    top = pan_to_edge('Up', 'y', False)
                    if args.preview_anchor:
                        def image_center(ui):
                            box, scroll, painted = (ui[k] for k in
                                ('previewViewport', 'previewImageScroll', 'previewImagePainted'))
                            return [(scroll[axis] + box[size]/2 - (scroll[size] - painted[size])/2)/painted[size]
                                    for axis, size in (('x','width'),('y','height'))]

                        def check_center(ui, intended):
                            current = image_center(ui)
                            for i, dimension in enumerate(('width', 'height')):
                                limit = min(.5, ui['previewViewport'][dimension] / (2*ui['previewImagePainted'][dimension]))
                                expected = max(limit, min(1-limit, intended[i]))
                                assert abs(current[i]-expected)<.012, (intended, current, ui['previewImageScroll'])
                            return current

                        pan_to_edge('Right', 'x', True)
                        pan_to_edge('Down', 'y', True)
                        before = image_center(files()['ui'])
                        zoom *= 1.5
                        ui = preview_zoom('ctrl+equal', zoom)
                        after_zoom = check_center(ui, before)
                        viewport_color((0,0,255),'preview-anchor-zoom.png')
                        previous = files()['preview']['generation']
                        preview_output(800, 560, 1.5)
                        wait(lambda: files()['preview']['generation'] > previous, 'new raster after output resize')
                        value = preview_ready('02-image.png', 'image')
                        after_resize = check_center(value['ui'], after_zoom)
                        viewport_color((0,0,255),'preview-anchor-resize.png')
                        result['preview_reading_position'] = dict(before=before, after_zoom=after_zoom,
                                                                  after_resize=after_resize)
                        record('zoom and live output resize preserve the same image reading region and visible pixels')
                    preview_zoom('ctrl+minus', zoom / 1.5)
                    fit = preview_zoom('ctrl+0', 1)
                    assert fit['previewImageScroll']['x'] == fit['previewImageScroll']['y'] == 0
                    assert actor.node('02-image.png', 'graphic', focused=True)['path'] == image_node['path']
                    result['preview_keyboard_pan'] = dict(left=left, right=right, top=top, bottom=bottom,
                                                          left_pixels=red, right_pixels=blue)
                    record('image zoom, Fit and all four pan edges work by keyboard with actual viewport pixels and stable focus')
                if args.preview_keyboard:
                    ev('key', 'Escape')
                    wait(lambda: not files()['ui'].get('previewVisible') and files()['ui']['listingFocused'],
                         'Escape returns from Quick Preview to the file list')
                    choose('03-pages.pdf', False)
                    ev('key', 'space')
                else:
                    click('previewNext')
                value = preview_ready('03-pages.pdf', 'pdf')
                assert value['preview']['pages'] == pdf_pages and value['preview']['page'] == 1
                if args.preview_pdf_fit:
                    def pdf_fit(mode, page, zoom=1):
                        def settled():
                            data = files()
                            ui = data['ui']
                            if (ui['previewPdfFitMode'] == mode and ui['previewZoom'] == zoom
                                    and ui['previewImageStatus'] == 1 and data['preview']['status'] == 'ready'
                                    and data['preview']['page'] == page):
                                return ui

                        view = wait(settled, f'PDF page {page} reaches {mode} fit at zoom {zoom}')
                        box, painted = view['previewViewport'], view['previewImagePainted']
                        if mode == 'width':
                            assert abs(painted['width'] - box['width'] * zoom) <= 2 and painted['height'] > box['height']
                        else:
                            assert painted['width'] <= box['width'] and painted['height'] <= box['height']
                        return dict(mode=mode, page=page, zoom=zoom, viewport=box, painted=painted,
                                    raster=view['previewImageSize'])

                    initial_fit = pdf_fit('auto', 1)
                    click('previewPdfFit')
                    wide = pdf_fit('width', 1)
                    assert wide['raster']['width'] > initial_fit['raster']['width']
                    actor.node('Fit Page', 'push button', focused=True)
                    ev('key', 'ctrl+equal')
                    zoomed = pdf_fit('width', 1, 1.5)
                    click('previewPageNext')
                    next_page = pdf_fit('width', 2, 1.5)
                    click('previewPdfFit')
                    whole_page = pdf_fit('page', 2)
                    actor.node('Fit Width', 'push button', focused=True)
                    click('previewPagePrevious')
                    click('previewPdfFit')
                    pdf_fit('width', 1)
                    ev('key', 'ctrl+0')
                    automatic = pdf_fit('auto', 1)
                    result['preview_pdf_fit_modes'] = [wide, zoomed, next_page, whole_page, automatic]
                    record('the PDF switches between width fit and whole page fit and preserves the chosen mode when paging and zooming')
                    click('previewPdfFit')
                    pdf_fit('width', 1)
                    ev('key', 'Escape')
                    wait(lambda: not files()['ui']['previewVisible'] and files()['ui']['listingFocused'],
                         'the original file list regains focus after closing a fitted PDF')
                    ev('key', 'space')
                    pdf_fit('auto', 1)
                    record('Fit resets to automatic sizing and closing a fitted PDF drops the temporary choice')
                if args.preview_pdf_rotate:
                    click('previewRotate')
                    actor.node('Rotate PDF clockwise', 'push button', focused=True)
                    markers = [rotated_marker(1, (255, 0, 0), 90, 'preview-pdf-rotate-90.png')]
                    click('previewPageNext')
                    markers.append(rotated_marker(2, (0, 0, 255), 90, 'preview-pdf-rotate-page-two.png'))
                    click('previewPagePrevious')
                    click('previewRotate')
                    markers.append(rotated_marker(1, (255, 0, 0), 180, 'preview-pdf-rotate-180.png'))
                    ev('key', 'space')
                    markers.append(rotated_marker(1, (255, 0, 0), 270, 'preview-pdf-rotate-270.png'))
                    ev('key', 'space')
                    rotated_pdf(1, 0)
                    preview_pixel(.2,.1,(255,0,0),'preview-pdf-rotate-full-cycle.png')
                    record('the original PDF paints at all four rotations and another page inherits the view angle')
                    click('previewRotate')
                    rotated_pdf(1, 90)
                    ev('key', 'Escape')
                    wait(lambda: not files()['ui']['previewVisible'] and files()['ui']['listingFocused'],
                         'closing the rotated PDF restores the original list focus')
                    ev('key', 'space')
                    rotated_pdf(1, 0)
                    result['preview_pdf_rotated_markers'] = markers
                    record('Space can rotate the focused PDF toolbar button and reopening the PDF clears the temporary angle')
                if args.preview_layout:
                    result['preview_layout'] = []

                    def capture_preview_layout(label):
                        value = preview_ready('03-pages.pdf', 'pdf')
                        ui = value['ui']
                        frame, button, viewport = (ui[k] for k in ('resizeFrame', 'previewClose', 'previewViewport'))
                        observation = dict(mode=label, scale=ui['scale'], frame={k:frame[k] for k in ('width', 'height')},
                                           button=button, viewport=viewport)
                        result['preview_layout'].append(observation)
                        shot = run/f'preview-layout-{label}.png'
                        capture(session['display'], session['xauthority'], shot, session['host_window'])
                        assert viewport['y'] >= ui['chrome']['height'] and viewport['height'] > 0, observation
                        assert button['enabled'] and button['y'] >= viewport['y'] + viewport['height'], observation
                        assert 0 <= button['x'] < button['x'] + button['width'] <= frame['width'], observation
                        assert button['y'] + button['height'] <= frame['height'] - 8, observation
                        return observation

                    initial_layout = capture_preview_layout('initial')
                    preview_output(640, 480, 1.5)
                    resized = capture_preview_layout('resized')
                    assert resized['frame']['height'] < initial_layout['frame']['height'], resized
                    button = resized['button']
                    # Target the part of the footer that must remain clickable after the resize.
                    click_box(dict(button, y=button['y'] + button['height'] - 4, height=2))
                    wait(lambda: not files()['ui'].get('previewVisible') and files()['ui']['listingFocused'],
                         'the bottom edge of Close dismisses the preview and restores focus')
                    ev('key', 'space')
                    preview_ready('03-pages.pdf', 'pdf')
                    record('Quick Preview keeps the full Close button after a live output resize and scale change')
                pdf_one=preview_pixel(.2,.1,(255,0,0),'preview-pdf-one.png')
                if args.preview_pan:
                    check_pointer_pan('03-pages.pdf', 'pdf')
                    assert files()['preview']['page'] == 1
                if args.preview_wheel:
                    check_wheel_zoom('pdf')
                    assert files()['preview']['page'] == 1
                if args.preview_keyboard:
                    ev('key', 'Page_Down')
                else:
                    click('previewPageNext')
                wait(lambda:files()['preview']['page']==2,'real PDF second page')
                preview_ready('03-pages.pdf','pdf')
                pdf_two=preview_pixel(.2,.1,(0,0,255),'preview-pdf-two.png');result['preview_pdf_pixels']=[pdf_one,pdf_two]
                if args.preview_keyboard:
                    first = actor.node(f'03-pages.pdf, page 2 of {pdf_pages}', 'graphic', focused=True)
                    ev('key', 'Page_Up')
                    wait(lambda: files()['preview']['page'] == 1, 'Page Up returns to the first PDF page')
                    preview_ready('03-pages.pdf', 'pdf')
                    preview_pixel(.2,.1,(255,0,0),'preview-pdf-keyboard-first.png')
                    second = actor.node(f'03-pages.pdf, page 1 of {pdf_pages}', 'graphic', focused=True)
                    assert first['path'] == second['path']
                    result['preview_pdf_accessibility'] = [first, second]
                    record('Page Down and Page Up update PDF pixels and the focused AT-SPI page name on the same object')
                    if args.preview_navigation:
                        preview_zoom('ctrl+equal', 1.5)
                        bottom = pan_to_edge('Down', 'y', True)
                        if args.preview_anchor:
                            ev('key', 'Page_Down')
                            wait(lambda: files()['preview']['page'] == 2, 'PDF traverses to the next page')
                            value = preview_ready('03-pages.pdf', 'pdf')
                            assert value['ui']['previewZoom'] == 1.5
                            wait(lambda: abs(files()['ui']['previewImageScroll']['y']) < .5, 'new page starts at the top')
                            assert actor.node(f'03-pages.pdf, page 2 of {pdf_pages}', 'graphic', focused=True)['path'] == second['path']
                            pan_to_edge('Down', 'y', True)
                            click('previewNext')
                            preview_ready('04-binary.bin', status='unsupported')
                            click('previewPrevious')
                            value = preview_ready('03-pages.pdf', 'pdf')
                            assert value['ui']['previewZoom'] == 1.5 and value['preview']['page'] == 1
                            wait(lambda: abs(files()['ui']['previewImageScroll']['y']) < .5, 'returning to the PDF starts at the top')
                            assert actor.request('focus', path=second['path'])
                            record('paging and switching files reset the PDF viewport to the destination top')
                        top = pan_to_edge('Up', 'y', False)
                        preview_zoom('ctrl+0', 1)
                        assert actor.node(f'03-pages.pdf, page 1 of {pdf_pages}', 'graphic', focused=True)['path'] == second['path']
                        result['preview_keyboard_pdf_pan'] = dict(top=top, bottom=bottom)
                        record('PDF zoom and keyboard panning keep the same page and focused AT-SPI graphic')
                    if args.preview_page_jump:
                        field = files()['ui']['previewPageNumber']
                        frame = files()['ui']['resizeFrame']
                        assert field['width'] >= 44 and 0 <= field['x'] < field['x'] + field['width'] <= frame['width']

                        def page_entry(*keys):
                            click('previewPageNumber')
                            actor.node('PDF page number', 'text', focused=True)
                            ev('key', 'ctrl+a', 'BackSpace', *keys)

                        generation = files()['preview']['generation']
                        for keys in ((), ('0',), ('4',), ('1', 'e', '0'), tuple('99999999999999999999')):
                            page_entry(*keys)
                            ev('key', 'Return')
                            rejected = wait(lambda: (f if (f := files())['ui']['previewPageNumberError'] else None),
                                            'visible feedback for invalid PDF page entry')
                            assert rejected['preview']['generation'] == generation and rejected['preview']['page'] == 1
                            wait(lambda: (entry := actor.find('PDF page number', 'text', focused=True))
                                 and entry['description'] == 'Enter a page from 1 to 3.',
                                 'AT-SPI receives the current invalid-page feedback')
                        record('invalid, empty and oversized PDF input keeps the same page and gives visible and accessible feedback')

                        page_entry('3')
                        ev('key', 'Return')
                        wait(lambda: files()['preview']['page'] == 3, 'keyboard jumps directly over page 2')
                        jumped = preview_ready('03-pages.pdf', 'pdf')
                        assert jumped['preview']['generation'] == generation + 1
                        third = actor.node('03-pages.pdf, page 3 of 3', 'graphic', focused=True)
                        assert third['path'] == second['path']
                        result['pdf_jump_pixel'] = preview_pixel(.2, .1, (0,255,0), 'preview-pdf-direct-jump.png')
                        result['pdf_jump_accessibility'] = third
                        record('Return at narrow output jumps from page 1 to page 3, presents its pixels and returns to the same accessible graphic')

                        page_entry('3')
                        ev('key', 'KP_Enter')
                        actor.node('03-pages.pdf, page 3 of 3', 'graphic', focused=True)
                        assert files()['preview']['generation'] == jumped['preview']['generation']
                        record('accepting the current page returns to the page without restarting the renderer')

                        page_entry('2')
                        click('previewNext')
                        preview_ready('04-binary.bin', status='unsupported')
                        wait(lambda: not files()['ui']['previewPageNumberVisible'], 'other file formats hide the PDF page entry')
                        click('previewPrevious')
                        reopened = preview_ready('03-pages.pdf', 'pdf')
                        assert reopened['preview']['page'] == 1 and reopened['ui']['previewPageNumberText'] == '1'
                        assert digest(preview_folder/'03-pages.pdf') == preview_hashes['03-pages.pdf']
                        record('changing files discards a draft page entry and reopens the original PDF on page 1')
                    if args.preview_find:
                        find_speech = None
                        if args.orca_runtime:
                            from validation_orca import OrcaSpeech
                            orca = OrcaSpeech(args.orca_runtime, session, run/'pdf-search-speech')
                            find_speech = result['pdf_search_speech'] = [orca.start()]
                            if args.standard_find_announcements:
                                wait(announcement_event_types, 'the PDF search reader registers for Announcement')
                            else:
                                assert not announcement_event_types(), 'expected a legacy reader in this run'

                        def speech_checkpoint():
                            return (orca.checkpoint(), event_mark()) if find_speech is not None else None

                        def hear_find(checkpoint, text):
                            if checkpoint is None:
                                return
                            sound, first_event = checkpoint
                            status = actor.node(text, 'label')
                            if args.standard_find_announcements:
                                def announcements():
                                    return [event for event in actor.request('events', after=first_event)
                                            if event['sender'] == status['service'] and event['path'] == status['path']
                                            and event['member'] == 'Announcement' and event['args'][3] == text]

                                events = wait(announcements, 'the visible PDF status emits one standard announcement')
                                assert len(events) == 1 and events[0]['args'][1] == 1, events
                                assert not actor.find(text, 'notification')
                                result.setdefault('pdf_search_announcements', []).extend(events)
                            else:
                                notice = actor.node(text, 'notification')
                                assert 'focusable' not in notice['states']
                            find_speech.append(orca.hear(sound, text))
                            actor.node('PDF search text', 'text', focused=True)

                        def find_text(value):
                            actor.node('PDF search text', 'text', focused=True)
                            ev('key', 'ctrl+a', 'BackSpace')
                            ev('type', '--clearmodifiers', '--', value)
                            ev('key', 'Return')

                        def found(index, page):
                            def after_paint():
                                current = files()
                                ui, preview = current['ui'], current['preview']
                                find = preview['pdf_find']
                                if (find['index'] == index and find['count'] == 3 and preview['page'] == page
                                        and not preview['busy'] and ui['previewImageStatus'] == 1):
                                    return current
                            return wait(after_paint, f'PDF occurrence {index} on page {page}')

                        actor.request('focus', path=second['path'])
                        ev('key', 'ctrl+f')
                        first_speech = speech_checkpoint()
                        find_text('SeArCh MaRkEr')
                        found(1, 2)
                        actor.node('1 of 3 matches', 'label')
                        hear_find(first_speech, '1 of 3 matches')
                        next_speech = speech_checkpoint()
                        ev('key', 'F3')
                        found(2, 3)
                        hear_find(next_speech, '2 of 3 matches')
                        ev('key', 'F3')
                        third_match = found(3, 3)
                        assert third_match['preview']['pdf_find']['match']['boxes'][0]['y'] > 0.7
                        ev('key', 'F3')
                        found(1, 2)
                        ev('key', 'shift+F3')
                        found(3, 3)
                        actor.node('PDF search text', 'text', focused=True)
                        record('Ctrl+F searches the PDF and F3 and Shift+F3 wrap across distinct occurrences within and between pages',
                               previous_input='Shift+F3')

                        click('previewZoomIn')
                        wait(lambda: files()['ui']['previewZoom'] == 1.5 and not files()['preview']['busy'], 'search highlight zoom')
                        if remote:
                            click('previewFindPrevious')
                        else:
                            ev('key', 'shift+F3')
                        found(2, 3)
                        ev('key', 'F3')

                        def yellow_match(rotation=0):
                            value = found(3, 3)
                            ui = value['ui']
                            view, scroll, image = (ui[key] for key in ('previewViewport', 'previewImageScroll', 'previewImagePainted'))
                            boxes = value['preview']['pdf_find']['match']['boxes']
                            x, y = min(b['x'] for b in boxes), min(b['y'] for b in boxes)
                            w = max(b['x']+b['width'] for b in boxes) - x
                            h = max(b['y']+b['height'] for b in boxes) - y
                            if rotation == 90:
                                x, y, w, h = 1 - y - h, x, h, w
                                image = dict(width=image['height'], height=image['width'])
                            top = window()
                            scale = state()['outputs'][0]['scale']
                            left = (top['x'] - top['geometry_offset']['x'] + view['x'] + (scroll['width']-image['width'])/2
                                    - scroll['x'] + x * image['width']) * scale
                            upper = (top['y'] - top['geometry_offset']['y'] + view['y'] + (scroll['height']-image['height'])/2
                                     - scroll['y'] + y * image['height']) * scale
                            region = (round(left), round(upper), round(left + w * image['width'] * scale),
                                      round(upper + h * image['height'] * scale))
                            if (not rotation and scroll['y'] <= 0) or not all(0 <= i for i in region):
                                return None
                            name = 'preview-rotated-pdf-find.png' if rotation else 'preview-pdf-find.png'
                            shot = capture(session['display'], session['xauthority'], run/name, session['host_window'])
                            rgb = shot.convert('RGB').crop(region).tobytes()
                            yellow = sum(r - b >= 50 and g - b >= 40 and r - g >= 10
                                         for r, g, b in zip(rgb[::3], rgb[1::3], rgb[2::3]))
                            return dict(region=region, highlighted_pixels=yellow, scroll=scroll, viewport=view) if yellow > 8 else None

                        result['pdf_find_highlight'] = wait(yellow_match, 'real yellow highlight at the scrolled PDF occurrence')
                        record('the rendered highlight follows real PDF text geometry after zoom and scrolls the selected match into view')

                        if args.preview_pdf_rotate:
                            click('previewRotate')
                            rotated_pdf(3, 90)
                            found(3, 3)
                            ev('key', 'shift+F3')
                            found(2, 3)
                            ev('key', 'F3')
                            result['pdf_rotated_find_highlight'] = wait(
                                lambda: yellow_match(90), 'the rotated highlight is painted over the selected PDF occurrence')
                            assert files()['ui']['previewZoom'] == 1.5 and files()['ui']['previewPdfRotation'] == 90
                            record('PDF rotation preserves zoom and the current match, then scrolls rotated text matches into view')

                        ev('keydown', 'Escape')
                        try:
                            actor.node('03-pages.pdf, page 3 of 3', 'graphic', focused=True)
                            ev('sleep', .8)
                            dismissed = files()
                            assert dismissed['ui']['previewOpened'] and not dismissed['ui']['previewFindOpen']
                            assert not dismissed['preview']['pdf_find']['count']
                        finally:
                            ev('keyup', 'Escape')
                        click('previewFind')
                        empty_speech = speech_checkpoint()
                        find_text('not present in this PDF')
                        wait(lambda: files()['ui']['previewFindStatus'] == 'No matches.', 'search shows a no-match result')
                        hear_find(empty_speech, 'No matches.')
                        assert files()['preview']['page'] == 3
                        record('holding Escape dismisses only Find, clears highlights and restores graphic focus; a missing phrase leaves the page unchanged')
                        if find_speech:
                            record('Orca speaks the search result, next match and no-match status while the original search field keeps focus',
                                   standard_announcement=args.standard_find_announcements)
                            result['orca_cleanup'] = orca.close()
                            assert result['orca_cleanup']
                            orca = None

                        (preview_gate/'arm-find').touch()
                        (preview_gate/'held.json').unlink(missing_ok=True)
                        find_text('search marker')

                        def held_find():
                            gate = read('preview-gate-control/held.json')
                            return gate if (gate.get('stage') == 'after_find_read' and
                                            gate['pid'] == files()['preview']['pdf_find_worker']) else None

                        held = wait(held_find, 'search paused at an actual PDF read')
                        assert held['parent'] == app_pid and _transport.identity(held['pid'])['start_ticks'] == held['start_ticks']
                        click('previewNext')
                        preview_ready('04-binary.bin', status='unsupported')
                        wait(lambda: not (proc := _transport.identity(held['pid'])) or proc['start_ticks'] != held['start_ticks'],
                             'original search worker retired on file change')
                        (preview_gate/'arm-find').unlink()
                        click('previewPrevious')
                        reopened = preview_ready('03-pages.pdf', 'pdf')
                        assert not reopened['ui']['previewFindOpen'] and not reopened['preview']['pdf_find']['count']
                        assert reopened['preview']['page'] == 1 and digest(preview_folder/'03-pages.pdf') == preview_hashes['03-pages.pdf']
                        record('changing files cancels a real stopped PDF search and leaves the original PDF and new preview intact')
                    actor.close()
                    actor = None
                def held_preview(stage='after_actual_read'):
                    def held():
                        value = read('preview-gate-control/held.json')
                        current = files()
                        preview = current.get('preview', {})
                        return value if (value and value['stage'] == stage
                                         and value['pid'] == preview.get('worker_pid')
                                         and preview.get('busy') and current['ui'].get('previewOpened')) else None

                    value = wait(held, 'actual held preview worker ' + stage)
                    assert value['parent'] == app_pid and _transport.identity(value['pid'])['start_ticks'] == value['start_ticks']
                    return value

                target_zoom = min(8, files()['ui']['previewZoom'] * 1.5)
                click('previewZoomIn')
                wait(lambda: files()['ui']['previewZoom'] == target_zoom and not files()['preview']['busy']
                     and files()['preview']['kind'] == 'pdf' and files()['ui']['previewImageStatus'] == 1,
                     'actual bounded PDF zoom')
                assert files()['preview']['render_width']<=2048 and files()['preview']['render_height']<=2048
                click('previewFit');wait(lambda:files()['ui']['previewZoom']==1 and not files()['preview']['busy'],'actual PDF Fit')
                record('actual PDF page controls change original page pixels and zoom stays inside the renderer pixel budget')
                held_page = files()['preview']['page']
                (preview_gate/'held.json').unlink(missing_ok=True)
                (preview_gate/'arm').touch()
                click('previewZoomIn')
                held = held_preview()
                (preview_gate/'arm').unlink()
                assert files()['ui']['previewFit']['enabled'], 'Fit stays enabled during a verified PDF rerender'
                click('previewFit')
                fitted = preview_ready('03-pages.pdf', 'pdf')
                assert fitted['ui']['previewZoom'] == 1 and fitted['preview']['page'] == held_page
                wait(lambda: not (proc := _transport.identity(held['pid'])) or proc['start_ticks'] != held['start_ticks'],
                     'obsolete PDF zoom worker retired after Fit')
                assert digest(preview_folder/'03-pages.pdf') == preview_hashes['03-pages.pdf']
                record('Fit supersedes a stopped PDF zoom renderer and keeps the current page and source')
                if args.preview_layout:
                    original_output = state()['outputs'][0]
                    output_size = tuple(original_output[key] for key in ('width', 'height', 'scale'))
                    resized_output = (720, 520, 1.25) if output_size != (720, 520, 1.25) else (800, 560, 1.5)
                    (preview_gate/'held.json').unlink(missing_ok=True)
                    (preview_gate/'arm').touch()
                    preview_output(*resized_output)
                    resize_worker = held_preview()
                    (preview_gate/'arm').unlink()
                    page = files()['preview']['page']
                    turn = 1 if page == 1 else -1
                    ev('key', 'Page_Down' if turn == 1 else 'Page_Up')
                    wait(lambda: files()['preview']['page'] == page + turn, 'the page key replaces the held resize render')
                    turned = preview_ready('03-pages.pdf', 'pdf')
                    wait(lambda: not (proc := _transport.identity(resize_worker['pid']))
                         or proc['start_ticks'] != resize_worker['start_ticks'], 'turning the page reaps the obsolete resize reader')
                    color = ((255, 0, 0), (0, 0, 255), (0, 255, 0))[page + turn - 1]
                    preview_pixel(.2, .1, color, 'preview-page-during-resize.png')
                    assert turned['ui']['previewZoom'] == 1

                    (preview_gate/'held.json').unlink(missing_ok=True)
                    (preview_gate/'arm').touch()
                    click('previewZoomIn')
                    zoom_worker = held_preview()
                    (preview_gate/'arm').unlink()
                    click('previewPagePrevious' if turn == 1 else 'previewPageNext')
                    wait(lambda: files()['preview']['page'] == page, 'the page button replaces the held zoom render')
                    returned = preview_ready('03-pages.pdf', 'pdf')
                    wait(lambda: not (proc := _transport.identity(zoom_worker['pid']))
                         or proc['start_ticks'] != zoom_worker['start_ticks'], 'the page button reaps the obsolete zoom reader')
                    assert returned['ui']['previewZoom'] == 1.5
                    click('previewFit')
                    preview_ready('03-pages.pdf', 'pdf')
                    preview_output(*output_size)
                    preview_ready('03-pages.pdf', 'pdf')
                    result['preview_page_during_render'] = dict(start=page, landed=page + turn, returned=page,
                                                              resize_worker=resize_worker, zoom_worker=zoom_worker,
                                                              zoom=returned['ui']['previewZoom'])
                    record('a page key replaces a stopped resize render and a page button replaces a stopped zoom render')
                click('previewNext');preview_ready('04-binary.bin',status='unsupported')
                click('previewNext');value=preview_ready('05-large.txt','text');assert value['preview']['truncated']and value['preview']['text_length']<=100000 and value['preview']['bytes_read']<=256*1024+4
                click('previewNext');value=preview_ready('06-utf16.txt','text');assert value['ui']['previewTextPrefix']=='UTF16 中文\n'
                click('previewNext');preview_ready('07-broken.pdf',status='error')
                vector_pixels = {}
                for name in ('08-vector.svg', '08-vector.svgz'):
                    click('previewNext')
                    preview_ready(name, 'image')
                    wait(lambda: files()['ui']['previewImageStatus'] == 1, 'actual vector preview is Ready')
                    vector_pixels[name] = [
                        preview_pixel(.25, .55, (255, 0, 0), f'preview-{name}.png'),
                        preview_pixel(.75, .55, (0, 0, 255), f'preview-{name}.png'),
                    ]
                result['preview_vector_pixels'] = vector_pixels
                initial_width = files()['preview']['render_width']
                click('previewZoomIn')
                wait(lambda: files()['ui']['previewZoom'] > 1 and files()['ui']['previewImageStatus'] == 1
                     and not files()['preview']['busy'] and files()['preview']['render_width'] > initial_width,
                     'compressed SVG rerenders at a higher resolution when zoomed')
                record('SVG and SVGZ show the actual vector colors in Files; zoom requests a larger render')
                click('previewNext');preview_ready('09-link.txt','text')
                click('previewNext');preview_ready('10-fifo',status='unsupported')
                record('real binary/FIFO and malformed PDF show recoverable states; text limits, UTF16 and symlink reads retain source data')
                (preview_gate/'held.json').unlink(missing_ok=True);(preview_gate/'arm').write_text('hold actual read')
                click('previewNext');held=held_preview();fd=os.pidfd_open(held['pid'])
                try:signal.pidfd_send_signal(fd,signal.SIGKILL)
                finally:os.close(fd)
                preview_ready('11-held.txt',status='error');assert window()['pid']==app_pid
                (preview_gate/'arm').unlink();click('previewRetry');preview_ready('11-held.txt','text')
                record('actual preview SIGKILL preserves original Files and real Retry reads the original source again')
                click('previewClose');wait(lambda:not files()['ui'].get('previewVisible'),'actual preview closes')
                (preview_gate/'held.json').unlink(missing_ok=True);(preview_gate/'arm').write_text('hold read for cancellation')
                choose('11-held.txt',False);ev('key','space');held=held_preview();click('previewNext');preview_ready('12-after.txt','text')
                wait(lambda:not(info:=_transport.identity(held['pid']))or info['start_ticks']!=held['start_ticks'],'original held preview retired on real file change')
                assert files()['ui']['previewTextPrefix']=='Current selection after held read'
                (preview_gate/'arm').unlink();result['preview_cancelled_worker']=held
                record('real file navigation cancels a stopped original preview reader without publishing its content into the next file')
                (preview_gate/'held.json').unlink(missing_ok=True);(preview_gate/'arm-late').write_text('hold complete original reply')
                click('previewNext');late=held_preview('after_actual_reply');click('previewNext');preview_ready('14-after-late.txt','text')
                assert files()['ui']['previewTextPrefix']=='Current selection after completed old response'
                wait(lambda:not(info:=_transport.identity(late['pid']))or info['start_ticks']!=late['start_ticks'],'old completed reply process retired')
                (preview_gate/'arm-late').unlink();result['preview_late_worker']=late
                record('original complete preview reply held before process exit cannot overwrite a later selected file')
                click('previewClose');wait(lambda:not files()['ui'].get('previewVisible'),'close before watchdog')
                (preview_gate/'held.json').unlink(missing_ok=True);(preview_gate/'arm').write_text('hold for real watchdog')
                choose('11-held.txt',False);ev('key','space');timeout_worker=held_preview();value=preview_ready('11-held.txt',status='error')
                assert 'too long'in value['preview']['message']and window()['pid']==app_pid
                (preview_gate/'arm').unlink();click('previewRetry');preview_ready('11-held.txt','text')
                result['preview_timeout_worker']=timeout_worker
                record('actual preview wall timeout kills its stopped reader and real Retry restores usable preview')
                if args.preview_password:
                    from preview_fixtures import PROTECTED_PASSWORD

                    actor = accessibility(session, run)
                    wait(lambda: actor.request('retarget', pid=app_pid), 'Files AT-SPI for protected PDF')

                    def password_entry():
                        return next((node for node in actor.snapshot()
                                     if node.get('role') == 'text'
                                     and node.get('description', '').startswith('PDF password. ')
                                     and {'visible', 'showing', 'focused'} <= set(node.get('states', ()))
                                     and not node.get('error')), None)

                    def locked(name):
                        value = preview_ready(name, 'pdf', status='password_required')
                        assert not value['preview']['image_url'] and value['preview']['pages'] == 0
                        assert not value['ui']['previewFindOpen'] and not value['preview']['pdf_find']['count']
                        return wait(password_entry, 'actual protected PDF accessibility focus')

                    def password_audio():
                        return orca.checkpoint() if orca else None

                    def hear_password(outcome, after_submit, phrase, *, typed=None, before_typing=None):
                        if not orca:
                            return
                        password_speech[outcome] = orca.hear(after_submit, phrase)
                        if typed is None:
                            return
                        characters = set(typed.casefold())
                        for utterance, _ in orca.utterances_since(before_typing):
                            normalized = utterance.casefold().strip(' .')
                            assert normalized != 'pdf password', 'Orca spoke a password prompt without a status'
                            assert typed.casefold() not in normalized, 'Orca spoke the test password'
                            key_echo = normalized.removeprefix('capital ')
                            assert key_echo not in characters and key_echo not in ('hyphen', 'dash', 'minus'), (
                                'Orca echoed an individual password key')

                    click('previewClose')
                    wait(lambda: not files()['ui'].get('previewVisible'), 'close before opening the protected PDF')
                    choose('15-protected.pdf', False)
                    if args.orca_runtime:
                        orca = speech = OrcaSpeech(args.orca_runtime, session, run/'pdf-password-speech')
                        password_speech = result['pdf_password_speech'] = dict(started=orca.start())
                    prompt_sound = password_audio()
                    ev('key', 'space')
                    password_node = locked('15-protected.pdf')
                    hear_password('prompt', prompt_sound, 'Enter the password to preview this PDF.')
                    ev('key', 'ctrl+f')
                    assert not files()['ui']['previewFindOpen']
                    wrong_password = 'Wrong-Preview-11'
                    event_start = max((e['sequence'] for e in actor.request('events')), default=0)
                    before_typing = password_audio()
                    ev('type', '--clearmodifiers', '--', wrong_password, sensitive=True)
                    wait(lambda: (entry := password_entry())
                         and entry.get('text') == '•' * len(wrong_password), 'AT-SPI sees only the password mask')
                    edits = [event['args'][3] for event in actor.request('events', after=event_start)
                             if event['sender'] == password_node['service'] and event['member'] == 'TextChanged']
                    assert all(isinstance(text, str) and not text.strip('•') for text in edits)
                    wrong_sound = password_audio()
                    ev('key', 'Return')
                    wait(lambda: 'Incorrect PDF password' in files()['preview'].get('message', ''),
                         'wrong password returns the prompt')
                    assert 'Incorrect PDF password' in locked('15-protected.pdf')['description']
                    hear_password('rejected', wrong_sound, 'Incorrect PDF password', typed=wrong_password,
                                  before_typing=before_typing)
                    record('a protected PDF focuses the masked entry and rejects an incorrect password without loading a page')

                    before_typing = password_audio()
                    ev('type', '--clearmodifiers', '--', PROTECTED_PASSWORD, sensitive=True)
                    unlock_sound = password_audio()
                    ev('key', 'Return')
                    first = actor.node('15-protected.pdf, page 1 of 3', 'graphic', focused=True)
                    assert preview_ready('15-protected.pdf', 'pdf')['preview']['pages'] == 3
                    hear_password('unlocked', unlock_sound, '15-protected.pdf, page 1 of 3', typed=PROTECTED_PASSWORD,
                                  before_typing=before_typing)
                    red = preview_pixel(.2, .1, (255, 0, 0), 'preview-protected-first.png')
                    ev('key', 'Page_Down')
                    second_page = actor.node('15-protected.pdf, page 2 of 3', 'graphic', focused=True)
                    assert first['path'] == second_page['path']
                    blue = preview_pixel(.2, .1, (0, 0, 255), 'preview-protected-second.png')
                    record('the correct password paints the protected PDF, hands focus to the graphic and permits keyboard paging',
                           pixels=[red, blue])
                    click('previewZoomIn')
                    wait(lambda: files()['ui']['previewZoom'] == 1.5 and not files()['preview']['busy']
                         and files()['ui']['previewImageStatus'] == 1, 'the unlocked PDF redraws at a new zoom')
                    actor.request('focus', path=second_page['path'])
                    ev('key', 'ctrl+f')
                    find_text('Search marker')
                    found(1, 2)
                    found_label = actor.node('1 of 3 matches', 'label')
                    record('zoom and in-document Find reuse the password for the current PDF', result=found_label['name'])

                    next_point = box_point(files()['ui']['previewNext'])
                    assert actor.find('PDF search text', 'text', focused=True)
                    next_sound = password_audio()
                    ev('key', 'Escape', 'mousemove', *next_point, 'click', 1)
                    locked('16-another.pdf')
                    hear_password('next_document', next_sound, 'Enter the password to preview this PDF.')
                    record('Escape followed immediately by Next closes only Find and opens the next protected preview')
                    ev('key', 'Escape')
                    wait(lambda: not (ui := files()['ui']).get('previewVisible') and ui['listingFocused'],
                         'a fresh Escape closes the second preview and returns focus to the list')
                    choose('15-protected.pdf', False)
                    ev('key', 'space')
                    locked('15-protected.pdf')
                    trace = ''.join((run/name).read_text() for name in ('input.jsonl', 'files-state.json', 'atspi-events.jsonl'))
                    assert PROTECTED_PASSWORD not in trace and wrong_password not in trace
                    record('a different file and reopening the original PDF require a fresh password with no plaintext in the recorded input or Files state')
                    if orca:
                        record('Orca speaks the password prompt, rejected attempt and unlocked page without echoing password input')
                        result['orca_cleanup'] = orca.close()
                        assert result['orca_cleanup']
                        orca = speech = None
                    actor.close()
                    actor = None
                if args.preview_animation:
                    click('previewClose')
                    wait(lambda: not files()['ui'].get('previewVisible'), 'close before the animated image')
                    choose('17-animation.gif', False)
                    ev('key', 'space')
                    preview_ready('17-animation.gif', 'image')
                    time.sleep(.55)
                    assert not files()['preview']['animation_playing']
                    red = (255, 0, 0)
                    blue = (0, 0, 255)
                    preview_pixel(.25, .55, red, 'preview-animation-poster.png')

                    (preview_gate/'held.json').unlink(missing_ok=True)
                    (preview_gate/'arm-animation').touch()
                    click('previewAnimation')
                    held = wait(lambda: (reading := read('preview-gate-control/held.json'))
                                and reading['stage'] == 'after_animation_read'
                                and reading['pid'] in files()['preview']['workers'] and reading,
                                'the playback worker is stopped during its actual read')
                    assert held['parent'] == app_pid
                    assert _transport.identity(held['pid'])['start_ticks'] == held['start_ticks']
                    click('previewNext')
                    preview_ready('18-animation.webp', 'image')
                    wait(lambda: not (info := _transport.identity(held['pid']))
                         or info['start_ticks'] != held['start_ticks'], 'changing document reaps the held playback worker')
                    assert not files()['preview']['animation_playing']
                    (preview_gate/'arm-animation').unlink()
                    record('changing files reaps a stopped real playback worker and leaves the next image paused')

                    click('previewPrevious')
                    preview_ready('17-animation.gif', 'image')
                    accessibility = runpy.run_path(str(ROOT/'scripts/verify-shell-accessibility.py'))['Accessibility']
                    actor = accessibility(session, run)
                    wait(lambda: actor.request('retarget', pid=app_pid), 'Files AT-SPI application for animation')
                    play = actor.node('Play animation', 'push button')
                    actor.request('focus', path=play['path'])
                    ev('key', 'space')
                    wait(lambda: files()['preview']['animation_playing'], 'Space plays from the focused animation button')
                    actor.node('Pause animation', 'push button', focused=True)
                    gif_blue = preview_pixel(.25, .55, blue, 'preview-animation-gif-blue.png')
                    gif_red = preview_pixel(.25, .55, red, 'preview-animation-gif-repeat.png')
                    ev('key', 'space')
                    wait(lambda: not files()['preview']['animation_playing'], 'Space pauses the focused animation')
                    paused = preview_pixel(.25, .55, None, 'preview-animation-gif-paused.png')
                    time.sleep(.8)
                    assert preview_pixel(.25, .55, None, 'preview-animation-gif-paused.png')['actual'] == paused['actual']
                    record('keyboard-accessible GIF playback advances and loops actual pixels, then holds the paused frame',
                           pixels=[gif_blue, gif_red, paused])
                    actor.close()
                    actor = None

                    click('previewNext')
                    preview_ready('18-animation.webp', 'image')
                    click('previewAnimation')
                    wait(lambda: files()['preview']['animation_playing'], 'WebP starts playback')
                    webp_blue = preview_pixel(.25, .55, blue, 'preview-animation-webp-blue.png')
                    wait(lambda: not files()['preview']['animation_playing'], 'one-pass WebP stops on its last frame')
                    assert preview_pixel(.25, .55, None, 'preview-animation-webp-finished.png')['actual'] == blue
                    click('previewAnimation')
                    wait(lambda: files()['preview']['animation_playing'], 'finished WebP can be replayed')
                    replay = preview_pixel(.25, .55, red, 'preview-animation-webp-replay.png')
                    click('previewNext')
                    preview_ready('19-still.gif', 'image')
                    wait(lambda: (still := files())['preview']['name'] == '19-still.gif'
                         and still['preview'].get('animated') is False and still['ui']['previewImageStatus'] == 1
                         and not still['preview']['animation_playing'] and not still['ui']['previewAnimation'],
                         'single-frame GIF has no playback control after the displayed image is ready')
                    record('one-pass WebP stops on its last frame, replays from the first, and single-frame GIF hides Play',
                           pixels=[webp_blue, replay])

                    click('previewNext')
                    preview_ready('20-oriented.webp', 'image')
                    portrait = wait(lambda: (value := files())['ui']['previewImageStatus'] == 1
                                    and value['ui']['previewImagePainted']['height']
                                    > value['ui']['previewImagePainted']['width'] and value,
                                    'oriented WebP paints an upright portrait')
                    assert (portrait['preview']['width'], portrait['preview']['height']) == (800, 1200)
                    oriented_poster = preview_pixel(.25, .25, blue, 'preview-oriented-webp-poster.png')
                    click('previewAnimation')
                    wait(lambda: files()['preview']['animation_playing'], 'oriented WebP starts playback')
                    last = preview_pixel(.25, .25, (0, 255, 0), 'preview-oriented-webp-last.png')
                    wait(lambda: not files()['preview']['animation_playing'], 'oriented WebP stops on its last frame')
                    assert preview_pixel(.25, .25, None, 'preview-oriented-webp-last.png')['actual'] == (0, 255, 0)
                    record('WebP rotation applies to the painted poster and playback, retaining the last upright frame',
                           pixels=[oriented_poster, last])
                assert all(digest(preview_folder/name)==before for name,before in preview_hashes.items())
                result['preview_final']=files();result['preview_source_hashes']=preview_hashes
                click('previewClose');wait(lambda:not files()['ui'].get('previewVisible'),'normal preview Close')
                if args.preview_burst:
                    ev('key', 'ctrl+l');ev('key', 'ctrl+a');ev('type', '--clearmodifiers', str(burst_folder));ev('key', 'Return')
                    assert [row['name'] for row in loaded(burst_folder)['rows']] == burst_names
                    (preview_gate/'held.json').unlink(missing_ok=True)
                    (preview_gate/'arm').touch()
                    choose(burst_names[0], False)
                    ev('key', 'space')
                    held = held_preview()
                    worker_script = product_root/'files/preview_worker.py'
                    worker_cmdline = Path('/proc', str(held['pid']), 'cmdline').read_bytes().split(b'\0')
                    assert os.fsencode(worker_script) in worker_cmdline
                    initial = files()
                    assert initial['preview']['name'] == burst_names[0]
                    assert initial['ui']['previewNext']['enabled']
                    actions = ['mousemove', *box_point(initial['ui']['previewNext'])]
                    for _ in burst_names[1:]:
                        actions.extend(('click', 1, 'sleep', '.03'))
                    started = time.monotonic()
                    ev(*actions)
                    input_seconds = time.monotonic() - started
                    final = preview_ready(burst_names[-1], 'text')
                    settled_seconds = time.monotonic() - started
                    assert final['rows'][final['selected']]['name'] == burst_names[-1]
                    assert final['ui']['previewTextPrefix'] == burst_final_text
                    assert final['preview']['generation'] >= initial['preview']['generation'] + len(burst_names) - 1
                    wait(lambda: not files()['preview']['workers'] and not files()['preview']['watchdogs'],
                         'all preview workers and watchdogs retire while Files stays open')
                    wait(lambda: not (info := _transport.identity(held['pid']))
                         or info['start_ticks'] != held['start_ticks'], 'the initially held reader retires')
                    assert (window()['id'], window()['pid']) == (original['id'], app_pid)
                    assert all(digest(burst_folder/name) == before for name, before in burst_hashes.items())
                    (preview_gate/'arm').unlink()
                    result['preview_burst'] = dict(
                        held=held, worker_script=str(worker_script), input_seconds=input_seconds,
                        settled_seconds=settled_seconds, source_hashes=burst_hashes,
                        clicks=len(burst_names) - 1, finished_generation=final['preview']['generation'],
                        started_generation=initial['preview']['generation'], final_name=final['preview']['name'],
                        final_text=final['ui']['previewTextPrefix'])
                    record('a burst of real Next clicks keeps the final preview and retires earlier readers in the same Files window')
                    click('previewClose')
                    wait(lambda: not files()['ui'].get('previewVisible'), 'close the final preview back to the file list')
                ev('key','ctrl+l');ev('key','ctrl+a');ev('type','--clearmodifiers',str(fixture));ev('key','Return');loaded(fixture)
            if args.large_directory:
                ev('key','ctrl+l');ev('key','ctrl+a');ev('type','--clearmodifiers',str(fixture/'Many'));ev('key','Return')
                many=loaded(fixture/'Many')
                size = args.directory_size
                assert len(many['rows']) == size and {r['name'] for r in many['rows']} == {
                    f'item-{i:04d}.txt' for i in range(size)}
                list_focus()
                ev('key', 'End')
                wait(lambda: files()['selected'] == size - 1, 'real large-list End selection')
                snapshot = result['large_directory'] = files()
                selected = snapshot['rows'][-1]['name']
                watcher = snapshot['worker_pid']
                watcher_identity = _transport.identity(watcher)
                assert watcher and watcher_identity and snapshot['watching']
                samples = []
                for _ in range(args.sort_trials):
                    names = [row['name'] for row in reversed(snapshot['rows'])]
                    generation = snapshot['generation']
                    selected_index = size - 1 - snapshot['selected']
                    started = time.monotonic()
                    click('descending')

                    def reversed_files():
                        value = files()
                        if (value['generation'] <= generation or value['busy']
                                or value['ui']['generation'] != value['generation'] or value['ui']['busy']):
                            return None
                        return value if [row['name'] for row in value['rows']] == names else None

                    snapshot = wait(reversed_files, f'all {size} real file rows reverse order')
                    samples.append(round((time.monotonic()-started)*1000, 1))
                    assert snapshot['selected_rows'] == [selected_index] and snapshot['selected'] == selected_index
                    assert snapshot['rows'][selected_index]['name'] == selected
                    assert snapshot['watching'] and snapshot['worker_pid'] == watcher
                    assert _transport.identity(watcher)['start_ticks'] == watcher_identity['start_ticks']
                record(f'actual {size}-row sort reversal keeps the same selected file',
                       elapsed_ms=statistics.median(samples), samples_ms=samples, selected=selected, watcher=watcher_identity)
                list_focus()
                ev('key','Home');wait(lambda:files()['selected']==0,'real large-list Home selection')
                before = files()
                names = [row['name'] for row in before['rows']]
                new_folder = fixture/'Many'/'New folder'
                new_folder.mkdir()

                def after_watched_change():
                    value = files()
                    if (value['generation'] <= before['generation'] or value['busy'] or not value['watching']
                            or value['ui']['generation'] != value['generation']):
                        return None
                    return value if [row['name'] for row in value['rows']] == [new_folder.name, *names] else None

                after = wait(after_watched_change, f'the original watcher adds a folder to the {size}-file list')
                assert after['worker_pid'] != watcher and after['descending'] == before['descending']
                assert after['selected_rows'] == [1] and after['selected'] == 1
                record('the original watcher observes a real directory change after reversal and refresh keeps the displayed order',
                       previous_reader=watcher, refreshed_reader=after['worker_pid'], descending=after['descending'])
                ev('key','alt+Left');loaded(fixture)
                record(f'actual {size}-entry directory is complete, sorted and keyboard-scrollable without truncation')
            if args.held_read:
                ev('key','ctrl+l');ev('key','ctrl+a');ev('type','--clearmodifiers',str(fixture/'Held'));ev('key','Return')
                held=wait(lambda:read('reader-gate/held.json'),'actual read paused before original os.scandir')
                assert files()['busy']and files()['path']==str(fixture/'Held')
                assert _transport.identity(held['pid'])['start_ticks']==held['start_ticks']
                assert str(product_root/'files/scan.py').encode()in Path('/proc',str(held['pid']),'cmdline').read_bytes()
                ev('key','ctrl+l');ev('key','ctrl+a');ev('type','--clearmodifiers',str(fixture/'Alpha'))
                wait(lambda:files()['ui']['addressText']==str(fixture/'Alpha'),'real path draft accepts input while reader remains held')
                assert _transport.identity(held['pid'])['start_ticks']==held['start_ticks'] and not(gate/'release').exists()
                result['held_reader']=dict(original=held,ui_while_held=files())
                ev('key','Return');assert[r['name']for r in loaded(fixture/'Alpha')['rows']]==['note.txt']
                wait(lambda:not(info:=_transport.identity(held['pid']))or info['start_ticks']!=held['start_ticks'],'original held reader retired by actual navigation')
                record('original directory read held in its own process does not block real address editing; navigation retires it and loads fresh contents')
            current=files()
            victim=wait(lambda:files().get('worker_pid'),'original live directory watcher')
            identity=_transport.identity(victim)
            fields=Path('/proc',str(victim),'stat').read_text().rsplit(') ',1)[1].split()
            assert int(fields[1])==app_pid and str(product_root/'files/scan.py').encode()in Path('/proc',str(victim),'cmdline').read_bytes()
            fd=os.pidfd_open(victim)
            try:signal.pidfd_send_signal(fd,signal.SIGKILL)
            finally:os.close(fd)
            wait(lambda:files().get('worker_pid')is None,'actual watcher crash observed')
            assert files()['rows']==current['rows']and window()['pid']==app_pid
            ev('key','ctrl+r');wait(lambda:files().get('worker_pid')and files()['worker_pid']!=victim and not files()['busy'],'actual refresh creates new reader')
            result['reader_fault']=dict(original=identity,after_refresh=files())
            record('actual reader SIGKILL preserves original window and cached listing; real Refresh starts a replacement reader')
            if remote:
                width, scale = (320, 1) if args.compact_queue else (640, 1.5)
                if not args.compact_queue:
                    remote.configure_output(width, 480, scale)
                wait(lambda: state()['outputs'][0]['scale'] == scale and not window()['layout_pending'],
                     'actual narrow output')
                wait(lambda: files()['ui']['scale'] == scale, 'original client matches the output scale')
                wait(lambda: window()['width'] <= width and window()['height'] <= state()['outputs'][0]['work_area']['height']
                     and not window()['layout_pending'], 'Files fits the actual output work area')
                ev('key','ctrl+l');ev('key','ctrl+a');ev('type','--clearmodifiers',str(fixture/'Alpha'));ev('key','Return')
                loaded(fixture/'Alpha')
                record(f'actual {width} by 480 at {scale} scale keeps native Files and keyboard path navigation inside the work area')
            if args.recovery:
                # Launch real Settings through the current Dock/Launcher.
                shell_root=next(w for w in state()['windows']if w['role']=='shell'and w['mapped'])
                box=read('shell-state.json')['switcher_ui']['buttons']['launcher'];scale=state()['outputs'][0]['scale']
                ev('mousemove',round((shell_root['x']+box['x']+box['width']/2)*scale),round((shell_root['y']+box['y']+box['height']/2)*scale),'click',1)
                wait(lambda:read('shell-state.json').get('catalog_popup_visible'),'actual Launcher for Settings')
                ev('key','ctrl+a')
                ev('type','--clearmodifiers','System Settings')
                wait(lambda:read('shell-state.json').get('catalog_query')=='System Settings'and len(read('shell-state.json').get('filtered_catalog',[]))==1,'unique real Settings entry')
                ev('key','Return')
                def settings_window():return next((w for w in state()['windows']if w['app_id']=='org.luma.Settings'and w['mapped']and w['buffer']),None)
                settings_original=wait(settings_window,'real native Settings')
                activate_window_menu(control,run,settings_original['id'],ev)
                def settings_click(name):
                    wait(lambda:read('display-settings.json').get('ui',{}).get('native_focused')and
                        not settings_window()['layout_pending']and
                        settings_window()['height']==read('display-settings.json')['ui']['window_height'],'actual Settings native focus and settled client geometry')
                    diagnostic=read('display-settings.json');w=settings_window();box=diagnostic['ui'][name];scale=state()['outputs'][0]['scale']
                    result.setdefault('settings_clicks',[]).append(dict(name=name,window=w,ui=diagnostic['ui']))
                    ev('mousemove',round((w['x']-w['geometry_offset']['x']+box['x']+box['width']/2)*scale),
                        round((w['y']-w['geometry_offset']['y']+box['y']+box['height']/2)*scale),'click',1)
                wait(lambda:read('display-settings.json').get('ui',{}).get('appearance'),'actual Settings Appearance controls')
                settings_click('appearance')
                wait(lambda:read('display-settings.json')['ui'].get('section')=='appearance'and not read('display-settings.json')['ui']['scrolling'],'actual Appearance navigation and stable controls')
                settings_click('dark')
                if args.contrast:
                    settings_click('contrast_control')
                if args.accent:
                    settings_click('accent_choice')
                    wait(lambda: read('display-settings.json')['ui']['accent_popup'], 'real accent menu opens above Files')
                    ev('key', 'End')
                    ev('key', 'Return')
                    wait(lambda: read('display-settings.json')['ui']['accent'] == 'rose', 'Settings saves Rose')
                def files_theme(scheme, contrast=args.contrast):
                    p=run/'appearance'/(str(app_pid)+'.json')
                    value=read(p.relative_to(run))
                    return value.get('scheme')==scheme and value.get('high_contrast') is contrast and value.get('accent') == (
                        'rose' if args.accent else 'default')
                wait(lambda:files_theme('dark'),'original Files observes actual theme preference')
                activate_window_menu(control,run,original['id'],ev)
                wait(lambda:files()['ui']['nativeFocused'],'original Files focused after real Dock action')
                time.sleep(.15)
                shot=capture(session['display'],session['xauthority'],run/'files-dark.png',session['host_window'])
                w=window();scale=state()['outputs'][0]['scale']
                palette_key='highContrastColors' if args.contrast else 'colors'
                colors = json.loads((product_root/'ui/tokens.json').read_text())[palette_key]['dark']

                def check_dark_pixel(name, dx):
                    point = (round((w['x'] - w['geometry_offset']['x'] + dx) * scale),
                             round((w['y'] - w['geometry_offset']['y'] + 34) * scale))
                    actual = shot.getpixel(point)[:3]
                    expected = tuple(bytes.fromhex(colors[name][1:]))
                    assert actual == expected, (name, point, actual, expected)
                    result[f'dark_{name}_pixel'] = dict(actual=actual, expected=expected)

                header_x = 4
                view = files()['ui']
                # A unified toolbar extends the sidebar behind the window controls.
                if args.contrast and view['unifiedToolbar'] and not view['sidebarCollapsed']:
                    check_dark_pixel('sidebar', 4)
                    header_x += view['listing']['x']
                check_dark_pixel('header', header_x)
                if args.accent:
                    choose(files()['rows'][0]['name'], False)
                    rose = json.loads((product_root/'ui/tokens.json').read_text())['accents']['rose'][palette_key]['dark']
                    def selected_pixel():
                        view = files()
                        key = 'accent' if view['ui'].get('vividSelection') else 'selection'
                        expected = tuple(bytes.fromhex(rose[key][1:]))
                        selected = next(item for item in view['ui']['visibleRows'] if item['index'] == view['selected'])
                        row = selected['geometry']
                        # Sample the gutter before Size, clear of right-aligned text.
                        cells = selected.get('detailCells', [])
                        sample_x = cells[-1]['x'] - 5 if len(cells) >= 2 else row['x'] + row['width'] - 20
                        w = window()
                        x = round((w['x'] - w['geometry_offset']['x'] + sample_x) * scale)
                        y = round((w['y'] - w['geometry_offset']['y'] + row['y'] + row['height']/2) * scale)
                        image = capture(session['display'], session['xauthority'], run/'files-rose.png', session['host_window'])
                        actual = image.getpixel((x, y))[:3]
                        return dict(point=[x,y], expected=expected, actual=actual) if actual == expected else None
                    result['accent_selection_pixel'] = wait(selected_pixel, 'original Files paints its selected row in Rose')
                    assert window()['id'] == original['id']
                    record('actual Settings accent updates the original Files selection color')
                original_state=files()
                old=read('session.json')['shell_pid'];fd=os.pidfd_open(old)
                try:signal.pidfd_send_signal(fd,signal.SIGKILL)
                finally:os.close(fd)
                result['replaced_shell_pids']=[old]
                replacement, _, _, _ = wait(lambda: presented_shell(control, run, previous=old),
                                             'replacement Shell presents fresh registered panels', 25)
                result['replaced_shell_pids'].append(replacement['shell_pid'])
                assert window()['id']==original['id']and window()['pid']==app_pid and files()['path']==original_state['path']and files()['tabs']==original_state['tabs']
                activate_window_menu(control,run,original['id'],ev)
                ev('key','ctrl+l');ev('key','ctrl+a');ev('type','--clearmodifiers',str(fixture/'Alpha'));ev('key','Return')
                loaded(fixture/'Alpha')
                record('actual dark preference reaches original Files pixels; Shell replacement preserves the app, tabs and usable path input')
                activate_window_menu(control,run,settings_original['id'],ev)
                settings_click('light');wait(lambda:files_theme('light'),'original Files returns to actual light preference')
                if args.contrast:
                    settings_click('contrast_control')
                    wait(lambda:files_theme('light', False),'original Files restores the ordinary light palette')
                    record('real contrast toggle, Light and Shell replacement preserve the original Files path and tabs')
                settings_click('close');wait(lambda:settings_window()is None,'standard Settings close')
                activate_window_menu(control,run,original['id'],ev)
                record('real Settings light choice and close preserve the original Files process and window')
            capture(session['display'],session['xauthority'],run/'files.png',session['host_window'])
            result['final']=files()
            assert window()['pid']==app_pid and window()['id']==original['id']
            if args.close_error:
                ev('key','ctrl+l');ev('key','ctrl+a');ev('type','--clearmodifiers',str(fixture/'Locked'));ev('key','Return')
                assert loaded(fixture/'Locked')['error']
                wait(lambda:files().get('worker_pid')is None,'error reader fully retired before close')
                result['error_before_close']=files()
            if args.preview and not args.close_error:
                ev('key','ctrl+l');ev('key','ctrl+a');ev('type','--clearmodifiers',str(preview_folder));ev('key','Return');loaded(preview_folder)
                (preview_gate/'held.json').unlink(missing_ok=True);(preview_gate/'arm').write_text('hold actual reader during application close')
                choose('11-held.txt',False);ev('key','space');closing_preview=held_preview()
                result['preview_before_application_close']=closing_preview
            if args.preview and not args.close_error:
                ev('key', 'ctrl+q')
            elif args.tab_context and len(files()['tabs']) == 1:
                ev('key', 'ctrl+w')
            else:
                click('windowClose')
            wait(lambda:window()is None,'actual application close retires original Files and any active preview')
            wait(lambda:any(v['desktop_id']=='org.luma.Files.desktop'and v.get('pid')==app_pid and v.get('exit_code')==0 for v in read('application-service-state.json')['launches']),'original worker observes normal Files exit')
            launch=next(v for v in read('application-service-state.json')['launches']if v.get('pid')==app_pid and v['desktop_id']=='org.luma.Files.desktop')
            logs=(run/'applications'/launch['instance']/'output.log').read_text()
            assert 'Traceback (most recent call last)'not in logs and 'Destroyed while process'not in logs and "of null"not in logs,logs[-4000:]
            if args.tab_search:
                layout_errors = [line for line in logs.splitlines() if 'Files.qml:' in line and
                                 ('recursive rearrange' in line or 'Binding loop detected for property "width"' in line)]
                assert not layout_errors, layout_errors[:3]
                record('resizing between the wide and short tab layouts avoids recursive width calculations')
            record('client close retires active readers and original application worker records exit zero')
            if args.favorites:
                (run/'files-state.json').unlink()
                open_files()
                reopened = wait(window, 'Launcher starts a fresh Files worker')
                assert reopened['pid'] != app_pid and reopened['id'] != original['id']
                result.setdefault('retired_files_pids', []).append(reopened['pid'])
                assert favorite_paths(loaded(fixture)) == settled_paths
                click_box(favorite_row(empty)['open'])
                assert not loaded(empty)['error']
                click('windowClose')
                wait(lambda: window() is None, 'the relaunched Files window closes')
                wait(lambda: any(entry.get('pid') == reopened['pid'] and entry.get('exit_code') == 0
                                 for entry in read('application-service-state.json')['launches']),
                     'the fresh Files worker exits normally')
                result['reopened_pid'] = reopened['pid']
                record('a new Files process loads the same profile favorites and opens a saved directory')
            result['passed']=True
    except BaseException:
        result['error']=traceback.format_exc();print(result['error'],flush=True)
        result['failure_files']=read('files-state.json')
        if session:
            try:
                with ControlClient(session['runtime'])as failure_control:
                    result['failure_core']=failure_control.state()
                    result['failure_core_diagnostics']=failure_control.request('metrics')
            except Exception as error:result['failure_state_error']=str(error)
            try:capture(session['display'],session['xauthority'],run/'failure.png',session['host_window'])
            except Exception as error:result['capture_error']=str(error)
    finally:
        if actor:
            actor.close()
        if fixture:
            for name in ('Locked','Readonly'):
                if(fixture/name).exists():(fixture/name).chmod(0o755)
        if remote and remote.socket:
            with ControlClient(session['runtime'])as control:result['remote_terminal']=remote.close(control)
        if process:
            if process.poll()is None:os.kill(session['session_pid']if session else process.pid,signal.SIGTERM)
            stdout,stderr=process.communicate(timeout=25);run.mkdir(parents=True,exist_ok=True);(run/'launcher.log').write_bytes(stdout+stderr)
            result['supervisor_exit']=process.returncode
        if orca:
            result['orca_cleanup'] = orca.close()
        if session:
            latest=read('session.json');pids=[v for k,v in latest.items()if k.endswith('_pid')and type(v)is int]+latest.get('remote_pids',[])+([app_pid]if app_pid else[])+result.get('replaced_shell_pids',[])+result.get('retired_files_pids',[])
            port_closed=True
            if session.get('remote'):
                with socket.socket()as probe:port_closed=probe.connect_ex(('127.0.0.1',session['remote']['port']))!=0
            result['display_paths_retired'] = bool(display_paths) and all(
                path_identity(path) != identity for path, identity in display_paths.items())
            result['cleanup']=process.returncode==0 and not Path(session['runtime']).exists()and all(not Path('/proc',str(pid)).exists()for pid in pids)and port_closed and result['display_paths_retired']
        display_pins.close()
        result['references_after']={pid:_transport.identity(int(pid))for pid in result['references']}
        result['preview_workers']=preview_workers
        result['preview_workers_retired']=all(not(info:=_transport.identity(pid))or info['start_ticks']!=before['start_ticks']for pid,before in preview_workers.items())
        result['readers']=readers
        result['readers_retired']=all(not(info:=_transport.identity(pid))or info['start_ticks']!=before['start_ticks']for pid,before in readers.items())
        result['references_unchanged']=all(result['references_after'][pid]and result['references_after'][pid]['start_ticks']==before['start_ticks']for pid,before in result['references'].items())
        result['sources_unchanged']=all(digest(p)==result['sources'][str(p.relative_to(product_root))]for p in sources)
        result['passed']=result.get('passed',False)and result.get('cleanup',False)and result['readers_retired']and result['references_unchanged']and result['sources_unchanged']and result['preview_workers_retired']
        if args.orca_runtime:
            result['passed'] = result['passed'] and result.get('orca_cleanup', False)
        if bundle:
            try:
                sealed = releases.validate(bundle_name) == (product_root, bundle)
            except (OSError, ValueError):
                sealed = False
            result['installed_bundle']['sealed_after_run'] = sealed
            result['passed'] = result['passed'] and sealed
        run.mkdir(parents=True,exist_ok=True);(run/'result.json').write_text(json.dumps(result,ensure_ascii=True,indent=2)+'\n');print(run,flush=True)
    return 0 if result['passed']else 1


if __name__=='__main__':raise SystemExit(main())
