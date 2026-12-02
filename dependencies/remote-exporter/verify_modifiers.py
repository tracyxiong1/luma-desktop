#!/usr/bin/env python3
"""Verify restricted modifier reset on a locked opt-in build; no lease claims."""
import argparse
import ctypes
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
import time
import traceback

sys.dont_write_bytecode = True
BASE = Path(__file__).resolve().parent
ROOT = BASE.parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from display_lease import DisplayLease, wait_xserver
spec = importlib.util.spec_from_file_location('raw_exporter_helpers', ROOT/'scripts/verify-remote-exporter.py')
helpers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)
wait, rows, key, pointer, handshake = helpers.wait, helpers.rows, helpers.key, helpers.pointer, helpers.handshake
def sha(path): return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class XkbState(ctypes.Structure):
    _fields_ = [(n, t) for n,t in (
        ('group',ctypes.c_ubyte),('locked_group',ctypes.c_ubyte),
        ('base_group',ctypes.c_ushort),('latched_group',ctypes.c_ushort),
        *[(n,ctypes.c_ubyte) for n in ('mods','base_mods','latched_mods','locked_mods','compat_state',
                                      'grab_mods','compat_grab_mods','lookup_mods','compat_lookup_mods')],
        ('ptr_buttons',ctypes.c_ushort))]


