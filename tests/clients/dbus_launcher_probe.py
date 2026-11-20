#!/usr/bin/env python3
"""An activatable application with an actual editable Wayland window."""
import asyncio
import ctypes
import hashlib
import json
import os
from pathlib import Path
import sys
from urllib.parse import unquote_to_bytes, urlsplit

from dbus_next.aio import MessageBus
from dbus_next.errors import DBusError
from dbus_next.service import ServiceInterface, method
from PySide6.QtWidgets import QApplication, QLineEdit


class LauncherProbe(ServiceInterface):
    def __init__(self, name, output, mode):
        super().__init__('org.freedesktop.Application')
        self.output = output
        self.mode = mode
        self.calls = 0
        self.opens = []
        self.actions = []
        self.tokens = []
        self.startup_ids = []
        self.files = []
        self.native = None
        self.show_native = False
        if mode == 'native-token':
            self.native = ctypes.CDLL(str(output.parent/'build/token-probe.so'))
            self.native.token_probe_start.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
            self.native.token_probe_start.restype = None
            self.native.token_probe_show_target.argtypes = []
            self.native.token_probe_show_target.restype = None
        self.window = QLineEdit()
        self.window.resize(500, 140)
        self.window.setWindowTitle(name)
        self.window.textChanged.connect(self.publish)

    def publish(self):
        temporary = self.output.with_suffix('.tmp')
        state = dict(pid=os.getpid(), calls=self.calls, opens=self.opens, actions=self.actions,
                     tokens=self.tokens, startup_ids=self.startup_ids, text=self.window.text())
        if self.mode.startswith('portal'):
            state['files'] = self.files
        temporary.write_text(json.dumps(state))
        temporary.replace(self.output)

    @method()
    async def Activate(self, platform_data: 'a{sv}'):
        self.record_token('Activate', platform_data)
        self.calls += 1
        if self.mode == 'startup' and (self.output.parent/'reject-bus').exists():
            self.publish()
            raise DBusError('org.luma.Probe.StartupRefused', 'The probe refused activation')
        if self.native is not None:
            self.native.token_probe_start(self.window.windowTitle().encode(),
                                          platform_data['activation-token'].value.encode())
            self.show_native = True
            self.publish()
            return
        if self.mode == 'slow':
            self.publish()
            await asyncio.sleep(.9)
        self.window.show()
        self.publish()

    @method()
    async def Open(self, uris: 'as', platform_data: 'a{sv}'):
        if any(uri.endswith('/refuse.txt') for uri in uris):
            raise DBusError('org.luma.Probe.OpenRefused', 'The probe refused this file')
        if self.mode.startswith('portal'):
            for uri in uris:
                parts = urlsplit(uri)
                if parts.scheme == 'file':
                    path = Path(os.fsdecode(unquote_to_bytes(parts.path)))
                    self.files.append(dict(uri=uri, sha256=hashlib.sha256(path.read_bytes()).hexdigest()))
        self.record_token('Open', platform_data)
        self.opens.append(uris)
        self.window.show()
        self.publish()

    @method()
    async def ActivateAction(self, action_name: 's', parameter: 'av', platform_data: 'a{sv}'):
        if action_name == 'Reject':
            raise DBusError('org.luma.Probe.ActionRefused', 'The probe refused this desktop action')
        self.record_token('ActivateAction', platform_data)
        self.actions.append(dict(name=action_name, parameters=len(parameter), platform_keys=sorted(platform_data)))
        self.window.show()
        self.publish()

    def record_token(self, member, data):
        startup = data.get('desktop-startup-id')
        if startup is not None and startup.signature == 's':
            self.startup_ids.append(dict(method=member, digest=hashlib.sha256(startup.value.encode()).hexdigest()))
        variant = data.get('activation-token')
        if variant is not None and variant.signature == 's':
            token = variant.value
            if len(token) == 32 and token.isascii() and token.isalnum():
                self.tokens.append(dict(method=member, digest=hashlib.sha256(token.encode()).hexdigest()))


async def main(name, output, warm):
    qt = QApplication([])
    qt.setDesktopFileName(name)
    probe = LauncherProbe(name, Path(output), warm)
    if warm == 'warm':
        qt.setDesktopFileName('org.luma.UnrelatedBusWindow')
        sibling = QLineEdit()
        sibling.setWindowTitle('Unrelated window on the same connection')
        sibling.show()
        qt.processEvents()
        qt.setDesktopFileName(name)
        probe.window.show()
        probe.publish()
    bus = await MessageBus(bus_address=os.environ['DBUS_STARTER_ADDRESS']).connect()
    bus.export('/'+name.replace('.', '/').replace('-', '_'), probe)
    if warm == 'portal-delayed':
        Path(output).with_suffix('.starting').touch()
        ready = Path(output).with_suffix('.ready')
        while not ready.exists():
            await asyncio.sleep(.02)
    await bus.request_name(name)
    disconnected = asyncio.create_task(bus.wait_for_disconnect())
    while not disconnected.done():
        qt.processEvents()
        if probe.show_native and (probe.output.parent/'show-bus-target').exists():
            probe.native.token_probe_show_target()
            probe.show_native = False
        await asyncio.sleep(.01)
    await disconnected


if __name__ == '__main__':
    asyncio.run(main(*sys.argv[1:]))
