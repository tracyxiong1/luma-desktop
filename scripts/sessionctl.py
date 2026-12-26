#!/usr/bin/env python3
"""Control only a live session owner whose PID and start identity both match."""
import argparse
import json
import os
from pathlib import Path
import signal
import sys


def matches_owner(process, manifest):
    try:
        ticks = (process / "stat").read_text().rsplit(") ", 1)[1].split()[19]
        argv = (process / "cmdline").read_bytes().split(b"\0")
        return (process.stat().st_uid == os.getuid() and ticks == manifest["session_start_ticks"]
                and any(argument.endswith(b"scripts/run-session.py") for argument in argv))
    except (OSError, KeyError, IndexError):
        return False


parser = argparse.ArgumentParser()
parser.add_argument("session", type=Path)
parser.add_argument("command", choices=["status", "stop", "restart-shell", "restart-ime", "restart-remote",
                                        "restart-xwayland", "restart-logind", "restart-locker"])
args = parser.parse_args()
manifest = json.loads((args.session / "session.json").read_text())
status = manifest.get('session_status')
if status in ('stopped', 'failed') and args.command == 'status':
    print(json.dumps(manifest, indent=2))
    raise SystemExit(0)
process = Path(f"/proc/{manifest['session_pid']}")
if not matches_owner(process, manifest):
    raise SystemExit("Session owner is no longer running; no signal sent")
if args.command == "status":
    print(json.dumps(manifest, indent=2))
elif status in ('stopping', 'stopped', 'failed'):
    raise SystemExit("Session is shutting down or has exited; no signal sent")
elif status in ('starting', 'recovering') and args.command != 'stop':
    raise SystemExit("Session is preparing a new generation; no signal sent")
elif args.command == 'restart-xwayland' and manifest.get('xwayland_status') not in ('failed', 'restart_limited'):
    raise SystemExit("XWayland is not waiting for a retry")
elif args.command in ('restart-logind', 'restart-locker'):
    if args.command == 'restart-logind':
        if manifest.get('logind_lock_retry_supported') is not True:
            raise SystemExit("This session does not support logind retry; no signal sent")
        if manifest.get('logind_lock_status') != 'restart_limited':
            raise SystemExit("Logind monitor is not waiting for a retry")
        retry_signal = signal.SIGRTMIN + 2
    else:
        if manifest.get('locker_retry_supported') is not True:
            raise SystemExit("This session does not support locker retry; no signal sent")
        sys.dont_write_bytecode = True
        from control_client import ControlClient
        from control_status import RuntimeStatus
        try:
            with ControlClient(manifest['runtime']) as control:
                runtime = RuntimeStatus.read(control)
        except (OSError, RuntimeError, ValueError, KeyError) as error:
            raise SystemExit(f"Could not read locker state: {error}") from None
        if not runtime.locker_retry_available:
            raise SystemExit("Session locker is not waiting for a retry")
        retry_signal = signal.SIGRTMIN + 3
    try:
        owner = os.pidfd_open(manifest["session_pid"])
        try:
            if not matches_owner(process, manifest):
                raise SystemExit("Session owner is no longer running; no signal sent")
            signal.pidfd_send_signal(owner, retry_signal)
        finally:
            os.close(owner)
    except OSError as error:
        raise SystemExit(f"Could not signal the session owner: {error}") from None
else:
    signals = {'stop': signal.SIGTERM, 'restart-shell': signal.SIGUSR1, 'restart-ime': signal.SIGUSR2,
               'restart-remote': signal.SIGRTMIN, 'restart-xwayland': signal.SIGRTMIN + 1}
    os.kill(manifest["session_pid"], signals[args.command])
