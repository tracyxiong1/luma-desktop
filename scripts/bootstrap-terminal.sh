#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
compat="$LUMA_ROOT/.local/compat/usr/lib"
if [[ ! -r "$compat/python3/dist-packages/gi/__init__.py" ||
      ! -r "$compat/x86_64-linux-gnu/girepository-1.0/Gtk-3.0.typelib" ]]; then
    "$LUMA_ROOT/scripts/bootstrap-compat.sh"
fi
exec "$LUMA_ROOT/scripts/bootstrap-vte-terminal.sh"
