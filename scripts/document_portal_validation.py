"""Actual sandbox file access after genuine Qt FileChooser acceptance."""
import base64
import ctypes
import json
import os
from pathlib import Path
import signal
import sys
from urllib.parse import quote_from_bytes, urlsplit,unquote_to_bytes
from portal_sandbox import Client
from document_portal_control import documents,sender_pid
from validation import wait
from validation_remote import _transport
from capture import capture


def enter_namespace(script):
    from portal_documents import namespace
    from display_lease import user_key

    os.environ.setdefault('LUMA_DISPLAY_LEASE_UID', user_key())
    try:
        namespace()
    except RuntimeError:
        # The validator and bus must share a UID mapping for EXTERNAL authentication.
        os.execv('/usr/bin/unshare', ['unshare', '--user', '--map-root-user', '--mount',
                                    '--propagation', 'private', sys.executable, str(script), *sys.argv[1:]])
    if ctypes.CDLL(None).prctl(36, 1, 0, 0, 0):
        raise RuntimeError('Cannot supervise the original sandbox descendants')


def reap_adopted():
    reaped = []
    children = Path('/proc/self/task', str(os.getpid()), 'children')

    def reap():
        for pid in map(int, children.read_text().split()):
            before = _transport.identity(pid)
            try:
                ended, status = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                continue
            if ended:
                reaped.append(dict(process=before, wait_status=status))
        return not children.read_text().split()

    wait(reap, 'actual adopted portal/UI children reaped', 10)
    return reaped


def serial(value):
    if isinstance(value,bytes):return list(value)
    if isinstance(value,dict):return {k:serial(v)for k,v in value.items()}
    if isinstance(value,(list,tuple)):return [serial(v)for v in value]
    return value


def descendants(roots):
    result={};todo=list(roots)
    while todo:
        pid=todo.pop()
        if pid in result:continue
        original=_transport.identity(pid)
        if original is None:continue
        result[pid]=original
        if len(result)>64:raise RuntimeError('Unexpected sandbox process tree')
        try:todo.extend(map(int,Path('/proc',str(pid),'task',str(pid),'children').read_text().split()))
        except FileNotFoundError:pass
    return result


