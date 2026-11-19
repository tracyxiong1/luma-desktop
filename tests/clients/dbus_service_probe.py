#!/usr/bin/env python3
"""A real activatable session service that records its application environment."""
import asyncio
import ctypes
import json
import os
from pathlib import Path
import signal
import sys

from dbus_next.aio import MessageBus
from dbus_next.service import ServiceInterface, method


def display_connections():
    wayland = ctypes.CDLL('libwayland-client.so.0')
    wayland.wl_display_connect.argtypes = [ctypes.c_char_p]
    wayland.wl_display_connect.restype = ctypes.c_void_p
    wayland.wl_display_roundtrip.argtypes = [ctypes.c_void_p]
    wayland.wl_display_disconnect.argtypes = [ctypes.c_void_p]
    display = wayland.wl_display_connect(None)
    native = False
    if display:
        try:
            native = wayland.wl_display_roundtrip(display) >= 0
        finally:
            wayland.wl_display_disconnect(display)
    x11 = False
    if os.environ.get('DISPLAY'):
        xlib = ctypes.CDLL('libX11.so.6')
        xlib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        xlib.XOpenDisplay.restype = ctypes.c_void_p
        xlib.XCloseDisplay.argtypes = [ctypes.c_void_p]
        display = xlib.XOpenDisplay(None)
        if display:
            xlib.XCloseDisplay(display)
            x11 = True
    return dict(wayland=native, x11=x11)


class Probe(ServiceInterface):
    def __init__(self, report):
        super().__init__('org.freedesktop.Application')
        self.report = report

    @method()
    def Activate(self, platform_data: 'a{sv}'):
        environment = {key: os.environ.get(key) for key in (
            'XDG_DATA_HOME', 'XDG_CONFIG_HOME', 'XDG_STATE_HOME', 'XDG_RUNTIME_DIR',
            'XDG_SESSION_TYPE', 'DBUS_STARTER_ADDRESS', 'DBUS_SESSION_BUS_ADDRESS',
            'AT_SPI_BUS_ADDRESS', 'WAYLAND_DISPLAY', 'DISPLAY', 'XAUTHORITY')}
        self.report.write_text(json.dumps(dict(pid=os.getpid(), group=os.getpgrp(), environment=environment,
                                               connections=display_connections(),
                                               control_token_present='LUMA_CONTROL_TOKEN' in os.environ)))


async def main(name, report):
    bus = await MessageBus(bus_address=os.environ['DBUS_STARTER_ADDRESS']).connect()
    bus.export('/'+name.replace('.', '/').replace('-', '_'), Probe(Path(report)))
    await bus.request_name(name)
    # Deliberately stay alive through bus disconnect and TERM to exercise the
    # supervisor's cleanup of the private process group after daemon loss.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    await asyncio.Event().wait()


if __name__ == '__main__':
    asyncio.run(main(*sys.argv[1:]))
