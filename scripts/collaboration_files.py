"""Read-only Files projection for a controller inspecting the active window."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import stat
import struct

SOCKET_NAME = 'files-context.sock'


@contextmanager
def endpoint(directory, name=SOCKET_NAME):
    # Session paths can exceed sockaddr_un.sun_path. Keep the socket inside
    # the launch's private directory, including when it has a long name.
    fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise PermissionError('Not a private application directory')
        yield f'/proc/self/fd/{fd}/{name}'
    finally:
        os.close(fd)


def receive(folder, name, pid):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as peer:
        peer.settimeout(0.15)
        with endpoint(folder, name) as address:
            peer.connect(address)
        owner, uid, _ = struct.unpack('3i', peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if pid != owner or uid != os.getuid():
            raise PermissionError('unexpected application')
        return json.loads(peer.recv(65536))


def context(directory, active, *, listing=False, entry=False):
    if (not active or active.get('app_id') != 'org.luma.Files' or not active.get('active')
            or not active.get('pid') or not active.get('id') or active.get('blocked_by')
            or active.get('parent') or active.get('modal_hint')):
        return {}
    try:
        launches = json.loads((directory/'application-service-state.json').read_bytes())['launches']
        instance, = [row['instance'] for row in launches if row['pid'] == active['pid']
                     and row['desktop_id'] == 'org.luma.Files.desktop' and active['id'] in row['window_ids']
                     and row['instance_generation'] == active['launch_instance_generation']]
        if not instance or instance == '..' or Path(instance).name != instance:
            return {}
        state = receive(directory/'applications'/instance, SOCKET_NAME, active['pid'])
        if any(state[key] != active[key] for key in ('title', 'width', 'height')):
            return {}
        app = dict(kind='files', **{key: state[key] for key in (
            'slot', 'tab', 'path', 'selection', 'selection_count', 'selection_revision', 'selected_row',
            'selected_name', 'focus', 'modal', 'conflict_item', 'preview', 'busy')})
        app['name_error'] = state['name_error'] if state['name_error'] in ('invalid_name', 'unchanged') else None
        if state.get('can_open') is True:
            app['can_open'] = True
        if 'entry' in state:
            app['can_replace'] = True
        if listing and 'listing' in state:
            app['listing'] = state['listing']
        if entry and 'entry' in state:
            app['entry'] = state['entry']
        receipt = ('id', 'operation', 'status', 'code')
        for key, fields in (('operation', ('id', 'operation')), ('result', receipt), ('conflict_result', receipt)):
            if key == 'conflict_result' and not state.get(key):
                continue
            app[key] = {k: state[key][k] for k in fields} if state.get(key) else None
        return app
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        # Older applications, closing windows and pending launches have no projection.
        return {}
