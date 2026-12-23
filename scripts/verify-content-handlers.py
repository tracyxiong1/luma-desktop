#!/usr/bin/env python3
"""Actual argv, GIO type detection and MIME Apps checks in private XDG roots."""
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
from desktop_catalog import EntryError,expand_exec,normalize_uri,scan_catalog

ROOT=Path(__file__).resolve().parents[1]


def main():
    run=ROOT/'.local/verification'/f'content-handlers-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    run.mkdir(parents=True,mode=0o700)
    sources=[Path(__file__),ROOT/'scripts/content_handlers.py',ROOT/'scripts/mime_associations.py',ROOT/'scripts/desktop_catalog.py',ROOT/'scripts/application_model.py']
    sha=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
    result=dict(scope='read-only shared MIME, MIME Apps and literal URI argv foundation; no portal/UI/launch authority acceptance',checks=[],queries=[],sources={str(p.relative_to(ROOT)):sha(p)for p in sources})
    def check(name):result['checks'].append(dict(name=name,passed=True));print(name,flush=True)
    try:
        with tempfile.TemporaryDirectory(prefix='fixture-',dir=run)as temporary:
            base=Path(temporary);user=base/'user';system=base/'system';config=base/'config';admin=base/'admin'
            for p in [user,system,config,admin]:p.mkdir()
            env=dict(os.environ,XDG_DATA_HOME=str(user),XDG_DATA_DIRS=str(system),XDG_CONFIG_HOME=str(config),XDG_CONFIG_DIRS=str(admin),XDG_CURRENT_DESKTOP='Luma',HOME=str(base))
            marker=base/'INJECTED';probe=base/'probe.py';probe.write_text('import json,sys\nprint(json.dumps(sys.argv[1:],ensure_ascii=True))\n')
            def app(root,name,code='%F',extra='MimeType=text/plain;\n',hidden=False):
                p=install_fixture_entry(root,name,'Handler '+name,[sys.executable,str(probe)],visible=not hidden)
                text=p.read_text();text='\n'.join(line+' '+code if line.startswith('Exec=')else line for line in text.splitlines())+'\n'+extra
                p.write_text(text);subprocess.run(['update-desktop-database',str(root/'applications')],check=True,capture_output=True,env=env);return p
            app(system,'system.desktop');app(user,'user.desktop');app(user,'nodisplay.desktop',hidden=True)
            app(user,'wrong.desktop',extra='MimeType=image/png;\n');app(user,'remote.desktop','%U','MimeType=x-scheme-handler/https;\n')
            text=base/'literal $HOME `touch INJECTED` %F 中文.txt';text.write_text('plain text\n')
            raw=os.fsencode(base)+b'/raw-\xff.txt';fd=os.open(raw,os.O_CREAT|os.O_WRONLY,0o600);os.write(fd,b'raw');os.close(fd)
            paths=[str(text),os.fsdecode(raw)];uris=[Path(p).as_uri()for p in paths]
            entries,_=scan_catalog(env,for_handlers=True)
            argv=entries['user.desktop'].argv(env,uris)
            actual=json.loads(subprocess.check_output(argv,text=True,env=env));assert actual==paths and not marker.exists()
            assert 'nodisplay.desktop'not in scan_catalog(env)[0]and'nodisplay.desktop'in entries
            check('real process receives all local %F paths, spaces, shell syntax, percent, Unicode and raw Linux bytes literally; NoDisplay handlers stay outside the launcher')
            for code in 'uU':
                value=expand_exec('/bin/echo %'+code,'Name','','/tmp/test.desktop',['https://example.invalid/a%20b?q=%25F'])
                assert value==['/bin/echo','https://example.invalid/a%20b?q=%25F']
            for code in 'fu':
                try:expand_exec('/bin/echo %'+code,'N','','/tmp/x.desktop',uris)
                except EntryError:pass
                else:raise AssertionError('single target field silently dropped another URI')
            assert expand_exec('/bin/echo %f','N','','/tmp/x.desktop',[uris[0]])==['/bin/echo',paths[0]]
            for command,targets in [('/bin/echo %F',['https://example.invalid/']),('/bin/echo',uris),('%f',[uris[0]]),('/bin/echo %U %f',uris),('/bin/echo "%U"',uris)]:
                try:expand_exec(command,'N','','/tmp/x.desktop',targets)
                except EntryError:pass
                else:raise AssertionError((command,targets))
            check('single/multiple URI contracts reject target loss, remote-to-local conversion, absent/quoted/duplicate placeholders and executable field substitution')
            assert normalize_uri('file://localhost'+uris[0][7:])==(uris[0],paths[0])
            for uri in ['relative','file://remote/tmp/x','file:///tmp/x?query','file:///tmp/x#fragment','file:///tmp/%00','https://example.invalid/%zz','https://example.invalid/\n','https://example.invalid/\udcff']:
                try:normalize_uri(uri)
                except EntryError:pass
                else:raise AssertionError(uri)
            check('local URI normalization retains percent-encoded filename bytes and refuses remote hosts, malformed encoding, NUL and invalid URI text')
            for suffix in ('?page=1', '#chapter', '?x=%23#part?2'):
                url = 'file:///tmp/a%23b%3Fc%252F' + suffix
                assert normalize_uri(url, reveal_local_file=True) == ('file:///tmp/a%23b%3Fc%252F', '/tmp/a#b?c%2F')
            for url in ('file://remote/tmp/a?x#part', 'file:///tmp/%00#part', 'file:///tmp/a?%ZZ',
                        'file:///tmp/a#bad text', 'file:///tmp/a?' + 'x' * 16384):
                try: normalize_uri(url, reveal_local_file=True)
                except EntryError: pass
                else: raise AssertionError(url)
            check('explicit file reveal ignores query and fragment while validating the full URI and local authority')
            def query(**request):
                before={str(p):sha(p)for root in [config,admin,user,system]for p in root.rglob('*')if p.is_file()}
                completed=subprocess.run([sys.executable,str(ROOT/'scripts/content_handlers.py')],input=json.dumps(request),text=True,capture_output=True,env=env,timeout=15)
                assert completed.returncode==0,completed.stderr
                value=json.loads(completed.stdout);result['queries'].append(dict(request=request,result=value,stderr=completed.stderr,fixture_sources={str(p.relative_to(base)):p.read_text()for root in [config,admin,user,system]for p in root.rglob('*')if p.is_file()}))
                after={str(p):sha(p)for root in [config,admin,user,system]for p in root.rglob('*')if p.is_file()};assert after==before
                return value
            value=query(uri=uris[0]);assert value['status']=='ready'and value['mime_type']=='text/plain'and value['bytes_read']==len(text.read_bytes())
            assert {'user.desktop','system.desktop','nodisplay.desktop'}<={h['desktop_id']for h in value['handlers']}
            assert 'wrong.desktop'not in {h['desktop_id']for h in value['handlers']}
            check('actual shared MIME detection and association lookup include hidden-from-menu handlers without modifying private application or config data')
            app(user, '00-optional.desktop', '%U', 'X-Luma-ExplicitMimeType=image/png;application/pdf;\n')
            png = query(mime_type='image/png')
            assert png['default'] == 'wrong.desktop' and '00-optional.desktop' in {h['desktop_id'] for h in png['handlers']}
            assert query(mime_type='application/pdf')['default'] is None
            (config/'mimeapps.list').write_text('[Default Applications]\nimage/png=00-optional.desktop;\n')
            assert query(mime_type='image/png')['default'] == '00-optional.desktop'
            (config/'mimeapps.list').write_text('[Removed Associations]\nimage/png=00-optional.desktop;\n')
            assert '00-optional.desktop' not in {h['desktop_id'] for h in query(mime_type='image/png')['handlers']}
            (user/'applications/00-optional.desktop').unlink()
            check('explicit handlers respect fallback, user-selected defaults and removed associations')
            (admin/'mimeapps.list').write_text('[Default Applications]\ntext/plain=system.desktop;\n')
            (config/'mimeapps.list').write_text('[Default Applications]\ntext/plain=missing.desktop;wrong.desktop;user.desktop;\n[Removed Associations]\ntext/plain=system.desktop;\n')
            value=query(mime_type='text/plain');assert value['default']=='user.desktop'and'system.desktop'not in {h['desktop_id']for h in value['handlers']}
            (config/'luma-mimeapps.list').write_text('[Default Applications]\ntext/plain=nodisplay.desktop;\n')
            assert query(mime_type='text/plain')['default']=='nodisplay.desktop'
            check('fresh-process MIME Apps lookup honors user/admin and desktop-specific default precedence, missing/unassociated default fallback, and removed associations')
            app(system,'override.desktop');app(user,'override.desktop',extra='Hidden=true\nMimeType=text/plain;\n')
            value=query(mime_type='text/plain');assert'override.desktop'not in {h['desktop_id']for h in value['handlers']}
            (config/'mimeapps.list').write_text('[Added Associations]\nimage/png=user.desktop;\n')
            value=query(mime_type='image/png');assert'user.desktop'in {h['desktop_id']for h in value['handlers']}
            check('Hidden user overrides mask lower handlers while explicit added associations can extend a declared MIME type')
            (system/'applications/mimeapps.list').write_text('[Removed Associations]\ntext/plain=user.desktop;\n')
            (config/'luma-mimeapps.list').write_text('[Added Associations]\napplication/pdf=wrong.desktop;\n[Default Applications]\ntext/plain=user.desktop;\n')
            assert 'user.desktop'in {h['desktop_id']for h in query(mime_type='text/plain')['handlers']}
            assert not query(mime_type='application/pdf')['handlers']
            check('lower data-directory removals cannot alter a higher desktop entry and desktop-specific added-association sections are ignored')
            app(user,'python.desktop','%F','MimeType=text/x-python;\n')
            value=query(mime_type='text/x-python');assert value['default']=='python.desktop'and'user.desktop'in {h['desktop_id']for h in value['handlers']}
            check('a specific MIME handler precedes an explicit text/plain default while shared MIME inheritance supplies fallback choices')
            value=query(uri='https://example.invalid/a%20b');assert value['mime_type']=='x-scheme-handler/https'and value['default']=='remote.desktop'
            assert value['handlers'][0]['argv'][-1]=='https://example.invalid/a%20b'
            assert json.loads(subprocess.check_output(value['handlers'][0]['argv'],text=True,env=env))==['https://example.invalid/a%20b']
            app(user,'binary.desktop','%U','MimeType=application/octet-stream;\n')
            assert not query(uri='luma-unhandled:example')['handlers']
            check('external URI resolution uses its declared scheme handler and preserves the exact URL as one argument without contacting the network')
            (config/'luma-mimeapps.list').unlink();(config/'mimeapps.list').write_text('[Default Applications]\ntext/plain=user.desktop;\n')
            p=user/'applications/user.desktop';p.write_text(p.read_text()+'DBusActivatable=true\n')
            value=query(uri=uris[0]);assert value['default']is None and value['unavailable_default']=='user.desktop'and any(h['desktop_id']=='user.desktop'for h in value['rejected'])
            check('an unsupported explicit default is reported for user choice without silently launching or substituting another application')
            fifo=base/'fifo';os.mkfifo(fifo);assert query(uri=fifo.as_uri())['status']=='error'
            assert query(mime_type='text/*')['status']=='error'
            assert query(uri=Path(os.fsdecode(raw)).as_uri())['status']=='ready'
            assert query(uri=base.as_uri())['mime_type']=='inode/directory'
            assert query(uri=uris[0],identity={})['status']=='error'
            check('actual FIFO and invalid MIME requests fail without blocking; an undecodable filename remains queryable through a file URI')
        result['passed']=True
    except BaseException:result.update(passed=False,error=traceback.format_exc());print(result['error'],flush=True)
    result['sources_unchanged']=all(sha(p)==result['sources'][str(p.relative_to(ROOT))]for p in sources)
    result['passed']=result['passed']and result['sources_unchanged']
    (run/'result.json').write_text(json.dumps(result,ensure_ascii=True,indent=2)+'\n');print(run,flush=True)
    return 0 if result['passed']else 1


if __name__=='__main__':raise SystemExit(main())
