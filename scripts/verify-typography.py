#!/usr/bin/env python3
"""Real worker-launched text, glyph fallback and grapheme selection checks."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import time
import traceback

from application_model import install_fixture_entry
from capture import capture
from control_client import ControlClient
from desktop_catalog import read_entry
from validation import wait
from validation_remote import RemoteInput, _transport

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--editing', action='store_true')
    args = parser.parse_args()
    run = ROOT / '.local/verification' / f'typography-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    sources = [Path(__file__), ROOT/'dependencies/fonts/source.json', ROOT/'ui/tokens.json',
        *[ROOT/'scripts'/name for name in ('font_profile.py', 'typography.py', 'appearance.py',
          'bootstrap-fonts.py', 'run-session.py', 'qt_runtime.py', 'validation_remote.py',
          'application_model.py', 'application_service.py', 'desktop_catalog.py', 'capture.py')],
        *[ROOT/'tests/clients'/name for name in ('typography_probe.py', 'typography_probe.qml', 'typography_editing.qml', 'qt_bootstrap.py')]]
    digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
    result = dict(scope='native Qt text fixture via original Launcher/worker and real input',
        input_mode='RFB' if args.remote_input else 'Native XTEST', gpu_validation=False, checks=[],
        editing=args.editing,
        references=_transport.reference_processes(), sources={str(p.relative_to(ROOT)): digest(p) for p in sources})
    process = session = remote = app_pid = None
    def read(name):
        path = run / name
        return json.loads(path.read_text()) if path.exists() else {}
    def record(name, **values):
        result['checks'].append(dict(name=name, passed=True, **values))
        print(name, flush=True)
    try:
        flags = ['--with-remote'] if args.remote_input else ['--max-output-size', '3200x2400']
        process = subprocess.Popen([str(ROOT/'scripts/run-session.sh'), '--with-demo', *flags,
            '--output-dir', str(run)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        def ready():
            if process.poll() is not None:
                raise RuntimeError(process.communicate())
            return read('session.json')
        session = wait(ready, 'owned session ready', 40)
        result['core'], result['qt'] = session['compositor_build'], session['qt_build']
        with ControlClient(session['runtime']) as control:
            def state(): return control.state()['state']
            if args.remote_input:
                remote = RemoteInput(session, run, control)
            def ev(*values):
                with (run/'input.jsonl').open('a') as log:
                    log.write(json.dumps(dict(time_ns=time.monotonic_ns(), arguments=values))+'\n')
                if remote:
                    remote.input(*values)
                else:
                    subprocess.run(['xdotool', *map(str, values)], check=True, capture_output=True,
                        env=dict(os.environ, DISPLAY=session['display'], XAUTHORITY=session['xauthority']))
            if not remote:
                ev('windowfocus', '--sync', session['host_window'])
                wait(lambda: control.request('metrics')['native_host_keys']['focused'], 'actual host focus')
            argv = read_entry('org.luma.Settings.desktop', run/'data/applications/org.luma.Settings.desktop', os.environ).argv(os.environ)
            argv[argv.index(str(ROOT/'settings/main.py'))] = str(ROOT/'tests/clients/typography_probe.py')
            argv.insert(1, 'LUMA_TYPOGRAPHY_STATE='+str(run/'typography.json'))
            if args.editing:
                argv.append('--editing')
            install_fixture_entry(run/'data', 'org.luma.TypographyProbe.desktop', 'Typography Probe', argv,
                                  visible=True, app_ids=['org.luma.TypographyProbe'])
            wait(lambda: read('shell-state.json').get('application_service_ready') and
                read('shell-state.json').get('switcher_ui', {}).get('buttons', {}).get('launcher'), 'actual Launcher ready')
            root = wait(lambda: next((w for w in state()['windows'] if w['role']=='shell' and w['mapped'] and w['buffer']), None), 'actual Dock surface')
            button = read('shell-state.json')['switcher_ui']['buttons']['launcher']
            ev('mousemove', round(root['x']+button['x']+button['width']/2),
                round(root['y']+button['y']+button['height']/2), 'click', 1)
            wait(lambda: read('shell-state.json').get('catalog_popup_visible'), 'actual Launcher opens')
            ev('type', '--clearmodifiers', 'Typography Probe')
            wait(lambda: len(read('shell-state.json').get('filtered_catalog', [])) == 1, 'unique fixture catalog result')
            ev('key', 'Return')
            def window():
                return next((w for w in state()['windows'] if w['app_id']=='org.luma.TypographyProbe' and w['mapped'] and w['buffer']), None)
            original = wait(window, 'real typography window')
            app_pid = original['pid']
            result['original_window'] = original
            wait(lambda: any(a['id']==window()['application'] and a['identity_source']=='session_launch'
                and a['desktop_id']=='org.luma.TypographyProbe.desktop' for a in state()['applications']), 'original worker claim')
            text = wait(lambda: read('typography.json'), 'actual text layout and QML observations')
            assert text['typography']['status'] == 'ready', text['typography']
            assert text['typography']['profile']['directory'] == session['font_profile']
            for layout in text['layouts']:
                assert all(run['glyphs'] and 0 not in run['glyphs'] for case in layout['cases'] for run in case['runs']), layout
                assert all(run['head_sha256']==text['emoji_head_sha256'] for case in layout['cases']
                           for run in case['runs'] if run['family']=='Noto Color Emoji'), layout
                if layout['role'] == 'code':
                    widths = layout['advances']
                    assert widths['M']==widths['0'] and abs(widths['中']-2*widths['M']) <= 1/32, layout
                    assert layout['family'] == 'Noto Sans Mono CJK SC'
                else:
                    assert layout['family'] == 'Inter Variable'
                    assert layout['weight']=={'regular':400, 'semibold':600, 'bold':700,
                        'italic':400, 'bold-italic':700}[layout['style']], layout
                    assert layout['italic']==('italic' in layout['style']), layout
            record('locked application fonts shape all mixed samples at 14/18/28 px without missing glyphs; code CJK uses two columns')
            for role in ('ui', 'editor', 'code'):
                styles = {item['style']: item for item in text['layouts'] if item['role']==role and item['size']==18}
                assert styles['semibold']['ink'] > styles['regular']['ink'], (role, styles)
                if role == 'code':
                    # The pinned static Mono CJK profile has 400 and 700;
                    # a requested 600 may resolve to its nearest bold face.
                    assert styles['bold']['ink'] >= styles['semibold']['ink'], (role, styles)
                else:
                    assert styles['bold']['ink'] > styles['semibold']['ink'], (role, styles)
                assert styles['italic']['raster_sha256'] != styles['regular']['raster_sha256']
                assert styles['bold-italic']['raster_sha256'] != styles['bold']['raster_sha256']
            record('semibold and bold increase actual raster ink; italic and bold-italic produce distinct glyph rasters')
            result['initial_text'] = text
            scales = (1, 1.25, 1.5, 2) if remote else (1,)
            for scale in scales:
                if remote:
                    remote.configure_output(1280, 800, scale)
                    wait(lambda: state()['outputs'][0]['scale']==scale and not window()['layout_pending'], 'actual output commit')
                    wait(lambda: read('typography.json')['ui']['scale']==scale, 'actual client DPR')
                ui = read('typography.json')['ui']
                w = window()
                assert w['id']==original['id'] and w['pid']==app_pid
                time.sleep(.15)
                shot = capture(session['display'], session['xauthority'], run/f'text-{scale}.png', session['host_window'])
                box = ui['emoji']
                x, y = w['x']-w['geometry_offset']['x']+box['x'], w['y']-w['geometry_offset']['y']+box['y']
                crop = shot.crop((round(x*scale), round(y*scale), round((x+box['width'])*scale), round((y+box['height'])*scale))).convert('RGB')
                colored = sum(max(p)-min(p)>40 for p in crop.getdata())
                assert colored > 200*scale*scale, colored
                record('actual same client renders colored emoji at output scale '+str(scale), colored_pixels=colored)
                # Real keyboard selection traverses UTF-16 grapheme boundaries.
                box = ui['editor']
                ev('mousemove', round((w['x']-w['geometry_offset']['x']+box['x']+40)*scale),
                    round((w['y']-w['geometry_offset']['y']+box['y']+15)*scale), 'click', 1)
                wait(lambda: read('typography.json')['ui']['focused'], 'original text editor focus')
                ev('key', 'End')
                wait(lambda: read('typography.json')['ui']['cursor']==10, 'actual UTF-16 document end')
                for expected in ('中', '👩🏽‍💻中', 'a\u0301👩🏽‍💻中'):
                    ev('keydown', 'Shift_L', 'key', 'Left', 'keyup', 'Shift_L')
                    wait(lambda: read('typography.json')['ui']['selected']==expected, 'actual grapheme selection '+expected)
                    result.setdefault('selections', []).append(dict(scale=scale, expected=expected,
                        ui=read('typography.json')['ui'], window=window()))
                capture(session['display'], session['xauthority'], run/f'selection-{scale}.png', session['host_window'])
                ev('key', 'End')
                record('real Shift+Left selects Han, whole ZWJ emoji and combining cluster at scale '+str(scale))
            ev('key', 'ctrl+a');ev('type', '--clearmodifiers', 'still-editable')
            wait(lambda: read('typography.json')['ui']['text']=='still-editable', 'real replacement input')
            result['final_text'] = read('typography.json')
            record('original sample remains editable after selection and output changes')
            if args.editing:
                scale = state()['outputs'][0]['scale']
                def editor(name): return read('typography.json')['ui']['editors'][name]
                def focus(name):
                    w, box = window(), editor(name)
                    if name == 'wrapped':
                        box = read('typography.json')['ui']['viewport']
                    ev('mousemove', round((w['x']-w['geometry_offset']['x']+box['x']+30)*scale),
                        round((w['y']-w['geometry_offset']['y']+box['y']+15)*scale), 'click', 1)
                    wait(lambda: editor(name)['focused'], 'actual '+name+' editor focus')
                for name, initial, right_to_left in [('rtl', 'العربية שלום 123', True),
                        ('mixed', 'ABC العربية 123 שלום XYZ', False)]:
                    focus(name)
                    assert editor(name)['text']==initial and editor(name)['rtl']==right_to_left
                    assert editor(name)['alignment']==(2 if right_to_left else 1), editor(name)
                    ev('key', 'ctrl+Home')
                    wait(lambda: editor(name)['cursor']==0, 'actual document start')
                    direction = 'Left' if right_to_left else 'Right'
                    selected = initial[0]
                    ev('keydown', 'Shift_L', 'key', direction, 'keyup', 'Shift_L')
                    wait(lambda: editor(name)['selected']==selected, 'direction-aware first character selection')
                    result.setdefault('direction_selections', []).append(dict(name=name, ui=editor(name), window=window()))
                    capture(session['display'], session['xauthority'], run/(name+'-selection.png'), session['host_window'])
                    ev('key', 'ctrl+Home');ev('key', 'ctrl+shift+End')
                    wait(lambda: editor(name)['selected']==initial, 'cross-direction full document selection')
                    ev('type', '--clearmodifiers', 'replacement')
                    wait(lambda: editor(name)['text']=='replacement' and not editor(name)['rtl'], 'real Latin replacement changes natural direction')
                    ev('key', 'ctrl+z')
                    wait(lambda: editor(name)['text']==initial and editor(name)['rtl']==right_to_left, 'undo restores original direction and content')
                    # Match the browser's shifted DOM key ("Z" -> XK_Z),
                    # rather than asking RFB for lowercase z under Shift.
                    ev('key', 'ctrl+shift+Z')
                    wait(lambda: editor(name)['text']=='replacement', 'redo restores actual replacement')
                    ev('key', 'ctrl+z')
                    wait(lambda: editor(name)['text']==initial, 'final undo restores original paragraph')
                    record('real '+name+' paragraph alignment, visual selection, replacement and undo/redo preserve the original text')
                focus('wrapped')
                original_document = editor('wrapped')['text']
                assert editor('wrapped')['lineCount'] > 10 and editor('wrapped')['contentWidth'] <= editor('wrapped')['width'], editor('wrapped')
                ev('key', 'ctrl+End')
                wait(lambda: editor('wrapped')['cursor']==len(original_document), 'long document end')
                def cursor_visible():
                    ui = read('typography.json')['ui']
                    box, view = ui['editors']['wrapped'], ui['viewport']
                    y = box['y'] + box['cursorRectangle']['y']
                    return view['y']-1 <= y and y+box['cursorRectangle']['height'] <= view['y']+view['height']+1
                wait(cursor_visible, 'end cursor follows actual scrolling viewport')
                result['wrapped_end'] = read('typography.json')['ui']
                capture(session['display'], session['xauthority'], run/'wrapped-end.png', session['host_window'])
                ev('type', '--clearmodifiers', '--', '-tail')
                wait(lambda: editor('wrapped')['text']==original_document+'-tail', 'actual long document edit')
                ev('key', 'ctrl+z')
                wait(lambda: editor('wrapped')['text']==original_document, 'long document undo')
                ev('key', 'ctrl+Home')
                wait(lambda: editor('wrapped')['cursor']==0 and cursor_visible(), 'start cursor follows original viewport')
                result['wrapped_start'] = read('typography.json')['ui']
                record('wrapped mixed text and long unbroken word fit the real viewport; document end/start and undo remain usable')
            result['passed'] = True
    except BaseException:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
        if session:
            capture(session['display'], session['xauthority'], run/'failure.png', session['host_window'])
    finally:
        if remote and remote.socket:
            with ControlClient(session['runtime']) as control:
                result['remote_terminal'] = remote.close(control)
        if process:
            if process.poll() is None:
                os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
            stdout, stderr = process.communicate(timeout=25)
            run.mkdir(parents=True, exist_ok=True)
            (run/'launcher.log').write_bytes(stdout+stderr)
            result['supervisor_exit'] = process.returncode
        if session:
            latest = read('session.json')
            pids = [v for k,v in latest.items() if k.endswith('_pid') and type(v) is int] + latest.get('remote_pids', []) + ([app_pid] if app_pid else [])
            n = session['display'][1:].split('.')[0]
            port_closed = True
            if session.get('remote'):
                with socket.socket() as probe:
                    port_closed = probe.connect_ex(('127.0.0.1', session['remote']['port'])) != 0
            result['cleanup'] = process.returncode==0 and not Path(session['runtime']).exists() and all(
                not Path('/proc', str(pid)).exists() for pid in pids) and port_closed and not Path('/tmp/.X11-unix/X'+n).exists() and not Path('/tmp/.X'+n+'-lock').exists()
        result['references_after'] = {pid: _transport.identity(int(pid)) for pid in result['references']}
        result['references_unchanged'] = all(result['references_after'][pid] and result['references_after'][pid]['start_ticks']==before['start_ticks'] for pid,before in result['references'].items())
        result['sources_unchanged'] = all(digest(p)==result['sources'][str(p.relative_to(ROOT))] for p in sources)
        result['passed'] = result.get('passed', False) and result.get('cleanup', False) and result['references_unchanged'] and result['sources_unchanged']
        run.mkdir(parents=True, exist_ok=True)
        (run/'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False)+'\n')
        print(run, flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
