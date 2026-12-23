#!/usr/bin/env python3
"""Present a local two-slide document with the system LibreOffice Impress on XWayland or native Wayland."""
import argparse
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import tempfile
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from capture import capture
from control_client import ControlClient
from validation import wait
from validation_dock import activate_window_menu
from validation_remote import RemoteInput

APPLICATION = runpy.run_path(str(Path(__file__).with_name('verify-application-recovery.py')))
SESSION = APPLICATION['helpers']
ROOT = Path(__file__).resolve().parents[1]
COLORS = ('#c02848', '#2878c0')


def slides():
    styles, pages = [], []
    for number, color in enumerate(COLORS, 1):
        styles.append(f'''<style:style style:name="s{number}" style:family="graphic">
<style:graphic-properties draw:stroke="none" draw:fill="solid" draw:fill-color="{color}"/>
</style:style>''')
        pages.append(f'''<draw:page draw:name="Slide {number}" draw:master-page-name="Default">
<draw:rect draw:style-name="s{number}" svg:x="2cm" svg:y="2cm" svg:width="24cm" svg:height="17cm"/>
</draw:page>''')
    return f'''<?xml version="1.0" encoding="UTF-8"?>
<office:document xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0"
 xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"
 xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0"
 xmlns:fo="urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0"
 office:mimetype="application/vnd.oasis.opendocument.presentation" office:version="1.3">
<office:automatic-styles>
<style:page-layout style:name="layout"><style:page-layout-properties fo:page-width="28cm"
 fo:page-height="21cm" style:print-orientation="landscape"/></style:page-layout>
{''.join(styles)}</office:automatic-styles>
<office:master-styles><style:master-page style:name="Default" style:page-layout-name="layout"/>
</office:master-styles>
<office:body><office:presentation>{''.join(pages)}</office:presentation></office:body>
</office:document>'''


EDIT = 'Luma saved'
COPY = 'review copy.odp'


def saved_text(document):
    try:
        with ZipFile(document) as archive:
            tree = ElementTree.fromstring(archive.read('content.xml'))
    except (FileNotFoundError, BadZipFile):
        return None
    pages = tree.findall('.//{urn:oasis:names:tc:opendocument:xmlns:drawing:1.0}page')
    return [''.join(t.itertext()).strip() for t in pages]


def exercise(desk, base, home, report):
    session = desk.session
    original = desk.open_app('Files', APPLICATION['FILES'])
    if report['reopen_copy']:
        document = home/COPY
        document.write_bytes(Path(report['reopen_copy']).read_bytes())
        assert saved_text(document) == [EDIT, '']
    else:
        document = home/'季度报告 #1.fodp'
        document.write_text(slides(), encoding='utf-8')
    env = dict(HOME=str(home), LANG='C.UTF-8', PATH='/usr/bin:/bin',
               DISPLAY=session['xwayland_display'], XAUTHORITY=session['xwayland_authority'],
               XDG_RUNTIME_DIR=session['runtime'], DBUS_SESSION_BUS_ADDRESS=session['dbus_address'])
    launcher = '/usr/bin/libreoffice'
    if report['gtk_program']:
        launcher = str(Path(report['gtk_program'])/'soffice')
        env.pop('DISPLAY')
        env.pop('XAUTHORITY')
        env.update(WAYLAND_DISPLAY=session['wayland_display'], GDK_BACKEND='wayland', SAL_USE_VCLPLUGIN='gtk3')
    command = [launcher, '-env:UserInstallation=' + (base/'office').as_uri()]
    if report['gtk_program']:
        command.append('-env:BRAND_BASE_DIR=' + Path(launcher).parents[1].as_uri())
    report['version'] = subprocess.check_output([*command, '--version'], env=env, text=True).strip()
    if report['edit_reopen']:
        subprocess.run([*command, '--headless', '--convert-to', 'odp', '--outdir', home, document],
                       env=env, cwd=home, check=True, timeout=30)
        document = document.with_suffix('.odp')
        assert saved_text(document) == ['', '']
        source = document
        before = source.read_bytes()
        try:
            run_editor(desk, base, home, report, env, command, document, original, edit=True)
        finally:
            if report['save_as']:
                report['original_unchanged'] = source.read_bytes() == before
        if report['save_as']:
            assert report['original_unchanged']
            document = home/COPY
        assert saved_text(document) == [EDIT, '']
    saved = document.read_bytes()
    run_editor(desk, base, home, report, env, command, document, original)
    assert document.read_bytes() == saved
    if report['save_as']:
        assert source.read_bytes() == before


