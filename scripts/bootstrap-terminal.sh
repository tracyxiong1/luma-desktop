#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
"$LUMA_ROOT/scripts/bootstrap-stock-terminal.sh"
exec "$LUMA_ROOT/scripts/bootstrap-terminal-ime.sh"
