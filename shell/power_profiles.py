"""Observe and explicitly change the selected power-profiles-daemon mode."""
import asyncio
from dataclasses import dataclass
import os
import threading

from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot

from system_bus import BUS_ERRORS, call, system_bus
from dbus_next import MessageType, Variant

DBUS = 'org.freedesktop.DBus'
PROPERTIES = f'{DBUS}.Properties'
ENDPOINTS = (
    ('org.freedesktop.UPower.PowerProfiles', '/org/freedesktop/UPower/PowerProfiles'),
    ('net.hadess.PowerProfiles', '/net/hadess/PowerProfiles'),
)
MODES = ('power-saver', 'balanced', 'performance')


def value(properties, name, signature, default=None):
    prop = properties.get(name)
    return prop.value if prop and prop.signature == signature else default


@dataclass(frozen=True)
class ProfileSnapshot:
    service: str
    path: str
    owner: str
    active: str
    offered: tuple
    inhibited: bool
    degraded: bool

    @property
    def selection(self):
        return self.owner, self.service, self.active, self.offered, self.inhibited


async def snapshot(bus):
    for service, path in ENDPOINTS:
        reply = await call(bus, DBUS, '/org/freedesktop/DBus', DBUS, 'GetNameOwner', 's', [service])
        if reply.message_type == MessageType.ERROR and reply.error_name == f'{DBUS}.Error.NameHasNoOwner':
            continue
        if reply.message_type != MessageType.METHOD_RETURN or reply.signature != 's':
            return None
        owner = reply.body[0]
        reply = await call(bus, owner, path, PROPERTIES, 'GetAll', 's', [service])
        if reply.message_type != MessageType.METHOD_RETURN or reply.sender != owner or reply.signature != 'a{sv}':
            return None
        properties = reply.body[0]
        active = value(properties, 'ActiveProfile', 's')
        advertised = [value(mode, 'Profile', 's') for mode in value(properties, 'Profiles', 'aa{sv}', [])]
        offered = tuple(mode for mode in MODES if mode in advertised)
        if active not in offered:
            return None
        return ProfileSnapshot(service, path, owner, active, offered,
                               bool(value(properties, 'PerformanceInhibited', 's', '')),
                               bool(value(properties, 'PerformanceDegraded', 's', '')))
    return None


async def transact(address, request):
    async with system_bus(address, timeout=2) as bus:
        current = await snapshot(bus)
        if request is None:
            return current, ''
        expected, mode = request
        if (not current or current.selection != expected.selection or mode not in current.offered
                or (mode == 'performance' and current.inhibited)):
            return current, 'changed'
        reply = await call(bus, current.owner, current.path, PROPERTIES, 'Set', 'ssv',
                           [current.service, 'ActiveProfile', Variant('s', mode)])
        updated = await snapshot(bus)
        if reply.message_type == MessageType.ERROR:
            if reply.error_name.rsplit('.', 1)[-1] in ('AccessDenied', 'NotAuthorized', 'PermissionDenied'):
                return updated, 'denied'
            return updated, 'failed'
        if (reply.message_type != MessageType.METHOD_RETURN or reply.sender != current.owner
                or not updated or updated.owner != current.owner or updated.active != mode):
            return updated, 'failed'
        return updated, ''


class PowerProfiles(QObject):
    changed = Signal()
    completed = Signal(object, str, bool)

    def __init__(self, desktop):
        super().__init__(desktop)
        self.desktop = desktop
        self.address = os.environ.get('LUMA_POWER_PROFILES_ADDRESS')
        self.active = False
        self.running = False
        self.changing = False
        self.generation = 0
        self.revision = 0
        self.current = None
        self.pending = None
        self.error = ''
        self.completed.connect(self.finished)
        self.timer = QTimer(self, interval=2000)
        self.timer.timeout.connect(self.refresh)

    def writable(self):
        return bool(self.address or self.desktop._dock_actions.native_accessibility)

    @Property('QVariantMap', notify=changed)
    def view(self):
        current = self.current
        return dict(active=current.active if current else '', offered=list(current.offered) if current else [],
                    revision=str(self.revision), inhibited=bool(current and current.inhibited),
                    degraded=bool(current and current.degraded), writable=self.writable(),
                    configured=bool(self.address), changing=self.changing, error=self.error)

    @Slot(bool)
    def watch(self, active):
        if self.active == active:
            return
        self.active = active
        self.generation += 1
        if active:
            self.timer.start()
            self.refresh()
        else:
            self.timer.stop()
            self.publish(None, '')

    def refresh(self):
        if self.active and not self.running:
            self.start(None)

    @Slot(QObject, str, str, bool)
    def select(self, popup, mode, revision, accessible):
        current = self.current
        if (not self.active or self.changing or not current or revision != str(self.revision)
                or not self.writable() or not self.desktop.windowMenuFocused(popup)
                or mode == current.active or mode not in current.offered
                or (mode == 'performance' and current.inhibited)):
            return
        if accessible:
            if not self.desktop._dock_actions.native_accessibility:
                return
        elif not self.desktop.captureInput():
            return
        if self.running:
            # An observation already in progress can finish before the write.
            # Keep the exact selection and popup opening until that read returns.
            self.pending = (current, mode, self.desktop.windowMenuOpening(popup), popup)
        else:
            self.start((current, mode))
        self.changing = True
        self.error = ''
        self.changed.emit()

    def start(self, request):
        self.running = True
        self.pending = None
        threading.Thread(target=self.work, args=(self.generation, request), daemon=True,
                         name='luma-power-profiles').start()

    def work(self, generation, request):
        try:
            current, error = asyncio.run(transact(self.address, request))
        except BUS_ERRORS:
            current, error = None, 'failed' if request else ''
        self.completed.emit((generation, current), error, request is not None)

    @Slot(object, str, bool)
    def finished(self, result, error, writing):
        generation, current = result
        pending, self.pending = self.pending, None
        self.running = False
        if generation != self.generation:
            self.changing = False
            self.refresh()
            return
        if pending:
            expected, mode, opening, popup = pending
            if (current and current.selection == expected.selection and opening
                    and self.desktop.windowMenuOpening(popup) == opening
                    and self.desktop.windowMenuFocused(popup) and self.writable()):
                self.start((expected, mode))
                return
            error = 'changed'
        self.changing = False
        self.publish(current, (error if writing or pending else self.error), force=bool(writing or pending))

    def publish(self, current, error, *, force=False):
        before = self.current.selection if self.current else None
        after = current.selection if current else None
        self.revision += before != after
        if force or (current, error) != (self.current, self.error):
            self.current, self.error = current, error
            self.changed.emit()
