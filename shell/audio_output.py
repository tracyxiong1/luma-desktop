"""Observe and change the default output on an explicitly selected Pulse server."""
from collections import Counter
from dataclasses import dataclass
import json
import os
import re
import shutil
import subprocess
import threading

from PySide6.QtCore import QObject, Property, QTimer, Signal, Slot

NORMAL = 65536
MAX_VOLUME = 100


@dataclass(frozen=True)
class Device:
    cookie: str
    name: str
    index: int
    description: str

    @property
    def identity(self):
        return self.cookie, self.name, self.index


@dataclass(frozen=True)
class Output:
    device: Device
    levels: tuple
    muted: bool

    @property
    def volume(self):
        return round(max(self.levels) * 100 / NORMAL)


@dataclass(frozen=True)
class Snapshot:
    cookie: str
    outputs: tuple
    current: Output | None


class PulseOutput:
    def __init__(self, server, pactl):
        self.program = ['/usr/bin/timeout', '--kill-after=0.5s', '2s', pactl, '--server', server, '--format=json', '--']

    def call(self, *args):
        result = subprocess.run([*self.program, *args], check=True, capture_output=True, timeout=3)
        return result.stdout

    def snapshot(self):
        info = json.loads(self.call('info'))
        if not isinstance(info, dict):
            raise ValueError('Unexpected audio server attributes')
        name, cookie = info.get('default_sink_name'), info.get('cookie')
        if not isinstance(cookie, str) or not cookie:
            raise ValueError('Missing audio server identity')
        devices = json.loads(self.call('list', 'sinks'))
        if not isinstance(devices, list) or any(not isinstance(device, dict) for device in devices):
            raise ValueError('Unexpected audio outputs')
        outputs = []
        current = None
        for sink in devices:
            sink_name, index = sink['name'], sink['index']
            if (not isinstance(sink_name, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,255}', sink_name)
                    or type(index) is not int or not 0 <= index < 2**32):
                raise ValueError('Unexpected output identity')
            device = Device(cookie, sink_name, index, str(sink['description']))
            outputs.append(device)
            if sink_name == name:
                current = self.output(device, sink)
        return Snapshot(cookie, tuple(sorted(outputs, key=lambda device: device.index)), current)

    @staticmethod
    def output(device, sink):
        channel_map = sink['channel_map']
        if not isinstance(channel_map, str):
            raise ValueError('Unexpected output channels')
        channels = channel_map.split(',')
        levels = tuple(sink['volume'][channel]['value'] for channel in channels)
        if not 1 <= len(levels) <= 32 or any(type(level) is not int or level < 0 for level in levels):
            raise ValueError('Unexpected audio volume')
        if type(sink['mute']) is not bool:
            raise ValueError('Unexpected mute state')
        return Output(device, levels, sink['mute'])

    def change(self, previous, operation, value):
        actual = self.snapshot()
        if actual.cookie != previous.cookie:
            return actual, 'changed'
        if operation == 'select':
            chosen = next((device for device in actual.outputs if device.identity == value), None)
            if chosen is None or self.selected(actual) != self.selected(previous):
                return actual, 'changed'
            self.call('set-default-sink', chosen.name)
            confirmed = self.snapshot()
            return confirmed, '' if self.selected(confirmed) == chosen.identity else 'changed'

        current, original = actual.current, previous.current
        if current is None or original is None or current.device.identity != original.device.identity:
            return actual, 'changed'
        if operation == 'mute':
            if current.muted != original.muted:
                return actual, 'changed'
            self.call('set-sink-mute', str(current.device.index), '0' if current.muted else '1')
        else:
            if current.levels != original.levels:
                return actual, 'changed'
            target = round(value * NORMAL / 100)
            peak = max(current.levels)
            levels = [str(round(level * target / peak)) if peak else str(target) for level in current.levels]
            self.call('set-sink-volume', str(current.device.index), *levels)
        return self.snapshot(), ''

    @staticmethod
    def selected(snapshot):
        return snapshot.current.device.identity if snapshot and snapshot.current else None


