#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
cd "$LUMA_ROOT"
exec /usr/bin/python3 -B scripts/build_native_helpers.py session-lock
