"""Real standard FileChooser client for private-session integration checks."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
import uuid

from portal_runtime import verify
sys.path.insert(0,str(verify()))
from dbus_next import Message,MessageType,Variant
from dbus_next.aio import MessageBus
from portal_backend import unwrap


async def main(args):
    bus=await MessageBus().connect();responses={};changed=asyncio.Event()
    def observe(message):
        if message.message_type==MessageType.SIGNAL and message.interface=='org.freedesktop.portal.Request'and message.member=='Response':responses[message.path]=message.body;changed.set()
        return False
    bus.add_message_handler(observe)
    await bus.call(Message(destination='org.freedesktop.DBus',path='/org/freedesktop/DBus',interface='org.freedesktop.DBus',member='AddMatch',signature='s',body=["type='signal',sender='org.freedesktop.portal.Desktop',interface='org.freedesktop.portal.Request',member='Response'"]))
    types=dict(current_folder='ay',current_file='ay',current_name='s',accept_label='s',multiple='b',directory='b',modal='b',filters='a(sa(us))',current_filter='(sa(us))',choices='a(ssa(ss)s)',files='aay')
    options=json.loads(args.options.read_text());values={key:Variant(types[key],bytes(value)if types[key]=='ay'else[bytes(v)for v in value]if types[key]=='aay'else value)for key,value in options.items()}
    values['handle_token']=Variant('s','luma_'+uuid.uuid4().hex)
    reply=await bus.call(Message(destination='org.freedesktop.portal.Desktop',path='/org/freedesktop/portal/desktop',interface='org.freedesktop.portal.FileChooser',member=args.method,signature='ssa{sv}',body=[args.parent_window,args.title,values]))
    if reply.message_type==MessageType.ERROR:raise RuntimeError(reply.body)
    handle=reply.body[0];state=dict(pid=os.getpid(),sender=bus.unique_name,handle=handle,method=args.method)
    def record():
        temporary=args.state.with_suffix('.tmp');temporary.write_text(json.dumps(state));temporary.replace(args.state)
    record()
    while handle not in responses:
        if args.close_file and args.close_file.exists():
            reply=await bus.call(Message(destination='org.freedesktop.portal.Desktop',path=handle,interface='org.freedesktop.portal.Request',member='Close'))
            if reply.message_type==MessageType.ERROR:raise RuntimeError(reply.body)
            state['closed']=True;record();bus.disconnect();return
        changed.clear()
        try:await asyncio.wait_for(changed.wait(),.1)
        except asyncio.TimeoutError:pass
    response,result=responses[handle];state.update(response=response,results=unwrap(result));record();bus.disconnect()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--options',type=Path,required=True);parser.add_argument('--state',type=Path,required=True);parser.add_argument('--method',choices=['OpenFile','SaveFile','SaveFiles'],default='OpenFile');parser.add_argument('--title',default='Luma chooser verification');parser.add_argument('--parent-window', default='');parser.add_argument('--close-file',type=Path);asyncio.run(main(parser.parse_args()))
