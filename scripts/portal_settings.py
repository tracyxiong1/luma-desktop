"""Read-only session appearance source for the XDG Settings portal."""
import asyncio
import ctypes
import errno
import json
import os
import time

from dbus_next import Variant

from appearance_preferences import (TOKENS_PATH, Preferences, palette_colors,
                                    preference_path, read_preference, seconds_until_local_minute)

INTERFACE = 'org.freedesktop.impl.portal.Settings'
NAMESPACE = 'org.freedesktop.appearance'
VERSION = 1
XML = f'''
<interface name="{INTERFACE}">
<method name="Read"><arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="out"/></method>
<method name="ReadAll"><arg type="as" direction="in"/><arg type="a{{sa{{sv}}}}" direction="out"/></method>
<signal name="SettingChanged"><arg type="s"/><arg type="s"/><arg type="v"/></signal>
<property name="version" type="u" access="read"/>
</interface>
'''

# Watch parent directories so atomic renames of the preference file are visible.
IN_ATTRIB = 0x4
IN_CLOSE_WRITE = 0x8
IN_MOVE = 0xC0
IN_CREATE = 0x100
IN_DELETE = 0x200
IN_DELETE_SELF = 0x400
IN_MOVE_SELF = 0x800
IN_ONLYDIR = 0x01000000
WATCH_MASK = IN_ATTRIB | IN_CLOSE_WRITE | IN_MOVE | IN_CREATE | IN_DELETE | IN_DELETE_SELF | IN_MOVE_SELF | IN_ONLYDIR


class PortalSettings:
    def __init__(self, publish, *, watch=True):
        self.loop = asyncio.get_running_loop()
        self.publish = publish
        self.source = json.loads(TOKENS_PATH.read_bytes())
        self.path = preference_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.preference = Preferences()
        self.values = {}
        self.clock = None
        self.retry = None
        self.watches = {}

        self.libc = ctypes.CDLL(None, use_errno=True)
        self.libc.inotify_init1.argtypes = (ctypes.c_int,)
        self.libc.inotify_add_watch.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
        self.libc.inotify_rm_watch.argtypes = (ctypes.c_int, ctypes.c_int)
        self.fd = None
        self.reload(watch=watch)

    def bind(self):
        if self.retry is not None:
            self.retry.cancel()
            self.retry = None
        if self.fd is None:
            fd = self.libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
            if fd < 0:
                error = ctypes.get_errno()
                if error not in (errno.EMFILE, errno.ENFILE, errno.ENOMEM):
                    raise OSError(error, os.strerror(error))
                self.retry = self.loop.call_later(1, self.reload)
                return
            self.fd = fd
            self.loop.add_reader(fd, self.read_events)
        for directory in (self.path.parent.parent, self.path.parent):
            active = self.libc.inotify_add_watch(self.fd, os.fsencode(directory), WATCH_MASK)
            previous = self.watches.pop(directory, None)
            if previous is not None and previous != active:
                self.libc.inotify_rm_watch(self.fd, previous)
            if active >= 0:
                self.watches[directory] = active
        # When either watch is unavailable, keep checking until it can be restored.
        # A normal session is event-driven.
        if len(self.watches) < 2:
            self.retry = self.loop.call_later(1, self.reload)

    def read_events(self):
        try:
            os.read(self.fd, 65536)
        except BlockingIOError:
            return
        self.reload()

    def reload(self, *, watch=True):
        if watch:
            self.bind()
        try:
            self.preference = read_preference(self.path, self.source)
        except (OSError, ValueError):
            # The Qt applications use the same last valid preference.
            pass
        self.refresh()

    def refresh(self):
        now = time.time()
        scheme = self.preference.effective_scheme(now)
        accent = palette_colors(self.source, self.preference, scheme)['accent']
        values = {
            'color-scheme': Variant('u', 1 if scheme == 'dark' else 2),
            'accent-color': Variant('(ddd)', [channel / 255 for channel in bytes.fromhex(accent[1:])]),
            'contrast': Variant('u', int(self.preference.high_contrast)),
            'reduced-motion': Variant('u', int(self.preference.reduce_motion)),
        }
        previous, self.values = self.values, values
        if previous:
            for key, value in values.items():
                if value != previous[key]:
                    self.publish(key, value)
        if self.clock is not None:
            self.clock.cancel()
            self.clock = None
        if self.preference.mode == 'auto':
            self.clock = self.loop.call_later(max(.001, seconds_until_local_minute(now)), self.refresh)

    def read(self, namespace, key):
        return self.values.get(key) if namespace == NAMESPACE else None

    def read_all(self, selectors):
        matches = not selectors or any(
            not pattern or pattern == NAMESPACE or (
                pattern.endswith('.*') and NAMESPACE.startswith(pattern[:-1]))
            for pattern in selectors
        )
        return {NAMESPACE: self.values} if matches else {}

    def close(self):
        for timer in (self.clock, self.retry):
            if timer is not None:
                timer.cancel()
        if self.fd is not None:
            self.loop.remove_reader(self.fd)
            os.close(self.fd)
            self.fd = None
