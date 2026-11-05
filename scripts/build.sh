#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
cd "$LUMA_ROOT"
cargo build --locked "$@"
python -m compileall -q shell

