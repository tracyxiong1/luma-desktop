#!/usr/bin/python3
"""Authenticate this PID, then preserve it and the control connection across exec."""
import os
import sys
from control_client import ControlClient

client = ControlClient(os.environ['XDG_RUNTIME_DIR'])
if client.request('register_input_method')['status'] != 'accepted':
    raise RuntimeError('Input method registration rejected')
# Keeping this private control fd open ties the grant to the Fcitx process lifetime.
os.set_inheritable(client.socket.fileno(), True)
os.environ.pop('LUMA_CONTROL_TOKEN', None)
os.execv('/usr/bin/fcitx5', ['fcitx5', '-D', '--disable=xcb,xim,notificationitem,notifications', *sys.argv[1:]])
