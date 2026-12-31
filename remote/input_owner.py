"""One gateway-owned control connection and one bounded remote input lease.

Control requests are serialized across HTTP/pump threads. A stopped pump may
release its browser objects while this coordinator keeps the terminal barrier;
only an exact core reply can make a subsequent connection eligible.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import secrets
import socket
import struct
import threading
import time

from clipboard_buffer import clipboard_buffer, load_payload, store_payload
from control_frames import ControlFrames
from rfb_capture import KeyEvent, ScrollEvent


CONTROL_TIMEOUT = 3.0
TERMINAL_WAIT = 3.0
CLIPBOARD_INLINE_BYTES = 3072
CLIPBOARD_MAX_BYTES = 256 * 1024
TEXT_INPUT_MAX_BYTES = 2048
CLIPBOARD_INVALID = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


class OwnerError(Exception):
    """A fixed public reason, without credentials or desktop input."""

    def __init__(self, reason, status=503):
        super().__init__(reason)
        self.reason, self.status = reason, status


@dataclass(frozen=True)
class Lease:
    source_epoch: str
    owner_generation: int
    browser_lease: str
    lease_generation: int
    previous_terminal: int
    expected_terminal: int

    def command_fields(self):
        return {name: getattr(self, name) for name in
                ('source_epoch', 'owner_generation', 'browser_lease', 'lease_generation')}

    def matches(self, state):
        return (all(state.get(name) == getattr(self, name) for name in
                    ('source_epoch', 'browser_lease', 'lease_generation',
                     'previous_terminal', 'expected_terminal')) and
                state.get('lease_owner_generation') == self.owner_generation)


class InputOwner:
    _pump_event = None

    @contextmanager
    def pump_events(self):
        """One reader per owner. Fall back to polling if no selectable FD is available."""
        fd = None
        with self._state_lock:
            if self._pump_event is None:
                try:
                    fd = os.eventfd(0, os.EFD_CLOEXEC | os.EFD_NONBLOCK)
                except OSError:
                    pass
                if fd is not None and fd >= 1024:  # Linux select() FD_SETSIZE
                    os.close(fd)
                    fd = None
                self._pump_event = fd
        try:
            yield fd
        finally:
            if fd is not None:
                with self._state_lock:
                    self._pump_event = None
                os.close(fd)

    def _wake_pump_locked(self):
        # Hold the same lock while writing and detaching the descriptor.
        if self._pump_event is not None:
            try:
                os.eventfd_write(self._pump_event, 1)
            except BlockingIOError:
                pass  # Already readable.

    def wake_pump(self):
        with self._state_lock:
            self._wake_pump_locked()

    def __init__(self, runtime, source_epoch, exporter_pid, exporter_start_ticks, event=None, *, delivery='host'):
        if not re.fullmatch(r'[0-9a-fA-F]{32}', source_epoch):
            raise ValueError('Invalid remote source epoch')
        if exporter_pid <= 0 or not re.fullmatch(r'[0-9]+', exporter_start_ticks):
            raise ValueError('Invalid exporter process identity')
        self.source_epoch = source_epoch
        self.exporter_pid = exporter_pid
        self.exporter_start_ticks = exporter_start_ticks
        self.delivery = delivery
        self._event = event or (lambda *_args, **_values: None)
        self._request_lock, self._state_lock = threading.Lock(), threading.Lock()
        self._socket = None
        self._frames = ControlFrames()
        self._sequence = 0
        self._epoch = None
        self._snapshot = None
        self._remote = {}
        self._owner = None
        self._lease = None
        self._acquiring = False
        self._retiring = False
        self._retire_reason = None
        self._terminal_deadline = None
        self._failure = None
        self._closing = False
        self._output_sequence = 0
        self._clipboard_sequence = 0
        self._clipboard_socket = str(Path(runtime) / 'clipboard-png.sock')
        try:
            connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self._socket = connection
            connection.settimeout(CONTROL_TIMEOUT)
            connection.connect(str(Path(runtime) / 'control.sock'))
            with self._serial() as deadline:
                reply = self._rpc('hello', deadline, version=1, snapshot_streams=True,
                                  token=(Path(runtime) / 'control.token').read_text())
                if reply.get('status') != 'accepted' or not isinstance(reply.get('epoch'), str):
                    raise OwnerError('control_authentication_failed')
                self._epoch = reply['epoch']
                self._refresh(deadline)
        except BaseException:
            self.fail('control_unavailable')
            raise

    @contextmanager
    def _serial(self, blocking=True):
        deadline = time.monotonic() + CONTROL_TIMEOUT
        acquired = self._request_lock.acquire(timeout=CONTROL_TIMEOUT) if blocking else self._request_lock.acquire(False)
        if not acquired:
            raise OwnerError('control_busy')
        try:
            yield deadline
        finally:
            self._request_lock.release()

    def fail(self, reason):
        # shutdown wakes an in-progress recv in another handler. No reconnect,
        # makefile buffer, inherited descriptor, or unbounded join is involved.
        with self._state_lock:
            self._failure = self._failure or reason
            self._wake_pump_locked()
            connection, self._socket = self._socket, None
        if connection is not None:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.close()
            self._event('owner_closed', reason=reason)

    def close(self):
        with self._state_lock:
            self._closing = True
            self._wake_pump_locked()
        self.fail('gateway_stopping')

    def stopping(self):
        with self._state_lock:
            return bool(self._failure or self._closing)

    def control_connection_lost(self):
        with self._state_lock:
            return self._failure == 'control_unavailable'

    def pump_allowed(self, lease):
        with self._state_lock:
            return (lease is self._lease and not self._retiring and not self._failure and not self._closing and
                    self._remote.get('phase') == 'active')

    def retained(self, browser_lease):
        with self._state_lock:
            return self._lease is not None and self._lease.browser_lease == browser_lease

    def _rpc(self, command, deadline, *, _timing=None, **values):
        with self._state_lock:
            connection = self._socket
        if connection is None:
            raise OwnerError('control_unavailable')
        self._sequence += 1
        sequence = self._sequence
        request = dict(command=command, id=sequence, epoch=self._epoch, **values)
        try:
            def budget():
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError()
                connection.settimeout(left)
            budget()
            connection.sendall((json.dumps(request, separators=(',', ':'), ensure_ascii=False) + '\n').encode())
            if _timing is not None:
                _timing.append(time.monotonic_ns() // 1000)
            def receive(size):
                budget()
                chunk = connection.recv(min(size, 16384))
                if not chunk:
                    raise EOFError()
                return chunk
            while True:
                reply = self._frames.read(receive)
                if self._epoch is not None and reply.get('epoch') != self._epoch:
                    raise ValueError()
                if reply.get('event') == 'snapshot' and command == 'snapshot':
                    self._snapshot = reply
                elif reply.get('event') == 'reply' and type(reply.get('id')) is int and reply['id'] == sequence:
                    return reply
                else:
                    raise ValueError()
        except (OSError, EOFError, ValueError, RecursionError) as error:
            reason = 'control_unavailable' if isinstance(error, (OSError, EOFError)) else 'control_protocol_invalid'
            self.fail(reason)
            self._event('control_rpc_failed', operation=command, error=type(error).__name__)
            raise OwnerError(reason) from None

    def _store(self, reply):
        value = reply.get('remote_input')
        if (not isinstance(value, dict) or value.get('enabled') is not True or
                value.get('source_epoch') != self.source_epoch or
                value.get('delivery', 'host') != self.delivery or
                value.get('phase') not in ('active', 'draining', 'fenced', 'blocked') or
                any(type(value.get(key)) is not int or value[key] < 0 for key in
                    ('terminal_count', 'owner_generation', 'lease_generation'))):
            self.fail('source_state_mismatch')
            raise OwnerError('source_state_mismatch')
        with self._state_lock:
            old = self._remote
            owner = self._owner
        if (value['terminal_count'] < old.get('terminal_count', 0) or
                (owner is not None and (value.get('owner_peer_id'), value.get('owner_pid'),
                                       value['owner_generation']) != owner)):
            self.fail('remote_owner_mismatch')
            raise OwnerError('remote_owner_mismatch')
        complete = False
        with self._state_lock:
            self._remote = dict(value)
            if value['phase'] != 'active':
                self._wake_pump_locked()
            if self._retiring and value['phase'] == 'fenced':
                if (self._lease is None or not self._lease.matches(value) or value.get('marker_down') is not False or
                        value['terminal_count'] != self._lease.expected_terminal):
                    invalid = True
                else:
                    invalid = False
                    self._retiring = False
                    self._terminal_deadline = None
                    self._retire_reason = None
                    complete = True
            else:
                invalid = False
        if invalid:
            self.fail('terminal_identity_mismatch')
            raise OwnerError('terminal_identity_mismatch')
        if complete:
            self._event('core_fence_seen', remote_input=value)
        return value

    def _refresh(self, deadline):
        reply = self._rpc('remote_input_status', deadline)
        if reply.get('status') != 'accepted':
            self.fail('control_status_rejected')
            raise OwnerError('control_status_rejected')
        value = self._store(reply)
        with self._state_lock:
            register = self._owner is None and not self._closing and not self._failure
        if register and value['phase'] == 'fenced' and value.get('owner_peer_id') is None:
            reply = self._rpc('register_remote_owner', deadline, source_epoch=self.source_epoch)
            value = self._store(reply)
            if reply.get('status') == 'accepted':
                if value.get('owner_pid') != os.getpid() or type(value.get('owner_peer_id')) is not int:
                    self.fail('remote_owner_mismatch')
                    raise OwnerError('remote_owner_mismatch')
                with self._state_lock:
                    self._owner = (value['owner_peer_id'], value['owner_pid'], value['owner_generation'])
                self._event('owner_registered', remote_input=value)
            elif reply.get('reason') not in ('remote_owner_in_use', 'remote_input_not_fenced', 'remote_input_blocked'):
                self.fail('remote_owner_rejected')
                raise OwnerError('remote_owner_rejected')
        return value

    def refresh(self):
        if not self.stopping():
            try:
                with self._serial(blocking=False) as deadline:
                    self._refresh(deadline)
            except OwnerError:
                pass
        return self.status()

    def status(self):
        with self._state_lock:
            value = dict(self._remote)
            phase = value.get('phase', 'unavailable')
            reason = value.get('blocked_reason')
            if self._failure or self._closing:
                phase, reason = 'unavailable', self._failure or 'gateway_stopping'
            elif self._retiring:
                phase = 'draining' if phase != 'blocked' else phase
                reason = reason or ('terminal_wait_timeout' if self._terminal_deadline is not None and
                                    time.monotonic() >= self._terminal_deadline else self._retire_reason)
            elif value.get('changing_layout'):
                phase, reason = 'draining', 'keyboard_layout_change'
            elif self._owner is None:
                reason = reason or 'previous_owner_pending'
            ready = (self._owner is not None and not self._acquiring and not self._retiring and not self._failure and
                     not self._closing and phase in ('active', 'fenced'))
            return {'input_state': phase, 'input_ready': ready, 'reason': reason,
                    'remote_input': value}

    def acquire(self, browser_lease):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', browser_lease):
            raise OwnerError('invalid_browser_lease', 400)
        with self._serial() as deadline:
            value = self._refresh(deadline)
            with self._state_lock:
                owner = self._owner
                unavailable = self._retiring or self._closing or self._failure
                if unavailable or owner is None or value['phase'] != 'fenced' or value.get('changing_layout'):
                    raise OwnerError('remote_input_not_fenced', 409)
                # Revoke the old HTTP context before releasing this lock for
                # the new acquire RPC. A delayed old disconnect cannot set the
                # retiring flag while the new grant is being acknowledged.
                self._lease = None
                self._wake_pump_locked()
                self._acquiring = True
            try:
                reply = self._rpc('remote_input_acquire', deadline, source_epoch=self.source_epoch,
                                  owner_generation=owner[2], browser_lease=browser_lease,
                                  previous_terminal=value['terminal_count'])
                current = self._store(reply)
                if reply.get('status') != 'accepted':
                    raise OwnerError(reply.get('reason', 'remote_acquire_rejected'), 409)
                lease = Lease(self.source_epoch, owner[2], browser_lease, current['lease_generation'],
                              value['terminal_count'], value['terminal_count'] + 1)
                if (current['phase'] != 'active' or current.get('allows_input') is not True or not lease.matches(current) or
                        current['lease_generation'] <= value['lease_generation'] or current.get('marker_down') is not False):
                    self.fail('remote_lease_mismatch')
                    raise OwnerError('remote_lease_mismatch')
                with self._state_lock:
                    self._lease = lease
                    self._output_sequence = 0
                    self._clipboard_sequence = 0
                    self._retire_reason = None
            finally:
                with self._state_lock:
                    self._acquiring = False
            self._event('lease_acquired', remote_input=current)
            return lease

    def mark_retiring(self, lease, reason):
        with self._state_lock:
            if lease is not self._lease:
                raise OwnerError('stale_connection', 409)
            self._retiring = True
            self._wake_pump_locked()
            self._retire_reason = self._retire_reason or reason

    def begin_retire(self, lease, reason, *, handoff=False):
        self.mark_retiring(lease, reason)
        with self._serial() as deadline:
            reply = self._rpc('remote_input_begin_retire', deadline, **lease.command_fields(),
                              **({'handoff': True} if handoff else {}))
            value = self._store(reply)
            if (reply.get('status') != 'accepted' or not lease.matches(value) or
                    value['phase'] not in ('draining', 'fenced')):
                self.fail('retirement_rejected')
                raise OwnerError('retirement_rejected')
            self._event('core_quarantined', remote_input=value)
            return value

    def target_closed(self, lease):
        with self._state_lock:
            if lease is not self._lease:
                raise OwnerError('stale_connection', 409)
            if self._retiring:
                self._terminal_deadline = time.monotonic() + TERMINAL_WAIT
        self._event('target_closed', **lease.command_fields())
        # One observation only; no sleeping handler or per-poll worker remains.
        # /session and the next admission attempt keep checking the same fence.
        return self.refresh()

    def _active(self, lease):
        with self._state_lock:
            valid = (lease is self._lease and not self._retiring and not self._failure and not self._closing and
                     self._remote.get('phase') == 'active' and lease.matches(self._remote))
        if not valid:
            raise OwnerError('stale_connection', 409)

    def seat_input(self, lease, events):
        if len(events) > 64:
            raise OwnerError('remote_seat_batch_limit', 400)
        wire = []
        for event in events:
            if isinstance(event, ScrollEvent):
                wire.append(dict(kind='scroll', x=event.x, y=event.y, dx=event.dx, dy=event.dy))
                continue
            if isinstance(event, KeyEvent):
                message = dict(kind='keysym', keysym=event.keysym, pressed=event.pressed)
            else:
                message = dict(kind='pointer', x=event.x, y=event.y, mask=event.mask)
            if event.secondary_lock_generation is not None:
                message['secondary_lock_generation'] = event.secondary_lock_generation
            wire.append(message)
        with self._serial() as deadline:
            self._active(lease)
            reply = self._rpc('remote_seat_input', deadline, **lease.command_fields(), events=wire)
            if reply.get('status') != 'accepted':
                raise OwnerError(reply.get('reason', 'remote_seat_input_rejected'), 409)

    def unlocked_generation(self):
        with self._serial() as deadline:
            reply = self._rpc('metrics', deadline)
            if reply.get('status') == 'accepted' and reply.get('session_lock') == 'unlocked':
                return reply.get('session_lock_generation')
            return None

    def window_action(self, lease, intent):
        with self._serial() as deadline:
            self._active(lease)
            reply = self._rpc('remote_window_action', deadline, **lease.command_fields(), intent=intent)
            self._active(lease)
            if reply.get('status') != 'accepted':
                raise OwnerError(reply.get('reason', 'target_unavailable'), 409)

    def configure_output(self, lease, sequence, width, height, scale):
        return self._change_output(lease, sequence, 'configure_output', width=width, height=height, scale=scale)

    def set_virtual_secondary_connected(self, lease, sequence, connected):
        if type(connected) is not bool:
            raise OwnerError('unsupported_output_configuration', 400)
        return self._change_output(lease, sequence, 'set_virtual_secondary_connected', connected=connected)

    def set_virtual_secondary_rotation(self, lease, sequence, rotation):
        if type(rotation) is not int or rotation not in (0, 90, 180, 270):
            raise OwnerError('unsupported_output_configuration', 400)
        return self._change_output(lease, sequence, 'set_virtual_secondary_rotation', rotation=rotation)

    def _change_output(self, lease, sequence, command, **configuration):
        if type(sequence) is not int or not 0 < sequence < 2**53:
            raise OwnerError('sequence', 400)
        with self._serial() as deadline:
            self._active(lease)
            if sequence <= self._output_sequence:
                raise OwnerError('stale_configuration', 409)
            reply = self._rpc(command, deadline, **lease.command_fields(), **configuration)
            if reply.get('status') != 'accepted':
                reason = reply.get('reason', 'unsupported_output_configuration')
                raise OwnerError(reason, 400 if reason == 'unsupported_output_configuration' else 409)
            # A simultaneous stop may invalidate the HTTP result, never transfer
            # this command or its sequence to a subsequent lease.
            self._active(lease)
            self._output_sequence = sequence
            return reply

    def clipboard(self, lease, sequence, operation, text, html=None, include_html=False, *, generation, buffered):
        if type(sequence) is not int or not 0 < sequence < 2**53:
            raise OwnerError('sequence', 400)
        if operation not in ('send', 'receive'):
            raise OwnerError('clipboard_operation', 400)
        arguments = {'generation': generation}
        if operation == 'send':
            try:
                if not isinstance(text, str) or not text or CLIPBOARD_INVALID.search(text):
                    raise OwnerError('clipboard_text', 400)
                payload = text.encode()
                if len(payload) > (CLIPBOARD_MAX_BYTES if buffered else CLIPBOARD_INLINE_BYTES):
                    raise OwnerError('clipboard_text_size', 413)
                if html is not None:
                    if (not isinstance(html, str) or not html or CLIPBOARD_INVALID.search(html)
                            or len(payload) + len(html.encode()) > CLIPBOARD_INLINE_BYTES):
                        raise OwnerError('clipboard_text', 400)
                    arguments['html'] = html
            except UnicodeEncodeError:
                raise OwnerError('clipboard_text', 400) from None
            if len(payload) <= CLIPBOARD_INLINE_BYTES:
                return self._clipboard_operation(lease, sequence, operation, dict(arguments, text=text))
        else:
            if type(include_html) is not bool:
                raise OwnerError('clipboard_operation', 400)
            arguments['include_html'] = include_html
            if not buffered:
                return self._clipboard_operation(lease, sequence, operation, arguments)

        # Send only metadata through control. Short reads can still reply inline.
        try:
            with clipboard_buffer() as fd:
                if operation == 'send':
                    store_payload(fd, payload)
                result = self._clipboard_operation(lease, sequence, operation + '_text', arguments,
                                                   fd=fd, poll='poll_text')
                if operation == 'receive' and 'size' in result:
                    raw = load_payload(fd, result['size'], CLIPBOARD_INLINE_BYTES + 1, CLIPBOARD_MAX_BYTES)
                    return {'text': raw.decode()}
                return result
        except (OSError, UnicodeDecodeError):
            raise OwnerError('clipboard_unavailable') from None

    def clipboard_generation(self, lease):
        with self._serial() as deadline:
            return self._clipboard_generation(lease, deadline)

    def _clipboard_generation(self, lease, deadline):
        self._active(lease)
        result = self._clipboard_rpc(lease, deadline, 'image_guard', 0)
        generation = result.get('generation')
        if type(generation) is not int or generation < 0:
            raise OwnerError('clipboard_image_unavailable')
        return generation

    def clipboard_image(self, lease, sequence, operation, generation, fd):
        if type(sequence) is not int or not 0 < sequence < 2**53:
            raise OwnerError('sequence', 400)
        return self._clipboard_operation(lease, sequence, operation + '_image', {'generation': generation},
                                         fd=fd, poll='poll_image', timeout=4.2)

    def _clipboard_operation(self, lease, sequence, operation, arguments, *, fd=None, poll='poll', timeout=1.1):
        with self._serial() as deadline:
            self._active(lease)
            if sequence <= self._clipboard_sequence:
                raise OwnerError('stale_clipboard_request', 409)
            self._clipboard_sequence = sequence
            if fd is not None:
                if self._clipboard_generation(lease, deadline) != arguments['generation']:
                    raise OwnerError('clipboard_locked', 409)
                packet = secrets.token_hex(16)
                try:
                    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
                        channel.settimeout(.1)
                        channel.connect(self._clipboard_socket)
                        channel.sendmsg([packet.encode('ascii')],
                                        [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack('i', fd))])
                except OSError:
                    reason = 'clipboard_image_unavailable' if operation.endswith('_image') else 'clipboard_unavailable'
                    raise OwnerError(reason) from None
                arguments['packet'] = packet
            result = self._clipboard_rpc(lease, deadline, operation, sequence, **arguments)
        limit = time.monotonic() + timeout
        poll_arguments = {'generation': arguments['generation']} if fd is not None else {}
        while result.get('pending') is True:
            if time.monotonic() >= limit:
                raise OwnerError('clipboard_read_expired', 409)
            time.sleep(.025)
            with self._serial() as deadline:
                self._active(lease)
                if self._clipboard_sequence != sequence:
                    raise OwnerError('stale_clipboard_request', 409)
                result = self._clipboard_rpc(lease, deadline, poll, sequence, **poll_arguments)
        return result

    def _clipboard_rpc(self, lease, deadline, operation, ticket, **arguments):
        reply = self._rpc('remote_clipboard', deadline, **lease.command_fields(),
                          operation=operation, ticket=ticket, **arguments)
        self._active(lease)
        if reply.get('status') != 'accepted':
            reason = reply.get('reason', 'clipboard_unavailable')
            raise OwnerError(reason, 413 if reason == 'clipboard_text_size' else 409)
        result = reply.get('clipboard')
        if not isinstance(result, dict):
            raise OwnerError('clipboard_unavailable', 409)
        return result

    def text_input(self, lease, operation, ticket, text):
        if operation not in ('prepare', 'commit', 'cancel', 'receipt'):
            raise OwnerError('text_input_invalid', 400)
        if operation != 'prepare' and (
            not isinstance(ticket, str) or not re.fullmatch(r'[1-9][0-9]{0,19}', ticket)
        ):
            raise OwnerError('text_input_invalid', 400)
        arguments = {}
        if operation == 'commit':
            try:
                valid = (isinstance(text, str) and 0 < len(text.encode()) <= TEXT_INPUT_MAX_BYTES
                         and not CLIPBOARD_INVALID.search(text))
            except UnicodeEncodeError:
                valid = False
            if not valid:
                raise OwnerError('text_input_invalid', 400)
            arguments['text'] = text
        with self._serial() as deadline:
            self._active(lease)
            reply = self._rpc('remote_text_input', deadline, **lease.command_fields(),
                              operation=operation, ticket=ticket, **arguments)
            self._active(lease)
            if reply.get('status') != 'accepted':
                raise OwnerError(reply.get('reason', 'text_input_unavailable'), 409)
            result = reply.get('text_input')
            if not isinstance(result, dict):
                raise OwnerError('text_input_unavailable')
            return result

    def transfer_generation(self, lease, kind, timing=None):
        return self._transfer_state(lease, kind, timing=timing)['lock_generation']

    def begin_file_reveal(self, lease, generation):
        reply = self._transfer_state(lease, 'files', begin_reveal=True, lock_generation=generation)
        if not reply.get('reveal_choice'):
            raise OwnerError('file_reveal_failed', 409)
        return reply['reveal_choice']

    def file_reveal_focused(self, lease, choice, *, cancel=False):
        reply = self._transfer_state(lease, 'files', reveal_choice=choice, cancel_reveal=cancel)
        return reply.get('focused')

    def video_state(self, lease, *, foreground=False):
        reply = self._transfer_state(lease, 'video', **({'foreground': True} if foreground else {}))
        configuration = reply.get('configuration_id')
        if type(configuration) is not int or reply.get('settled') is not True:
            raise OwnerError('video_layout_pending', 409)
        state = reply['lock_generation'], configuration
        return (*state, reply.get('foreground')) if foreground else state

    def _transfer_state(self, lease, kind, *, timing=None, **options):
        with self._serial() as deadline:
            if timing is not None:
                timing.append(time.monotonic_ns() // 1000)
            self._active(lease)
            reply = self._rpc('remote_' + kind, deadline, _timing=timing, **lease.command_fields(), **options)
            self._active(lease)
            if reply.get('status') != 'accepted':
                raise OwnerError(reply.get('reason', kind + '_unavailable'), 409)
            generation = reply.get('lock_generation')
            if type(generation) is not int or generation < 0:
                raise OwnerError(kind + '_unavailable')
            return reply

    def output(self, lease):
        with self._serial() as deadline:
            self._active(lease)
            self._snapshot = None
            reply = self._rpc('snapshot', deadline)
            try:
                if reply.get('status') != 'accepted':
                    raise KeyError()
                state = self._snapshot['state']
                outputs = state['outputs']
                topology = {'output': outputs[0], 'outputs': outputs, 'canvas': state.get('output_canvas'),
                            'secondary_connected': state.get('virtual_secondary_connected')}
            except (KeyError, TypeError, IndexError):
                raise OwnerError('output_unavailable') from None
            self._active(lease)
            return topology

    def verify_target(self, target):
        try:
            pid, uid, _gid = struct.unpack('3i', target.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            fields = Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()
            valid = (pid == self.exporter_pid and uid == os.getuid() and
                     fields[19] == self.exporter_start_ticks and fields[0] not in ('Z', 'X'))
        except (OSError, ValueError, IndexError, struct.error):
            valid = False
        if not valid:
            self._event('source_fault', reason='exporter_identity_mismatch')
            self.fail('exporter_identity_mismatch')
            raise OwnerError('exporter_identity_mismatch')
        self._event('exporter_connected', pid=pid, start_ticks=fields[19])
