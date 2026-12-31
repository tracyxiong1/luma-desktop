"""Actual Document Portal readiness and owned private-namespace cleanup."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys

from portal_supervision import PortalProcess

BUS_NAME = 'org.freedesktop.portal.Documents'
PERMISSION_STORE_BUS_NAME = 'org.freedesktop.impl.portal.PermissionStore'
FLATPAK_RUNTIME_ROOT = Path('/run/user')
FLATPAK_SESSION_FLAG = '--with-flatpak-document-portal'


def reserve_bus_activation(runtime, *, queue_permission_calls=False):
    # The session supervisor must be the only source of replacements.
    services = runtime/'dbus-1/services'
    services.mkdir(mode=0o700, parents=True)
    (services/(BUS_NAME+'.service')).write_text(f'[D-BUS Service]\nName={BUS_NAME}\nExec=/usr/bin/false\n')
    if queue_permission_calls:
        # A successful activation command leaves calls pending in dbus-daemon
        # until the supervisor's replacement bridge takes the public name.
        name = PERMISSION_STORE_BUS_NAME
        (services/(name+'.service')).write_text(f'[D-BUS Service]\nName={name}\nExec=/usr/bin/true\n')


def namespace():
    mappings=[list(map(int,line.split()))for line in Path('/proc/self/uid_map').read_text().splitlines()]
    if os.getuid()!=0 or len(mappings)!=1 or mappings[0][0]!=0 or mappings[0][2]!=1:
        raise RuntimeError('Document Portal requires scripts/run-session.sh --with-document-portal in its private user/mount namespace')
    capabilities=next(line.split(':',1)[1]for line in Path('/proc/self/status').read_text().splitlines()if line.startswith('CapEff:'))
    if not int(capabilities,16)&(1<<21):raise RuntimeError('The private document namespace lacks its mount capability')
    mounts=Path('/proc/self/mountinfo').read_text().splitlines()
    if any(any(v.startswith(('shared:','master:'))for v in line.split(' - ',1)[0].split()[6:])for line in mounts):
        raise RuntimeError('Document Portal requires private mount propagation')
    return dict(uid_map=mappings,user=os.readlink('/proc/self/ns/user'),mount=os.readlink('/proc/self/ns/mnt'),mapped_parent_uid=mappings[0][1])


def mount_at(path):
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        left,right=line.split(' - ',1);fields=left.split()
        if fields[4]==str(path):
            return dict(id=int(fields[0]),device=fields[2],path=fields[4],filesystem=right.split()[0],raw=line)
    return None


def flatpak_runtime(runtime):
    mount = mount_at(FLATPAK_RUNTIME_ROOT)
    if mount is None or mount['filesystem'] != 'tmpfs':
        raise RuntimeError('Start Flatpak document sessions through scripts/run-session.sh')
    session = FLATPAK_RUNTIME_ROOT/str(os.getuid())
    # The session controls keep using the same backing directory from outside
    # this mount namespace. Flatpak can find the sockets and FUSE mount here.
    session.symlink_to(runtime, target_is_directory=True)
    return session


def document_mount_at(runtime):
    return mount_at(Path(runtime).resolve(strict=True)/'doc')


async def query(runtime,pid,bus_address):
    from portal_runtime import verify
    sys.path.insert(0,str(verify()))
    from dbus_next import Message,MessageType
    from dbus_next.aio import MessageBus
    bus=await MessageBus(bus_address=bus_address).connect()
    try:
        async def call(destination,path,interface,member,signature='',body=[]):
            return await asyncio.wait_for(bus.call(Message(destination=destination,path=path,interface=interface,member=member,signature=signature,body=body)),2)
        owner=await call('org.freedesktop.DBus','/org/freedesktop/DBus','org.freedesktop.DBus','GetNameOwner','s',[BUS_NAME])
        if owner.message_type!=MessageType.METHOD_RETURN:return None
        original=await call('org.freedesktop.DBus','/org/freedesktop/DBus','org.freedesktop.DBus','GetConnectionUnixProcessID','s',owner.body)
        if original.message_type!=MessageType.METHOD_RETURN or original.body!=[pid]:
            raise RuntimeError('Document Portal bus owner differs from the original launched process')
        reply=await call(owner.body[0],'/org/freedesktop/portal/documents','org.freedesktop.portal.Documents','GetMountPoint')
        if reply.message_type!=MessageType.METHOD_RETURN:return None
        raw=bytes(reply.body[0]);expected=Path(runtime)/'doc'
        if raw!=os.fsencode(expected)+b'\0':raise RuntimeError('Document Portal returned an unexpected mount point')
        mount=document_mount_at(runtime)
        if mount is None:return None
        if mount['filesystem']!='fuse.portal':raise RuntimeError('The document store is not an actual portal FUSE mount')
        return dict(pid=pid,owner=owner.body[0],mount=mount,namespace=namespace())
    finally:bus.disconnect()


def ready(runtime,process,bus_address):return asyncio.run(query(runtime,process.pid,bus_address))


def unmount(runtime,prefix,original,*,detach=False):
    """After child reaping, detach only this session's original FUSE mount."""
    path=Path(runtime).resolve(strict=True)/'doc';current=mount_at(path)
    if current is None:return dict(unmounted=True,already_removed=True)
    namespace()
    if original is None or current!=original['mount'] or current['filesystem']!='fuse.portal':
        raise RuntimeError('Refusing to unmount a changed document mount')
    helper=Path(prefix)/'bin/fusermount3'
    options = ['-u', '-z'] if detach else ['-u']
    result=subprocess.run([str(helper),*options,str(path)],capture_output=True,text=True,timeout=5)
    # The portal can remove its mount after the identity check but before the helper runs.
    if mount_at(path) is not None:
        raise RuntimeError('The original document mount could not be removed: '+result.stderr[:256])
    return dict(unmounted=True, already_removed=False, original=current, helper_exit=result.returncode)


