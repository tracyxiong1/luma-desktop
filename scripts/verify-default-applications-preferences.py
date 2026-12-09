#!/usr/bin/env python3
"""Actual default Settings workers and private XDG writes; no GUI/Core proof."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import traceback
from application_model import install_fixture_entry

ROOT=Path(__file__).resolve().parents[1]


def main():
    run=ROOT/'.local/verification'/f'default-applications-preferences-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}';run.mkdir(parents=True)
    sources=[Path(__file__),*[ROOT/'scripts'/name for name in ('default_applications_model.py','default_applications_worker.py','mime_preferences.py','mime_associations.py','content_handlers.py','desktop_catalog.py','application_content.py','application_model.py')]]
    sha=lambda path:hashlib.sha256(path.read_bytes()).hexdigest()
    result=dict(scope='actual disposable preference workers and private XDG configuration; no application execution, GUI or Core authorization proof',sources={str(p.relative_to(ROOT)):sha(p)for p in sources},checks=[],workers=[])
    def check(name):result['checks'].append(dict(name=name,passed=True));print(name,flush=True)
    try:
        with tempfile.TemporaryDirectory(prefix='private-',dir=run)as temporary:
            home=Path(temporary);data=home/'data';config=home/'config';config.mkdir();marker=home/'EXECUTED'
            env=dict(os.environ,HOME=str(home),XDG_CONFIG_HOME=str(config),XDG_CONFIG_DIRS=str(home/'empty-config'),XDG_DATA_HOME=str(data),XDG_DATA_DIRS=str(home/'empty-data'),XDG_CURRENT_DESKTOP='Luma',LC_ALL='C.UTF-8')
            paths={}
            for identifier,name in [('first.desktop','<b>First</b> 中文'),('second.desktop','Second application')]:
                path=install_fixture_entry(data,identifier,name,[sys.executable,'-c',"from pathlib import Path;Path("+repr(str(marker))+").touch()"],visible=False)
                path.write_text('\n'.join(line+' %F'if line.startswith('Exec=')else line for line in path.read_text().splitlines())+'\nMimeType=text/plain;image/png;application/x-luma-settings-only;\nPath='+str(home)+'\n')
                paths[identifier]=path
            unsupported=install_fixture_entry(data,'dbus.desktop','D-Bus application',['/bin/true'],visible=False)
            unsupported.write_text(unsupported.read_text()+'\nMimeType=text/plain;\nDBusActivatable=true\n')
            inherited=home/'empty-config';inherited.mkdir()
            (inherited/'mimeapps.list').write_text('[Default Applications]\ntext/plain=first.desktop;\n')
            def worker(request):
                process=subprocess.Popen([sys.executable,str(ROOT/'scripts/default_applications_worker.py')],env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
                try:output,error=process.communicate((json.dumps(request)+'\n').encode(),timeout=20)
                except BaseException:
                    process.kill();process.communicate();raise
                result['workers'].append(dict(pid=process.pid,exit_code=process.returncode,request=request,stderr=error.decode(),response=output.decode()))
                assert process.returncode==0,error.decode()
                return json.loads(output)
            catalog=worker(dict(command='catalog'));assert catalog['status']=='ready'
            assert {'text/plain','image/png','application/x-luma-settings-only'}<={row['mime_type']for row in catalog['types']}
            assert not (config/'mimeapps.list').exists()and not marker.exists()
            check('actual MIME registration and installed custom types are catalogued without creating preferences or executing desktop commands')
            described=worker(dict(command='describe',mime_type='text/plain'));assert described['status']=='ready'and described['snapshot']is not None
            assert {row['desktop_id']for row in described['handlers']}=={'first.desktop','second.desktop'}
            assert next(row['name']for row in described['handlers']if row['desktop_id']=='first.desktop')=='<b>First</b> 中文'
            check('read-only description includes NoDisplay handlers and literal names, excludes unsupported D-Bus launchers and binds actual commands')
            chosen=next(row for row in described['handlers']if row['desktop_id']=='second.desktop')
            request=dict(command='save',mime_type='text/plain',desktop_id=chosen['desktop_id'],entry_fingerprint=chosen['entry_fingerprint'],snapshot=described['snapshot'])
            saved=worker(request);assert saved['status']=='saved'and not marker.exists()
            actual=(config/'mimeapps.list').read_text();assert 'text/plain=second.desktop;'in actual and '[Added Associations]'in actual
            query_code="""import ctypes as C
from ctypes.util import find_library
lib=C.CDLL(find_library('gio-2.0'));obj=C.CDLL(find_library('gobject-2.0'))
lib.g_app_info_get_default_for_type.argtypes=[C.c_char_p,C.c_int];lib.g_app_info_get_default_for_type.restype=C.c_void_p
lib.g_app_info_get_id.argtypes=[C.c_void_p];lib.g_app_info_get_id.restype=C.c_char_p
obj.g_object_unref.argtypes=[C.c_void_p];obj.g_object_unref.restype=None
info=lib.g_app_info_get_default_for_type(b'text/plain',0)
try:print(lib.g_app_info_get_id(info).decode()if info else '')
finally:
 if info:obj.g_object_unref(info)