class AudioOutput(QObject):
    changed = Signal()
    devicesChanged = Signal()
    completed = Signal(object, str, bool)

    def __init__(self, desktop, device_model=None, *, authorize=None):
        super().__init__(desktop)
        self.desktop = desktop
        self.device_model = device_model
        self.authorize = authorize or self.authorize_shell
        pactl = shutil.which('pactl')
        server = os.getenv('LUMA_AUDIO_SERVER')
        self.backend = PulseOutput(server, pactl) if server and pactl else None
        self.configured = bool(server)
        self.state = None
        self.devices = ()
        self.device_rows = []
        self.error = 'unavailable' if server and not pactl else ''
        self.visible = self.running = self.changing = False
        self.pending = None
        self.revision = 0
        self.selection_revision = 0
        self.completed.connect(self.finished)
        self.timer = QTimer(self)
        self.timer.setInterval(1500)
        self.timer.timeout.connect(self.drive)

    @Property('QVariantMap', notify=changed)
    def view(self):
        output = self.state.current if self.state else None
        return dict(configured=self.configured, available=output is not None, changing=self.changing,
                    loading=self.configured and self.state is None and not self.error,
                    revision=str(self.revision), selectionRevision=str(self.selection_revision),
                    count=len(self.devices), error=self.error,
                    selected=str(output.device.index) if output else '',
                    name=output.device.description if output else '',
                    volume=output.volume if output else 0, muted=output.muted if output else False)

    @Property(QObject, constant=True)
    def outputs(self):
        return self.device_model

    @Property('QVariantList', notify=devicesChanged)
    def deviceList(self):
        return self.device_rows

    @staticmethod
    def device_label(device, counts):
        if not device.description:
            return device.name
        if counts[device.description] > 1 and device.description != device.name:
            return f'{device.description} ({device.name})'
        return device.description

    @Slot(bool)
    def watch(self, visible):
        self.visible = visible
        if visible and self.backend:
            self.timer.start()
            self.drive()
        else:
            self.timer.stop()
            self.set_view(None, self.error)

    @Slot(QObject, str, bool)
    def request(self, popup, operation, accessible):
        if not self.state or not self.state.current or operation not in ('down', 'up', 'mute'):
            return
        value = self.state.current.volume + (-5 if operation == 'down' else 5)
        self.submit(popup, 'mute' if operation == 'mute' else 'volume',
                    max(0, min(MAX_VOLUME, value)), accessible)

    @Slot(QObject, int, bool)
    def setVolume(self, popup, percent, accessible):
        if self.state and self.state.current and 0 <= percent <= MAX_VOLUME:
            self.submit(popup, 'volume', percent, accessible)

    @Slot(QObject, str, bool)
    def selectOutput(self, popup, index, accessible):
        device = next((device for device in self.devices if str(device.index) == index), None)
        if device is not None and self.state is not None and self.backend.selected(self.state) != device.identity:
            self.submit(popup, 'select', device.identity, accessible)

    def submit(self, popup, operation, value, accessible):
        if self.changing or not self.visible or not self.authorize(popup, accessible):
            return
        self.pending = (self.state, operation, value)
        self.changing = True
        self.changed.emit()
        self.drive()

    def authorize_shell(self, popup, accessible):
        if not self.desktop.windowMenuFocused(popup):
            return False
        return self.desktop._dock_actions.native_accessibility if accessible else bool(self.desktop.captureInput())

    @Slot()
    def drive(self):
        if not self.backend or self.running or (not self.visible and self.pending is None):
            return
        self.running = True
        request, self.pending = self.pending, None
        threading.Thread(target=self.work, args=(request,), daemon=True, name='luma-audio').start()

    def work(self, request):
        try:
            output, error = self.backend.change(*request) if request else (self.backend.snapshot(), '')
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            output, error = None, 'write_failed' if request else 'unavailable'
            if request:
                try:
                    output = self.backend.snapshot()
                except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
                    pass
        self.completed.emit(output, error, request is not None)

    @Slot(object, str, bool)
    def finished(self, output, error, writing):
        self.running = False
        if writing:
            self.changing = False
        if self.visible:
            status = error
            if not writing and self.error in ('changed', 'write_failed') and output:
                status = self.error
            self.set_view(output, status, force=writing)
        elif writing:
            self.changed.emit()
        if self.pending:
            self.drive()

    def set_view(self, output, error, *, force=False):
        if (output, error) == (self.state, self.error) and not force:
            return
        previous = self.state.current if self.state else None
        if (output.current if output else None) != previous:
            self.revision += 1
        devices = output.outputs if output else ()
        if devices != self.devices or PulseOutput.selected(output) != PulseOutput.selected(self.state):
            self.selection_revision += 1
        self.state, self.error = output, error
        if devices != self.devices:
            self.devices = devices
            counts = Counter(device.description for device in devices)
            self.device_rows = [
                dict(id=device.index, target=str(device.index), name=self.device_label(device, counts))
                for device in devices
            ]
            if self.device_model is not None:
                self.device_model.update(self.device_rows)
            self.devicesChanged.emit()
        self.changed.emit()
