"""Session-local FileChooser, Settings and Screenshot backends for the standard portal."""
import argparse
import asyncio
from contextlib import ExitStack, suppress
import ctypes
import json
import os
from pathlib import Path
import re
import signal
import socket
import stat
import sys

from portal_runtime import verify
sys.path.insert(0,str(verify()))
from dbus_next import Message,MessageFlag,MessageType,Variant,NameFlag,RequestNameReply
from dbus_next.aio import MessageBus
from application_content import current_identity
from chooser_identity import still_selected
import portal_settings
import portal_screenshot
import portal_screencast
import portal_open_uri
import portal_lockdown
from portal_chooser_hints import ChooserHints
from portal_launch_lifetime import PortalRequestClosed, require_live_request
from qt_runtime import prepare
from x11_client_identity import X11IdentityError, process_start_ticks

ROOT=Path(__file__).resolve().parents[1]
INTERFACE='org.freedesktop.impl.portal.FileChooser'
FRONTEND='org.freedesktop.portal.Desktop'
BACKEND='org.freedesktop.impl.portal.desktop.luma'
OBJECT='/org/freedesktop/portal/desktop'
DOCUMENTS = 'org.freedesktop.portal.Documents'
PATH_COMPONENT = re.compile(r'[A-Za-z0-9_-][A-Za-z0-9_.-]*')
XML='''<node><interface name="org.freedesktop.impl.portal.FileChooser">
<method name="OpenFile"><arg type="o" direction="in"/><arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="a{sv}" direction="in"/><arg type="u" direction="out"/><arg type="a{sv}" direction="out"/></method>
<method name="SaveFile"><arg type="o" direction="in"/><arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="a{sv}" direction="in"/><arg type="u" direction="out"/><arg type="a{sv}" direction="out"/></method>
<method name="SaveFiles"><arg type="o" direction="in"/><arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="a{sv}" direction="in"/><arg type="u" direction="out"/><arg type="a{sv}" direction="out"/></method>
<property name="version" type="u" access="read"/></interface>''' + portal_settings.XML + '''
<interface name="org.freedesktop.DBus.Introspectable"><method name="Introspect"><arg type="s" direction="out"/></method></interface>
<interface name="org.freedesktop.DBus.Properties"><method name="Get"><arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="out"/></method><method name="GetAll"><arg type="s" direction="in"/><arg type="a{sv}" direction="out"/></method></interface></node>'''


def unwrap(value):
    if isinstance(value,Variant):return unwrap(value.value)
    if isinstance(value,dict):return {k:unwrap(v)for k,v in value.items()}
    if isinstance(value,(list,tuple)):return [unwrap(v)for v in value]
    return value


def document_path(raw):
    if not raw.startswith(b'/') or not raw.endswith(b'\0') or b'\0' in raw[:-1]:
        return None
    path = Path(os.fsdecode(raw[:-1]))
    if path.anchor == '/' and '..' not in path.parts:
        return path
    return None


def document_hint(original, scoped_root, relative, key):
    """Resolve an existing hint against the actual application document view."""
    is_expected = stat.S_ISDIR if key == 'current_folder' else stat.S_ISREG
    try:
        if relative.parts and not stat.S_ISDIR(scoped_root.lstat().st_mode):
            return None
        scoped = scoped_root/relative
        if not is_expected(scoped.lstat().st_mode):
            return None
        if not relative.parts:
            return os.fspath(original) if is_expected(original.lstat().st_mode) else None
        directory = original.resolve(strict=True)
        target = directory/relative
        if target.resolve(strict=True) == target and is_expected(target.lstat().st_mode):
            return os.fspath(target)
    except (OSError, RuntimeError):
        pass
    return None


def encode_request(request):
    encoded = json.dumps(request, ensure_ascii=True).encode() + b'\n'
    if len(encoded) > 65536:
        raise ValueError('The chooser request exceeds 64 KiB')
    return encoded


def request_data(message):
    handle,app,parent,title,options=message.body;options=unwrap(options)
    if not handle.startswith(OBJECT+'/request/'):raise ValueError('Invalid request handle')
    if len(app)>256 or len(parent)>1024 or len(title)>1024:raise ValueError('The request text exceeds its limit')
    request=dict(mode='save-files'if message.member=='SaveFiles'else'save'if message.member=='SaveFile'else'directory'if options.get('directory')else'open',app_id=app,parent_window=parent,title=title)
    if parent.startswith('x11:'):request['x11_parent']=False
    for key in ('accept_label','modal','multiple','filters','current_filter','choices','current_name'):
        if key in options:request[key]=options[key]
    for key in ('current_folder','current_file'):
        if key in options:
            raw=bytes(options[key])
            if raw.startswith(b'/') and raw.endswith(b'\0') and b'\0' not in raw[:-1]:
                request[key]=os.fsdecode(raw[:-1])
    if message.member=='SaveFiles':
        values=options.get('files',[])
        if not isinstance(values,list)or not 1<=len(values)<=64:raise ValueError('Choose between one and 64 file names')
        request['files']=[]
        for value in values:
            raw=bytes(value)
            if not raw or raw[-1]!=0 or b'\0'in raw[:-1]:raise ValueError('Invalid save file name')
            request['files'].append(os.fsdecode(raw[:-1]))
        # FileChooser SaveFiles selects a folder, without single-file hints.
        for key in ('current_file','current_name','filters','current_filter','multiple'):request.pop(key,None)
    return handle, request


