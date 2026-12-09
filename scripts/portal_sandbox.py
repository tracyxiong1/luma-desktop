"""Prepare a pinned user-local bubblewrap for actual portal client checks."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import signal
import re
import time

ROOT=Path(__file__).resolve().parents[1]
LOCK=ROOT/'dependencies/portal/sandbox.json'
def digest(path):return hashlib.sha256(path.read_bytes()).hexdigest()
def directory():return ROOT/'.local/portal-sandboxes'/digest(LOCK)


def verify(target=None):
    target=Path(target)if target else directory();lock=json.loads(LOCK.read_text())
    if lock['schema']!='luma.portal-sandbox.v1':raise ValueError('Invalid sandbox tool lock')
    for name,expected in lock['files'].items():
        path=target/name
        if (path.is_symlink()or not path.is_file()or digest(path)!=expected['sha256']
                or bool(path.stat().st_mode&0o111)!=expected['executable']or path.stat().st_mode&0o6000):
            raise ValueError('Sandbox tool file mismatch: '+name)
    return target


def prepare():
    target=directory()
    if target.exists():return verify(target)
    lock=json.loads(LOCK.read_text());cache=ROOT/'.local/portal-sandbox-debs';cache.mkdir(parents=True,exist_ok=True)
    archives=[]
    for package in lock['packages']:
        archive=cache/package['archive']
        if not archive.exists():subprocess.run(['apt-get','download',package['name']+'='+package['version']],cwd=cache,check=True)
        if digest(archive)!=package['sha256']or archive.stat().st_size!=package['bytes']:
            raise ValueError('Sandbox package checksum mismatch')
        archives.append(archive)
    target.parent.mkdir(parents=True,exist_ok=True);stage=Path(tempfile.mkdtemp(prefix='prepare-',dir=target.parent))
    try:
        for archive in archives:subprocess.run(['dpkg-deb','-x',str(archive),str(stage)],check=True)
        for path in stage.rglob('*'):
            if path.is_file()and not path.is_symlink():path.chmod(0o555 if path.stat().st_mode&0o111 else 0o444)
        verify(stage)
        for parent,dirs,files in os.walk(stage,topdown=False):Path(parent).chmod(0o555)
        try:stage.rename(target)
        except FileExistsError:verify(target)
    finally:
        if stage.exists():
            for parent,dirs,files in os.walk(stage):Path(parent).chmod(0o700)
            shutil.rmtree(stage)
    return target


class Client:
    """Actual private-root client with an app-specific FUSE view and bus proxy.

    Flatpak metadata is a fixture in a real mount namespace. This helper does
    not install Flatpak or claim its complete confinement/identity guarantees.
    """
    def __init__(self,session,workspace,app_id):
        if not re.fullmatch(r'org\.luma\.[A-Za-z][A-Za-z0-9.]*',app_id):raise ValueError('Invalid fixture application ID')
        self.session=session;self.path=Path(workspace).resolve();self.path.mkdir(mode=0o700);self.app_id=app_id;self.processes=[];self.namespace_fds=[];self.sequence=0
        pid=session['session_pid'];birth=lambda:Path('/proc',str(pid),'stat').read_text().rsplit(') ',1)[1].split()[19]
        if birth()!=session['session_start_ticks']:raise RuntimeError('The original document session exited')
        try:
            for name in ('user','mnt'):self.namespace_fds.append(os.open('/proc/'+str(pid)+'/ns/'+name,os.O_RDONLY|os.O_CLOEXEC))
            if birth()!=session['session_start_ticks']:raise RuntimeError('The original namespace owner changed')
            self.start()
        except BaseException:self.close();raise

    def root(self):
        args=[str(self.tool/'usr/bin/bwrap'),'--die-with-parent','--unshare-user','--unshare-pid','--unshare-ipc','--unshare-uts','--unshare-net','--cap-drop','ALL','--clearenv']
        for source in ('/usr','/lib','/lib64'):
            if Path(source).exists():args+=['--ro-bind',source,source]
        args+=['--proc','/proc','--dev','/dev','--tmpfs','/tmp','--dir','/app','--dir','/home/sandbox',
            '--ro-bind',str(self.path/'flatpak-info'),'/.flatpak-info','--chdir','/app',
            '--setenv','HOME','/home/sandbox','--setenv','LANG','C.UTF-8','--setenv','PATH','/usr/bin:/bin']
        return args

    def in_session_namespace(self, args):
        enter = [f'--{option}=/proc/self/fd/{fd}' for (name, option), fd in
                 zip((('user', 'user'), ('mnt', 'mount')), self.namespace_fds)
                 if os.fstat(fd).st_ino != os.stat('/proc/self/ns/'+name).st_ino]
        return ['/usr/bin/nsenter', '--preserve-credentials', *enter, '--', *args] if enter else args

    def spawn(self,args,label,pipe=False):
        with (self.path/(label+'-info.json')).open('wb')as info,(self.path/(label+'.log')).open('wb')as log,(self.path/(label+'-stderr.log')).open('wb')as error:
            marker=args.index('--');args=args[:marker]+['--info-fd',str(info.fileno())]+args[marker:]
            process=subprocess.Popen(self.in_session_namespace(args),
                stdin=subprocess.PIPE if pipe else subprocess.DEVNULL,stdout=log,stderr=error,
                pass_fds=(*self.namespace_fds,info.fileno()),start_new_session=True)
        self.processes.append(process);return process

    def start(self):
        from portal_runtime import verify as runtime

        self.tool = verify()
        self.runtime = runtime()
        (self.path/'flatpak-info').write_text('[Application]\nname='+self.app_id+'\n[Instance]\ninstance-id='+self.app_id+'\n')
        address=self.session['dbus_address']
        if not address.startswith('unix:path='):raise ValueError('The fixture requires a filesystem bus socket')
        upstream=address[len('unix:path='):].split(',',1)[0]
        proxy=self.root()+['--ro-bind',upstream,'/upstream/bus','--bind',str(self.path),'/client',
            '--ro-bind',str(self.tool/'usr/bin/xdg-dbus-proxy'),'/app/proxy',
            '--','/app/proxy','unix:path=/upstream/bus','/client/bus','--filter','--log',
            '--talk=org.freedesktop.portal.Desktop','--talk=org.freedesktop.portal.Documents']
        self.proxy=self.spawn(proxy,'proxy')
        deadline=time.monotonic()+10
        while not(self.path/'bus').exists():
            if self.proxy.poll()is not None or time.monotonic()>deadline:raise RuntimeError('The actual filtered bus proxy did not start: '+(self.path/'proxy-stderr.log').read_text())
            time.sleep(.02)
        directory=self.session['runtime'];app=self.root()+[
            '--ro-bind',str(self.path/'bus'),'/app/bus',
            '--ro-bind',str(self.runtime),'/app/dbus-runtime','--ro-bind',str(ROOT/'scripts/document_portal_probe.py'),'/app/probe.py']
        if self.session.get('portal_documents_pid') is not None:
            app += ['--bind', directory+'/doc/by-app/'+self.app_id, directory+'/doc']
        app += [
            '--setenv','XDG_RUNTIME_DIR',directory,'--setenv','DBUS_SESSION_BUS_ADDRESS','unix:path=/app/bus',
            '--','/usr/bin/python3','/app/probe.py']
        self.app=self.spawn(app,'app',pipe=True)

    def events(self):
        return [json.loads(line)for line in (self.path/'app.log').read_text().splitlines(keepends=True)if line.endswith('\n')and line.strip()]

    def send(self,command,**values):
        self.sequence+=1;request=dict(id=self.sequence,command=command,**values)
        with(self.path/'commands.jsonl').open('a')as log:log.write(json.dumps(request,ensure_ascii=True)+'\n')
        self.app.stdin.write(json.dumps(request,ensure_ascii=True).encode()+b'\n');self.app.stdin.flush();return self.sequence

    def close(self):
        for process in reversed(self.processes):
            if process.poll()is None:
                try:os.killpg(process.pid,signal.SIGTERM)
                except ProcessLookupError:pass
            try:process.wait(timeout=5)
            except subprocess.TimeoutExpired:os.killpg(process.pid,signal.SIGKILL);process.wait()
        for fd in self.namespace_fds:os.close(fd)
        self.namespace_fds=[]


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--check',action='store_true');args=parser.parse_args()
    target=verify()if args.check else prepare()
    print(json.dumps(dict(directory=str(target),lock_sha256=digest(LOCK),binary_sha256=digest(target/'usr/bin/bwrap'))))
