#!/usr/bin/env python3
"""Actual private XDG writes, concurrent processes, errors and publication death."""
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import resource
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from application_content import ContentIntent,FIELDS,current_identity,entry_plan
from application_catalog_watch import ENTRY_EVENTS, EVENT
from application_model import install_fixture_entry
from desktop_catalog import scan_catalog
from mime_preferences import PENDING_FILE, STAGING_DIRECTORY, snapshot, parse

ROOT=Path(__file__).resolve().parents[1]


def configuration_watch(path):
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
    if fd < 0:
        raise OSError(ctypes.get_errno(), 'Could not watch the configuration directory')
    if libc.inotify_add_watch(fd, os.fsencode(path), ENTRY_EVENTS) < 0:
        error = ctypes.get_errno()
        os.close(fd)
        raise OSError(error, 'Could not watch the configuration directory')
    return fd


def configuration_events(fd):
    try:
        data = os.read(fd, 65536)
    except BlockingIOError:
        return []
    events, offset = [], 0
    while offset < len(data):
        _, mask, _, length = EVENT.unpack_from(data, offset)
        offset += EVENT.size
        events.append(dict(mask=mask, name=os.fsdecode(data[offset:offset+length].rstrip(b'\0'))))
        offset += length
    return events


def main():
    run=ROOT/'.local/verification'/f'mime-preferences-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}';run.mkdir(parents=True)
    paths=[Path(__file__),*[ROOT/'scripts'/n for n in ('application_content.py','mime_preferences.py','mime_preferences_worker.py','mime_associations.py','content_handlers.py','desktop_catalog.py','application_model.py','application_catalog_watch.py')]]
    sha=lambda p:hashlib.sha256(p.read_bytes()).hexdigest();result=dict(scope='actual user MIME configuration worker writes in isolated XDG roots; no GUI, input or application execution assertion',checks=[],workers=[],sources={str(p.relative_to(ROOT)):sha(p)for p in paths});children=[]
    def check(name,**values):result['checks'].append(dict(name=name,passed=True,**values));print(name,flush=True)
    try:
        with tempfile.TemporaryDirectory(prefix='fixture-',dir=run)as temporary:
            base=Path(temporary);config=base/'config';config.mkdir();data=base/'data';data.mkdir();system=base/'system';system.mkdir();marker=base/'EXECUTED'
            env=dict(os.environ,HOME=str(base),XDG_CONFIG_HOME=str(config),XDG_CONFIG_DIRS=str(base/'empty-config'),XDG_DATA_HOME=str(data),XDG_DATA_DIRS=str(system),XDG_CURRENT_DESKTOP='Luma')
            for identifier in ('first.desktop','second.desktop'):
                path=install_fixture_entry(data,identifier,identifier,[sys.executable,'-c','raise SystemExit(99)'],visible=False)
                path.write_text('\n'.join(line+' %F'if line.startswith('Exec=')else line for line in path.read_text().splitlines())+'\nMimeType=text/plain;image/png;\nPath='+str(base)+'\n')
            source=base/'中文.txt';source.write_text('original content');info=dict(zip(FIELDS,current_identity(source.stat())))
            content=ContentIntent.parse(dict(version=1,sources=[dict(uri=source.as_uri(),identity=info,target_identity=info)]))
            target=config/'mimeapps.list';initial=b'# preserved header\r\n[Default Applications]\r\ntext/plain=first.desktop;\r\napplication/pdf=keep.desktop;\r\n[Added Associations]\r\ntext/plain=first.desktop;\r\n[Removed Associations]\r\ntext/plain=second.desktop;other.desktop;\r\n[User Notes]\r\nvalue=first line\r\n  second line = literal\r\n# preserved comment\r\n';target.write_bytes(initial)
            def payload(identifier='second.desktop'):
                entries,_=scan_catalog(env,for_handlers=True)
                return dict(content=content.public(),desktop_id=identifier,entry_fingerprint=entry_plan(entries[identifier],env,content)[0],mime_types=['text/plain'],snapshot=snapshot(env))
            def start(value,extra=None,limit=False):
                def file_limit():resource.setrlimit(resource.RLIMIT_FSIZE,(1,1))
                p=subprocess.Popen([sys.executable,str(ROOT/'scripts/mime_preferences_worker.py')],env=dict(env,**(extra or{})),stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,preexec_fn=file_limit if limit else None);children.append(p);return p
            def execute(value,extra=None,limit=False):
                p=start(value,extra,limit);out,err=p.communicate((json.dumps(value,ensure_ascii=True)+'\n').encode(),timeout=15);v=json.loads(out);result['workers'].append(dict(pid=p.pid,code=p.returncode,reply=v,stderr=err.decode()));assert p.returncode==0;return v
            before=payload();saved=execute(before);assert saved['status']=='saved';doc=target.read_bytes();parser=parse(doc)
            assert parser.get('Default Applications','text/plain')=='second.desktop;first.desktop;'
            assert parser.get('Added Associations','text/plain')=='second.desktop;first.desktop;'
            assert parser.get('Removed Associations','text/plain')=='other.desktop;'
            assert b'application/pdf=keep.desktop;\r\n'in doc and b'[User Notes]\r\nvalue=first line\r\n  second line = literal\r\n# preserved comment\r\n'in doc
            query_code='''import ctypes as C
from ctypes.util import find_library
lib=C.CDLL(find_library('gio-2.0'));obj=C.CDLL(find_library('gobject-2.0'))
lib.g_app_info_get_default_for_type.argtypes=[C.c_char_p,C.c_int];lib.g_app_info_get_default_for_type.restype=C.c_void_p
lib.g_app_info_get_id.argtypes=[C.c_void_p];lib.g_app_info_get_id.restype=C.c_char_p
obj.g_object_unref.argtypes=[C.c_void_p];obj.g_object_unref.restype=None
info=lib.g_app_info_get_default_for_type(b'text/plain',0)
try:print(lib.g_app_info_get_id(info).decode()if info else '')
finally:
 if info:obj.g_object_unref(info)
'''
            actual=subprocess.check_output([sys.executable,'-c',query_code],env=env,text=True).strip();result['external_gio_query']=dict(program=query_code,default=actual);assert actual=='second.desktop'
            check('real worker saves default plus association, removes the conflicting removal, preserves unrelated CRLF/comments/multiline keys; independent GIO resolves the selected app')
            held=payload('first.desktop');target.write_bytes(doc+b'# external edit\r\n');edited=target.read_bytes();reply=execute(held);assert reply['status']=='error'and'changed since'in reply['message']and target.read_bytes()==edited
            check('an actual external edit after the displayed snapshot is refused and its bytes remain intact')
            advanced=config/'luma-mimeapps.list';advanced.write_text('[Default Applications]\ntext/plain=second.desktop;\n');old=target.read_bytes();reply=execute(payload('first.desktop'));assert reply['status']=='error'and'desktop-specific'in reply['message']and target.read_bytes()==old;advanced.unlink()
            check('a higher desktop-specific override refuses a misleading saved default before generic publication')
            lock=os.open(config/'.luma-mimeapps.lock',os.O_RDWR);fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            try:reply=execute(payload('first.desktop'));assert reply['status']=='error'and'in progress'in reply['message']and target.read_bytes()==old
            finally:os.close(lock)
            check('an actual independently held flock returns busy without changing the configuration')
            value=payload('first.desktop');p1=start(value);p2=start(value)
            replies=[]
            for p in (p1,p2):
                p.stdin.write((json.dumps(value)+'\n').encode());p.stdin.close();p.stdin=None
            for p in (p1,p2):
                out,err=p.communicate(timeout=15);replies.append(json.loads(out));result['workers'].append(dict(pid=p.pid,code=p.returncode,reply=replies[-1],stderr=err.decode()))
            assert sorted(v['status']for v in replies)==['error','saved']
            check('two real processes sharing the old snapshot produce one saved change and one refusal',replies=replies)
            old=target.read_bytes();value=payload('second.desktop');config.chmod(0o500)
            try:reply=execute(value);assert reply['status']=='error'and target.read_bytes()==old
            finally:config.chmod(0o700)
            pending = config/STAGING_DIRECTORY/PENDING_FILE
            reply=execute(value,limit=True);assert reply['status']=='error'and target.read_bytes()==old and not pending.exists()
            check('real directory permission denial and a real file-size write failure preserve the old configuration and clean temporary files')
            target.unlink();outside=base/'outside';outside.write_bytes(old);target.symlink_to(outside)
            try:snapshot(env)
            except OSError:pass
            else:raise AssertionError('symlink configuration accepted')
            assert outside.read_bytes()==old;target.unlink();target.write_bytes(b'[Default Applications]\ntext/plain=first.desktop;\ntext/plain=second.desktop;\n')
            try:snapshot(env)
            except Exception:pass
            else:raise AssertionError('duplicate configuration key accepted')
            check('symlink targets and malformed duplicate-key configurations are refused without rewriting user data')
            target.write_bytes(initial)
            value=payload('second.desktop');entry=data/'applications/second.desktop';entry.write_text(entry.read_text().replace('Name=second.desktop','Name=Changed choice'));reply=execute(value);assert reply['status']=='error'and'application changed'in reply['message']and target.read_bytes()==initial
            check('a changed real desktop entry cannot save the earlier selected command fingerprint')
            # Freeze only scheduling around the original fsync; never synthesize
            # a write, publication, Core result or config snapshot.
            gate=run/'fsync-gate';gate.mkdir();module=gate/'sitecustomize.py'
            module.write_text('''import os,signal
from pathlib import Path
original=os.fsync
count=0
def fsync(fd):
 global count
 result=original(fd);count+=1
 if count==int(os.environ['PREF_SYNC_PHASE']):
  Path(os.environ['PREF_SYNC_MARKER']).write_text(str(os.getpid()))
  os.kill(os.getpid(),signal.SIGSTOP)
 return result
os.fsync=fsync
''');result['private_sources']={str(module.relative_to(ROOT)):sha(module)}
            for phase in (1,2):
                target.write_bytes(initial);value=payload('second.desktop');flag=gate/f'phase-{phase}'
                watch = configuration_watch(config)
                try:
                    p=start(value,dict(PYTHONPATH=str(gate),PREF_SYNC_PHASE=str(phase),PREF_SYNC_MARKER=str(flag)))
                    p.stdin.write((json.dumps(value)+'\n').encode());p.stdin.flush();p.stdin.close();p.stdin=None
                    until=time.monotonic()+10
                    while not flag.exists()and p.poll()is None and time.monotonic()<until:time.sleep(.01)
                    assert flag.exists()and int(flag.read_text())==p.pid and Path('/proc',str(p.pid),'stat').read_text().rsplit(') ',1)[1].startswith('T ')
                    actual=target.read_bytes();assert(actual==initial)if phase==1 else(parse(actual).get('Default Applications','text/plain').startswith('second.desktop;'))
                    observed = configuration_events(watch)
                finally:
                    os.close(watch)
                fd=os.pidfd_open(p.pid)
                try:signal.pidfd_send_signal(fd,signal.SIGKILL)
                finally:os.close(fd)
                p.communicate(timeout=10);assert p.returncode==-signal.SIGKILL and target.read_bytes()==actual
                result['workers'].append(dict(pid=p.pid,code=p.returncode,fsync_phase=phase,
                    configuration_sha256=hashlib.sha256(actual).hexdigest(), configuration_events=observed))
                expected = [] if phase == 1 else [dict(mask=0x80, name='mimeapps.list')]
                assert observed == expected, observed
                assert pending.exists() == (phase == 1)
            check('actual SIGKILL after temporary-file fsync preserves old bytes; after publication/directory fsync preserves a complete new default, without replay')
            check('a warmed watcher sees only the final rename, and the next save reuses the abandoned staging file')
            # A new profile has no association file or parent directories yet.
            env['XDG_CONFIG_HOME']=str(base/'new-config'/'nested');target=Path(env['XDG_CONFIG_HOME'])/'mimeapps.list'
            value=payload('first.desktop');assert value['snapshot']['exists']is False
            reply=execute(value);assert reply['status']=='saved'and(target.stat().st_mode&0o777)==0o600
            check('a real missing user configuration is created in its own XDG root with a private mode')
            value=payload('second.desktop');value['mime_types']=['text/plain','image/png']
            reply=execute(value);assert reply['status']=='saved';parsed=parse(target.read_bytes())
            assert all(parsed.get('Default Applications',mime).startswith('second.desktop;')and parsed.get('Added Associations',mime).startswith('second.desktop;')for mime in value['mime_types'])
            check('one publication saves both explicitly selected MIME defaults and their associations')
            interpreter = base/'fixture-interpreter'
            interpreter.symlink_to('/bin/sh')
            script = base/'script-handler'
            script.write_text(f'#!{interpreter}\nexit 0\n')
            script.chmod(0o700)
            entry = install_fixture_entry(data, 'script.desktop', 'Script handler', [script],
                                          file_argument=True, mime_types=('text/plain',))
            value = payload(entry.name)
            before = target.read_bytes()
            interpreter.unlink()
            rejected = execute(value)
            assert rejected['status'] == 'error' and 'interpreter' in rejected['message']
            assert target.read_bytes() == before
            check('the file handler preference writer preserves the old default when the selected script loses its interpreter')
        result['passed']=True
    except BaseException:result.update(passed=False,error=traceback.format_exc());print(result['error'],flush=True)
    finally:
        for p in children:
            if p.poll()is None:p.kill()
            p.wait(timeout=5)
        result['children_reaped']=all(p.poll()is not None for p in children);result['sources_unchanged']=all(sha(p)==result['sources'][str(p.relative_to(ROOT))]for p in paths);result['passed']=result.get('passed',False)and result['children_reaped']and result['sources_unchanged'];(run/'result.json').write_text(json.dumps(result,ensure_ascii=True,indent=2)+'\n');print(run,flush=True)
    return 0 if result['passed']else 1


if __name__=='__main__':raise SystemExit(main())
