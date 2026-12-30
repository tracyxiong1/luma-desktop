"""Shell-owned content confirmation. Requests alone never authorize execution."""
import json
import errno
import os
from pathlib import Path
import secrets
import socket
import struct
import sys
import time
from PySide6.QtCore import QByteArray,QObject,Property,Signal,Slot,QProcess,QTimer
from PySide6.QtGui import QWindow,QGuiApplication
from PySide6.QtNetwork import QLocalServer
import shiboken6
from application_content import ContentIntent,ContentInput,FOLDER_HANDLER
from launch_actions import LaunchOwner
from actions import ActionError
from desktop_catalog import normalize_uri, parse_local_uri_list
from file_clipboard_formats import bind_desktop_item
from default_applications import DefaultApplications
from application_icons import icon_url
from filename_jump import find_name_prefix

ROOT=Path(__file__).resolve().parents[1]


class ContentOpen(QObject):
    changed=Signal()
    def __init__(self,desktop):
        super().__init__(desktop);self.desktop=desktop;self.peer=None;self.process=None;self.workers=set();self._window_identity=secrets.token_hex(16)
        self.identity='';self.content=None;self.rows=[];self.index=-1;self._message='';self.pending='';self.awaiting='';self.accepted_instance=''
        self._message_is_failure = False
        self.accepted_bus = False
        self.reveal_commit = None
        self.incoming=bytearray();self.output=bytearray();self.peer_pid=None
        self.ui={}
        self.direct=False;self.input_source=None;self.item_origin='';self.dock_drop=None
        self.revealing_item = False
        self.files_focus_origin = None
        self.folder_stage = ''
        self.folder_lookup = None
        self.defaults=DefaultApplications(self)
        self.server=QLocalServer(self);self.server.setSocketOptions(QLocalServer.UserAccessOption)
        self.server.setMaxPendingConnections(8)
        self.server.newConnection.connect(self.connection)
        desktop.changed.connect(self.ensure_listening)
        desktop.changed.connect(self.focus_files_chooser)
        self.timer=QTimer(self);self.timer.setSingleShot(True);self.timer.setInterval(15000);self.timer.timeout.connect(self.timeout)
        desktop.launchActionFinished.connect(self.launch_finished)
        self.observer=QTimer(self);self.observer.setInterval(200);self.observer.timeout.connect(self.observe)

    def ensure_listening(self):
        if not self.desktop.ready or self.server.isListening():return
        path=str(Path(os.environ['XDG_RUNTIME_DIR'])/'content-open.sock')
        if self.server.listen(path):return
        # Only the registered Shell may reclaim its refused stale Unix socket.
        with socket.socket(socket.AF_UNIX)as probe:
            probe.settimeout(.05)
            if probe.connect_ex(path)!=errno.ECONNREFUSED:return
        QLocalServer.removeServer(path);self.server.listen(path)

    @Property(bool,notify=changed)
    def opened(self):return bool(self.identity)and not self.direct and not self.folder_stage
    @Property(bool,notify=changed)
    def desktopItem(self):return self.item_origin=='desktop'
    @Property(bool, notify=changed)
    def revealingItem(self):return self.revealing_item
    @Property(bool,notify=changed)
    def searchResult(self):return self.item_origin=='launcher'
    @Property(str,notify=changed)
    def dockAppName(self):return self.dock_drop['name'] if self.dock_drop is not None else ''
    @Property(bool,notify=changed)
    def folder(self):return bool(self.content and self.content.folder)
    @Property(bool, notify=changed)
    def terminalFolder(self):return bool(self.content and self.content.terminal_folder)
    @Property(str,notify=changed)
    def message(self):return self._message
    @Property(bool, notify=changed)
    def messageIsFailure(self):return self._message_is_failure
    @Property('QVariantList',notify=changed)
    def handlers(self):
        # The Open button reads the fingerprint from target. A description
        # reply must not replace the focused ListView delegate.
        return [{k: v for k, v in row.items() if k != 'entry_fingerprint'} for row in self.rows]
    @Property(int,notify=changed)
    def selected(self):return self.index
    @Property(str,notify=changed)
    def files(self):
        if self.content:
            uris = (self.content.reveal.uri,) if self.content.desktop_reveal else self.content.uris
            return '\n'.join(json.dumps(normalize_uri(uri)[1]or uri,ensure_ascii=False)[1:-1].encode('utf-8','backslashreplace').decode()for uri in uris)
        return ''
    @Property('QVariantMap',notify=changed)
    def target(self):return self.rows[self.index]if 0<=self.index<len(self.rows)else{}
    @Property(str,notify=changed)
    def requestKey(self):return self.identity
    @Property(bool,notify=changed)
    def busy(self):return bool(self.process or self.awaiting or self.pending or self.accepted_instance or self.defaults.busy or self.folder_stage)
    @Property(bool,notify=changed)
    def ready(self):
        # The original button stays live while its prepared request is pending.
        # Disabling it would withdraw the owner before Core can accept input.
        return bool(self.target.get('entry_fingerprint'))and not(self.process or self.awaiting or self.accepted_instance or self.defaults.busy)

    @Property(QObject,constant=True)
    def defaultApplications(self):return self.defaults

    @Slot(QObject)
    def bindWindow(self,window):
        if isinstance(window,QWindow):window.setProperty('_luma_content_root_identity',self._window_identity)

    @property
    def window(self):
        return next((window for window in QGuiApplication.allWindows()if shiboken6.isValid(window)
            and window.property('_luma_content_root_identity')==self._window_identity),None)

    def publish(self, message=None, *, failure=False):
        if message is not None:
            self._message = message
            self._message_is_failure = failure
        self.changed.emit();self.desktop.record_state()

    def send(self,message,status='pending'):
        if self.peer:self.peer.write((json.dumps(dict(status=status,message=message))+'\n').encode())

    def connection(self):
        while self.server.hasPendingConnections():
            peer=self.server.nextPendingConnection()
            # This endpoint only accepts the currently owned Files process.
            raw=socket.socket(fileno=int(peer.socketDescriptor()))
            try:pid,uid,_=struct.unpack('3i',raw.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
            finally:raw.detach()
            allowed=uid==os.getuid()and any(row['desktop_id']=='org.luma.Files.desktop'and row.get('pid')==pid and row.get('exit_code')is None for row in self.desktop._directory.launches)
            if self.peer or self.identity or self.defaults.busy or len(self.workers)>=4 or not allowed:
                peer.disconnected.connect(peer.deleteLater)
                peer.write(b'{"status":"error","message":"The application chooser is busy or the caller is unavailable."}\n');peer.disconnectFromServer();continue
            self.peer=peer;self.peer_pid=pid;self.incoming=bytearray()
            peer.readyRead.connect(lambda p=peer:self.receive(p));peer.disconnected.connect(lambda p=peer:self.lost(p))
            self.timer.start()
            if peer.bytesAvailable():self.receive(peer)

    def receive(self,peer):
        if peer is not self.peer:return
        self.incoming.extend(bytes(peer.readAll()))
        if len(self.incoming)>16384:self.cancel();return
        if b'\n'not in self.incoming:return
        if self.identity:self.cancel();return
        try:
            request=json.loads(self.incoming.partition(b'\n')[0]);self.identity=secrets.token_hex(16)
            if not isinstance(request,dict) or {'desktop_item','desktop_reveal','dock_drop'} & request.keys():raise ValueError('Invalid Files selection request.')
            if 'activation'in request:
                activation=request.pop('activation')
                windows=[row for row in (self.desktop.last_snapshot or{}).get('state',{}).get('windows',[])
                    if row.get('pid')==self.peer_pid and row.get('backend')=='wayland'and row.get('role')=='application'and row.get('launch_instance_generation')and row.get('mapped')]
                # Files can own multiple toplevels in one process. Nominate
                # only the active one. Core checks the original receipt pair
                # against that exact surface at preparation and submission.
                if len(windows) > 1:
                    windows = [row for row in windows if row.get('active')]
                if len(windows)!=1 or not isinstance(activation,dict)or set(activation)!={'press','release'}:raise ValueError('The original Files window is unavailable.')
                source=windows[0]
                self.input_source=ContentInput.parse(dict(window=str(source['id']),instance_generation=source['launch_instance_generation'],pid=self.peer_pid,**activation));self.direct=True
        except(ValueError,UnicodeError)as error:self.cancel(str(error));return
        state = (self.desktop.last_snapshot or {}).get('state', {})
        choice = state.get('launch_intents', {}).get('focus_choice_generation')
        origin = next((window for window in state.get('windows', [])
                       if window.get('active') and window.get('pid') == self.peer_pid
                       and window.get('role') == 'application' and window.get('launch_instance_generation')), None)
        if origin and choice:
            self.files_focus_origin = str(origin['id']), choice
        self.start_lookup(request)

    def focus_files_chooser(self):
        if not self.files_focus_origin or not self.opened:
            return
        state = (self.desktop.last_snapshot or {}).get('state', {})
        dialog = next((window for window in state.get('windows', []) if window.get('title') == 'Luma Open With'
                       and window.get('shell_panel') == 'content_dialog' and window.get('mapped')
                       and window.get('visible') and window.get('buffer')), None)
        if dialog:
            source, choice = self.files_focus_origin
            self.files_focus_origin = None
            self.desktop.command('focus_files_content_dialog', source=source, dialog=str(dialog['id']),
                                 focus_choice_generation=choice)

    def open_local_item(self, source, *, origin, reveal=False):
        if self.identity or self.peer or self.defaults.busy or len(self.workers)>=4:
            return False
        self.identity=secrets.token_hex(16)
        self.item_origin = origin
        self.revealing_item = reveal
        self.timer.start()
        self.start_lookup(dict(desktop_reveal=source) if reveal else dict(sources=[source], desktop_item=True))
        return True

    @Slot('QStringList')
    def rejectChangedDockDrop(self, formats):
        if not self.desktop.ready:
            return
        prefix = 'application/x-luma-dock-x11-'
        tags = [fmt[len(prefix):] for fmt in formats if fmt.startswith(prefix)]
        if len(tags) == 1 and len(tags[0]) == 32 and all(c in '0123456789abcdef' for c in tags[0]):
            self.desktop.command('dock_x11_reject', action_id=tags[0])

    @Slot(str,str,str,str,str,QByteArray,bool,QByteArray,result=bool)
    def openDockDrop(self, desktop_id, fingerprint, capability, name, application, payload, desktop_copy, binding):
        if not self.desktop.ready or not self.desktop._directory.ready:
            return False
        if self.identity or self.peer or self.defaults.busy or len(self.workers)>=4:
            return False
        self.identity = secrets.token_hex(16)
        self.dock_drop = dict(desktop_id=desktop_id, entry_fingerprint=fingerprint, file_drop_capability=capability, name=name)
        try:
            if not self.dock_target_is_current():
                raise ValueError('This Dock application does not have a launchable file handler.')
            paths = parse_local_uri_list(bytes(payload), 'drop', max_bytes=12000, max_items=64)
            sources = None
            if desktop_copy:
                sources = bind_desktop_item(bytes(binding), 'copy', [dict(source=path) for path in paths], source='drop')
                if any('target_identity' not in item for item in sources):
                    raise ValueError('The desktop drag item is invalid. Drag it again.')
        except ValueError as error:
            self.publish(str(error), failure=True)
        else:
            self.timer.start()
            lookup = dict(dock_drop=dict(desktop_id=desktop_id, entry_fingerprint=fingerprint, file_drop_capability=capability,
                                         uris=list(paths.values())))
            if sources is not None:
                lookup['dock_drop']['desktop_sources'] = sources
            if desktop_id == FOLDER_HANDLER and application:
                self.folder_stage, self.folder_lookup = 'reserve', lookup
                self.desktop.command('dock_folder_reserve', action_id=self.identity, application=application)
                self.publish('Finding the Files window…')
            else:
                self.start_lookup(lookup)
        return True

    def folder_core_reply(self, command, message):
        if not self.folder_stage or message.get('action_id') != self.identity:
            return
        reason = message.get('reason')
        accepted = message.get('status') == 'accepted'
        if command == 'dock_folder_reserve' and self.folder_stage == 'reserve':
            lookup, self.folder_lookup = self.folder_lookup, None
            if accepted:
                self.folder_stage = 'inspect'
                self.start_lookup(lookup)
            elif reason == 'folder_drop_target_unsupported':
                self.folder_stage = ''
                self.start_lookup(lookup)
            else:
                self.refuse_folder_drop('The original Files drop is no longer available.')
        elif command == 'dock_folder_deliver' and self.folder_stage == 'deliver':
            if accepted:
                self.observe()
            elif reason == 'folder_drop_requires_updated_files':
                self.folder_stage = ''
                self.timer.stop()
                self.publish('')
            else:
                self.refuse_folder_drop('The original Files window or drop is no longer available.')

    def refuse_folder_drop(self, message):
        self.folder_stage = ''
        self.folder_lookup = None
        self.awaiting = ''
        self.rows = []
        self.index = -1
        self.timer.stop()
        self.publish(message, failure=True)

    def dock_target_is_current(self):
        target = self.dock_drop
        return bool(target['entry_fingerprint'] and target['file_drop_capability'] and any(
            row['desktop_id'] == target['desktop_id']
            and row.get('entry_fingerprint') == target['entry_fingerprint']
            and row.get('file_drop_capability') == target['file_drop_capability']
            for row in self.desktop._directory.entries))

    def start_lookup(self,request):
        encoded=(json.dumps(request,ensure_ascii=True)+'\n').encode()
        process=QProcess(self);self.process=process;self.workers.add(process);self.output=bytearray()
        process.setProgram(sys.executable);process.setArguments([str(ROOT/'scripts/content_open_worker.py')])
        process.setProcessChannelMode(QProcess.SeparateChannels)
        process.readyReadStandardOutput.connect(lambda:self.read_worker(process))
        process.readyReadStandardError.connect(lambda:process.readAllStandardError())
        process.finished.connect(lambda code,status:self.worker_finished(process,code,status))
        process.errorOccurred.connect(lambda error:self.worker_error(process,error))
        process.started.connect(lambda:(process.write(encoded),process.closeWriteChannel()))
        process.start();self.publish('Finding applications…')

    def read_worker(self,process):
        if process is not self.process:process.readAllStandardOutput();return
        self.output.extend(bytes(process.readAllStandardOutput()))
        if len(self.output)>1048576:self.cancel()

    def worker_error(self,process,error):
        if error==QProcess.FailedToStart:self.worker_finished(process,-1,QProcess.CrashExit)

    def worker_finished(self,process,code,status):
        if process not in self.workers:return
        self.workers.discard(process)
        if process is self.process:
            self.read_worker(process)
            if process is not self.process:process.deleteLater();return
            self.process=None;self.timer.stop()
            try:
                result=json.loads(self.output)
                if code or status!=QProcess.NormalExit or result.get('status')!='ready':raise ValueError(result.get('message','Could not inspect these files.'))
                if self.dock_drop is not None and not self.dock_target_is_current():
                    raise ValueError('This Dock application changed. Drop the files again.')
                self.content=ContentIntent.parse(result['content'])
                self.rows = [dict(row, icon_url=icon_url(row.get('icon', ''))) for row in result['handlers']]
                if self.dock_drop is None:self.defaults.bind(result)
                if len(self.content.encoded())>12000:raise ValueError('This file selection is too large. Choose fewer files.')
                if self.content.terminal_folder:
                    self.send('Opening Terminal…' if self.direct else 'Confirm the folder to open in Terminal.')
                else:
                    self.send('Choose an application in Open With.')
                if self.direct and not any(row.get('default')for row in self.rows):self.direct=False;self.input_source=None
                if self.rows:self.choose(0)
                else:self.publish('No installed application can open this selection.')
            except(ValueError,KeyError,TypeError)as error:self.failed(str(error)[:256])
        process.deleteLater()

    def timeout(self):
        if self.process:self.process.kill();self.publish('Application lookup timed out.', failure=True)
        elif self.folder_stage:self.refuse_folder_drop('Files did not respond to this folder drop.')
        elif not self.identity:self.cancel()

    @Slot(str, bool, result=bool)
    def pickNamePrefix(self, prefix, include_current):
        index = find_name_prefix(self.rows, prefix, self.index, include_current)
        if index < 0:
            return False
        if index != self.index:
            self.choose(index)
        return True

    @Slot(int)
    def choose(self,index):
        if self.process or self.pending or self.accepted_instance or self.defaults.busy or not 0<=index<len(self.rows):return
        self.index=index;self.awaiting=secrets.token_hex(16)
        options = {} if self.dock_drop is None else dict(expected_catalog_fingerprint=self.dock_drop['entry_fingerprint'])
        try:self.desktop._directory.command('describe_content',action_id=self.awaiting,desktop_id=self.rows[index]['desktop_id'],content=self.content.public(),**options)
        except ActionError as error:self.awaiting='';self.failed(str(error));return
        if self.folder_stage == 'inspect':
            self.timer.start()
        self.publish('Checking application…')

    def described(self,action_id,message):
        if action_id!=self.awaiting:return
        self.awaiting=''
        if self.dock_drop is not None and not self.dock_target_is_current():
            self.refuse_folder_drop('This Dock application changed. Drop the files again.')
            return
        if message.get('status')=='accepted'and message.get('desktop_id')==self.target.get('desktop_id')and message.get('content_fingerprint')==self.content.digest:
            self.rows[self.index]=dict(self.target,entry_fingerprint=message['entry_fingerprint']);self.publish('')
            if self.folder_stage == 'inspect':
                encoded = self.content.encoded()
                if len(encoded) <= 6144:
                    self.folder_stage = 'deliver'
                    self.timer.start()
                    self.desktop.command('dock_folder_deliver', action_id=self.identity, content=encoded.decode())
                else:
                    self.folder_stage = ''
                    self.timer.stop()
                    self.publish('')
            elif self.direct:
                try:self.pending=self.desktop.prepare_launch(self.desktop._launch_actions.content_input(self.source_owner()))
                except ActionError as error:self.failed(str(error))
        else:self.rows[self.index]=dict(self.target,entry_fingerprint='');self.failed(message.get('reason','The application is unavailable.'))

    def source_owner(self):
        if not(self.direct and self.peer and self.identity and self.content and self.input_source and self.target.get('entry_fingerprint')):return None
        return LaunchOwner(self.desktop._root_identity,'',0,0,self.identity,'content-input:'+self.identity,
            self.target['desktop_id'],self.target['entry_fingerprint'],self.content.encoded().decode(),
            json.dumps(self.input_source.public(),sort_keys=True,separators=(',',':')))

    def failed(self,message):
        if self.folder_stage:self.refuse_folder_drop(message)
        elif self.direct:self.cancel(message)
        else:self.publish(message, failure=True)

    def owner_content(self,item,desktop_id):
        if self.dock_drop is not None and not self.dock_target_is_current():
            return None
        if (self.identity and self.content and self.window and item.window()==self.window
                and item.property('launchContentRequest')==self.identity
                and self.target.get('desktop_id')==desktop_id
                and self.target.get('entry_fingerprint')==item.property('launchFingerprint')):
            return self.content.encoded().decode()
        return None

    @Slot(str)
    def started(self, action):
        self.pending = action
        self.publish('Opening…' if action else 'Could not accept this action. Please try again.', failure=not action)

    def launch_finished(self,action_id,accepted,reason):
        if action_id!=self.pending:return
        self.pending=''
        if not accepted:self.failed('Could not open this application. '+reason);return
        # The exact accepted action is available in the committing ledger.
        pair=next((value for value in self.desktop._launch_actions.committing.values()if value[0].action_id==action_id),None)
        if pair:self.wait_for_window(pair[0].plan.instance)

    def wait_for_window(self, instance, bus=False):
        self.accepted_instance = instance
        self.reveal_commit = None
        self.accepted_bus = bus
        self.accepted_at=time.monotonic();self.observer.start()
        self.send('Opening Terminal…' if self.terminalFolder else 'Opening the selected files…','accepted')
        self.publish('Opening…')

    def committed(self,action,message):
        if not action.owner.content:return
        if action.plan.transport == 'dbus':
            if action.action_id != self.pending:
                return
            self.pending = ''
            if message.get('status') == 'accepted':
                self.wait_for_window(action.plan.instance, bus=True)
            else:
                self.failed('Could not open this application. '+(message.get('reason') or 'The application did not accept the files.'))
            return
        if message.get('status')!='accepted':
            self.accepted_instance='';self.observer.stop();self.failed(message.get('reason','Could not open the application.'))
        elif (self.item_origin == 'desktop' and self.revealing_item and self.content
              and self.content.desktop_reveal and action.plan.desktop_id == FOLDER_HANDLER
              and action.plan.instance == self.accepted_instance):
            # committed() is reached after the original plan, instance and launch ID matched.
            self.reveal_commit = (action.action_id, message['launch_id'])

    def awaiting_reveal_window(self, state, row):
        # A reveal needs a window. Keep the existing cancellable confirmation
        # only while Core still holds the original, unclaimed foreground.
        generation = row.get('instance_generation')
        if not (self.reveal_commit and generation and row.get('pid')
                and row.get('desktop_id') == FOLDER_HANDLER
                and self.desktop.ready and self.desktop._directory.ready):
            return False
        intents = state.get('launch_intents', {})
        choice = intents.get('focus_choice_generation')
        worker = intents.get('worker_generation')
        # If snapshots stall, stop waiting no later than one Core HOST_TTL
        # after acceptance. Only Core can consume or revoke foreground.
        if not choice or not worker or time.monotonic() - self.accepted_at >= 30:
            return False
        return any((item.get('action_id'), item.get('launch_id')) == self.reveal_commit
                   and item.get('worker_generation') == worker
                   and item.get('instance_generation') == generation
                   and item.get('focus_choice_generation') == choice
                   and item.get('foreground_state') == 'pending'
                   and item.get('execution_state') == 'executed'
                   for item in intents.get('recent', ()))

    def observe(self):
        if not self.identity:return
        if self.folder_stage == 'deliver':
            state = (self.desktop.last_snapshot or {}).get('state', {}).get('dock_folder_drop') or {}
            if state.get('action_id') == self.identity:
                if state.get('status') == 'opened':
                    self.cancel()
                    return
                if state.get('status') in ('unavailable', 'rejected'):
                    self.refuse_folder_drop('Files could not open the selection in the original window.')
        if not self.item_origin and self.dock_drop is None and not any(row['desktop_id']=='org.luma.Files.desktop'and row.get('pid')==self.peer_pid for row in self.desktop._directory.launches):self.cancel();return
        if self.dock_drop is not None and self.rows and not self.accepted_instance and not self.dock_target_is_current():
            self.desktop.cancel_launches(lambda owner:bool(owner.content),'content_request_changed')
            self.pending=''
            self.refuse_folder_drop('This Dock application changed. Drop the files again.')
        if self.accepted_instance:
            state=(self.desktop.last_snapshot or{}).get('state',{})
            row=next((row for row in self.desktop._directory.launches if row['instance']==self.accepted_instance),None)
            mapped = {window for app in state.get('applications', []) if app.get('instance') == self.accepted_instance
                      for window in app.get('mapped_window_ids', [])}
            if self.accepted_bus:
                # App labels can appear before Core binds the bus owner's window.
                mapped.intersection_update(w['id'] for w in state.get('windows', []) if w.get('launch_instance_generation'))
            if mapped:self.send('');self.cancel()
            elif row and(row['execution_state']=='exec_failed'or row.get('exit_code')not in(None,0)):
                self.accepted_instance='';self.observer.stop();self.failed(row['detail'])
            elif row and(row.get('exit_code')==0 or(row['execution_state']=='executed'and time.monotonic()-self.accepted_at>=5)):
                if row.get('exit_code') is None and self.awaiting_reveal_window(state, row):
                    return
                self.send('The application finished.'if row.get('exit_code')==0 else 'The application is running without a window.');self.cancel()

    @Slot()
    def cancel(self,message=''):
        self.identity='';self.timer.stop();self.observer.stop()
        self.defaults.reset()
        self.desktop.cancel_launches(lambda owner:bool(owner.content),'content_request_closed')
        self.pending='';self.awaiting='';self.accepted_instance='';self.content=None;self.rows=[];self.index=-1
        self.accepted_bus = False
        self.reveal_commit = None
        self.direct=False;self.input_source=None;self.item_origin='';self.dock_drop=None
        self.revealing_item = False
        self.files_focus_origin = None
        self.folder_stage = ''
        self.folder_lookup = None
        if self.process:self.process.kill();self.process=None
        peer,self.peer=self.peer,None
        if peer:
            peer.write((json.dumps(dict(status='closed',message=message))+'\n').encode());peer.disconnectFromServer()
        self.publish('')

    def lost(self,peer):
        if peer is self.peer:self.peer=None;self.cancel()
        peer.deleteLater()

    @Slot('QVariantMap')
    def recordUi(self,value):
        if self.ui!=value:self.ui=value;self.desktop.record_state()

    def snapshot(self):return dict(request=self.identity,files=self.files,handlers=self.rows,selected=self.index,message=self._message,busy=self.busy,worker_pid=self.process.processId()if self.process else None,pending=self.pending,accepted_instance=self.accepted_instance,ui=self.ui,defaults=self.defaults.state(),dock_drop=self.dock_drop,folder_stage=self.folder_stage)
