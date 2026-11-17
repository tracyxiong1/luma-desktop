"""Read actual portal replies (and explicitly revoke test grants) on one bus."""
import asyncio
import sys
from portal_runtime import verify
sys.path.insert(0,str(verify()))
from dbus_next import Message,MessageType
from dbus_next.aio import MessageBus


async def request(address,destination,path,interface,member,signature,body):
    bus=await MessageBus(bus_address=address).connect()
    try:
        reply=await asyncio.wait_for(bus.call(Message(destination=destination,path=path,interface=interface,member=member,signature=signature,body=body)),5)
        if reply.message_type==MessageType.ERROR:raise RuntimeError((reply.error_name,reply.body))
        return reply.body
    finally:bus.disconnect()


def documents(session,member,signature='',body=[]):
    return asyncio.run(request(session['dbus_address'],'org.freedesktop.portal.Documents','/org/freedesktop/portal/documents','org.freedesktop.portal.Documents',member,signature,body))


def sender_pid(session,sender):
    return asyncio.run(request(session['dbus_address'],'org.freedesktop.DBus','/org/freedesktop/DBus','org.freedesktop.DBus','GetConnectionUnixProcessID','s',[sender]))[0]
