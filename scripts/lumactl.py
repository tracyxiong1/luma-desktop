#!/usr/bin/env python3
import argparse
import json
from pathlib import Path

from control_client import ControlClient


parser = argparse.ArgumentParser(description="Inspect one explicitly selected Luma session")
parser.add_argument("session", type=Path, help="directory printed by run-session.sh")
parser.add_argument("command", choices=["snapshot", "metrics", "activate-application", "activate", "minimize", "maximize", "unmaximize", "fullscreen", "unfullscreen", "set-scale"])
parser.add_argument("value", nargs="?")
args = parser.parse_args()
manifest = json.loads((args.session / "session.json").read_text())
with ControlClient(manifest["runtime"]) as client:
    if args.command == "snapshot":
        result = client.state()
    elif args.command == "activate-application":
        result = client.request("activate_application", application=int(args.value))
    elif args.command == "set-scale":
        result = client.request("set_scale", scale=float(args.value))
    else:
        result = client.request(args.command, **({"window": int(args.value)} if args.value is not None else {}))
    print(json.dumps(result, ensure_ascii=False, indent=2))
