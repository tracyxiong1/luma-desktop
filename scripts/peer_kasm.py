"""KasmVNC's own web viewer and server on a temporary, authenticated display."""
from pathlib import Path
import os
import re
import secrets
import subprocess
import time


def start_kasm(start, private, display, auth, port, scale):
    root = Path(__file__).resolve().parents[1]/'.local/kasmvnc/usr'
    server = root/'bin/Xkasmvnc'
    if not server.is_file():
        raise RuntimeError('Prepare the optional viewer with scripts/bootstrap-kasmvnc.sh')
    version = subprocess.run([server, '-version'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, check=True).stdout
    build = re.search(r'Xvnc KasmVNC ([\w.\-]+)', version)
    if not build:
        raise RuntimeError('Cannot identify KasmVNC build')
    # This web viewer authenticates the HTTP and WebSocket connections
    # with Basic auth. There is no legacy, raw RFB listener.
    password = secrets.token_urlsafe(24)
    secret = private/'kasm-password'
    subprocess.run([root/'bin/kasmvncpasswd', '-u', 'benchmark', '-w', secret], check=True,
                   input=f'{password}\n{password}\n'.encode(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    proc = start([server, display, '-auth', auth, '-nolisten', 'tcp', '-localhost', '-interface', '127.0.0.1',
                  '-UseIPv6=0', '-publicIP', '127.0.0.1', '-geometry', f'{1120*scale}x{704*scale}', '-depth', '24',
                  '-websocketPort', str(port), '-KasmPasswordFile', secret, '-SecurityTypes', 'None',
                  '-httpd', root/'share/kasmvnc/www', '-AcceptSetDesktopSize=0',
                  '-PreferBandwidth=1'], HOME=str(private))
    deadline = time.monotonic() + 8
    while proc.poll() is None and time.monotonic() < deadline:
        if not subprocess.run(['xdpyinfo', '-display', display], env=dict(os.environ, XAUTHORITY=auth),
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
            return password, {'KasmVNC': build.group(1), 'video_quality': '1', 'DetectScrolling': '0',
                              'PreferBandwidth': '1'}
        time.sleep(.1)
    raise RuntimeError('KasmVNC display did not start')
