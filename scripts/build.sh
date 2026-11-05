#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
cd "$LUMA_ROOT"
cargo build --locked "$@"
/usr/bin/python3 scripts/qt_runtime.py
python -m compileall -q shell