class Backend:
    def __init__(self,bus,environment,output,screenshot,open_uri_fd,frontend,lifetime,cast_fd=None,cast_dir=None,
                 *, with_document_portal=False, with_file_manager=False, observe_portal_launches=False):
        self.bus=bus;self.environment=environment;self.output=output;self.active={};self.tasks=set();self.stopping=False
        self.with_document_portal = with_document_portal
        self.with_file_manager = with_file_manager
        self.observe_portal_launches = observe_portal_launches
        self.chooser_hints = None
        self.lockdown = (portal_lockdown.Lockdown(environment['XDG_RUNTIME_DIR'], bus, OBJECT)
                         if with_file_manager else None)
        self.settings = portal_settings.PortalSettings(self.publish_setting)
        self.screenshot = screenshot
        self.screenshot_handle = None
        self.open_uri = portal_open_uri.OpenURI(self, open_uri_fd, frontend, lifetime) if open_uri_fd is not None else None
        self.screencast = portal_screencast.ScreenCast(self, cast_fd, cast_dir, frontend) if cast_fd is not None else None

    def publish_setting(self, key, value):
        self.bus.send(Message.new_signal(OBJECT, portal_settings.INTERFACE, 'SettingChanged',
                                         'ssv', [portal_settings.NAMESPACE, key, value]))

    async def read_settings(self, message):
        if not await self.authorized(message):
            reply = Message.new_error(message, 'org.freedesktop.DBus.Error.AccessDenied',
                                      'Settings requests must originate at the session portal frontend.')
        elif message.member == 'ReadAll':
            reply = Message.new_method_return(message, 'a{sa{sv}}', [self.settings.read_all(message.body[0])])
        elif (value := self.settings.read(*message.body)) is not None:
            reply = Message.new_method_return(message, 'v', [value])
        else:
            reply = Message.new_error(message, 'org.freedesktop.portal.Error.NotFound', 'Requested setting not found.')
        self.bus.send(reply)

    def record(self):
        if not self.output:return
        value=dict(pid=os.getpid(),ready=not self.stopping,requests=[dict(handle=h,sender=v['sender'],pid=v['process'].pid if v.get('process')else None,cancelled=v['cancelled'])for h,v in self.active.items()])
        temporary=self.output.with_suffix('.tmp');temporary.write_text(json.dumps(value));temporary.replace(self.output)

    def spawn(self,coroutine):
        task=asyncio.create_task(coroutine);self.tasks.add(task);task.add_done_callback(self.tasks.discard)

    async def authorized(self,message, *, expected_pid=None):
        if self.open_uri and not await self.open_uri.supervised_frontend(message.sender, expected_pid):
            return False
        reply=await self.bus.call(Message(destination='org.freedesktop.DBus',path='/org/freedesktop/DBus',interface='org.freedesktop.DBus',member='GetNameOwner',signature='s',body=[FRONTEND]))
        return reply.message_type == MessageType.METHOD_RETURN and reply.body == [message.sender]

    async def caller_pid(self, sender):
        reply = await self.bus.call(Message(destination='org.freedesktop.DBus',
            path='/org/freedesktop/DBus', interface='org.freedesktop.DBus',
            member='GetConnectionUnixProcessID', signature='s', body=[sender]))
        return reply.body[0] if reply.message_type == MessageType.METHOD_RETURN else None

    async def document_call(self, owner, member, value, reply_signature):
        reply = await self.bus.call(Message(destination=owner, path='/org/freedesktop/portal/documents',
            interface=DOCUMENTS, member=member, signature='s', body=[value]))
        if reply.message_type == MessageType.METHOD_RETURN and reply.signature == reply_signature:
            return reply.body
        return None

    async def document_owner(self):
        try:
            async with asyncio.timeout(1):
                reply = await self.bus.call(Message(destination='org.freedesktop.DBus',
                    path='/org/freedesktop/DBus', interface='org.freedesktop.DBus',
                    member='GetNameOwner', signature='s', body=[DOCUMENTS]))
        except (OSError, TimeoutError):
            return None
        if reply.message_type == MessageType.METHOD_RETURN and reply.signature == 's':
            return reply.body[0]
        return None

    async def scoped_chooser_hints(self, owner, app_id, hints):
        if not owner or not PATH_COMPONENT.fullmatch(app_id):
            return {}
        mount = Path(self.environment['XDG_RUNTIME_DIR']) / 'doc'
        pending = {key: path for key, hint in hints.items()
                   if (path := document_path(os.fsencode(hint)+b'\0')) is not None}
        if not pending:
            return {}
        allowed = {}
        try:
            async with asyncio.timeout(1):
                listed = await self.document_call(owner, 'List', app_id, 'a{say}')
                if listed is None:
                    return {}
                for doc_id, raw in listed[0].items():
                    original = document_path(raw)
                    if not original or not PATH_COMPONENT.fullmatch(doc_id):
                        continue
                    scoped_root = mount/'by-app'/app_id/doc_id/original.name
                    roots = (original, mount/doc_id/original.name, scoped_root)
                    matches = {key: hint.relative_to(root) for key, hint in pending.items()
                               for root in roots if hint.is_relative_to(root)}
                    if not matches:
                        continue
                    info = await self.document_call(owner, 'Info', doc_id, 'aya{sas}')
                    if info is None or info[0] != raw or 'read' not in info[1].get(app_id, ()):
                        continue
                    for key, relative in matches.items():
                        selected = await asyncio.to_thread(document_hint, original, scoped_root, relative, key)
                        if selected is not None:
                            allowed[key] = selected
                            pending.pop(key)
                    if not pending:
                        break
        except (OSError, TimeoutError):
            pass
        return allowed if allowed and await self.document_owner() == owner else {}

    async def application_choice_grants(self, app_id, filename):
        """Identify readable exports that cover the stock Portal's host path."""
        if not PATH_COMPONENT.fullmatch(app_id):
            raise ValueError('Invalid requesting application')
        path = Path(filename)
        mount = Path(self.environment['XDG_RUNTIME_DIR'])/'doc'
        async with asyncio.timeout(1):
            owner = await self.document_owner()
            if not owner:
                raise ValueError('The document service is unavailable')
            listed = await self.document_call(owner, 'List', app_id, 'a{say}')
            if listed is None:
                raise ValueError('The application document grants are unavailable')
            grants = set()
            for doc_id, raw in listed[0].items():
                original = document_path(raw)
                if original is None or not PATH_COMPONENT.fullmatch(doc_id) or not path.is_relative_to(original):
                    continue
                info = await self.document_call(owner, 'Info', doc_id, 'aya{sas}')
                if info is None or info[0] != raw or 'read' not in info[1].get(app_id, ()):
                    continue
                scoped = mount/'by-app'/app_id/doc_id/original.name
                selected = await asyncio.to_thread(document_hint, original, scoped,
                                                   path.relative_to(original), 'current_file')
                if selected is not None:
                    snapshot = await asyncio.to_thread(Path(selected).lstat)
                    grants.add((owner, doc_id, original, current_identity(snapshot)))
            if await self.document_owner() != owner:
                raise ValueError('The document service changed during the application choice')
        return grants

    async def attach_x11_file_chooser(self, handle, parent, peer, chooser_pid):
        # The authenticated frontend builds this component itself from the bus
        # sender. The portion after it is an application-supplied request token.
        caller, _, _ = handle.removeprefix(OBJECT+'/request/').partition('/')
        xid = re.fullmatch(r'x11:([0-9a-fA-F]{1,8})', parent)
        if not self.screenshot or not xid or not re.fullmatch(r'[0-9]+_[0-9]+', caller):
            return False
        sender = ':' + caller.replace('_', '.')
        try:
            pid = await self.caller_pid(sender)
            start = int(process_start_ticks(pid))
            if pid != await self.caller_pid(sender):
                return False
            await self.screenshot.attach_x11_file_chooser(peer, int(xid[1], 16), pid, start, chooser_pid)
        except (X11IdentityError, OSError, TimeoutError):
            return False
        return True

    async def stop_request(self,value):
        value['cancelled']=True;process=value.get('process')
        if writer := value.get('launch_writer'):
            writer.close()
        if process is not None and process.returncode is None:
            process.terminate()
            try:await asyncio.wait_for(process.wait(),2)
            except asyncio.TimeoutError:process.kill();await process.wait()
        self.record()

    async def watch_file_chooser(self, handles, value):
        # Native and unparented choosers do not use a private Wayland socket.
        # Keep the Core lifetime through the final Documents lookup as well.
        if not self.screenshot:
            raise OSError('The compositor portal channel is unavailable')
        _, reader = await self.screenshot.begin_choice(handles)
        require_live_request(reader)
        loop = asyncio.get_running_loop()

        def revoke():
            loop.remove_reader(reader)
            if not value['cancelled']:
                value['cancelled'] = True
                self.spawn(self.stop_request(value))

        loop.add_reader(reader, revoke)
        handles.callback(loop.remove_reader, reader)
        return reader

    async def screenshot_ui(self, value, request, epoch=None, frame=None):
        server, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        with server, child:
            if request['mode'] == 'window-list':
                epoch, windows = await self.screenshot.start_window_list(server, request['requester'])
                request = dict(request, windows=windows)
            elif frame is None:
                require_storage = request['mode'] != 'color' and request.get('purpose') != 'screen-text'
                epoch = await self.screenshot.start(server, require_storage=require_storage,
                                                    requester=request.get('requester'))
            else:
                await self.screenshot.attach_picker(epoch, server)
            if value['cancelled']:
                return epoch, None
            # A picker can publish pixels. Like the first prompt, it must
            # keep a delayed AT-SPI keyboard cancellation ahead of a click.
            environment = self.environment.copy()
            environment['WAYLAND_SOCKET'] = str(child.fileno())
            passed = (child.fileno(),)
            if frame is not None:
                fd, width, height = frame
                passed += (fd,)
                request = dict(request, frame_fd=fd, width=width, height=height)
            process = await asyncio.create_subprocess_exec(
                str(ROOT/'.local/venv/bin/python'), str(ROOT/'scripts/portal_screenshot_ui.py'),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                env=environment, pass_fds=passed)
        value['process'] = process
        self.record()
        if value['cancelled']:
            return epoch, None
        data = json.dumps(request, ensure_ascii=False).encode()+b'\n'
        decision, _ = await asyncio.wait_for(process.communicate(data), 90)
        if value['cancelled'] or decision == b'canceled\n':
            return epoch, None
        if process.returncode != 0:
            raise OSError('The screenshot window did not return a decision')
        return epoch, decision

    async def select_snapshot(self, value, request, epoch):
        fd, width, height = await self.screenshot.capture_frame(epoch)
        try:
            _, decision = await self.screenshot_ui(value, request, epoch=epoch, frame=(fd, width, height))
            if decision is None:
                return None
            color = request['mode'] == 'color'
            rectangle = portal_screenshot.selection_bounds(decision, width, height, color=color)
            x, y, _, _ = rectangle
            if color:
                pixels = os.pread(fd, 3, 4*(y*width+x))
            else:
                pixels = await asyncio.to_thread(portal_screenshot.encode_region, fd, width, rectangle)
            if value['cancelled']:
                return None
            await self.screenshot.authorize_selection(epoch)
            if value['cancelled']:
                return None
            require_live_request(value['lock_reader'])
            if color:
                return {'color': Variant('(ddd)', [channel/255 for channel in pixels])}
            path = self.screenshot.save_region(pixels, value['lock_reader'])
            return {'uri': Variant('s', path.as_uri())}
        finally:
            os.close(fd)

    async def capture_screenshot(self, message):
        handle, app_id, parent_window, options = message.body
        mode = 'desktop'
        if message.member == 'PickColor':
            mode = 'color'
        elif (interactive := options.get('interactive')) is not None and interactive.signature == 'b' and interactive.value:
            mode = 'region'
        results = {}
        response = 2
        if (not self.stopping and self.screenshot is not None and self.screenshot_handle is None
                and len(self.active) < 8 and handle.startswith(OBJECT+'/request/') and handle not in self.active
                and len(app_id) <= 256 and len(parent_window) <= 1024):
            value = dict(sender=message.sender, cancelled=False)
            self.active[handle] = value
            self.screenshot_handle = handle
            self.record()
            handles = ExitStack()
            try:
                _, value['lock_reader'] = await self.screenshot.begin_choice(handles)
                require_live_request(value['lock_reader'])
                request = {'app_id': app_id, 'mode': mode}
                epoch, decision = await self.screenshot_ui(value, request)
                if decision is None:
                    response = 1
                elif decision != b'approved\n':
                    raise OSError('Invalid screenshot confirmation')
                elif await self.authorized(message) and not value['cancelled']:
                    if mode != 'desktop':
                        selection = await self.select_snapshot(value, request, epoch)
                        results = selection or {}
                        response = 0 if selection is not None else 1
                    else:
                        path = await self.screenshot.finish(epoch, value['lock_reader'])
                        try:
                            require_live_request(value['lock_reader'])
                        except PortalRequestClosed:
                            path.unlink(missing_ok=True)
                            raise
                        if value['cancelled'] or self.stopping:
                            path.unlink(missing_ok=True)
                        else:
                            results = {'uri': Variant('s', path.as_uri())}
                            response = 0
            except (OSError, TimeoutError, PortalRequestClosed) as error:
                print(f'Screenshot could not complete: {error}', file=sys.stderr, flush=True)
                response = 2
            finally:
                handles.close()
                if (process := value.get('process')) is not None and process.returncode is None:
                    await self.stop_request(value)
                self.active.pop(handle, None)
                self.screenshot_handle = None
                self.record()
        self.bus.send(Message.new_method_return(message, 'ua{sv}', [response, results]))

    async def request(self,message):
        try:
            if not await self.authorized(message):
                self.bus.send(Message.new_error(message,'org.freedesktop.DBus.Error.AccessDenied','Requests must originate at the session portal frontend.'));return
            if message.interface == 'org.freedesktop.impl.portal.Request' and message.member == 'Close':
                if self.screencast and self.screencast.owns_request(message.path):
                    await self.screencast.close_request(message)
                value=self.active.get(message.path)
                if value and value['sender']==message.sender:await self.stop_request(value)
                self.bus.send(Message.new_method_return(message));return
            if self.screencast and message.interface in (portal_screencast.INTERFACE, portal_screencast.SESSION_INTERFACE):
                await self.screencast.request(message)
                return
            if message.interface == portal_screenshot.INTERFACE:
                await self.capture_screenshot(message)
                return
            if self.open_uri and message.interface in (portal_open_uri.INTERFACE, portal_open_uri.LAUNCH,
                                                        portal_open_uri.FILE_MANAGER):
                self.bus.send(await self.open_uri.handle(message))
                return
            if message.interface == portal_screenshot.ACCESS_INTERFACE:
                # Frontend 1.16 requires an Access backend even for Screenshot
                # v1, where approval happens inside the Screenshot call.
                self.bus.send(Message.new_method_return(message, 'ua{sv}', [2, {}]))
                return
            if self.stopping or len(self.active)>=8:raise ValueError('The chooser is busy')
            handle,request=request_data(message)
            if handle in self.active:raise ValueError('The request handle is already active')
            value=dict(sender=message.sender,cancelled=False);self.active[handle]=value;self.record()
            handles = ExitStack()
            try:
                try:
                    lock_reader = await self.watch_file_chooser(handles, value)
                except (OSError, TimeoutError):
                    self.bus.send(Message.new_method_return(message, 'ua{sv}', [2, {}]))
                    return
                original = await self.chooser_hints.take(message) if self.chooser_hints else {}
                observed = {}
                for key, hint in original.items():
                    if key == 'current_file' and message.member == 'SaveFiles':
                        continue
                    if hint is None:
                        request.pop(key, None)
                    elif request['app_id']:
                        # The application view still needs its own Documents grant.
                        observed[key] = hint
                needs_document_export = self.with_document_portal and bool(request['app_id'])
                document_owner = await self.document_owner() if needs_document_export else None
                if request['app_id']:
                    # A frontend may translate path hints before handing them
                    # over. Require an independent grant for their host path.
                    forwarded = {key: request.pop(key) for key in ('current_folder', 'current_file') if key in request}
                    hints = forwarded | observed
                    if hints:
                        accepted = await self.scoped_chooser_hints(document_owner, request['app_id'], hints)
                        fallback = {key: path for key, path in forwarded.items()
                                    if key not in accepted and key in observed and path != observed[key]}
                        if fallback:
                            accepted.update(await self.scoped_chooser_hints(document_owner, request['app_id'], fallback))
                        request.update(accepted)
                encoded = encode_request(request)
                require_live_request(lock_reader)
                if value['cancelled']:
                    self.bus.send(Message.new_method_return(message, 'ua{sv}', [1, {}]))
                    return
                environment=dict(self.environment)
                if self.output:environment['LUMA_CHOOSER_STATE_LOG']=str(self.output.parent/(handle.rsplit('/',1)[-1]+'-chooser.json'))
                with ExitStack() as sockets:
                    passed = ()
                    if 'x11_parent' in request:
                        server, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
                        sockets.enter_context(server)
                        sockets.enter_context(child)
                        environment['LUMA_FILE_CHOOSER_SOCKET'] = str(child.fileno())
                        passed = (child.fileno(),)
                    process=await asyncio.create_subprocess_exec(str(ROOT/'.local/venv/bin/python'),str(ROOT/'scripts/portal_ui.py'),stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,env=environment,pass_fds=passed)
                    value['process']=process;self.record()
                    if passed and not value['cancelled'] and await self.attach_x11_file_chooser(handle, request['parent_window'], server, process.pid):
                        encoded = encode_request(dict(request, x11_parent=True))
                if value['cancelled']:await self.stop_request(value)
                else:
                    process.stdin.write(encoded);await process.stdin.drain();process.stdin.close()
                data=bytearray()
                # Keep the original 64 KiB limit plus one private fingerprint.
                limit = 65536 + len(json.dumps({'fingerprint': '0'*64}))
                while len(data)<=limit:
                    chunk=await process.stdout.read(min(8192,limit+1-len(data)))
                    if not chunk:break
                    data.extend(chunk)
                if len(data)>limit:await self.stop_request(value);raise ValueError('The chooser reply is oversized')
                await process.wait()
                result=dict(response=1,results={})if value['cancelled']else json.loads(data)
                fingerprint = result.pop('fingerprint', None)
                if len(data) > 65536 and len(json.dumps(result))+1 > 65536:
                    raise ValueError('The chooser reply exceeds 64 KiB')
                if process.returncode and not value['cancelled']:raise ValueError('The chooser stopped before returning a result')
                if result['response'] == 0 and (self.stopping or not await self.authorized(message)):
                    result = dict(response=2, results={})
                if result['response'] == 0 and not value['cancelled']:
                    require_live_request(lock_reader)
                    try:
                        async with asyncio.timeout(15):
                            unchanged = await asyncio.to_thread(still_selected, result['results'].get('uris'), fingerprint)
                    except TimeoutError:
                        unchanged = False
                    if not unchanged:
                        result = dict(response=2, results={})
                if result['response'] == 0 and needs_document_export:
                    # The frontend exports the selection after the backend
                    # returns. An unavailable or replaced store cannot complete
                    # a grant for this request's original document view.
                    same_owner = document_owner and await self.document_owner() == document_owner
                    if value['cancelled']:
                        result = dict(response=1, results={})
                    elif not same_owner:
                        result = dict(response=2, results={})
                if result['response'] == 0:
                    require_live_request(lock_reader)
                    if value['cancelled'] or self.stopping:
                        result = dict(response=1, results={})
                values=result['results'];reply={}
                for key,signature in [('uris','as'),('choices','a(ss)'),('current_filter','(sa(us))'),('writable','b')]:
                    if key in values:reply[key]=Variant(signature,values[key])
                self.bus.send(Message.new_method_return(message,signature='ua{sv}',body=[result['response'],reply]))
            except PortalRequestClosed:
                self.bus.send(Message.new_method_return(message, 'ua{sv}', [1, {}]))
            finally:
                handles.close()
                if (process:=value.get('process'))is not None and process.returncode is None:await self.stop_request(value)
                self.active.pop(handle,None);self.record()
        except Exception as error:
            self.bus.send(Message.new_error(message,'org.freedesktop.portal.Error.Failed',str(error)[:512]))
        finally:
            for fd in message.unix_fds:
                os.close(fd)

    def owner_gone(self, sender):
        if self.open_uri:
            self.open_uri.revoke(sender)
        if self.screencast:
            self.screencast.owner_gone(sender)
        for value in list(self.active.values()):
            if value['sender'] == sender and not value['cancelled']:
                value['cancelled'] = True
                self.spawn(self.stop_request(value))

    def dispatch(self,message):
        if (self.observe_portal_launches and self.open_uri and message.message_type == MessageType.SIGNAL
                and message.path == portal_open_uri.GIO_LAUNCHED_PATH
                and message.interface == portal_open_uri.GIO_LAUNCHED
                and message.member == 'Launched' and message.signature == 'aysxasa{sv}'):
            self.open_uri.queue_observation(message)
            return False
        if (message.message_type == MessageType.SIGNAL and message.sender == 'org.freedesktop.DBus'
                and message.interface == 'org.freedesktop.DBus' and message.member == 'NameOwnerChanged'):
            name,old,new=message.body
            if name == FRONTEND and old and old != new:
                self.owner_gone(old)
            return False
        if message.message_type!=MessageType.METHOD_CALL:return False
        launch_methods = {'Launch': portal_open_uri.LAUNCH_SIGNATURE, 'Reveal': portal_open_uri.REVEAL_SIGNATURE}
        private_launch = (self.open_uri and message.path == OBJECT and message.interface == portal_open_uri.LAUNCH
                          and launch_methods.get(message.member) == message.signature)
        if private_launch:
            for fd in message.unix_fds:
                os.set_inheritable(fd, False)
            self.spawn(self.request(message))
            return True
        if message.unix_fds:
            for fd in message.unix_fds:
                os.close(fd)
            self.bus.send(Message.new_error(message, 'org.freedesktop.DBus.Error.InvalidArgs',
                                            'This method does not accept file descriptors.'))
            return True
        if self.with_file_manager and message.path == portal_open_uri.FILE_MANAGER_PATH:
            if (message.interface == portal_open_uri.FILE_MANAGER and message.member == 'ShowItems'
                    and message.signature == 'ass'):
                self.spawn(self.request(message))
                return True
            if (message.interface == 'org.freedesktop.DBus.Introspectable' and message.member == 'Introspect'
                    and message.signature == ''):
                self.bus.send(Message.new_method_return(message, 's', [portal_open_uri.FILE_MANAGER_XML]))
                return True
            return False
        if message.path.startswith(OBJECT+'/request/'):
            if message.interface=='org.freedesktop.DBus.Properties'and message.member=='GetAll'and message.signature=='s':
                self.bus.send(Message.new_method_return(message,signature='a{sv}',body=[{}]));return True
            if message.interface=='org.freedesktop.DBus.Introspectable'and message.member=='Introspect':
                self.bus.send(Message.new_method_return(message,signature='s',body=['<node><interface name="org.freedesktop.impl.portal.Request"><method name="Close"/></interface></node>']));return True
        if self.screencast and portal_screencast.path_owner(message.path, 'session'):
            if message.interface == portal_screencast.SESSION_INTERFACE and message.member == 'Close' and message.signature == '':
                self.spawn(self.request(message))
                return True
            if message.interface == 'org.freedesktop.DBus.Introspectable' and message.member == 'Introspect':
                self.bus.send(Message.new_method_return(message, 's', [portal_screencast.SESSION_XML]))
                return True
            if message.interface == 'org.freedesktop.DBus.Properties':
                reply = self.screencast.session_properties(message)
                if reply is not None:
                    self.bus.send(reply)
                    return True
        if message.path==OBJECT:
            if (self.open_uri and message.interface == portal_open_uri.LAUNCH
                    and message.member == portal_open_uri.SCHEME_HANDLERS and message.signature == 's'):
                self.spawn(self.request(message))
                return True
            if message.interface=='org.freedesktop.DBus.Introspectable'and message.member=='Introspect':
                extra = (portal_screenshot.XML if self.screenshot else '') + (portal_open_uri.XML if self.open_uri else '')
                if self.screencast:
                    extra += portal_screencast.XML
                if self.lockdown:
                    extra += portal_lockdown.XML
                xml = XML.replace('</node>', extra+'</node>')
                self.bus.send(Message.new_method_return(message,signature='s',body=[xml]));return True
            if message.interface=='org.freedesktop.DBus.Properties':
                if self.lockdown and message.body and message.body[0] == portal_lockdown.INTERFACE:
                    reply = self.lockdown.properties_reply(message)
                    if reply is not None:
                        self.bus.send(reply)
                        return True
                if self.screencast and message.body and message.body[0] == portal_screencast.INTERFACE:
                    if message.member == 'GetAll' and message.signature == 's':
                        self.bus.send(Message.new_method_return(message, 'a{sv}', [portal_screencast.PROPERTIES]))
                        return True
                    if message.member == 'Get' and message.signature == 'ss':
                        value = portal_screencast.PROPERTIES.get(message.body[1])
                        if value is not None:
                            self.bus.send(Message.new_method_return(message, 'v', [value]))
                            return True
                if message.member=='Get'and message.body==[INTERFACE,'version']:
                    self.bus.send(Message.new_method_return(message,signature='v',body=[Variant('u',2)]));return True
                if message.member=='GetAll'and message.body==[INTERFACE]:
                    self.bus.send(Message.new_method_return(message,signature='a{sv}',body=[{'version':Variant('u',2)}]));return True
                if message.member == 'Get' and message.body == [portal_settings.INTERFACE, 'version']:
                    self.bus.send(Message.new_method_return(message, 'v', [Variant('u', portal_settings.VERSION)]))
                    return True
                if message.member == 'GetAll' and message.body == [portal_settings.INTERFACE]:
                    self.bus.send(Message.new_method_return(message, 'a{sv}', [{'version': Variant('u', portal_settings.VERSION)}]))
                    return True
                if self.screenshot and message.member == 'Get' and message.body == [portal_screenshot.INTERFACE, 'version']:
                    self.bus.send(Message.new_method_return(message, 'v', [Variant('u', portal_screenshot.VERSION)]))
                    return True
                if self.screenshot and message.member == 'GetAll' and message.body == [portal_screenshot.INTERFACE]:
                    self.bus.send(Message.new_method_return(message, 'a{sv}', [{'version': Variant('u', portal_screenshot.VERSION)}]))
                    return True
                if self.screenshot and message.member == 'GetAll' and message.body == [portal_screenshot.ACCESS_INTERFACE]:
                    self.bus.send(Message.new_method_return(message, 'a{sv}', [{}]))
                    return True
                if self.open_uri and message.member == 'GetAll' and message.body == [portal_open_uri.INTERFACE]:
                    self.bus.send(Message.new_method_return(message, 'a{sv}', [{}]))
                    return True
            if message.interface == portal_settings.INTERFACE:
                signatures = {'Read': 'ss', 'ReadAll': 'as'}
                if signatures.get(message.member) == message.signature:
                    self.spawn(self.read_settings(message))
                    return True
            if self.open_uri:
                uri_methods = {'ChooseApplication': 'ossasa{sv}', 'UpdateChoices': 'oas'}
                if message.interface == portal_open_uri.INTERFACE and uri_methods.get(message.member) == message.signature:
                    self.spawn(self.request(message))
                    return True
            if message.interface==INTERFACE and message.member in ('OpenFile','SaveFile','SaveFiles')and message.signature=='osssa{sv}':self.spawn(self.request(message));return True
            if (self.screenshot and message.interface == portal_screenshot.INTERFACE
                    and message.member in portal_screenshot.CAPTURE_METHODS and message.signature == 'ossa{sv}'):
                self.spawn(self.request(message))
                return True
            if (self.screenshot and message.interface == portal_screenshot.ACCESS_INTERFACE
                    and message.member == 'AccessDialog' and message.signature == 'osssssa{sv}'):
                self.spawn(self.request(message))
                return True
            if (self.screencast and message.interface == portal_screencast.INTERFACE
                    and portal_screencast.METHODS.get(message.member) == message.signature):
                self.spawn(self.request(message))
                return True
        if message.interface=='org.freedesktop.impl.portal.Request'and message.member=='Close'and message.signature=='':self.spawn(self.request(message));return True
        return False