def xstate(display, inject=None):
    lib=ctypes.CDLL('libX11.so.6')
    lib.XOpenDisplay.argtypes=[ctypes.c_char_p]; lib.XOpenDisplay.restype=ctypes.c_void_p
    lib.XCloseDisplay.argtypes=[ctypes.c_void_p]
    lib.XQueryKeymap.argtypes=[ctypes.c_void_p,ctypes.c_void_p]
    lib.XkbGetState.argtypes=[ctypes.c_void_p,ctypes.c_uint,ctypes.POINTER(XkbState)]
    lib.XSync.argtypes=[ctypes.c_void_p,ctypes.c_int]
    handle=lib.XOpenDisplay(display.encode()); assert handle
    try:
        if inject=='latch':
            lib.XkbLatchModifiers.argtypes=[ctypes.c_void_p,ctypes.c_uint,ctypes.c_uint,ctypes.c_uint]
            assert lib.XkbLatchModifiers(handle,0x100,1,1)
        if inject=='lock':
            lib.XkbLockModifiers.argtypes=[ctypes.c_void_p,ctypes.c_uint,ctypes.c_uint,ctypes.c_uint]
            assert lib.XkbLockModifiers(handle,0x100,1,1)
        if inject=='group':
            lib.XkbLockGroup.argtypes=[ctypes.c_void_p,ctypes.c_uint,ctypes.c_uint]
            assert lib.XkbLockGroup(handle,0x100,1)
        lib.XSync(handle,False)
        keys=(ctypes.c_ubyte*32)(); lib.XQueryKeymap(handle,keys)
        state=XkbState(); assert lib.XkbGetState(handle,0x100,ctypes.byref(state))==0
        return dict(keys=[k for k in range(8,256) if keys[k//8]&(1<<(k%8))],
                    xkb={name:getattr(state,name) for name,_ in state._fields_})
    finally:
        lib.XCloseDisplay(handle)


def neutral(state): return not state['keys'] and not any(state['xkb'].values())


def reject(endpoint):
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as peer:
        peer.settimeout(3); peer.connect(str(endpoint)); data=bytearray()
        while block:=peer.recv(32):
            data.extend(block); assert len(data)<=12
        assert bytes(data) in (b'',b'RFB 003.008\n')
        return data.hex()


def scenario(mode, name, run, build, manifest, lock):
    title=f'{mode}-{name}'; folder=run/title; folder.mkdir()
    result=dict(name=title,mode=mode,scenario=name,passed=False,checks=[])
    processes=[]; peers=[]; lease=None
    previous_auth=os.environ.get('XAUTHORITY')
    # Keep AF_UNIX path below 108 bytes independently of run name.
    endpoint=ROOT/'.local'/f'modifier-rfb-{os.getpid()}.sock'
    assert not os.path.lexists(endpoint) and len(str(endpoint).encode())<108
    observer_log=folder/'observer.jsonl'; exporter_log=folder/'exporter.log'
    def events(): return [e for e in rows(observer_log) if 'seq' in e]
    def marks(): return [e for e in events() if e.get('kind')=='key' and e.get('code')==201]
    def log(): return exporter_log.read_text() if exporter_log.exists() else ''
    def spawn(command,path,env,pass_fds=()):
        with path.open('wb') as stream:
            process=subprocess.Popen(command,env=env,stdout=stream,stderr=stream,start_new_session=True,pass_fds=pass_fds)
        processes.append(process); return process
    try:
        lease=DisplayLease(350,400); display=f':{lease.number}'
        env={k:v for k,v in os.environ.items() if not k.startswith('LUMA_FENCE_') and k not in ('LD_PRELOAD','MAX_KEYREPEAT','MODTWEAK_LOWEST')}
        env.update(DISPLAY=display,XAUTHORITY=str(folder/'Xauthority'),
                   LD_LIBRARY_PATH=str(build/'sysroot/usr/lib/x86_64-linux-gnu'),LUMA_FENCE_PROTO='1')
        if name!='missing-opt-in': env['LUMA_FENCE_MODIFIERS']='1'
        if name=='lib-queue': env['LUMA_FENCE_LIB_DEFER']='1'
        if name=='x11-queue': env['LUMA_FENCE_HOLD_POINTER']='1'
        os.environ['XAUTHORITY']=env['XAUTHORITY']
        subprocess.run(['xauth','-f',env['XAUTHORITY'],'add',display,'.',secrets.token_hex(16)],check=True,capture_output=True)
        xvfb=spawn(['Xvfb',display,'-screen','0','640x480x24','-noreset','-nolisten','tcp','-auth',env['XAUTHORITY']],folder/'xvfb.log',env,(lease.fd,))
        wait_xserver(xvfb,lease.number)
        mapping=['setxkbmap','-layout','us,ru'] if name=='group-guard' else ['setxkbmap','-layout','us','-variant','altgr-intl']
        subprocess.run(mapping,env=env,check=True,capture_output=True)
        subprocess.run(['xmodmap','-e','keycode 201 = F23','-e','keycode 203 = Mode_switch','-e','add mod5 = Mode_switch'],env=env,check=True,capture_output=True)
        if name=='xkb-history':
            subprocess.run(['xmodmap','-e','keycode 200 = a A'],env=env,check=True,capture_output=True)
        (folder/'keymap.txt').write_bytes(subprocess.check_output(['xmodmap','-pke'],env=env))
        (folder/'modifiers.txt').write_bytes(subprocess.check_output(['xmodmap','-pm'],env=env))
        observer=spawn([str(run/'observer')],observer_log,env)
        ready=wait(lambda:next((r for r in rows(observer_log) if r.get('ready')),None),'observer')
        assert ready['f23']==201 and ready['mode'] and ready['iso']
        result['initial_state']=xstate(display); assert neutral(result['initial_state'])
        binary=build/manifest['binary']['path']
        argv=[str(binary),'-display',display,'-auth',env['XAUTHORITY'],'-unixsock',str(endpoint),
              '-id',str(ready['window']),'-rfbport','0','-rfbportv6','0','-forever','-shared','-nopw',
              '-speeds','0,100000,1','-nosel','-noxrecord','-nowireframe','-noscrollcopyrect',
              '-noxdamage','-clear_all','-noremote','-debug_keyboard','-debug_scroll']
        if name!='dynamic-map-guard': argv+=['-noadd_keysyms']
        if mode=='noxkb':
            argv+=['-noxkb']
            if name!='missing-lowest': env['MODTWEAK_LOWEST']='1'
        if name=='same-key': argv+=['-skip_dups']
        exporter=spawn(argv,exporter_log,env)
        wait(lambda:endpoint.exists() or exporter.poll() is not None,'exporter socket')
        assert exporter.poll() is None,log()
        actual=sha(f'/proc/{exporter.pid}/exe'); assert actual==manifest['binary']['sha256']
        maps=Path(f'/proc/{exporter.pid}/maps').read_text(); (folder/'exporter-maps.txt').write_text(maps)
        libraries=sorted({line.split()[-1] for line in maps.splitlines() if '/' in line and 'libvnc' in line})
        loaded={p:sha(p) for p in libraries}
        for row in lock['runtime_packages'][1:]:
            target=(build/'sysroot'/row['member'].removeprefix('./')).resolve()
            assert any(Path(p).resolve()==target and h==row['member_sha256'] for p,h in loaded.items())
        result.update(display=display,exporter_argv=argv,binary_sha256=actual,loaded_libraries=loaded,
                      fixture_env={k:v for k,v in env.items() if k.startswith('LUMA_FENCE_') or k in ('MAX_KEYREPEAT','MODTWEAK_LOWEST')},ready=ready)
        if name in ('missing-opt-in','dynamic-map-guard','missing-lowest'):
            result['refused_bytes']=reject(endpoint)
            assert 'refused: unsupported configuration' in log() and not marks()
            result['checks'].append('extra modifier prerequisites enforced at admission')
            result['passed']=True
            return result
        peer=handshake(endpoint); peers.append(peer)
        wait(lambda:f'LUMA_MODIFIER accepted modtweak=1 xkb={1 if mode=="auto" else 0}' in log(),'actual modifier path')
        hold={'shift':(0xffe1,'shift'),'mode':(0xff7e,'mode'),'iso':(0xfe03,'iso')}
        if name in hold:
            symbol,field=hold[name]; peer.sendall(key(symbol,True))
            wait(lambda:ready[field] in xstate(display)['keys'],'held modifier')
        elif name in ('same-key','xkb-history'):
            peer.sendall(key(ord('a'),True))
            wait(lambda:ready['a'] in xstate(display)['keys'] or any(e.get('text_hex')=='61' and e.get('down') for e in events()),'old a press')
        elif name=='forged':
            peer.sendall(key(0xffd4,True)+key(0xffd4,False))
            wait(lambda:log().count('rejected reserved client key')>=2,'reserved key rejected')
            assert not marks(); result['checks'].append('F23 client injection rejected in modifier path')
        elif name=='lib-queue':
            peer.sendall(pointer(0,311,209))
        elif name=='x11-queue':
            # x11vnc sends its first pointer directly before using the queue.
            peer.sendall(pointer(0,50,50))
            wait(lambda:any(e.get('kind')=='motion' and e.get('x')==50 and e.get('y')==50 for e in events()),'initial direct pointer')
            peer.sendall(pointer(0,91,89)+pointer(1,212,117)+pointer(0,311,209))
            wait(lambda:'queued_pointer count=3' in log(),'three queued pointer events')
        elif name in ('caps-lock', 'num-lock', 'both-locks'):
            locks = {'caps-lock': ((0xffe5,), 2), 'num-lock': ((0xff7f,), 16),
                     'both-locks': ((0xffe5, 0xff7f), 18)}
            keysyms, mask = locks[name]
            peer.sendall(b''.join(key(symbol, True) + key(symbol, False) for symbol in keysyms))
            wait(lambda: xstate(display)['xkb']['locked_mods'] == mask, 'standard XKB lock state')
        elif name=='lock-guard':
            assert xstate(display, 'lock')['xkb']['locked_mods'] == 1
        elif name=='latch-guard':
            assert xstate(display,'latch')['xkb']['latched_mods']==1
        elif name=='group-guard':
            assert xstate(display,'group')['xkb']['locked_group']==1
        elif name=='mapping-guard':
            subprocess.run(['xmodmap','-e','keycode 38 = b B'],env=env,check=True,capture_output=True)
        elif name == 'function-keys':
            shift, right_shift, ctrl = 0xffe1, 0xffe2, 0xffe3
            f1, f3, f5, f12 = 0xffbe, 0xffc0, 0xffc2, 0xffc9
            cases = (
                ((f3, True, 0), (f3, False, 0)),
                ((shift, True, 0), (f3, True, 1), (shift, False, 1), (f3, False, 0)),
                ((right_shift, True, 0), (f1, True, 1), (f12, True, 1), (f12, False, 1),
                 (f1, False, 1), (right_shift, False, 1)),
                ((ctrl, True, 0), (shift, True, 4), (f5, True, 5), (f5, False, 5),
                 (shift, False, 5), (ctrl, False, 4)),
            )
            for expected in cases:
                before = len(events())
                peer.sendall(b''.join(key(symbol, down) for symbol, down, _ in expected))
                wait(lambda: len(events()) >= before + len(expected), 'function-key chord reaches X11')
                assert neutral(xstate(display))
                observed = events()[before:]
                actual = tuple((e['symbol'], e['down'], e['state']) for e in observed if e['kind'] == 'key')
                assert actual == expected, (expected, actual)
                for symbol in (f1, f3, f5, f12):
                    codes = [e['code'] for e in observed if e.get('symbol') == symbol]
                    assert not codes or len(codes) == 2 and codes[0] == codes[1]
            result['checks'].append('plain and shifted function keys retain physical modifier state and paired releases')
            before = len(events())
            peer.sendall(key(shift, True) + key(f3, True))
            wait(lambda: len(xstate(display)['keys']) == 2, 'function key and Shift held at disconnect')
            wait(lambda: len(events()) >= before+2, 'held function key reaches the X11 observer')
            assert [(e['symbol'], e['down'], e['state']) for e in events()[before:]] == [(shift, True, 0), (f3, True, 1)]
        result['before_close']=xstate(display)
        peer.close(); peers.remove(peer)
        if name.endswith('-guard'):
            wait(lambda:'blocked: terminal keyboard preconditions' in log(),'terminal refuses nonneutral/mutated keyboard')
            time.sleep(.35); assert not marks()
            result['refused_next_bytes']=reject(endpoint)
            assert not marks(); result['state_after_block']=xstate(display)
            result['checks'].append('unsupported keyboard state withholds the terminal and refuses the next client')
            result['passed']=True
            return result
        wait(lambda:len(marks())==2,'first terminal marker')
        state=xstate(display); assert neutral(state),state
        result['after_first_terminal']=state
        assert 'reset complete mod=0 duplicate=0 skipped=0 history=0' in log()
        assert [m['down'] for m in marks()]==[True,False]
        first_mark=marks()[0]['seq']
        for code in result['before_close']['keys']:
            assert any(e.get('kind')=='key' and e.get('code')==code and not e['down'] and e['seq']<first_mark for e in events()), (code,events())
        assert events()[-1]['seq']==marks()[-1]['seq']
        closed=re.search(r'closing lib_pointer=(\d+) x11_pointer=(\d+)',log()); assert closed
        result['discarded_queues']=dict(libvncserver=int(closed[1]),x11vnc=int(closed[2]))
        if name=='lib-queue': assert result['discarded_queues']['libvncserver']==1
        if name=='x11-queue': assert result['discarded_queues']['x11vnc']==3
        result['checks'].append('old client released before terminal marker with neutral XKB/key state')
        first_boundary=marks()[-1]['seq']
        again=handshake(endpoint); peers.append(again)
        expected='aA1!@'
        again.sendall(b''.join(key(ord(c),True)+key(ord(c),False) for c in expected))
        def received():
            return b''.join(bytes.fromhex(e.get('text_hex','')) for e in events() if e['seq']>first_boundary and e.get('kind')=='key' and e.get('down')).decode('latin1')
        wait(lambda:len(received())>=len(expected),'new client text')
        result['new_client_text']=received(); result['new_client_state']=xstate(display)
        assert result['new_client_text']==expected,result['new_client_text']
        assert neutral(result['new_client_state']),result['new_client_state']
        result['checks'].append('new client case/symbol text correct without old modifier resurrection')
        again.close(); peers.remove(again)
        wait(lambda:len(marks())==4,'second terminal marker')
        time.sleep(.35)
        assert [m['down'] for m in marks()]==[True,False,True,False]
        assert neutral(xstate(display))
        assert events()[-1]['seq']==marks()[-1]['seq']
        result['passed']=True
    except BaseException:
        result['traceback']=traceback.format_exc(); print(result['traceback'],flush=True)
    finally:
        result['events']=events()
        for peer in peers: peer.close()
        for process in reversed(processes):
            if process.poll() is None:
                try: os.killpg(process.pid,signal.SIGTERM)
                except ProcessLookupError: pass
            try: process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid,signal.SIGKILL); process.wait()
        endpoint.unlink(missing_ok=True)
        result['cleanup_detail']=dict(processes=[dict(pid=p.pid,absent=not Path(f'/proc/{p.pid}').exists(),returncode=p.returncode) for p in processes],
            endpoint_absent=not endpoint.exists(),display_socket_absent=not lease or not os.path.lexists(f'/tmp/.X11-unix/X{lease.number}'),
            display_lock_absent=not lease or not os.path.lexists(f'/tmp/.X{lease.number}-lock'))
        result['cleanup']=all(p['absent'] for p in result['cleanup_detail']['processes']) and all(result['cleanup_detail'][k] for k in ('endpoint_absent','display_socket_absent','display_lock_absent'))
        if lease: lease.close()
        (folder/'Xauthority').unlink(missing_ok=True)
        if previous_auth is None: os.environ.pop('XAUTHORITY',None)
        else: os.environ['XAUTHORITY']=previous_auth
        result['cleanup_detail']['authority_absent']=not (folder/'Xauthority').exists()
        result['cleanup'] &= result['cleanup_detail']['authority_absent']
        result['passed'] &= result['cleanup']
        (folder/'result.json').write_text(json.dumps(result,indent=2)+'\n'); print(title,result['passed'],flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build-dir', type=Path, default=ROOT / '.local/remote-exporter')
    parser.add_argument('--cases', help='Comma-separated mode:name pairs; default is all cases')
    args = parser.parse_args()
    cases = [(mode, name) for mode in ('auto', 'noxkb') for name in (
        'shift', 'mode', 'iso', 'same-key', 'xkb-history', 'forged', 'lib-queue', 'x11-queue')]
    cases += [('auto', name) for name in (
        'caps-lock', 'num-lock', 'both-locks', 'lock-guard', 'latch-guard', 'group-guard',
        'mapping-guard', 'missing-opt-in', 'dynamic-map-guard', 'function-keys')]
    cases += [('noxkb', 'missing-lowest')]
    if args.cases:
        selected = [tuple(name.split(':')) for name in args.cases.split(',')]
        if any(case not in cases for case in selected) or len(selected) != len(set(selected)):
            parser.error('Choose distinct supported pairs: ' + ','.join(':'.join(c) for c in cases))
        cases = selected
    build = args.build_dir.resolve()
    if not build.is_relative_to((ROOT / '.local').resolve()):
        parser.error('--build-dir must be under this repository .local')
    run = ROOT / '.local/verification' / f'remote-exporter-modifiers-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    run.mkdir(parents=True)
    summary = dict(scope='restricted modifier exporter to raw X11 observer; no compositor, gateway, lease or IME guarantee',
                   command=[sys.executable, *sys.argv], build=str(build), cases=[], passed=False,
                   started_utc=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
    before = {}
    try:
        manifest = json.loads((build / 'build.json').read_text())
        lock = json.loads((BASE / 'source.json').read_text())
        assert manifest['passed'] and manifest['inputs_unchanged']
        for name, expected in manifest['inputs'].items():
            assert sha(ROOT / name) == expected, f'Build input changed: {name}'
        for name, expected in manifest['built_sources'].items():
            assert sha(build / name) == expected, f'Built source changed: {name}'
        assert sha(build / manifest['binary']['path']) == manifest['binary']['sha256']
        paths = [Path(__file__), BASE / 'modifier-observer.c', ROOT / 'scripts/verify-remote-exporter.py',
                 ROOT / 'scripts/display_lease.py', build / 'build.json', build / manifest['binary']['path'],
                 *[ROOT / name for name in manifest['inputs']],
                 *[build / name for name in manifest['built_sources']]]
        before = {str(path.relative_to(ROOT)):sha(path) for path in paths}
        summary['sources'] = before
        command = ['gcc', '-O0', '-g', '-I' + str(build / 'sysroot/usr/include'),
                   str(BASE / 'modifier-observer.c'), '-o', str(run / 'observer'),
                   '-L' + str(build / 'sysroot/usr/lib/x86_64-linux-gnu'), '-lX11']
        summary['observer_compile_command'] = command
        with (run / 'observer-build.log').open('wb') as stream:
            subprocess.run(command, check=True, stdout=stream, stderr=subprocess.STDOUT)
        summary['observer_binary_sha256'] = sha(run / 'observer')
        summary['build_binary_sha256'] = manifest['binary']['sha256']
        for mode, name in cases:
            result = scenario(mode, name, run, build, manifest, lock)
            summary['cases'].append(dict(name=result['name'], passed=result['passed'], result=result['name'] + '/result.json'))
            if not result['passed']:
                break
        summary['passed'] = len(summary['cases']) == len(cases) and all(row['passed'] for row in summary['cases'])
    except BaseException:
        summary['traceback'] = traceback.format_exc()
        print(summary['traceback'], flush=True)
    finally:
        summary['source_changes'] = [name for name, value in before.items() if sha(ROOT / name) != value]
        summary['sources_unchanged'] = not summary['source_changes']
        summary['passed'] = summary['passed'] and summary['sources_unchanged']
        summary['ended_utc'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        (run / 'result.json').write_text(json.dumps(summary, indent=2) + '\n')
        print(run, flush=True)
    return 0 if summary['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
