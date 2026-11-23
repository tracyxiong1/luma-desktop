#!/usr/bin/env python3
"""Control only a live session owner whose PID and start identity both match."""
import argparse
import json
import os
from pathlib import Path
import signal


parser = argparse.ArgumentParser()
parser.add_argument("session", type=Path)
parser.add_argument("command", choices=["status", "stop", "restart-shell", "restart-ime", "restart-remote",
                                        "restart-xwayland"])
args = parser.parse_args()
manifest = json.loads((args.session / "session.json").read_text())
status = manifest.get('session_status')
if status in ('stopped', 'failed') and args.command == 'status':
    print(json.dumps(manifest, indent=2))
    raise SystemExit(0)
process = Path(f"/proc/{manifest['session_pid']}")
try:
    ticks = (process / "stat").read_text().split(") ", 1)[1].split()[19]
    argv = (process / "cmdline").read_bytes().split(b"\0")
    valid = (process.stat().st_uid == os.getuid() and ticks == manifest["session_start_ticks"]
             and any(argument.endswith(b"scripts/run-session.py") for argument in argv))
except (OSError, KeyError):
    valid = False
if not valid:
    raise SystemExit("Session owner is no longer running; no signal sent")
if args.command == "status":
    print(json.dumps(manifest, indent=2))
elif status in ('stopping', 'stopped', 'failed'):
    raise SystemExit("Session is shutting down or has exited; no signal sent")
elif status in ('starting', 'recovering') and args.command != 'stop':
    raise SystemExit("Session is preparing a new generation; no signal sent")
elif args.command == 'restart-xwayland' and manifest.get('xwayland_status') not in ('failed', 'restart_limited'):
    raise SystemExit("XWayland is not waiting for a retry")
else:
    signals = {'stop': signal.SIGTERM, 'restart-shell': signal.SIGUSR1, 'restart-ime': signal.SIGUSR2,
               'restart-remote': signal.SIGRTMIN, 'restart-xwayland': signal.SIGRTMIN + 1}
    os.kill(manifest["session_pid"], signals[args.command])
