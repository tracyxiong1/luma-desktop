#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
cd "$LUMA_ROOT"
exec dbus-run-session -- /usr/bin/python3 scripts/run-session.py "$@"