class SandboxValidation:
    def __init__(self,**context):
        self.__dict__.update(context);self.clients=[];self.result['documents']=dict(calls=[],access=[],clients={})
        self.flatpak_fixture = context.get('flatpak_fixture')
        self.proxies = {}
        def client(suffix, app_id):
            if self.flatpak_fixture:
                from flatpak_document_client import FlatpakDocumentClient

                return FlatpakDocumentClient(self.session, self.run/suffix, app_id, self.flatpak_fixture)
            return Client(self.session, self.run/suffix, app_id)

        try:
            self.a=client('sandbox-a','org.luma.SandboxProbeA');self.clients.append(self.a)
            self.b=client('sandbox-b','org.luma.SandboxProbeB');self.clients.append(self.b)
        except BaseException:self.close();raise

    def event(self,client,kind,identifier=None,handle=None):
        def ready():
            events=client.events()
            if client.app.poll()is not None:raise RuntimeError((client.path/'app-stderr.log').read_text())
            errors=[e for e in events if e['event'] in ('error', 'request-error')
                    and e['event'] != kind and e.get('id') == identifier]
            if errors:raise RuntimeError(errors[-1])
            return next((e for e in events if e['event']==kind and(identifier is None or e.get('id')==identifier)and(handle is None or e.get('handle')==handle)),None)
        return wait(ready,'actual sandbox '+kind,20)

    def access(self,client,kind,path,**values):
        n=client.send(kind,path=path,**values);event=self.event(client,'access',n)
        self.result['documents']['access'].append(dict(app_id=client.app_id,event=event));return event

    def call(self,member,signature='',body=[]):
        reply=documents(self.session,member,signature,body)
        self.result['documents']['calls'].append(dict(member=member,body=serial(body),reply=serial(reply)))
        return reply

    def doc_id(self,uri):
        path=Path(os.fsdecode(unquote_to_bytes(urlsplit(uri).path)))
        runtime = self.session.get('xdg_runtime_dir', self.session['runtime'])
        relative=path.relative_to(Path(runtime)/'doc');assert len(relative.parts)==2,uri
        return relative.parts[0]

    def check_identities(self):
        for client in self.clients:
            ready=self.event(client,'ready');assert ready['permission_store_error']=='org.freedesktop.DBus.Error.ServiceUnknown',ready
            assert int(ready['capabilities'].split(':')[1],16)==0,ready
            assert ready['no_new_privileges'].split(':')[1].strip()=='1',ready
            pid = sender_pid(self.session, ready['sender'])
            proxy = Path('/proc', str(pid))
            metadata = (proxy/'root/.flatpak-info').read_text()
            evidence = dict(ready=ready, proxy_pid=pid, proxy_metadata=metadata)
            if self.flatpak_fixture:
                assert (proxy/'exe').samefile(client.proxy_binary)
                instance = client.instance(metadata)
                assert client.instance(ready['metadata']) == instance
                assert instance['pid'] in descendants([client.app.pid])
                evidence['flatpak_instance'] = instance
                process = _transport.identity(pid)
                assert process is not None
                evidence['proxy_process'] = process
                self.proxies[pid] = process['start_ticks']
            else:
                tree = descendants([client.proxy.pid])
                assert pid in tree and metadata == (client.path/'flatpak-info').read_text()
                evidence['proxy_process'] = tree[pid]
            self.result['documents']['clients'][client.app_id] = evidence
            assert not self.access(client,'writable','/.flatpak-info')['allowed']

    def replacement(self, session_directory):
        original = self.session

        def current_session():
            current = json.loads((session_directory/'session.json').read_text())
            if current['portal_status'] == 'running' and current['portal_documents_pid'] != original['portal_documents_pid']:
                return current
            return None

        current = wait(current_session, 'the new document mount and portal backend are ready', 25)
        new_mount = current['portal_document_state']['mount']
        mounts = Path('/proc', str(current['session_pid']), 'mountinfo').read_text().splitlines()
        assert new_mount['filesystem'] == 'fuse.portal' and new_mount['raw'] in mounts
        assert new_mount['path'] == str(Path(original['runtime'])/'doc')
        assert new_mount != original['portal_document_state']['mount']
        assert current['portal_documents_pid'] == sender_pid(original, 'org.freedesktop.portal.Documents')
        assert current['portal_backend_pid'] != original['portal_backend_pid']
        assert current['portal_last_documents_exit'] == -signal.SIGKILL
        for field in ('portal_permission_pid', 'portal_frontend_pid', 'shell_pid', 'compositor_pid'):
            assert current[field] == original[field]
        return current

    def close(self):
        proxies = [pid for pid, start in self.proxies.items()
                   if (process := _transport.identity(pid)) and process['start_ticks'] == start]
        original=descendants([*(p.pid for c in self.clients for p in c.processes), *proxies])
        for client in reversed(self.clients):client.close()
        def retired():
            for pid,before in original.items():
                value=_transport.identity(pid)
                if value and value['start_ticks']==before['start_ticks']and value['state']=='Z':
                    # Only an original descendant adopted by this validator's
                    # subreaper may be reaped; never accept a zombie as gone.
                    try:os.waitpid(pid,os.WNOHANG)
                    except ChildProcessError:pass
            return all(not(v:=_transport.identity(pid))or v['start_ticks']!=before['start_ticks']for pid,before in original.items())
        wait(retired,'actual sandbox and proxy processes reaped',10)
        self.result.setdefault('documents',{})['cleanup']=dict(processes=original,all_retired=True)


