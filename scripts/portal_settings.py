"""Read-only session appearance source for the XDG Settings portal."""
import asyncio
import json
import stat
import time

from dbus_next import Variant

from appearance_preferences import (GTK_BUTTON_LAYOUT, WINDOW_BUTTONS, TOKENS_PATH, Preferences, palette_colors,
                                    preference_path, read_preference, seconds_until_local_minute)

INTERFACE = 'org.freedesktop.impl.portal.Settings'
NAMESPACE = 'org.freedesktop.appearance'
WM_NAMESPACE = 'org.gnome.desktop.wm.preferences'
VERSION = 1
XML = f'''
<interface name="{INTERFACE}">
<method name="Read"><arg type="s" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="out"/></method>
<method name="ReadAll"><arg type="as" direction="in"/><arg type="a{{sa{{sv}}}}" direction="out"/></method>
<signal name="SettingChanged"><arg type="s"/><arg type="s"/><arg type="v"/></signal>
<property name="version" type="u" access="read"/>
</interface>
'''

PREFERENCE_CHECK_INTERVAL = .25


class PortalSettings:
    def __init__(self, publish):
        self.loop = asyncio.get_running_loop()
        self.publish = publish
        self.source = json.loads(TOKENS_PATH.read_bytes())
        self.path = preference_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.preference = Preferences()
        self.values = {}
        self.window_defaults = {'button-layout': Variant('s', GTK_BUTTON_LAYOUT)}
        self.clock = None
        self.file_state = object()
        self.poll_preferences()
        if not self.values:
            self.refresh()

    def poll_preferences(self):
        self.check_preference()
        self.preference_timer = self.loop.call_later(PREFERENCE_CHECK_INTERVAL, self.poll_preferences)

    def check_preference(self):
        # Check this one file without using an inotify instance. The inode and
        # change time distinguish atomic replacements and in-place edits.
        try:
            info = self.path.stat()
            if not stat.S_ISREG(info.st_mode):
                return
            state = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        except FileNotFoundError:
            state = None
        except OSError:
            return
        if state == self.file_state:
            return
        try:
            self.preference = read_preference(self.path, self.source)
        except OSError:
            return  # Retry a transient read failure on the next check.
        except ValueError:
            # The Qt applications use the same last valid preference.
            pass
        self.file_state = state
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
            'button-placement': Variant('(asas)', [list(WINDOW_BUTTONS), []]),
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
        if namespace == WM_NAMESPACE:
            return self.window_defaults.get(key)
        if namespace != NAMESPACE:
            return None
        self.check_preference()
        return self.values.get(key)

    def read_all(self, selectors):
        def matches(namespace):
            return not selectors or any(
                not pattern or pattern == namespace or (
                    pattern.endswith('.*') and namespace.startswith(pattern[:-1]))
                for pattern in selectors
            )
        result = {}
        if matches(NAMESPACE):
            self.check_preference()
            result[NAMESPACE] = self.values
        if matches(WM_NAMESPACE):
            result[WM_NAMESPACE] = self.window_defaults
        return result

    def close(self):
        self.preference_timer.cancel()
        if self.clock is not None:
            self.clock.cancel()