def run_editor(desk, base, home, report, env, command, document, original, *, edit=False):
    session = desk.session
    with (base/'impress.log').open('ab') as log:
        process = subprocess.Popen([*command, '--norestore', '--nologo', document],
                                   env=env, cwd=home, stdout=log, stderr=log, start_new_session=True)
        try:
            def windows():
                result = [w for w in desk.state()['windows'] if w['mapped']]
                report['windows'] = [{k: w.get(k) for k in ('id', 'pid', 'active', 'backend', 'title',
                                                              'app_id', 'fullscreen', 'minimized', 'visible', 'width', 'height')} for w in result]
                return result

            def screenshot():
                return capture(session['display'], session['xauthority'], None, session['host_window'])

            backend = 'wayland' if report['gtk_program'] else 'x11'
            editor = wait(lambda: next((w for w in windows() if w['backend'] == backend
                                        and w['app_id'] == 'libreoffice-impress' and w['buffer']), None),
                          'Impress document window', 20)
            executable = Path(f"/proc/{editor['pid']}/exe").resolve(strict=True)
            assert executable == Path(report['gtk_program'] or '/usr/lib/libreoffice/program')/'soffice.bin'
            report['editor'] = dict(window=editor['id'], pid=editor['pid'], executable=str(executable),
                                    app_id=editor['app_id'], backend=editor['backend'])
            if not editor['active']:
                activate_window_menu(desk.control, desk.run, editor['id'], desk.send)
            if report['gtk_program'] and editor['height'] < 120:
                report.setdefault('initial_height', []).append(editor['height'])
                desk.send('mousemove', editor['x'] + editor['width']//2, editor['y'] + 16,
                          'click', 1, 'sleep', '.06', 'click', 1)
                wait(lambda: any(w['id'] == editor['id'] and w['height'] >= 400 and w['active']
                                 for w in windows()), 'expand the short GTK title bar')
            if edit:
                report['writer'] = report['editor']
                if report['gtk_program']:
                    # The GTK title bar initially owns focus. Click the red
                    # shape on the main slide before starting text entry.
                    color = tuple(bytes.fromhex(COLORS[0][1:]))
                    wait(lambda: screenshot().getpixel((500, 400)) == color, 'red shape is painted')
                    desk.send('mousemove', 500, 400, 'click', 1, 'sleep', '.08', 'click', 1, 'sleep', '.3')
                else:
                    desk.send('key', 'Escape', 'key', 'ctrl+a', 'key', 'F2')
                desk.send('type', '--clearmodifiers', '--', EDIT)
                if report['gtk_program']:
                    desk.send('sleep', '.3')
                    screenshot().save(base/'editing.png')
                desk.send('key', 'Escape')
                if report['save_as']:
                    target = home/COPY
                    assert not target.exists()

                    def restore_editor(action):
                        def settled():
                            current = windows()
                            if any(w['id'] == report['dialogs'][-1] for w in current):
                                return None
                            return next((w for w in current if w['id'] == editor['id']), None)

                        owner = wait(settled, 'Save As closes and returns to Impress')
                        report.setdefault('after_dialog', []).append(dict(action=action, window=owner))
                        if report['reactivate']:
                            activate_window_menu(desk.control, desk.run, editor['id'], desk.send)
                        wait(lambda: any(w['id'] == editor['id'] and w['active'] and w['visible'] for w in windows()),
                             'Impress is ready after ' + action)

                    def name_copy():
                        desk.send('key', 'ctrl+shift+S' if desk.remote else 'ctrl+shift+s')
                        dialog = wait(lambda: next((w for w in windows() if w['active'] and w['buffer']
                                                   and w['pid'] == editor['pid'] and w['id'] != editor['id']
                                                   and w['title'].lower() == ('save' if report['gtk_program'] else 'save as')), None),
                                      'Save As dialog receives focus')
                        report.setdefault('dialogs', []).append(dialog['id'])
                        if report['gtk_program']:
                            desk.send('sleep', '.4')
                        desk.send('key', 'ctrl+a')
                        desk.send('type', '--clearmodifiers', '--', target.name)

                    if report['cancel_save_as']:
                        name_copy()
                        desk.send('key', 'Escape')
                        restore_editor('Cancel')
                        assert not target.exists() and saved_text(document) == ['', '']
                        report['steps'].append(dict(action='Cancel', focused=editor['id']))
                    name_copy()
                    desk.send('key', 'Return')
                    action = 'Ctrl+Shift+S'
                else:
                    target = document
                    desk.send('key', 'ctrl+s')
                    action = 'Ctrl+S'
                wait(lambda: saved_text(target) == [EDIT, ''], action + ' saves text only on slide one')
                report['steps'].append(dict(action=action, name=target.name, pages=saved_text(target)))
                if report['save_as']:
                    assert target != document and saved_text(document) == ['', '']
                    restore_editor('Save')
            else:
                if report['edit_reopen']:
                    assert report['writer']['pid'] != editor['pid']
                if report['edit_reopen'] or report['reopen_copy']:
                    report['ink_pixels'] = [None, None]
                desk.send('key', 'Escape', 'key', 'F5')

                presenter = editor
                if report['gtk_program']:
                    presenter = wait(lambda: next((w for w in windows() if w['pid'] == editor['pid']
                                     and w['fullscreen'] and w['buffer'] and w['title'].startswith('Presenting:')), None),
                                     'native presentation window')
                    report['presenter'] = dict(id=presenter['id'], active=presenter['active'])
                    if not presenter['active'] and report['reactivate']:
                        activate_window_menu(desk.control, desk.run, presenter['id'], desk.send)

                # The X11 slideshow can cover the output while the editor
                # remains the focused managed window. Check the visible frame.
                def painted(index):
                    if not any(w['id'] == presenter['id'] and w['active'] for w in windows()):
                        return None
                    image = screenshot().convert('RGB')
                    if any(image.getpixel((image.width//2, y)) != (0, 0, 0)
                           for y in (5, image.height-5)):
                        return None
                    color = tuple(bytes.fromhex(COLORS[index][1:]))
                    if any(image.getpixel((image.width*x//10, image.height*y//10)) != color
                           for x in (3, 5, 7) for y in (3, 5, 7)):
                        return None
                    if 'ink_pixels' in report:
                        # Text is left aligned at the top of the colored rectangle.
                        region = image.crop((image.width//14, image.height//6,
                                             image.width//3, image.height//4))
                        ink = sum(region.convert('L').histogram()[:45])
                        if (index == 0 and ink < 100) or (index == 1 and ink != 0):
                            return None
                        report['ink_pixels'][index] = ink
                    return image

                for key, index in ((None, 0), ('Page_Down', 1), ('Page_Up', 0), ('End', 1), ('Home', 0)):
                    if key:
                        desk.send('key', key)
                    image = wait(lambda: painted(index), f'Impress paints slide {index+1}', 8)
                    report['steps'].append(dict(action=key or 'F5', slide=index+1))
                    if key in (None, 'Page_Down'):
                        image.save(base/f'slide-{index+1}.png')
                desk.send('key', 'Escape')
                wait(lambda: any(w['id'] == editor['id'] and w['active'] for w in windows())
                     and screenshot().getpixel((30, 5)) != (0, 0, 0),
                     'Escape restores the editor')
                report['steps'].append(dict(action='Escape', focused=editor['id']))
            desk.send('key', 'ctrl+q')
            wait(lambda: any(w['id'] == original['id'] and w['active'] for w in windows()),
                 'Closing Impress restores Files focus')
            report['steps'].append(dict(action='Ctrl+Q', focused=original['id']))
            process.wait(timeout=10)
            assert process.returncode == 0
        except Exception:
            screenshot().save(base/'failure.png')
            raise
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--reopen-copy', type=Path, metavar='RUN',
                        help='independently present a byte copy of review copy.odp from a prior verification run')
    parser.add_argument('--reactivate', action='store_true',
                        help='activate the editor after Save As and any unfocused GTK presenter via the Dock')
    parser.add_argument('--gtk-program', type=Path, help='use a private distribution LibreOffice program directory with the matching GTK3 package')
    parser.add_argument('--cancel-save-as', action='store_true',
                        help='cancel the first Save As dialog and retry from the same editor')
    parser.add_argument('--save-as', action='store_true',
                        help='save edits to a new ODP and reopen it while preserving the original bytes')
    parser.add_argument('--edit-reopen', action='store_true',
                        help='edit an ODP shape, save, close and present in a new Impress process')
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    if args.cancel_save_as or args.reactivate:
        args.save_as = True
    if args.save_as:
        args.edit_reopen = True
    root = ROOT/'.local/verification'
    copy = None
    if args.reopen_copy:
        if args.edit_reopen:
            parser.error('--reopen-copy is a separate read-only verification')
        copy = (args.reopen_copy/'home'/COPY).resolve(strict=True)
        if not copy.is_relative_to(root) or not copy.parent.parent.name.startswith('impress-slides-'):
            parser.error('expected an Impress verification run')
    root.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='impress-slides-', dir=root))
    print(base, flush=True)
    home, run = base/'home', base/'session'
    home.mkdir()
    report = dict(passed=False, gtk_program=str(args.gtk_program.resolve()) if args.gtk_program else None,
                  remote=args.remote_input, edit_reopen=args.edit_reopen, save_as=args.save_as,
                  cancel_save_as=args.cancel_save_as, reactivate=args.reactivate,
                  reopen_copy=str(copy) if copy else None, steps=[])
    try:
        with SESSION.launch(run, home, base/'profile', remote=args.remote_input, demo=False,
                            extra_args=('--profile', 'release', '--with-xwayland')) as (_, session), \
                ControlClient(session['runtime']) as control:
            remote = RemoteInput(session, run, control) if args.remote_input else None
            try:
                exercise(SESSION.Desktop(run, session, control, remote), base, home, report)
            finally:
                if remote:
                    remote.close(control)
        report['passed'] = True
    finally:
        (base/'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')


if __name__ == '__main__':
    main()
