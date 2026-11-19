#!/usr/bin/env python3
"""An activatable application with an actual editable Wayland window."""
import asyncio
import json
import os
from pathlib import Path
import sys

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
        self.window = QLineEdit()
        self.window.resize(500, 140)
        self.window.setWindowTitle(name)
        self.window.textChanged.connect(self.publish)

    def publish(self):
        temporary = self.output.with_suffix('.tmp')
        temporary.write_text(json.dumps(dict(pid=os.getpid(), calls=self.calls, opens=self.opens, actions=self.actions,
                                             text=self.window.text())))
        temporary.replace(self.output)

    @method()
    async def Activate(self, platform_data: 'a{sv}'):
        self.calls += 1
        if self.mode == 'slow':
            self.publish()
            await asyncio.sleep(.9)
        self.window.show()
        self.publish()

    @method()
    async def Open(self, uris: 'as', platform_data: 'a{sv}'):
        if any(uri.endswith('/refuse.txt') for uri in uris):
            raise DBusError('org.luma.Probe.OpenRefused', 'The probe refused this file')
        self.opens.append(uris)
        self.window.show()
        self.publish()

    @method()
    async def ActivateAction(self, action_name: 's', parameter: 'av', platform_data: 'a{sv}'):
        if action_name == 'Reject':
            raise DBusError('org.luma.Probe.ActionRefused', 'The probe refused this desktop action')
        self.actions.append(dict(name=action_name, parameters=len(parameter), platform_keys=sorted(platform_data)))
        self.window.show()
        self.publish()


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
    await bus.request_name(name)
    disconnected = asyncio.create_task(bus.wait_for_disconnect())
    while not disconnected.done():
        qt.processEvents()
        await asyncio.sleep(.01)
    await disconnected


if __name__ == '__main__':
    asyncio.run(main(*sys.argv[1:]))
