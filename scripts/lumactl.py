#!/usr/bin/env python3
import argparse
import json
from pathlib import Path

from control_client import ControlClient


parser = argparse.ArgumentParser(description="Inspect one explicitly selected Luma session")
parser.add_argument("session", type=Path, help="directory printed by run-session.sh")
parser.add_argument("command", choices=["snapshot", "metrics", "activate"])
parser.add_argument("window", nargs="?", type=int)
args = parser.parse_args()
manifest = json.loads((args.session / "session.json").read_text())
with ControlClient(manifest["runtime"]) as client:
    if args.command == "snapshot":
        result = client.state()
    else:
        result = client.request(args.command, **({"window": args.window} if args.window is not None else {}))
    print(json.dumps(result, ensure_ascii=False, indent=2))
