#!/usr/bin/python3
"""Authenticate this PID, then preserve it and the control connection across exec."""
import os
import sys
from control_client import ControlClient
from fcitx_classicui_runtime import load as load_classicui

options = sys.argv[1:]
xim = '--xwayland-xim' in options
if xim:
    options.remove('--xwayland-xim')
    if not os.environ.get('DISPLAY') or not os.environ.get('XAUTHORITY'):
        raise RuntimeError('XIM requires the private XWayland display and authority')
    os.environ['FCITX_ADDON_DIRS'] = f'{load_classicui()}:/usr/lib/x86_64-linux-gnu/fcitx5'
    options.append('--enable=xcb,xim')
client = ControlClient(os.environ['XDG_RUNTIME_DIR'])
if client.request('register_input_method')['status'] != 'accepted':
    raise RuntimeError('Input method registration rejected')
# Keeping this private control fd open ties the grant to the Fcitx process lifetime.
os.set_inheritable(client.socket.fileno(), True)
os.environ.pop('LUMA_CONTROL_TOKEN', None)
disabled = 'notificationitem,notifications' if xim else 'xcb,xim,notificationitem,notifications'
os.execv('/usr/bin/fcitx5', ['fcitx5', '-D', '--disable='+disabled, *options])