"""
            actual_default=subprocess.check_output([sys.executable,'-c',query_code],env=env,text=True).strip()
            assert actual_default=='second.desktop';result['independent_gio']=dict(program=query_code,default=actual_default)
            check('explicit save writes default and association through the existing publisher; an independent system GIO process resolves the saved default without executing it')
            fresh=worker(dict(command='describe',mime_type='text/plain'));assert fresh['default']=='second.desktop'and fresh['snapshot']==saved['snapshot']
            check('a fresh worker reopens the actual persisted configuration with its original file identity and SHA snapshot')
            first=next(row for row in fresh['handlers']if row['desktop_id']=='first.desktop')
            stale=dict(command='save',mime_type='text/plain',desktop_id=first['desktop_id'],entry_fingerprint=first['entry_fingerprint'],snapshot=fresh['snapshot'])
            external=actual+'\n# external change\n';(config/'mimeapps.list').write_text(external)
            rejected=worker(stale);assert rejected['status']=='error'and (config/'mimeapps.list').read_text()==external
            check('an actual external configuration change refuses the stale selection and preserves the external bytes')
            fresh=worker(dict(command='describe',mime_type='text/plain'));stale['snapshot']=fresh['snapshot']
            original=paths['first.desktop'].read_text();paths['first.desktop'].write_text(original.replace('First</b>','Changed</b>'))
            rejected=worker(stale);assert rejected['status']=='error'and (config/'mimeapps.list').read_text()==external
            check('a desktop entry changed after description cannot reuse the original application command fingerprint')
            paths['first.desktop'].write_text(original)
            for invalid in [dict(command='catalog',unexpected=True),dict(command='describe',mime_type='../plain'),dict(command='describe',mime_type=True),dict(command='other')]:
                assert worker(invalid)['status']=='error'
            assert not marker.exists()and (config/'mimeapps.list').read_text()==external
            check('invalid request shapes and noncanonical MIME values are rejected without changing configuration or running an application')
            custom=config/'mimeapps.list'
            external=external.replace('[Default Applications]\n','[Default Applications]\nimage/png=first.desktop;\n')
            external+='[Removed Associations]\nimage/png=second.desktop;\n'
            custom.write_text(external)
            clear=dict(command='clear',mime_type='text/plain',snapshot=saved['snapshot'])
            assert worker(clear)['status']=='error' and custom.read_text()==external
            described=worker(dict(command='describe',mime_type='text/plain'))
            assert described['has_override'] and described['default']=='second.desktop'
            clear['snapshot']=described['snapshot']
            cleared=worker(clear)
            assert cleared['status']=='cleared' and not cleared['has_override'] and cleared['default']=='first.desktop', cleared
            assert custom.read_text()==external.replace('text/plain=second.desktop;\n','',1)
            assert subprocess.check_output([sys.executable,'-c',query_code],env=env,text=True).strip()=='first.desktop'
            assert not marker.exists()
            check('a stale clear is rejected, and a fresh clear removes only the explicit default and restores inherited GIO resolution')
            interpreter = home/'fixture-interpreter'
            interpreter.symlink_to('/bin/sh')
            script = home/'script-handler'
            script.write_text(f'#!{interpreter}\nexit 0\n')
            script.chmod(0o700)
            entry = install_fixture_entry(data, 'script.desktop', 'Script handler', [script],
                                          file_argument=True, mime_types=('text/plain',))
            available = worker(dict(command='describe', mime_type='text/plain'))
            selected = next(row for row in available['handlers'] if row['desktop_id'] == entry.name)
            interpreter.unlink()
            write = worker(dict(command='save', mime_type='text/plain', desktop_id=entry.name,
                                entry_fingerprint=selected['entry_fingerprint'], snapshot=available['snapshot']))
            current = worker(dict(command='describe', mime_type='text/plain'))
            assert write['status'] == 'error' and custom.read_bytes() == external.replace(
                'text/plain=second.desktop;\n', '', 1).encode()
            assert entry.name not in {row['desktop_id'] for row in current['handlers']}
            custom.write_text('[Default Applications]\ntext/plain=script.desktop;\n')
            expired = worker(dict(command='describe', mime_type='text/plain'))
            assert expired['default'] is None and expired['unavailable_default'] == entry.name
            check('a script with a vanished interpreter cannot become the default and existing overrides show as unavailable')
            (config/'mimeapps.list').write_text('[broken\n')
            broken=worker(dict(command='describe',mime_type='text/plain'));assert broken['status']=='ready'and broken['snapshot']is None and broken['preference_error']
            assert (config/'mimeapps.list').read_text()=='[broken\n'and not marker.exists()
            check('malformed configuration leaves read-only choices available but provides no writable snapshot')
            result['passed']=True
    except BaseException:result.update(passed=False,error=traceback.format_exc());print(result['error'],flush=True)
    result['sources_unchanged']=all(sha(p)==result['sources'][str(p.relative_to(ROOT))]for p in sources)
    result['passed']=result.get('passed',False)and result['sources_unchanged']
    (run/'result.json').write_text(json.dumps(result,ensure_ascii=True,indent=2)+'\n');print(run,flush=True)
    return 0 if result['passed']else 1


if __name__=='__main__':raise SystemExit(main())
