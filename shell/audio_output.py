"""Observe and change the default output on an explicitly selected Pulse server."""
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
class Output:
    cookie: str
    name: str
    index: int
    description: str
    levels: tuple
    muted: bool

    @property
    def identity(self):
        return self.cookie, self.name, self.index

    @property
    def volume(self):
        return round(max(self.levels) * 100 / NORMAL)


class PulseOutput:
    def __init__(self, server, pactl):
        self.program = ['/usr/bin/timeout', '--kill-after=0.5s', '2s', pactl, '--server', server, '--format=json']

    def call(self, *args):
        result = subprocess.run([*self.program, *args], check=True, capture_output=True, timeout=3)
        return result.stdout

    def snapshot(self):
        info = json.loads(self.call('info'))
        if not isinstance(info, dict):
            raise ValueError('Unexpected audio server attributes')
        name, cookie = info.get('default_sink_name'), info.get('cookie')
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,255}', name):
            return None
        if not isinstance(cookie, str) or not cookie:
            raise ValueError('Missing audio server identity')
        devices = json.loads(self.call('list', 'sinks'))
        if not isinstance(devices, list) or any(not isinstance(device, dict) for device in devices):
            raise ValueError('Unexpected audio outputs')
        sink = next((device for device in devices if device.get('name') == name), None)
        if sink is None:
            return None
        channel_map = sink['channel_map']
        if not isinstance(channel_map, str):
            raise ValueError('Unexpected output channels')
        channels = channel_map.split(',')
        levels = tuple(sink['volume'][channel]['value'] for channel in channels)
        if not 1 <= len(levels) <= 32 or any(type(level) is not int or level < 0 for level in levels):
            raise ValueError('Unexpected audio volume')
        if type(sink['index']) is not int or sink['index'] < 0 or type(sink['mute']) is not bool:
            raise ValueError('Unexpected output attributes')
        return Output(cookie, name, sink['index'], str(sink['description']), levels, sink['mute'])

    def change(self, output, operation):
        current = self.snapshot()
        if current is None or current.identity != output.identity:
            return current, 'changed'
        if operation == 'mute':
            if current.muted != output.muted:
                return current, 'changed'
            self.call('set-sink-mute', str(current.index), '0' if current.muted else '1')
        else:
            if current.levels != output.levels:
                return current, 'changed'
            value = max(0, min(MAX_VOLUME, current.volume + (-5 if operation == 'down' else 5)))
            target = round(value * NORMAL / 100)
            peak = max(current.levels)
            levels = [str(round(level * target / peak)) if peak else str(target) for level in current.levels]
            self.call('set-sink-volume', str(current.index), *levels)
        return self.snapshot(), ''


class AudioOutput(QObject):
    changed = Signal()
    completed = Signal(object, str, bool)

    def __init__(self, desktop):
        super().__init__(desktop)
        self.desktop = desktop
        pactl = shutil.which('pactl')
        server = os.getenv('LUMA_AUDIO_SERVER')
        self.backend = PulseOutput(server, pactl) if server and pactl else None
        self.configured = bool(server)
        self.output = None
        self.error = 'unavailable' if server and not pactl else ''
        self.visible = self.running = self.changing = False
        self.pending = None
        self.revision = 0
        self.completed.connect(self.finished)
        self.timer = QTimer(self)
        self.timer.setInterval(1500)
        self.timer.timeout.connect(self.drive)

    @Property('QVariantMap', notify=changed)
    def view(self):
        output = self.output
        return dict(configured=self.configured, available=output is not None, changing=self.changing,
                    revision=str(self.revision),
                    error=self.error, name=output.description if output else '',
                    volume=output.volume if output else 0, muted=output.muted if output else False)

    @Slot(bool)
    def watch(self, visible):
        self.visible = visible
        if visible and self.backend:
            self.timer.start()
            self.drive()
        else:
            self.timer.stop()
            if self.output is not None:
                self.output = None
                self.revision += 1
                self.changed.emit()

    @Slot(QObject, str, bool)
    def request(self, popup, operation, accessible):
        if operation not in ('down', 'up', 'mute') or not self.output or self.changing:
            return
        if not self.desktop.windowMenuFocused(popup):
            return
        if accessible:
            if not self.desktop._dock_actions.native_accessibility:
                return
        elif not self.desktop.captureInput():
            return
        self.pending = (self.output, operation)
        self.changing = True
        self.changed.emit()
        self.drive()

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
            if (output, status) != (self.output, self.error) or writing:
                if output != self.output:
                    self.revision += 1
                self.output, self.error = output, status
                self.changed.emit()
        elif writing:
            self.changed.emit()
        if self.pending:
            self.drive()
