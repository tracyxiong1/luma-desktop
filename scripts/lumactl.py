#!/usr/bin/env python3
import argparse
import json
from pathlib import Path

from control_client import ControlClient


parser = argparse.ArgumentParser(description="Inspect one explicitly selected Luma session",
    epilog="Use the Dock and application window controls for activation, minimization and fullscreen.")
parser.add_argument("session", type=Path, help="directory printed by run-session.sh")
parser.add_argument("command", choices=["snapshot", "metrics", "set-scale"])
parser.add_argument("value", nargs="?")
args = parser.parse_args()
if args.command == "set-scale" and args.value is None:
    parser.error("set-scale requires a scale value")
if args.command != "set-scale" and args.value is not None:
    parser.error("this inspection command takes no value")
manifest = json.loads((args.session / "session.json").read_text())
with ControlClient(manifest["runtime"]) as client:
    if args.command == "snapshot":
        result = client.state()
    elif args.command == "set-scale":
        result = client.request("set_scale", scale=float(args.value))
    else:
        result = client.request(args.command)
    print(json.dumps(result, ensure_ascii=False, indent=2))
