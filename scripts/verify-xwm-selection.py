#!/usr/bin/env python3
"""Private X11/native selection transfers, fault isolation and byte-exact INCR."""
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import threading
import time
import traceback

from control_client import ControlClient
from selection_fixture import SelectionFixture, build_client
from validation import wait
from validation_dock import activate_window_menu
from x11_selection_client import X11Selection

ROOT = Path(__file__).resolve().parents[1]


def main():
    run = ROOT/'.local/verification'/f"xwm-selection-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    build = ROOT/'.local'/('build-'+run.name); build.mkdir()
    result = {'scope': 'private XWayland/Wayland clipboard, real protocol bytes and paused peer isolation', 'checks': []}
    paths = [Path(__file__), ROOT/'scripts/x11_selection_client.py', ROOT/'scripts/x11_test_client.py',
        ROOT/'scripts/selection_fixture.py', ROOT/'scripts/validation_dock.py', ROOT/'tests/clients/selection_protocol.c',
        ROOT/'scripts/run-session.py', ROOT/'scripts/application_service.py', ROOT/'scripts/application_process.py', ROOT/'scripts/application_model.py',
        ROOT/'scripts/desktop_catalog.py', ROOT/'shell/main.py', ROOT/'shell/Shell.qml',
        ROOT/'dependencies/smithay/source.json', *sorted((ROOT/'dependencies/smithay').glob('*.patch')),
        *sorted((ROOT/'crates/luma-compositor/src').rglob('*.rs'))]
    hashes = lambda: {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    result['source_sha256'] = hashes()
    session = process = raw = fixture = None
    try:
        binary = build_client(build)
        result['client_sha256'] = hashlib.sha256(Path(binary).read_bytes()).hexdigest()
        process = subprocess.Popen([str(ROOT/'scripts/run-session.sh'), '--with-demo', '--with-x11',
            '--output-dir', str(run)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        def ready():
            if process.poll() is not None: raise RuntimeError(process.communicate())
            return (run/'session.json').exists()
        wait(ready, 'session', 40); session = json.loads((run/'session.json').read_text())
        result['compositor_build'] = session['compositor_build']
        def ev(*args):
            subprocess.run(['xdotool', *map(str, args)], env=dict(os.environ, DISPLAY=session['display'],
                XAUTHORITY=session['xauthority']), check=True, capture_output=True)
        def record(name, **values):
            result['checks'].append(dict(name=name, passed=True, **values)); print(name, flush=True)
        with ControlClient(session['runtime']) as control:
            def windows(): return control.state()['state']['windows']
            def window(title): return next((w for w in windows() if w['title']==title and w['mapped'] and w['buffer']), None)
            x11 = wait(lambda: window('Luma X11 Probe'), 'X11 mapped')
            notes = wait(lambda: window('Luma Notes'), 'Notes mapped')
            ev('search', '--name', '^Luma Desktop$', 'windowfocus', '--sync')
            raw = X11Selection(session['xwayland_display'], session['xwayland_authority'])
            owner = raw.create('Selection owner A'); owner2 = raw.create('Selection owner B')
            fixture = SelectionFixture(binary, session, run)
            native = wait(lambda: window('Luma Selection Probe'), 'native clipboard receiver')
            wait(lambda: (run/'shell-state.json').is_file(), 'Shell has published its Dock state')
            def activate(w):
                activate_window_menu(control, run, w['id'], ev)
            def request(target, owner_id=None):
                owner_id = raw.owner() if owner_id is None else owner_id
                return wait(lambda: raw.take(30, lambda e: e.target==raw.atom(target)
                    and e.selection==raw.atom('CLIPBOARD') and e.property==raw.atom('_WL_SELECTION')
                    and e.owner==owner_id), 'XWM selection request '+target)
            def announce(mime, owner_id=owner):
                activate(x11)
                generation = control.request('metrics')['clipboard_generation']
                raw.own(owner_id); req = request('TARGETS', owner_id); raw.targets(req, [mime])
                wait(lambda: control.request('metrics')['clipboard_generation']>generation, 'X11 offer published')
                activate(native)
                expected_mime = 'text/plain;charset=utf-8' if mime=='UTF8_STRING' else mime
                wait(lambda: expected_mime in fixture.state()['mimes'], 'native MIME offer')
                # A toolkit can probe a text offer before the byte fixture
                # issues its own receive. Finish those earlier conversions.
                fixture.command('sync')
                raw.sync()
                while older := raw.take(30, lambda e: e.owner==owner_id
                        and e.selection==raw.atom('CLIPBOARD') and e.target!=raw.atom('TARGETS')):
                    raw.notify(older, success=False)
                return req
            expected_notes = ''
            def isolated(label, queue):
                nonlocal expected_notes
                activate(notes)
                ev('mousemove', notes['x']+100, notes['y']+180, 'click', 1, 'key', 'ctrl+End')
                core, server = session['compositor_pid'], session['xwayland_pid']
                def stopped(pid): return Path('/proc', str(pid), 'stat').read_text().rsplit(') ', 1)[1].split()[0]=='T'
                os.kill(core, signal.SIGSTOP); wait(lambda: stopped(core), 'core stopped')
                queue(); os.kill(server, signal.SIGSTOP); wait(lambda: stopped(server), 'XWayland stopped')
                os.kill(core, signal.SIGCONT); time.sleep(.1)
                resumed = threading.Event()
                def resume(): resumed.set(); os.kill(server, signal.SIGCONT)
                timer = threading.Timer(1.2, resume); timer.start()
                try:
                    start = time.monotonic(); control.state(); seconds = time.monotonic()-start
                    check = dict(name=label+' control', seconds=seconds, still_stopped=stopped(server), safety_timer_fired=resumed.is_set())
                    check['passed'] = seconds<.3 and check['still_stopped'] and not check['safety_timer_fired']
                    result['checks'].append(check); assert check['passed'], check
                    ev('type', '--clearmodifiers', 'x'); expected_notes += 'x'
                    wait(lambda: (run/'input.txt').exists() and (run/'input.txt').read_text()==expected_notes, 'native input while X server stopped', .5)
                    assert stopped(server) and not resumed.is_set()
                    record(label+' real native input with server still stopped')
                finally:
                    os.kill(server, signal.SIGCONT); timer.cancel(); timer.join()
            activate(x11); raw.own(owner); first = request('TARGETS', owner)
            isolated('TARGETS SelectionNotify', lambda: raw.targets(first, ['application/x-luma-selection']))

            mime = 'application/x-luma-selection'
            payload = bytes(range(256))*513 + b'\x00Luma\xff-tail'
            announce(mime)
            destination = run/'small.bin'; fixture.command(f'receive {mime} {destination} 0')
            transfer = request(mime)
            small = b'\x00binary\xffcustom-mime\n'
            isolated('data SelectionNotify', lambda: raw.data(transfer, small))
            wait(lambda: fixture.state()['receive']['eof'], 'native small transfer EOF')
            assert destination.read_bytes()==small
            record('custom MIME X11 to native data exact after paused-server recovery', bytes=len(small), sha256=hashlib.sha256(small).hexdigest())

            # A conforming owner cannot send a second INCR chunk until the
            # first has actually drained into the native receiver's pipe.
            announce(mime)
            destination = run/'incr.bin'; fixture.command(f'receive {mime} {destination} 1')
            capacity = fixture.state()['receive']['pipe_capacity']
            assert 0 < capacity <= 1024*1024
            chunk_size = max(65536, capacity*2)
            payload = bytes(range(256))*(chunk_size*2//256+1)+b'\x00Luma\xff-tail'
            transfer = request(mime); raw.start_incr(transfer, len(payload))
            wait(lambda: raw.deleted(transfer), 'INCR header consumed')
            chunk = payload[:chunk_size]
            isolated('INCR PropertyNotify', lambda: raw.change(transfer.requestor, transfer.property, transfer.target, chunk))
            time.sleep(.2)
            assert not raw.deleted(transfer), 'INCR data was acknowledged before the paused consumer read it'
            assert fixture.state()['receive']['bytes']==0
            record('paused native reader applies backpressure before the next X11 INCR chunk', chunk_bytes=len(chunk), pipe_capacity=capacity)
            fixture.command('read')
            for offset in range(chunk_size, len(payload), chunk_size):
                wait(lambda: raw.deleted(transfer), 'previous INCR chunk consumed')
                raw.change(transfer.requestor, transfer.property, transfer.target, payload[offset:offset+chunk_size])
            wait(lambda: raw.deleted(transfer), 'last INCR chunk consumed')
            raw.change(transfer.requestor, transfer.property, transfer.target, b'')
            wait(lambda: fixture.state()['receive']['eof'], 'INCR EOF')
            assert destination.read_bytes()==payload
            record('multi-chunk X11 INCR resumes without header bytes, loss or duplication', bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest())

            activate(x11); raw.own(owner); stale = request('TARGETS', owner)
            generation = control.request('metrics')['clipboard_generation']
            raw.own(owner2); fresh = request('TARGETS', owner2)
            mime_b = 'application/x-luma-new-owner'; raw.targets(fresh, [mime_b])
            wait(lambda: control.request('metrics')['clipboard_generation']>generation, 'new owner offer')
            raw.targets(stale, ['application/x-luma-stale-owner'])
            # Observe a later XWM metadata event in its main loop, not a sleep.
            raw.x.XStoreName(raw.display, x11['x11_id'], b'Owner generation barrier'); raw.sync()
            # GTK owns _NET_WM_NAME, so use an explicit UTF-8 property barrier.
            raw.change(x11['x11_id'], raw.atom('_NET_WM_NAME'), raw.atom('UTF8_STRING'), b'Owner generation barrier')
            wait(lambda: window('Owner generation barrier'), 'late reply event barrier')
            activate(native); wait(lambda: mime_b in fixture.state()['mimes'], 'new owner remains advertised')
            assert 'application/x-luma-stale-owner' not in fixture.state()['mimes']
            record('late TARGETS response cannot replace a newer owner offer', stale_requestor=stale.requestor, current_requestor=fresh.requestor)

            activate(x11); raw.own(owner2); stale = request('TARGETS', owner2)
            generation = control.request('metrics')['clipboard_generation']
            raw.own(owner2); fresh = request('TARGETS', owner2)
            assert stale.requestor != fresh.requestor
            mime_b = 'application/x-luma-same-owner-new-offer'; raw.targets(fresh, [mime_b])
            wait(lambda: control.request('metrics')['clipboard_generation']>generation, 'same owner new offer')
            raw.targets(stale, ['application/x-luma-same-owner-old-offer'])
            raw.change(x11['x11_id'], raw.atom('_NET_WM_NAME'), raw.atom('UTF8_STRING'), b'Same owner generation barrier')
            wait(lambda: window('Same owner generation barrier'), 'same owner late reply event barrier')
            activate(native); wait(lambda: mime_b in fixture.state()['mimes'], 'same owner current offer preserved')
            assert 'application/x-luma-same-owner-old-offer' not in fixture.state()['mimes']
            record('late TARGETS from the same owner cannot replace its newer offer', stale_requestor=stale.requestor, current_requestor=fresh.requestor)

            # A real input serial publishes a native source; its data is larger
            # than the proxy INCR threshold and contains non-text bytes.
            source = run/'source.bin'; source.write_bytes(payload*4)
            activate(native); ev('key', 'a'); wait(lambda: fixture.state()['input_serial']>0, 'native input serial')
            generation = control.request('metrics')['clipboard_generation']
            fixture.command(f'offer {mime} {source}')
            wait(lambda: control.request('metrics')['clipboard_generation']>generation and raw.owner()!=owner2, 'native clipboard owner')
            requester = raw.create('Selection requestor')
            isolated('TARGETS SelectionRequest', lambda: raw.convert(requester, 'TARGETS'))
            wait(lambda: raw.take(31, lambda e: e.requestor==requester and e.target==raw.atom('TARGETS')), 'denied unfocused TARGETS response')
            isolated('custom SelectionRequest', lambda: raw.convert(requester, mime))
            wait(lambda: raw.take(31, lambda e: e.requestor==requester and e.target==raw.atom(mime)), 'denied unfocused custom response')
            activate(x11)
            raw.convert(requester, 'TARGETS')
            offered = wait(lambda: raw.take(31, lambda e: e.requestor==requester and e.target==raw.atom('TARGETS')), 'native TARGETS response')
            assert offered.property
            type_, format_, targets = raw.property_value(requester, offered.property)
            assert type_==4 and format_==32 and raw.atom(mime) in targets
            raw.delete(requester, offered.property)
            raw.convert(requester, mime)
            response = wait(lambda: raw.take(31, lambda e: e.requestor==requester and e.target==raw.atom(mime)), 'native transfer response')
            assert response.property
            type_, format_, value = raw.property_value(requester, response.property)
            assert type_==raw.atom('INCR') and format_==32, (type_, format_, value)
            raw.collect(); raw.events = [e for e in raw.events if not(e.type==28 and e.property.window==requester)]
            wait(lambda: fixture.state()['send']['blocked'], 'native writer receives X11 backpressure')
            sent = fixture.state()['send']['bytes']; time.sleep(.2)
            assert fixture.state()['send']['bytes']==sent and sent < source.stat().st_size
            record('X11 requestor withholding INCR acknowledgement backpressures native source', source_bytes=source.stat().st_size, sent_bytes=sent)
            raw.delete(requester, response.property)
            output = bytearray()
            while True:
                wait(lambda: raw.take(28, lambda e: e.window==requester and e.atom==response.property and e.state==0), 'native INCR chunk')
                type_, format_, value = raw.property_value(requester, response.property)
                assert type_==raw.atom(mime) and format_==8
                raw.delete(requester, response.property)
                if not value: break
                output.extend(value)
                assert len(output)<=source.stat().st_size
            assert bytes(output)==source.read_bytes()
            record('native custom MIME TARGETS and large INCR transfer arrive byte-exact at X11', bytes=len(output), sha256=hashlib.sha256(output).hexdigest())

            # Reuse the original requestor and its property. A completed
            # transfer must not send another (failure) SelectionNotify.
            short = run / 'short-source.bin'
            for value in (b'first native selection', b'next native selection'):
                short.write_bytes(value)
                activate(native)
                serial = fixture.state()['input_serial']
                ev('key', 'a')
                wait(lambda: fixture.state()['input_serial'] != serial, 'fresh native input serial')
                generation = control.request('metrics')['clipboard_generation']
                fixture.command('offer', mime, short)
                wait(lambda: control.request('metrics')['clipboard_generation'] > generation, 'fresh native offer')
                activate(x11)
                raw.convert(requester, mime)
                response = wait(lambda: raw.take(31, lambda e: e.requestor == requester
                                    and e.target == raw.atom(mime)), 'notification for the current selection')
                assert response.property == raw.atom('_LUMA_TEST_SELECTION'), 'stale selection failure'
                assert raw.property_value(requester, response.property) == (raw.atom(mime), 8, value)
                raw.delete(requester, response.property)
            record('consecutive completed selections reuse the same X11 property without stale failures')

            announce('UTF8_STRING')
            fixture.command(f'receive text/plain;charset=utf-8 {run/"failed.bin"} 0')
            transfer = request('UTF8_STRING'); raw.notify(transfer, success=False)
            wait(lambda: fixture.state()['receive']['eof'], 'property=None closes native receive pipe')
            assert (run/'failed.bin').read_bytes()==b''
            record('failed conversion with property=None terminates the native receiver')

            activate(x11); raw.own(owner)
            generation = control.request('metrics')['clipboard_generation']
            excessive = request('TARGETS', owner)
            raw.targets(excessive, [f'application/x-luma-target-{i}' for i in range(257)])
            wait(lambda: control.request('metrics')['clipboard_generation']>generation, 'oversized TARGETS processed')
            activate(native); fixture.command('sync')
            assert fixture.state()['mimes']==[], fixture.state()['mimes']
            record('257 TARGETS are rejected as a whole instead of advertising a truncated list', targets=257, limit=256)

            announce(mime)
            destination = run/'oversized.bin'; fixture.command(f'receive {mime} {destination} 0')
            transfer = request(mime)
            raw.data(transfer, b'z'*(4*1024*1024+1))
            wait(lambda: fixture.state()['receive']['eof'], 'oversized property closes the native pipe')
            assert destination.read_bytes()==b''
            record('over-4-MiB property aborts the transfer without delivering truncated bytes', bytes=4*1024*1024+1, limit=4*1024*1024)

            announce(mime)
            destination = run/'after-limit.bin'; fixture.command(f'receive {mime} {destination} 0')
            raw.data(request(mime), small)
            wait(lambda: fixture.state()['receive']['eof'], 'normal transfer after limits')
            assert destination.read_bytes()==small
            record('a fresh offer transfers exact data after both limit rejections', bytes=len(small))

            # A SelectionNotify is a one-shot response for an exact target.
            # Repeating it must not bypass the pending INCR/data buffer bounds.
            announce(mime)
            destination = run/'duplicate-notify.bin'; fixture.command(f'receive {mime} {destination} 1')
            capacity = fixture.state()['receive']['pipe_capacity']
            transfer = request(mime)
            raw.x.XSelectInput(raw.display, transfer.requestor, 1 << 22); raw.sync()
            initial = b'A'*max(65536, capacity*2)
            raw.data(transfer, initial)
            wait(lambda: raw.deleted(transfer), 'first non-INCR SelectionNotify accepted')
            raw.data(transfer, b'B'*65536)
            raw.change(x11['x11_id'], raw.atom('_NET_WM_NAME'), raw.atom('UTF8_STRING'), b'Duplicate notify barrier')
            wait(lambda: window('Duplicate notify barrier'), 'duplicate reply processed')
            fixture.command('read'); wait(lambda: fixture.state()['receive']['eof'], 'duplicate reply closes native pipe')
            received = destination.read_bytes()
            assert len(received)<=len(initial) and received==initial[:len(received)]
            record('duplicate SelectionNotify aborts without appending a second reply', delivered_prefix_bytes=len(received))

            for target in ('UTF8_STRING', 'TARGETS'):
                announce(mime)
                destination = run/f'wrong-target-{target}.bin'; fixture.command(f'receive {mime} {destination} 0')
                transfer = request(mime); transfer.target = raw.atom(target)
                raw.data(transfer, b'wrong-target')
                wait(lambda: fixture.state()['receive']['eof'], 'wrong-target reply closes native pipe')
                assert destination.read_bytes()==b''
                record('SelectionNotify target '+target+' cannot substitute for the actual conversion target')

            announce(mime)
            destination = run/'wrong-property.bin'; fixture.command(f'receive {mime} {destination} 0')
            transfer = request(mime); transfer.property = raw.atom('_LUMA_WRONG_PROPERTY')
            raw.data(transfer, b'wrong-property')
            wait(lambda: fixture.state()['receive']['eof'], 'wrong-property reply closes native pipe')
            assert destination.read_bytes()==b''
            record('SelectionNotify property must match the actual conversion request')
            result['x11_errors'] = raw.errors
            result['passed'] = all(c['passed'] for c in result['checks'])
    except Exception as error:
        result.update(passed=False, error=str(error), traceback=traceback.format_exc())
        if fixture:
            result['native_failure'] = fixture.state()
        if session:
            with ControlClient(session['runtime']) as diagnostic:
                result['failure_metrics'] = diagnostic.request('metrics')
        if raw:
            result['failure_owner'] = raw.owner()
    finally:
        if session:
            for key in ['compositor_pid', 'xwayland_pid']:
                try: os.kill(session[key], signal.SIGCONT)
                except ProcessLookupError: pass
        if fixture:
            result['fixture_exit_code'] = fixture.close()
            result['fixture_pid'] = fixture.process.pid
        if raw: raw.close()
        if process:
            if process.poll() is None: os.kill(session['session_pid'] if session else process.pid, signal.SIGTERM)
            process.communicate(timeout=30)
        if session:
            pids = [v for k,v in session.items() if k.endswith('_pid') and isinstance(v,int)]
            result['cleanup'] = not Path(session['runtime']).exists() and all(not Path('/proc',str(p)).exists() for p in pids)
            result['passed'] = result.get('passed',False) and result['cleanup'] and result.get('fixture_exit_code')==0
        result['sources_unchanged'] = result['source_sha256']==hashes()
        result['passed'] = result.get('passed', False) and result['sources_unchanged']
        run.mkdir(parents=True, exist_ok=True)
        (run/'result.json').write_text(json.dumps(result,indent=2)+'\n'); print(run,flush=True)
    if not result.get('passed'): raise SystemExit(result.get('error','Selection validation failed'))


if __name__=='__main__': main()