async def prime_portal_mime_monitor(bus):
    # Let the original frontend's GIO claim its file monitor before the
    # supervisor starts the Shell and application catalog.
    while True:
        try:
            reply = await asyncio.wait_for(bus.call(Message(destination=FRONTEND, path=OBJECT,
                interface='org.freedesktop.portal.OpenURI', member='SchemeSupported',
                flags=MessageFlag.NO_AUTOSTART, signature='sa{sv}', body=['https', {}])), timeout=2)
        except TimeoutError:
            outcome = 'timeout'
            break
        except (EOFError, OSError):
            outcome = 'disconnected'
            break
        if reply.error_name not in ('org.freedesktop.DBus.Error.NameHasNoOwner',
                                    'org.freedesktop.DBus.Error.ServiceUnknown'):
            outcome = 'queried' if reply.message_type == MessageType.METHOD_RETURN else reply.error_name
            break
        await asyncio.sleep(.05)
    print(f'LUMA_PORTAL_MIME_PROBED {outcome}', flush=True)


async def serve(output, screenshot_fd, open_uri_fd, frontend, screen_text_enabled, lifetime, cast_fd, cast_dir,
                *, with_document_portal=False, with_file_manager=False, observe_portal_launches=False,
                prime_mime_monitor=False, observe_chooser_hints=False):
    environment,_=prepare(os.environ,'luma');environment['QT_QPA_PLATFORM']='wayland'
    for key in ('LUMA_APPLICATION_WORKER_CAPABILITY','LUMA_SHELL_INPUT_RECEIPTS','LUMA_FILES_STATE_LOG'):environment.pop(key,None)
    screenshot = portal_screenshot.Screenshot(screenshot_fd) if screenshot_fd is not None else None
    if screenshot:
        await screenshot.register_backend(lifetime)
    bus=await MessageBus(negotiate_unix_fd=True).connect()
    backend=Backend(bus,environment,output,screenshot,open_uri_fd,frontend,lifetime,cast_fd,cast_dir,
                    with_document_portal=with_document_portal, with_file_manager=with_file_manager,
                    observe_portal_launches=observe_portal_launches)
    bus.add_message_handler(backend.dispatch)
    reply=await bus.request_name(BACKEND,NameFlag.DO_NOT_QUEUE)
    if reply!=RequestNameReply.PRIMARY_OWNER:raise RuntimeError('Another Luma portal backend already owns this bus')
    if observe_chooser_hints:
        backend.chooser_hints = await ChooserHints.connect(os.environ['DBUS_SESSION_BUS_ADDRESS'], bus)
    if with_file_manager:
        reply = await bus.request_name(portal_open_uri.FILE_MANAGER, NameFlag.DO_NOT_QUEUE)
        if reply != RequestNameReply.PRIMARY_OWNER:
            raise RuntimeError('Another file manager already owns the private session bus')
    await bus.call(Message(destination='org.freedesktop.DBus',path='/org/freedesktop/DBus',interface='org.freedesktop.DBus',member='AddMatch',signature='s',body=["type='signal',sender='org.freedesktop.DBus',interface='org.freedesktop.DBus',member='NameOwnerChanged',arg0='"+FRONTEND+"'"]))
    if observe_portal_launches:
        reply = await bus.call(Message(destination='org.freedesktop.DBus', path='/org/freedesktop/DBus',
            interface='org.freedesktop.DBus', member='AddMatch', signature='s', body=[portal_open_uri.GIO_LAUNCHED_RULE]))
        if reply.message_type != MessageType.METHOD_RETURN:
            raise RuntimeError('Could not subscribe to original Portal launch notifications')
    screen_text = None
    if screen_text_enabled:
        from portal_screen_text import ScreenTextService
        screen_text = ScreenTextService(backend)
        await screen_text.start()
    stopped=asyncio.Event();loop=asyncio.get_running_loop()
    for sig in (signal.SIGTERM,signal.SIGINT):loop.add_signal_handler(sig,stopped.set)
    lockdown_task = asyncio.create_task(backend.lockdown.watch()) if backend.lockdown else None
    if lockdown_task:
        try:
            await asyncio.wait_for(backend.lockdown.ready.wait(), 4)
        except TimeoutError:
            lockdown_task.cancel()
            raise RuntimeError('The Core lock subscription did not become ready') from None
    backend.record();print('LUMA_PORTAL_READY',flush=True)
    mime_task = asyncio.create_task(prime_portal_mime_monitor(bus)) if prime_mime_monitor else None
    disconnected=asyncio.create_task(bus.wait_for_disconnect());stopping=asyncio.create_task(stopped.wait())
    try:
        exit_tasks = {disconnected, stopping}
        if mime_task:
            done, _ = await asyncio.wait(exit_tasks | {mime_task}, return_when=asyncio.FIRST_COMPLETED)
            if mime_task in done:
                mime_task.result()
        await asyncio.wait(exit_tasks,return_when=asyncio.FIRST_COMPLETED)
    finally:
        if mime_task and not mime_task.done():
            mime_task.cancel()
            with suppress(asyncio.CancelledError):
                await mime_task
        backend.settings.close()
        if backend.chooser_hints:
            await backend.chooser_hints.close()
        if lockdown_task:
            lockdown_task.cancel()
            with suppress(asyncio.CancelledError):
                await lockdown_task
    backend.stopping=True
    if screen_text:
        await screen_text.close()
    if backend.screencast:
        await backend.screencast.close()
    for value in list(backend.active.values()):await backend.stop_request(value)
    if backend.tasks:await asyncio.gather(*list(backend.tasks),return_exceptions=True)
    if screenshot:
        screenshot.close()
    if backend.open_uri:
        backend.open_uri.close()
    backend.record();bus.disconnect();disconnected.cancel();stopping.cancel()


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--state-log',type=Path)
    parser.add_argument('--screenshot-fd', type=int)
    parser.add_argument('--open-uri-fd', type=int)
    parser.add_argument('--frontend-executable', type=Path)
    parser.add_argument('--document-portal', action='store_true', help='require the original document store for scoped selections')
    parser.add_argument('--with-file-manager', action='store_true',
                        help='serve the original portal frontend through FileManager1')
    parser.add_argument('--observe-portal-launches', action='store_true',
                        help='group windows started by the original portal frontend')
    parser.add_argument('--prime-mime-monitor', action='store_true',
                        help='initialize the original portal MIME monitor before starting the Shell')
    parser.add_argument('--observe-chooser-hints', action='store_true',
                        help='correlate FileChooser path hints on the private session bus')
    parser.add_argument('--screen-text', action='store_true')
    parser.add_argument('--screencast-fd', type=int)
    parser.add_argument('--screencast-dir', type=Path)
    args=parser.parse_args()
    if (args.open_uri_fd is None) != (args.frontend_executable is None):
        parser.error('--open-uri-fd and --frontend-executable must be supplied together')
    if args.open_uri_fd is not None and args.screenshot_fd is None:
        parser.error('OpenURI requires the compositor portal channel')
    if args.with_file_manager and args.open_uri_fd is None:
        parser.error('FileManager1 requires the application worker channel')
    if args.observe_portal_launches and args.open_uri_fd is None:
        parser.error('Portal launch notifications require the application worker channel')
    if args.observe_chooser_hints and args.frontend_executable is None:
        parser.error('FileChooser hint observations require a supervised frontend')
    if args.screen_text and args.screenshot_fd is None:
        parser.error('Screen Text requires the compositor portal channel')
    if (args.screencast_fd is None) != (args.screencast_dir is None) or (
            args.screencast_fd is not None and args.frontend_executable is None):
        parser.error('ScreenCast requires a channel, private directory, and supervised frontend')
    parent=os.getppid()
    if ctypes.CDLL(None).prctl(1,9,0,0,0)or os.getppid()!=parent:return 1
    reader, writer = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        asyncio.run(serve(args.state_log, args.screenshot_fd, args.open_uri_fd,
                          args.frontend_executable, args.screen_text, reader, args.screencast_fd, args.screencast_dir,
                          with_document_portal=args.document_portal, with_file_manager=args.with_file_manager,
                          observe_portal_launches=args.observe_portal_launches,
                          prime_mime_monitor=args.prime_mime_monitor,
                          observe_chooser_hints=args.observe_chooser_hints))
    finally:
        os.close(writer)
        os.close(reader)
    return 0


if __name__=='__main__':raise SystemExit(main())