class Validation(SandboxValidation):
    def request(self,client,method='OpenFile',*, start_at=None, observe_start=False, **options):
        n=client.send('request',method=method,options=options)
        handle=self.event(client,'request',n)['handle'];self.adopt(handle)
        if start_at is None and not observe_start:
            self.navigate(self.folder)
        else:
            wait(lambda: (view := self.ui())['path'] and not view['browser_busy']
                 and (start_at is None or view['path'] == str(start_at)),
                 'the sandbox chooser initial location settles')
        assert self.ui()['app_id']==client.app_id,self.ui()
        return handle

    def response(self,client,handle,expected):
        event=self.event(client,'response',handle=handle);assert event['response']==expected,event
        wait(lambda:not self.window(),'original sandbox chooser removed');return event['results']

    def check_open_editing(self, send):
        self.check_identities()

        def set_editing(allowed):
            view = self.ui()['ui']
            assert 'allowEditing' in view, 'the chooser does not offer an editing permission'
            compact = view['options']['enabled']
            if compact:
                self.click('options')
                wait(lambda: self.ui()['ui']['optionsOpen'] and self.ui()['ui']['allowEditing']['focused'],
                     'the compact options give the editing permission keyboard focus')
                send('key', 'space')
            else:
                self.click('allowEditing')
            wait(lambda: self.ui()['ui']['editingAllowed'] == allowed, 'the requested editing option is shown')
            if compact:
                send('key', 'Escape')
                wait(lambda: not self.ui()['ui']['optionsOpen'], 'the chooser returns from its options')

        def open_target(name):
            handle = self.request(self.a)
            self.choose(name)
            assert self.ui()['ui'].get('editingAllowed', False) is False
            return handle

        def finish_open(handle, file, *, writable):
            self.click('accept')
            uri, = self.response(self.a, handle, 0)['uris']
            info = self.call('Info', 's', [self.doc_id(uri)])
            assert os.fsdecode(bytes(info[0]).rstrip(b'\0')) == str(file), info
            permissions = info[1][self.a.app_id]
            assert 'read' in permissions and ('write' in permissions) == writable, info
            assert self.b.app_id not in info[1], info
            assert self.access(self.a, 'writable', uri)['allowed'] == writable
            assert not self.access(self.b, 'read', uri)['allowed']
            assert not self.access(self.b, 'writable', uri)['allowed']
            original = self.access(self.a, 'read', uri)
            assert original['allowed'] and base64.b64decode(original['data']) == file.read_bytes()
            assert not self.access(self.a, 'read', str(file))['allowed']
            assert file.read_bytes() == b'Original document'

        editable = self.folder/'Editable document.txt'
        read_only = self.folder/'Read-only document.txt'
        for file in (editable, read_only):
            file.write_bytes(b'Original document')
        read_only.chmod(0o400)
        first = open_target(editable.name)
        finish_open(first, editable, writable=False)
        self.record('a new OpenFile request defaults to a read-only Flatpak document')

        explicit = open_target(editable.name)
        set_editing(True)
        finish_open(explicit, editable, writable=True)
        self.record('explicit editing grants O_WRONLY on the exact existing file to just the requesting Flatpak app')

        blocked = open_target(read_only.name)
        set_editing(True)
        self.click('accept')
        wait(lambda: 'selected file is read-only' in self.ui()['message'], 'the host read-only file refuses editing')
        assert not any(event['event'] == 'response' and event['handle'] == blocked for event in self.a.events())
        set_editing(False)
        finish_open(blocked, read_only, writable=False)
        self.record('a read-only host file stays in the chooser until the user turns editing off')

    def checks(self):
        self.check_identities()
        for client in self.clients:
            assert not self.access(client,'read',str(self.folder/'01 <b>中文.txt'))['allowed']
        self.record('two real private-root clients cannot read the host fixture or change their metadata, have zero effective capabilities and are denied the private permission-store bus name')
        h=self.request(self.a);self.choose('01 <b>中文.txt')
        capture(self.session['display'],self.session['xauthority'],self.run/'chooser-sandbox-open.png',self.session['host_window'])
        self.click('accept');opened=self.response(self.a,h,0)
        assert len(opened['uris'])==1,opened
        self.open_uri=opened['uris'][0];doc=self.doc_id(self.open_uri);info=self.call('Info','s',[doc])
        read=self.access(self.a,'read',self.open_uri);assert read['allowed']and base64.b64decode(read['data'])==(self.folder/'01 <b>中文.txt').read_bytes()
        assert not self.access(self.b,'read',self.open_uri)['allowed']
        assert not self.access(self.a,'read',str(self.folder/'01 <b>中文.txt'))['allowed']
        writable=self.access(self.a,'writable',self.open_uri)
        assert not writable['allowed'],dict(reason='a read-only OpenFile must not grant write access',info=serial(info),writable=writable)
        assert 'write'not in info[1].get(self.a.app_id,[])and self.b.app_id not in info[1],info
        self.record('a genuinely approved OpenFile exports a readable read-only FUSE URI for its exact application; the original host path and other application view stay inaccessible')
        self.call('RevokePermissions','ssas',[doc,self.a.app_id,['read']])
        assert not self.access(self.a,'read',self.open_uri)['allowed']
        self.record('actual Document Portal read permission revocation denies a fresh open of the previously approved application URI')
        h=self.request(self.a,'SaveFile',current_name='sandbox-created.txt');self.click('accept');saved=self.response(self.a,h,0)
        assert len(saved['uris'])==1,saved
        self.saved_uri=saved['uris'][0];self.doc_id(self.saved_uri);data=b'saved by the actual scoped portal client'
        assert self.access(self.a,'write',self.saved_uri,data=base64.b64encode(data).decode())['allowed']
        assert(self.folder/'sandbox-created.txt').read_bytes()==data
        assert not self.access(self.b,'read',self.saved_uri)['allowed']
        self.record('a genuinely approved SaveFile lets the original sandbox client exclusively create and sync its exported file while the other application cannot read that URI')

        file_hint = list(unquote_to_bytes(urlsplit(self.saved_uri).path) + b'\0')
        before = self.call('List', 's', [self.a.app_id])
        handle = self.request(self.a, 'SaveFile', start_at=self.folder, current_file=file_hint,
                              current_name='unused draft.txt')
        assert self.ui()['file_name'] == 'sandbox-created.txt'
        assert self.call('List', 's', [self.a.app_id]) == before
        self.click('accept')
        wait(lambda: self.ui()['ui'].get('overwriteReady'), 'saving the hinted document requires explicit overwrite review')
        self.click('overwriteYes')
        [reopened] = self.response(self.a, handle, 0)['uris']
        assert self.doc_id(reopened) == self.doc_id(self.saved_uri)
        assert (self.folder/'sandbox-created.txt').read_bytes() == data
        self.record('SaveFile resolves the original exported file, prefills its name and returns it only after overwrite review')

        before = self.call('List', 's', [self.b.app_id])
        handle = self.request(self.b, 'SaveFile', start_at=self.folder.parent, current_file=file_hint,
                              current_name='fresh draft.txt')
        assert self.ui()['file_name'] == 'fresh draft.txt'
        self.click('cancel')
        self.response(self.b, handle, 1)
        assert self.call('List', 's', [self.b.app_id]) == before
        self.record('an unavailable current file leaves another app’s suggested save name and permissions intact')

        h=self.request(self.b);self.choose('02-other.txt');self.click('accept');other=self.response(self.b,h,0)['uris'][0]
        assert self.access(self.b,'read',other)['allowed']and not self.access(self.a,'read',other)['allowed']
        self.record('the second application receives its own actual export without exposing it through the first application mount')
        h=self.request(self.a,'SaveFiles',files=[list(b'sandbox-batch.txt\0')]*2);self.click('currentFolder')
        wait(lambda:self.ui()['ui'].get('overwriteReady'),'actual sandbox batch review');self.click('overwriteYes');batch=self.response(self.a,h,0)
        assert len(batch['uris'])==2 and len(set(batch['uris']))==2,batch
        for index,uri in enumerate(batch['uris']):
            payload=('actual sandbox batch '+str(index)).encode();self.doc_id(uri)
            assert self.access(self.a,'write',uri,data=base64.b64encode(payload).decode())['allowed']
            expected='sandbox-batch.txt'if not index else'sandbox-batch (1).txt'
            assert(self.folder/expected).read_bytes()==payload and not self.access(self.b,'read',uri)['allowed']
        self.record('real SaveFiles approval exports two distinct ordered write locations which the original client creates through its actual FUSE view and the other app cannot open')
        before=self.call('List','s',[self.a.app_id]);h=self.request(self.a);self.click('cancel');self.response(self.a,h,1)
        assert self.call('List','s',[self.a.app_id])==before
        self.record('actual Cancel adds no document grant for the original sandbox caller')

        handle = self.request(self.a, directory=True)
        self.click('currentFolder')
        [directory_uri] = self.response(self.a, handle, 0)['uris']
        directory_id = self.doc_id(directory_uri)

        def observed_start(client, method, expected, selector, uri, expected_name=None, **options):
            before = self.call('List', 's', [client.app_id])
            hint = list(unquote_to_bytes(urlsplit(uri).path) + b'\0')
            handle = self.request(client, method, observe_start=True, **{selector: hint}, **options)
            view = self.ui()
            actual = view['path']
            actual_name = view['file_name']
            self.click('cancel')
            self.response(client, handle, 1)
            assert self.call('List', 's', [client.app_id]) == before
            self.result['documents'].setdefault('directory_hints', []).append(
                dict(app_id=client.app_id, method=method, expected=str(expected), actual=actual,
                     selector=selector, expected_name=expected_name, actual_name=actual_name))
            return actual == str(expected) and (expected_name is None or actual_name == expected_name)

        granted_open = observed_start(self.a, 'OpenFile', self.folder, 'current_folder', directory_uri)
        unrelated_open = observed_start(self.b, 'OpenFile', self.folder.parent, 'current_folder', directory_uri)
        saves = []
        for method, options in (('SaveFile', {'current_name': 'draft.txt'}),
                                ('SaveFiles', {'files': [list(b'draft.txt\0')]})):
            saves.append(observed_start(self.a, method, self.folder, 'current_folder', directory_uri, **options))
        self.record('single and batch saves start in an already granted directory without acquiring another grant', all(saves))

        nested = self.folder/'Nested'/'Shared documents'
        nested.mkdir()
        name = '笔记.txt'
        (nested/name).write_text('existing document inside the granted directory')
        nested_uri = directory_uri+'/'+quote_from_bytes(os.fsencode(nested.relative_to(self.folder)))
        file_uri = nested_uri+'/'+quote_from_bytes(os.fsencode(name))
        assert self.access(self.a, 'read', file_uri)['allowed']
        assert not self.access(self.b, 'read', file_uri)['allowed']
        # The historical frontend discards suffixes of a document-view path.
        # Its explicit host hints still exercise the backend's grant check.
        folder_hint = nested_uri if self.flatpak_fixture else nested.as_uri()
        existing_hint = file_uri if self.flatpak_fixture else (nested/name).as_uri()
        opened = observed_start(self.a, 'OpenFile', nested, 'current_folder', folder_hint+'/')
        self.record('opening with a preserved nested folder hint starts inside the granted directory', opened)
        saved = observed_start(self.a, 'SaveFile', nested, 'current_file', existing_hint,
                               expected_name=name, current_name='Untitled')
        self.record('saving an existing document under a directory grant preserves its parent and file name', saved)
        batch = dict(files=[list(b'draft.txt\0')])
        inside = observed_start(self.a, 'SaveFiles', nested, 'current_folder', folder_hint, **batch)
        outside = observed_start(self.b, 'SaveFiles', self.folder.parent, 'current_folder', folder_hint, **batch)
        if self.flatpak_fixture:
            exact_directory = directory_uri.rstrip('/') + '/'
            directory_open = observed_start(self.a, 'OpenFile', self.folder, 'current_folder', exact_directory)
            directory_save = observed_start(self.a, 'SaveFile', self.folder, 'current_folder', exact_directory,
                                            expected_name='draft.txt', current_name='draft.txt')
            unrelated_start = observed_start(self.b, 'OpenFile', self.folder.parent, 'current_folder', exact_directory)
            self.record('the original Portal preserves an exact directory grant with the directory separator and the other app has no corresponding hint',
                        directory_open and directory_save and unrelated_start)
        self.call('RevokePermissions', 'ssas', [directory_id, self.a.app_id, ['read']])
        revoked = observed_start(self.a, 'SaveFiles', self.folder.parent, 'current_folder', folder_hint, **batch)
        self.record('batch save honors a nested folder only while the requesting application has its directory grant',
                    inside and outside and revoked)
        self.record('the same directory hint opens the granted app’s host folder and leaves the unrelated app at Home without granting either app new access',
                    granted_open and unrelated_open)
        self.document_birth=_transport.identity(self.session['portal_documents_pid']);assert self.document_birth

    def fault(self):
        h = self.request(self.a)
        pid = self.session['portal_documents_pid']
        supervisor = self.session['session_pid']
        fd, supervisor_fd = os.pidfd_open(pid), os.pidfd_open(supervisor)
        try:
            signal.pidfd_send_signal(supervisor_fd, signal.SIGSTOP)
            try:
                wait(lambda: _transport.identity(supervisor)['state'] == 'T', 'the replacing supervisor is paused', 2)
                assert _transport.identity(pid)['start_ticks'] == self.document_birth['start_ticks']
                signal.pidfd_send_signal(fd, signal.SIGKILL)

                def document_owner_gone():
                    try:
                        sender_pid(self.session, 'org.freedesktop.portal.Documents')
                    except RuntimeError as error:
                        return error.args[0][0] == 'org.freedesktop.DBus.Error.NameHasNoOwner'
                    return False

                wait(document_owner_gone, 'the document service has left the bus', 2)
                self.choose('02-other.txt')
                self.click('accept')
                assert not self.response(self.a, h, 2).get('uris')
            finally:
                signal.pidfd_send_signal(supervisor_fd, signal.SIGCONT)
        finally:
            os.close(fd)
            os.close(supervisor_fd)
        assert not self.access(self.a,'read',self.saved_uri)['allowed']
        assert self.control.state()['state']['shell_connected']and _transport.identity(self.session['compositor_pid'])
        self.record('accepting a file while Document Portal is gone reports export failure and no host path')
        replacement = self.replacement(self.run/'desktop')
        fresh_run = self.run/'replacement'
        fresh_run.mkdir(mode=0o700)
        fresh = SandboxValidation(session=replacement, run=fresh_run, result={}, flatpak_fixture=self.flatpak_fixture)
        try:
            fresh.check_identities()
            assert fresh.access(fresh.a, 'read', self.saved_uri)['allowed']
            assert not fresh.access(fresh.b, 'read', self.saved_uri)['allowed']
            assert not self.access(self.a, 'read', self.saved_uri)['allowed']
        finally:
            fresh.close()
        self.record('the replacement mount restores the saved file for a new instance of its requesting application')
