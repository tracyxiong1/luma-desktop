"""Bounded, worker-only XRes identity queries for a private Xwayland display.

This module never reads a client-supplied PID property.  XRes identifies the
local process which opened the window's X client connection; it does not prove
process ancestry, a launch instance, or an irrevocable X resource lifetime.

The caller must obtain window_generation, xwayland_generation and a one-use
challenge from the compositor.  On receipt, the compositor must still match
the original live window object after processing its XWM lifecycle events.
Echoing these fields is correlation, not a server-signed birth certificate.
DestroyNotify is watched from selection through the final query round trip;
replacement before observation begins or after it ends needs that core gate.

All Xlib calls run in a disposable subprocess.  Neither XAUTHORITY nor Xlib's
process-global error handlers are changed in the application-service process.
Use this function from its worker, never from the compositor render thread.
"""

import ctypes as C
import json
import math
import os
from pathlib import Path
import re
import secrets
import select
import signal
import stat
import subprocess
import sys
import time


_U64_MAX = (1 << 64) - 1
_BINDING_FIELDS = ('window_id', 'window_generation', 'xwayland_generation', 'challenge')


class X11IdentityError(RuntimeError):
    """A failed query; no returned identity may be used to bind a window."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _decimal(value, field):
    if not isinstance(value, str) or not re.fullmatch(r'[1-9][0-9]{0,19}', value):
        raise X11IdentityError('invalid_' + field)
    if int(value) > _U64_MAX:
        raise X11IdentityError('invalid_' + field)
    return value


def _request(display, xauthority, window_id, window_generation,
             xwayland_generation, challenge):
    if not isinstance(display, str) or not re.fullmatch(r':[0-9]{1,5}(?:\.0)?', display):
        raise X11IdentityError('nonlocal_or_invalid_display')
    if type(window_id) is not int or not 0 < window_id <= 0xffffffff:
        raise X11IdentityError('invalid_window_id')
    _decimal(window_generation, 'window_generation')
    _decimal(xwayland_generation, 'xwayland_generation')
    if not isinstance(challenge, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', challenge):
        raise X11IdentityError('invalid_challenge')
    try:
        authority = Path(xauthority)
        if not authority.is_absolute():
            raise X11IdentityError('nonabsolute_xauthority')
        info = authority.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise X11IdentityError('invalid_xauthority_owner_or_type')
        if info.st_mode & 0o077:
            raise X11IdentityError('nonprivate_xauthority')
        if not 0 < info.st_size <= 65536:
            raise X11IdentityError('invalid_xauthority_size')
    except (OSError, TypeError, ValueError):
        raise X11IdentityError('unavailable_xauthority') from None
    return dict(display=display, xauthority=str(authority), window_id=window_id,
                window_generation=window_generation,
                xwayland_generation=xwayland_generation, challenge=challenge)


def _process_start_ticks(pid):
    """Read a live same-UID process, using an open proc directory throughout."""
    if type(pid) is not int or not 0 < pid <= 0x7fffffff:
        raise X11IdentityError('invalid_client_pid')
    directory = descriptor = None
    try:
        directory = os.open('/proc/' + str(pid), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        if os.fstat(directory).st_uid != os.getuid():
            raise X11IdentityError('client_uid_mismatch')
        descriptor = os.open('stat', os.O_RDONLY | os.O_CLOEXEC, dir_fd=directory)
        raw = os.read(descriptor, 16385)
        if len(raw) > 16384 or not raw.startswith(str(pid).encode() + b' ('):
            raise X11IdentityError('invalid_proc_stat')
        # comm can contain spaces, newlines and ')'; field 3 follows the last ') '.
        fields = raw.rsplit(b') ', 1)[1].split()
        if fields[0] in (b'Z', b'X', b'x'):
            raise X11IdentityError('client_exited')
        return _decimal(fields[19].decode('ascii'), 'start_ticks')
    except (OSError, IndexError, UnicodeError):
        raise X11IdentityError('client_process_unavailable') from None
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if directory is not None:
            os.close(directory)


def _validate_reply(request, reply):
    if not isinstance(reply, dict) or reply.get('ok') is not True:
        code = reply.get('error') if isinstance(reply, dict) else None
        if not isinstance(code, str) or not re.fullmatch(r'[a-z0-9_]{1,80}', code):
            code = 'invalid_helper_reply'
        raise X11IdentityError(code)
    if any(reply.get(key) != request[key] for key in _BINDING_FIELDS):
        raise X11IdentityError('helper_binding_mismatch')
    if not re.fullmatch(r'[0-9a-f]{32}', str(reply.get('connection_nonce', ''))):
        raise X11IdentityError('invalid_connection_nonce')
    if type(reply.get('client_resource_base')) is not int or not 0 < reply['client_resource_base'] <= 0xffffffff:
        raise X11IdentityError('invalid_client_resource_base')
    version = reply.get('xres_version')
    if (not isinstance(version, list) or len(version) != 2
            or any(type(v) is not int or not 0 <= v <= 65535 for v in version)
            or tuple(version) < (1, 2)):
        raise X11IdentityError('unsupported_xres_version')
    if reply.get('destroy_observed') is not False:
        raise X11IdentityError('window_destroyed_during_query')
    _decimal(reply.get('start_ticks'), 'start_ticks')
    if _process_start_ticks(reply.get('pid')) != reply['start_ticks']:
        raise X11IdentityError('client_process_changed')
    return reply


def query_x11_client_identity(display, xauthority, *, window_id, window_generation,
                              xwayland_generation, challenge, timeout=2.0):
    """Return a query proof, or raise X11IdentityError without any fallback.

    Timeout covers child startup, authentication, both XRes queries and exit.
    The child is killed and reaped on timeout.  A fresh connection_nonce denotes
    this query's connection, not the target client's birth. The service must
    additionally hold and recheck an exact pidfd/start_ticks identity before
    binding a window owner. That owner need not be a launched instance; any
    separate launch association still requires a registered held process.
    """
    request = _request(display, xauthority, window_id, window_generation,
                       xwayland_generation, challenge)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0 < timeout <= 10:
        raise X11IdentityError('invalid_timeout')
    child_env = {'XAUTHORITY': request['xauthority'], 'LC_ALL': 'C', 'PATH': os.defpath}
    try:
        process = subprocess.run(
            [sys.executable, '-I', str(Path(__file__).resolve()), '--query-child'],
            input=json.dumps(request), text=True, encoding='ascii', capture_output=True,
            env=child_env, timeout=timeout, close_fds=True,
        )
    except subprocess.TimeoutExpired:
        raise X11IdentityError('query_timeout') from None
    except OSError:
        raise X11IdentityError('helper_start_failed') from None
    # A fatal Xlib I/O error exits only this child.  Its stderr is deliberately
    # not forwarded: the caller gets a bounded code, not display/auth details.
    if process.returncode != 0:
        raise X11IdentityError('helper_process_failed')
    if len(process.stdout) > 8192:
        raise X11IdentityError('oversized_helper_reply')
    try:
        reply = json.loads(process.stdout)
    except (ValueError, UnicodeError):
        raise X11IdentityError('invalid_helper_reply') from None
    return _validate_reply(request, reply)


class _ClientIdSpec(C.Structure):
    _fields_ = [('client', C.c_ulong), ('mask', C.c_uint)]


class _ClientIdValue(C.Structure):
    _fields_ = [('spec', _ClientIdSpec), ('length', C.c_long), ('value', C.c_void_p)]


class _WindowAttributes(C.Structure):
    _fields_ = [
        ('x', C.c_int), ('y', C.c_int), ('width', C.c_int), ('height', C.c_int),
        ('border_width', C.c_int), ('depth', C.c_int), ('visual', C.c_void_p),
        ('root', C.c_ulong), ('window_class', C.c_int), ('bit_gravity', C.c_int),
        ('win_gravity', C.c_int), ('backing_store', C.c_int), ('backing_planes', C.c_ulong),
        ('backing_pixel', C.c_ulong), ('save_under', C.c_int), ('colormap', C.c_ulong),
        ('map_installed', C.c_int), ('map_state', C.c_int), ('all_event_masks', C.c_long),
        ('your_event_mask', C.c_long), ('do_not_propagate_mask', C.c_long),
        ('override_redirect', C.c_int), ('screen', C.c_void_p),
    ]


class _Event(C.Union):
    _fields_ = [('type', C.c_int), ('padding', C.c_long * 24)]


class _XlibQuery:
    """Private to --query-child: installing an Xlib handler is process-global."""

    def __init__(self, request):
        self.request = request
        self.display = None
        self.error = False
        try:
            self.x = C.CDLL('libX11.so.6')
            self.res = C.CDLL('libXRes.so.1')
        except OSError:
            raise X11IdentityError('xres_library_unavailable') from None
        error_callback = C.CFUNCTYPE(C.c_int, C.c_void_p, C.c_void_p)
        self.on_error = error_callback(self._error)
        signatures = {
            'XOpenDisplay': ([C.c_char_p], C.c_void_p),
            'XCloseDisplay': ([C.c_void_p], C.c_int),
            'XSetErrorHandler': ([error_callback], C.c_void_p),
            'XSelectInput': ([C.c_void_p, C.c_ulong, C.c_long], C.c_int),
            'XGetWindowAttributes': ([C.c_void_p, C.c_ulong, C.POINTER(_WindowAttributes)], C.c_int),
            'XSync': ([C.c_void_p, C.c_int], C.c_int),
            'XCheckTypedWindowEvent': ([C.c_void_p, C.c_ulong, C.c_int, C.POINTER(_Event)], C.c_int),
        }
        for name, (arguments, result) in signatures.items():
            function = getattr(self.x, name)
            function.argtypes, function.restype = arguments, result
        signatures = {
            'XResQueryExtension': ([C.c_void_p, C.POINTER(C.c_int), C.POINTER(C.c_int)], C.c_int),
            'XResQueryVersion': ([C.c_void_p, C.POINTER(C.c_int), C.POINTER(C.c_int)], C.c_int),
            'XResQueryClientIds': ([C.c_void_p, C.c_long, C.POINTER(_ClientIdSpec),
                                   C.POINTER(C.c_long), C.POINTER(C.POINTER(_ClientIdValue))], C.c_int),
            'XResGetClientPid': ([C.POINTER(_ClientIdValue)], C.c_int),
            'XResClientIdsDestroy': ([C.c_long, C.POINTER(_ClientIdValue)], None),
        }
        for name, (arguments, result) in signatures.items():
            function = getattr(self.res, name)
            function.argtypes, function.restype = arguments, result

    def _error(self, _display, _event):
        self.error = True
        return 0

    def _check_window(self):
        attributes = _WindowAttributes()
        status = self.x.XGetWindowAttributes(self.display, self.request['window_id'], C.byref(attributes))
        if not status or self.error:
            raise X11IdentityError('window_unavailable')

    def _check_events(self):
        # Sync leaves events queued; discard=True would silently lose DestroyNotify.
        self.x.XSync(self.display, 0)
        event = _Event()
        destroyed = self.x.XCheckTypedWindowEvent(self.display, self.request['window_id'], 17, C.byref(event))
        if destroyed:
            raise X11IdentityError('window_destroyed_during_query')
        if self.error:
            raise X11IdentityError('x11_protocol_error')

    def _identity(self):
        # Both XID and LOCAL_CLIENT_PID must describe the same server client.
        spec = _ClientIdSpec(self.request['window_id'], 1 | 2)
        count = C.c_long()
        values = C.POINTER(_ClientIdValue)()
        status = self.res.XResQueryClientIds(self.display, 1, C.byref(spec), C.byref(count), C.byref(values))
        try:
            # Unlike XResQueryVersion's Bool, this API returns X Success (0).
            if status != 0 or self.error or count.value != 2 or not values:
                raise X11IdentityError('xres_identity_unavailable')
            base = pid_base = pid = None
            for index in range(count.value):
                value = values[index]
                if value.spec.mask == 1 and value.length == 0 and base is None:
                    base = int(value.spec.client)
                elif value.spec.mask == 2 and value.length == 4 and value.value and pid is None:
                    pid_base = int(value.spec.client)
                    pid = int(self.res.XResGetClientPid(C.byref(value)))
                else:
                    raise X11IdentityError('invalid_xres_identity')
            if base is None or not 0 < base <= 0xffffffff or base != pid_base:
                raise X11IdentityError('invalid_xres_client_base')
            if pid is None or not 0 < pid <= 0x7fffffff:
                raise X11IdentityError('invalid_client_pid')
            return base, pid
        finally:
            if values:
                self.res.XResClientIdsDestroy(count, values)

    def run(self):
        pidfd = None
        self.x.XSetErrorHandler(self.on_error)
        self.display = self.x.XOpenDisplay(self.request['display'].encode('ascii'))
        if not self.display:
            raise X11IdentityError('display_connect_failed')
        connection_nonce = secrets.token_hex(16)
        try:
            event_base, error_base = C.c_int(), C.c_int()
            major, minor = C.c_int(), C.c_int()
            if not self.res.XResQueryExtension(self.display, C.byref(event_base), C.byref(error_base)):
                raise X11IdentityError('xres_extension_unavailable')
            if not self.res.XResQueryVersion(self.display, C.byref(major), C.byref(minor)) or self.error:
                raise X11IdentityError('xres_version_unavailable')
            if (major.value, minor.value) < (1, 2):
                raise X11IdentityError('unsupported_xres_version')
            # This is this helper client's selection, not a change to the
            # target client's event mask.  It creates no window/property/grab.
            observation_start = time.monotonic_ns()
            self.x.XSelectInput(self.display, self.request['window_id'], 1 << 17)
            self._check_window()
            self._check_events()
            base, pid = self._identity()
            before = _process_start_ticks(pid)
            try:
                pidfd = os.pidfd_open(pid)
            except (OSError, AttributeError):
                raise X11IdentityError('client_pidfd_unavailable') from None
            if select.select([pidfd], [], [], 0)[0]:
                raise X11IdentityError('client_exited')
            if _process_start_ticks(pid) != before:
                raise X11IdentityError('client_process_changed')
            if self._identity() != (base, pid):
                raise X11IdentityError('xres_client_changed')
            self._check_window()
            self._check_events()
            if select.select([pidfd], [], [], 0)[0] or _process_start_ticks(pid) != before:
                raise X11IdentityError('client_process_changed')
            # One last round trip covers the second procfs check too.
            self._check_events()
            observation_end = time.monotonic_ns()
            return dict(ok=True, **{key: self.request[key] for key in _BINDING_FIELDS},
                        connection_nonce=connection_nonce, client_resource_base=base,
                        pid=pid, start_ticks=before, xres_version=[major.value, minor.value],
                        destroy_observed=False, observation_start_ns=str(observation_start),
                        observation_end_ns=str(observation_end))
        finally:
            if pidfd is not None:
                os.close(pidfd)
            if self.display:
                self.x.XCloseDisplay(self.display)
                self.display = None


def _child_main():
    # A caller killed during its bounded wait must not leave a blocked Xlib
    # process indefinitely.  The parent's normal timeout also kills and reaps.
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.alarm(12)
    try:
        raw = sys.stdin.buffer.read(4097)
        if len(raw) > 4096:
            raise X11IdentityError('oversized_request')
        request = json.loads(raw)
        request = _request(**request)
        # This process was launched with the exact authority in its environment.
        if os.environ.get('XAUTHORITY') != request['xauthority']:
            raise X11IdentityError('authority_environment_mismatch')
        response = _XlibQuery(request).run()
    except X11IdentityError as error:
        response = dict(ok=False, error=error.code)
    except (ValueError, TypeError, AttributeError, OSError):
        response = dict(ok=False, error='invalid_request_or_environment')
    print(json.dumps(response, separators=(',', ':')), flush=True)


if __name__ == '__main__':
    if sys.argv[1:] != ['--query-child']:
        raise SystemExit('This helper is called by the session application worker.')
    _child_main()
