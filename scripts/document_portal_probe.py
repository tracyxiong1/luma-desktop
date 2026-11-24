"""A real sandbox consumer; all responses and file access come from the system."""
import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit,unquote_to_bytes

sys.path.insert(0,'/app/dbus-runtime')
from dbus_next import Message,MessageType,Variant
from dbus_next.aio import MessageBus


def unwrap(value):
    if isinstance(value,Variant):return unwrap(value.value)
    if isinstance(value,dict):return {k:unwrap(v)for k,v in value.items()}
    if isinstance(value,(list,tuple)):return [unwrap(v)for v in value]
    return value


def emit(event,**values):print(json.dumps(dict(event=event,**values),ensure_ascii=True),flush=True)


def local(value):
    if not value.startswith('file:'):return value
    parsed=urlsplit(value)
    if parsed.netloc not in ('','localhost'):raise ValueError('Not a local file URI')
    return os.fsdecode(unquote_to_bytes(parsed.path))


async def main():
    bus=await MessageBus(negotiate_unix_fd=True).connect();handles=set()
    held = {}
    def observe(message):
        if message.message_type==MessageType.SIGNAL and message.interface=='org.freedesktop.portal.Request'and message.member=='Response':
            emit('response',handle=message.path,response=message.body[0],results=unwrap(message.body[1]))
        return False
    bus.add_message_handler(observe)
    await bus.call(Message(destination='org.freedesktop.DBus',path='/org/freedesktop/DBus',interface='org.freedesktop.DBus',member='AddMatch',signature='s',body=["type='signal',sender='org.freedesktop.portal.Desktop',interface='org.freedesktop.portal.Request',member='Response'"]))
    blocked=await bus.call(Message(destination='org.freedesktop.impl.portal.PermissionStore',path='/org/freedesktop/impl/portal/PermissionStore',interface='org.freedesktop.impl.portal.PermissionStore',member='Lookup',signature='ss',body=['documents','not-a-grant']))
    emit('ready',pid=os.getpid(),sender=bus.unique_name,permission_store_error=blocked.error_name,
        uid_map=Path('/proc/self/uid_map').read_text(),metadata=Path('/.flatpak-info').read_text(),
        no_new_privileges=next(v for v in Path('/proc/self/status').read_text().splitlines()if v.startswith('NoNewPrivs:')),
        capabilities=next(v for v in Path('/proc/self/status').read_text().splitlines()if v.startswith('CapEff:')))
    reader=asyncio.StreamReader();protocol=asyncio.StreamReaderProtocol(reader)
    await asyncio.get_running_loop().connect_read_pipe(lambda:protocol,sys.stdin.buffer)
    while raw:=await reader.readline():
        command=json.loads(raw);identifier=command['id'];kind=command['command']
        try:
            if kind=='request':
                types=dict(current_folder='ay',current_file='ay',current_name='s',files='aay',multiple='b',directory='b')
                values={k:Variant(types[k],bytes(v)if types[k]=='ay'else[bytes(n)for n in v]if types[k]=='aay'else v)for k,v in command.get('options',{}).items()}
                values['handle_token']=Variant('s','sandbox_'+str(identifier))
                reply=await bus.call(Message(destination='org.freedesktop.portal.Desktop',path='/org/freedesktop/portal/desktop',interface='org.freedesktop.portal.FileChooser',member=command.get('method','OpenFile'),signature='ssa{sv}',body=['',command.get('title','Sandbox document selection'),values]))
                if reply.message_type==MessageType.ERROR:emit('request-error',id=identifier,error=reply.error_name,message=reply.body)
                else:handles.add(reply.body[0]);emit('request',id=identifier,handle=reply.body[0])
            elif kind=='screenshot':
                values = {'handle_token': Variant('s', f'sandbox_{identifier}'),
                          'interactive': Variant('b', command.get('interactive', False))}
                reply = await bus.call(Message(destination='org.freedesktop.portal.Desktop',
                    path='/org/freedesktop/portal/desktop', interface='org.freedesktop.portal.Screenshot',
                    member='Screenshot', signature='sa{sv}', body=['', values]))
                if reply.message_type == MessageType.ERROR:
                    emit('request-error', id=identifier, error=reply.error_name, message=reply.body)
                else:
                    handles.add(reply.body[0])
                    emit('request', id=identifier, handle=reply.body[0])
            elif kind=='open-uri':
                values = {'handle_token': Variant('s', f'sandbox_{identifier}'),
                          'ask': Variant('b', command.get('ask', False))}
                reply = await bus.call(Message(destination='org.freedesktop.portal.Desktop',
                    path='/org/freedesktop/portal/desktop', interface='org.freedesktop.portal.OpenURI',
                    member='OpenURI', signature='ssa{sv}', body=['', command['uri'], values]))
                if reply.message_type == MessageType.ERROR:
                    emit('request-error', id=identifier, error=reply.error_name, message=reply.body)
                else:
                    handles.add(reply.body[0])
                    emit('request', id=identifier, handle=reply.body[0])
            elif kind=='hold-file':
                held[identifier] = os.open(local(command['path']), os.O_RDONLY | os.O_CLOEXEC)
                emit('held', id=identifier)
            elif kind in ('open-file', 'open-directory'):
                values = {'handle_token': Variant('s', f'sandbox_{identifier}'),
                          'ask': Variant('b', command.get('ask', False)),
                          'writable': Variant('b', command.get('writable', False))}
                method = 'OpenDirectory' if kind == 'open-directory' else 'OpenFile'
                fd = (held.pop(command['held_file']) if 'held_file' in command
                      else os.open(local(command['path']), os.O_RDONLY | os.O_CLOEXEC))
                try:
                    reply = await bus.call(Message(destination='org.freedesktop.portal.Desktop',
                        path='/org/freedesktop/portal/desktop', interface='org.freedesktop.portal.OpenURI',
                        member=method, signature='sha{sv}', body=['', 0, values], unix_fds=[fd]))
                finally:
                    os.close(fd)
                if reply.message_type == MessageType.ERROR:
                    emit('request-error', id=identifier, error=reply.error_name, message=reply.body)
                else:
                    handles.add(reply.body[0])
                    emit('request', id=identifier, handle=reply.body[0])
            elif kind=='close':
                handle=command['handle']
                if handle not in handles:raise ValueError('Not an original request')
                reply=await bus.call(Message(destination='org.freedesktop.portal.Desktop',path=handle,interface='org.freedesktop.portal.Request',member='Close'))
                emit('closed',id=identifier,error=reply.error_name)
            elif kind in ('read','digest','writable','write'):
                path=local(command['path'])
                try:
                    if kind=='read':
                        with open(path,'rb')as stream:data=stream.read(65537)
                        if len(data)>65536:raise ValueError('Fixture contents exceed the read limit')
                        emit('access',id=identifier,command=kind,path=path,allowed=True,data=base64.b64encode(data).decode())
                    elif kind=='digest':
                        with open(path, 'rb') as stream:
                            checksum = hashlib.file_digest(stream, 'sha256').hexdigest()
                        emit('access', id=identifier, command=kind, path=path, allowed=True, sha256=checksum)
                    else:
                        flags=os.O_WRONLY|os.O_CLOEXEC
                        if kind=='write':flags|=os.O_CREAT|os.O_EXCL
                        fd=os.open(path,flags,0o600)
                        try:
                            if kind=='write':
                                data=base64.b64decode(command['data']);assert os.write(fd,data)==len(data);os.fsync(fd)
                        finally:os.close(fd)
                        emit('access',id=identifier,command=kind,path=path,allowed=True)
                except OSError as error:emit('access',id=identifier,command=kind,path=path,allowed=False,errno=error.errno,message=error.strerror)
            elif kind=='finish':break
            else:raise ValueError('Unknown fixture command')
        except Exception as error:emit('error',id=identifier,message=str(error))
    for fd in held.values():
        os.close(fd)
    bus.disconnect()


if __name__=='__main__':asyncio.run(main())
