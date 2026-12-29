#!/usr/bin/python3
"""Authenticate this PID, then preserve it and the control connection across exec."""
import os
from pathlib import Path
import sys
from control_client import ControlClient
from fcitx_classicui_runtime import load as load_fcitx_modules

options = sys.argv[1:]
stock = '--stock' in options
if stock:
    options.remove('--stock')
backports = '--backports' in options
if backports:
    options.remove('--backports')
    stock = True
xim = '--xwayland-xim' in options
if xim:
    options.remove('--xwayland-xim')
    if not os.environ.get('DISPLAY') or not os.environ.get('XAUTHORITY'):
        raise RuntimeError('XIM requires the private XWayland display and authority')
    options.append('--enable=xcb,lumaxim' if backports else '--enable=xcb,xim')
binary = Path('/usr/bin/fcitx5')
if stock:
    from stock_ime_runtime import BACKPORTS, HOST_ADDONS, LIB, ROOT

    os.environ['FCITX_ADDON_DIRS'] = str(HOST_ADDONS)
    if backports:
        runtime = ROOT / BACKPORTS
        library = runtime / LIB
        binary = runtime / 'usr/bin/fcitx5'
        os.environ['LD_LIBRARY_PATH'] = str(library)
        addons = [library / 'fcitx5', HOST_ADDONS]
        data = [runtime / 'usr/share/fcitx5', Path('/usr/share/fcitx5')]
        if xim:
            from fcitx_xim import load
            frontend = load()
            addons.insert(0, frontend)
            data.insert(0, frontend)
        os.environ['FCITX_ADDON_DIRS'] = os.pathsep.join(map(str, addons))
        os.environ['FCITX_DATA_DIRS'] = os.pathsep.join(map(str, data))
elif modules := load_fcitx_modules(required=xim):
    os.environ['FCITX_ADDON_DIRS'] = f'{modules}:/usr/lib/x86_64-linux-gnu/fcitx5'
client = ControlClient(os.environ['XDG_RUNTIME_DIR'])
if client.request('register_input_method')['status'] != 'accepted':
    raise RuntimeError('Input method registration rejected')
# Keeping this private control fd open ties the grant to the Fcitx process lifetime.
os.set_inheritable(client.socket.fileno(), True)
os.environ.pop('LUMA_CONTROL_TOKEN', None)
disabled = 'notificationitem,notifications'
if not xim:
    disabled += ',xcb,xim'
elif backports:
    disabled += ',xim'
os.execv(binary, ['fcitx5', '-D', '--disable='+disabled, *options])
