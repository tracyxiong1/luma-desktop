"""Read actual portal replies (and explicitly revoke test grants) on one bus."""
import asyncio
import os
from pathlib import Path
import sys
from portal_runtime import verify
sys.path.insert(0,str(verify()))
from dbus_next import Message,MessageType
from dbus_next.aio import MessageBus


async def request(address,destination,path,interface,member,signature,body,*,unix_fds=None):
    bus=await MessageBus(bus_address=address,negotiate_unix_fd=bool(unix_fds)).connect()
    try:
        reply=await asyncio.wait_for(bus.call(Message(destination=destination,path=path,interface=interface,member=member,signature=signature,body=body,unix_fds=unix_fds or [])),5)
        if reply.message_type==MessageType.ERROR:raise RuntimeError((reply.error_name,reply.body))
        return reply.body
    finally:bus.disconnect()


def documents(session,member,signature='',body=[]):
    return asyncio.run(request(session['dbus_address'],'org.freedesktop.portal.Documents','/org/freedesktop/portal/documents','org.freedesktop.portal.Documents',member,signature,body))


def sender_pid(session,sender):
    return asyncio.run(request(session['dbus_address'],'org.freedesktop.DBus','/org/freedesktop/DBus','org.freedesktop.DBus','GetConnectionUnixProcessID','s',[sender]))[0]


def verify_permission_store(session, pid, product, binary):
    """Verify the session owner and, when relayed, its original backend child."""
    proc = Path('/proc', str(pid))
    assert sender_pid(session, 'org.freedesktop.impl.portal.PermissionStore') == pid
    assert (proc/'cwd').resolve(strict=True) == product
    assert int((proc/'stat').read_text().rsplit(') ', 1)[1].split()[1]) == session['session_pid']
    executable = (proc/'exe').resolve(strict=True)
    if executable != binary:
        assert executable == Path('/usr/bin/python3').resolve(strict=True)
        arguments = (proc/'cmdline').read_bytes().rstrip(b'\0').split(b'\0')
        assert arguments[1:] == [b'scripts/portal_permission_bridge.py', os.fsencode(binary),
                                 os.fsencode(session['runtime'])]
        children = (proc/'task'/str(pid)/'children').read_text().split()
        assert sum((Path('/proc', child, 'exe').resolve() == binary) for child in children) == 1
    return executable


def verify_documents_worker(session, binary):
    """Pin both the public bus endpoint and the stock FUSE worker."""
    pid = str(session['portal_documents_pid'])
    proc = Path('/proc', pid)
    assert session['portal_document_state']['pid'] == int(pid)
    assert int((proc/'stat').read_text().rsplit(') ', 1)[1].split()[1]) == session['session_pid']
    assert (proc/'exe').resolve(strict=True) == Path('/usr/bin/python3').resolve()
    assert (proc/'cmdline').read_bytes().split(b'\0')[1:] == [
        b'scripts/portal_document_receipts.py', os.fsencode(binary), os.fsencode(session['runtime']), b'']
    worker, = (proc/'task'/pid/'children').read_text().split()
    child = Path('/proc', worker)
    assert (child/'exe').resolve(strict=True) == binary
    assert session['portal_document_state']['mount']['raw'] in (child/'mountinfo').read_text().splitlines()
    return child/'exe'
