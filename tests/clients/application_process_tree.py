#!/usr/bin/env python3
"""An exited direct leader leaves one TERM-resistant same-group child."""
import json
import os
from pathlib import Path
import signal
import sys

read_fd, write_fd = os.pipe()
child = os.fork()
if child == 0:
    os.close(read_fd)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    os.write(write_fd, b'1')
    os.close(write_fd)
    while True:
        signal.pause()
os.close(write_fd)
assert os.read(read_fd, 1) == b'1'
os.close(read_fd)
Path(sys.argv[1]).write_text(json.dumps({'leader': os.getpid(), 'child': child, 'pgid': os.getpgrp()}))
sys.exit(7)
