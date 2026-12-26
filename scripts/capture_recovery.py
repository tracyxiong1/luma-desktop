"""Launcher side of the private Headless frame-channel replacement protocol."""
import json
import os
import socket
import stat

from remote_exporter import SourceFailure


class CaptureRecovery:
    """Retain the original supervisor and never retry an uncertain handover."""

    restart_limit = 2  # per Core generation

    def __init__(self, channel, supervisor):
        self.channel = channel
        self.channel.settimeout(2)
        self.supervisor = supervisor
        self.rebound = False
        self.endpoint = None

    def close(self):
        if self.endpoint is not None:
            os.close(self.endpoint)
            self.endpoint = None
        self.channel.close()

    @staticmethod
    def _matches(info, identity):
        return (stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid()
                and (info.st_dev, info.st_ino) == (identity['rfb_socket_dev'], identity['rfb_socket_inode']))

    def track(self, path, identity):
        # Pin the verified socket inode without connecting to the capture process.
        # A replacement at the same path cannot reuse a pinned inode.
        if self.endpoint is not None:
            raise RuntimeError('The previous capture endpoint is still pinned')
        fd = os.open(path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            if not self._matches(os.fstat(fd), identity):
                raise SourceFailure('source_identity_mismatch', 'Capture socket identity changed')
        except BaseException:
            os.close(fd)
            raise
        self.endpoint = fd

    def remove_retired(self, path, identity):
        # Called only after reaping our own capture process and its gateway.
        try:
            valid = (self.endpoint is not None and self._matches(os.fstat(self.endpoint), identity)
                     and self._matches(path.lstat(), identity))
        except OSError:
            valid = False
        if not valid:
            raise SourceFailure('source_identity_mismatch', 'Capture socket identity changed')
        path.unlink()
        os.close(self.endpoint)
        self.endpoint = None

    def _exchange(self, op, *, fd=None, next_source=None, gateway_pid=None):
        owner = self.supervisor
        owner.check_connection()
        request = dict(op=op, source_epoch=owner.source_epoch, supervisor_peer_id=owner.peer_id)
        if next_source is not None:
            request['next_source'] = next_source
        if gateway_pid is not None:
            request['gateway_pid'] = gateway_pid
        packet = json.dumps(request).encode()
        sent = (self.channel.send(packet) if fd is None
                else socket.send_fds(self.channel, [packet], [fd]))
        if sent != len(packet):
            raise RuntimeError('Incomplete capture handover request')
        response, _, flags, _ = self.channel.recvmsg(8192)
        if not response or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
            raise RuntimeError('Incomplete capture handover reply')
        message = json.loads(response)
        state = message.get('remote_input') if isinstance(message, dict) else None
        if (not isinstance(state, dict) or message.get('op') != op or message.get('status') != 'accepted'
                or state.get('source_epoch') != (next_source or owner.source_epoch)
                or state.get('supervisor_peer_id') != owner.peer_id or state.get('supervisor_pid') != os.getpid()
                or state.get('delivery') != 'control' or state.get('phase') != 'fenced'
                or state.get('allows_input') is not False or state.get('marker_down') is not False
                or state.get('changing_layout') is not False or state.get('capture_replacing') is not (op == 'retire')):
            raise RuntimeError('Unconfirmed capture handover')
        if op != 'retire' and (state.get('capture_frame_required') is not True
                               or state.get('capture_gateway_pid') != gateway_pid):
            raise RuntimeError('Unconfirmed capture gateway')
        return state

    def retire(self):
        state = self._exchange('retire')
        if (type(state.get('terminal_count')) is not int or state['terminal_count'] < 0
                or (state.get('expected_terminal') is not None
                    and state['terminal_count'] != state['expected_terminal'])):
            raise RuntimeError('Unconfirmed input retirement')
        self.supervisor.snapshot = state
        return state['terminal_count']

    def drained(self, terminal, check_stop):
        owner = self.supervisor
        state = owner.status(check_stop)
        if (state['phase'] != 'fenced' or state['terminal_count'] != terminal
                or state['allows_input'] or not state['capture_replacing'] or state['changing_layout']):
            raise RuntimeError('Capture retirement changed while waiting for the old gateway')
        return state['owner_peer_id'] is None

    def bind(self, frame, next_source, terminal):
        try:
            state = self._exchange('bind', next_source=next_source, fd=frame.fileno())
            if (state['terminal_count'] != terminal or state['owner_peer_id'] is not None
                    or state['browser_lease'] is not None or state['capture_frame_generation'] != 0):
                raise RuntimeError('Unexpected control state after capture handover')
        except Exception:
            # An acknowledgement may have been lost after the source changed.
            # Never try either epoch speculatively. Supervisor EOF fences both.
            self.supervisor.close()
            raise
        self.supervisor.source_epoch = next_source
        self.supervisor.snapshot = state
        self.rebound = True

    def permit_gateway(self, pid, lifetime):
        if self.rebound:
            try:
                self.supervisor.snapshot = self._exchange('gateway', gateway_pid=pid, fd=lifetime)
            except (RuntimeError, OSError, ValueError) as error:
                raise SourceFailure('source_configuration_changed', 'Capture gateway not confirmed') from error