class DocumentMount:
    """Verify and detach mount generations off the session watchdog's thread."""
    def __init__(self, runtime, prefix, bus_address, run):
        self.runtime, self.prefix, self.bus_address = runtime, prefix, bus_address
        self.run = run
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='document-mount')
        self.checking = self.detaching = None
        self.state = None
        self.error = None

    def finish_check(self):
        try:
            state = self.checking.result()
        except (OSError, RuntimeError, TimeoutError, ValueError):
            state = None
        finally:
            self.checking = None
        if state is not None:
            self.state = state
            temporary = self.run/'document-state.tmp'
            temporary.write_text(json.dumps(state, indent=2)+'\n')
            temporary.replace(self.run/'document-state.json')
        return state

    def ready(self, process):
        if self.checking is None:
            self.checking = self.worker.submit(ready, self.runtime, process, self.bus_address)
        if not self.checking.done():
            return False
        return self.finish_check() is not None

    def retired(self):
        if self.checking is not None:
            if not self.checking.done():
                return False
            self.finish_check()
        if self.detaching is not None:
            if not self.detaching.done():
                return False
            try:
                self.detaching.result()
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                self.error = str(error)
                print(f'Cannot retire the Document Portal mount: {error}', file=sys.stderr, flush=True)
                return False
            finally:
                self.detaching = None
        if document_mount_at(self.runtime) is None:
            self.state = None
            return True
        self.detaching = self.worker.submit(unmount, self.runtime, self.prefix, self.state, detach=True)
        return False

    def close(self):
        self.worker.shutdown(wait=True)
        if self.checking is not None:
            self.finish_check()


class DocumentPortal(PortalProcess):
    def tick(self, enabled=True):
        if self.owner.error is not None:
            self.status = 'failed'
            return
        alive = self.process is not None and self.process.poll() is None
        super().tick(enabled=enabled if alive else self.owner.retired() and enabled)
        if self.owner.error is not None:
            self.status = 'failed'

    def state(self):
        state = self.owner.state if self.status == 'running' else None
        return dict(**super().state(), portal_documents=self.status, portal_document_state=state,
                    portal_document_error=self.owner.error)


def main():
    from display_lease import user_key

    mode, args = sys.argv[1:2], sys.argv[2:]
    root = Path(__file__).parents[1]
    python = str(root/'.local/venv/bin/python') if (root/'bundle.json').is_file() else '/usr/bin/python3'
    command = [python, str(Path(__file__).with_name('run-session.py')), *args]
    if mode == ['--enter-flatpak-session']:
        namespace()
        if FLATPAK_RUNTIME_ROOT.is_symlink() or not FLATPAK_RUNTIME_ROOT.is_dir():
            raise RuntimeError('Expected the standard /run/user directory')
        subprocess.run(['/usr/bin/mount', '-t', 'tmpfs', '-o', 'mode=0755,nosuid,nodev,noexec',
                        'tmpfs', str(FLATPAK_RUNTIME_ROOT)], check=True)
        os.execv(command[0], command)
    if mode != ['--launch-session']:
        raise SystemExit('Use scripts/run-session.sh --with-document-portal')
    os.environ.setdefault('LUMA_DISPLAY_LEASE_UID', user_key())
    try:
        namespace()
    except RuntimeError:
        mapping = ['--user', '--map-root-user']
    else:
        mapping = []
    flatpak = FLATPAK_SESSION_FLAG in args
    if flatpak:
        command = [python, __file__, '--enter-flatpak-session', *args]
    if mapping or flatpak:
        command = ['/usr/bin/unshare', *mapping, '--mount', '--propagation', 'private', *command]
    os.execv(command[0], command)


if __name__=='__main__':
    main()
