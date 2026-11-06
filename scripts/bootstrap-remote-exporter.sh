#!/usr/bin/env bash
# Explicit opt-in only: this does not change the desktop launcher.
set -euo pipefail
LUMA_EXPORTER_REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec /usr/bin/python3 -B "$LUMA_EXPORTER_REPO/dependencies/remote-exporter/build.py" "$@"
