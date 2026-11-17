#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
cd "$LUMA_ROOT"
/usr/bin/python3 scripts/bootstrap-smithay.py
/usr/bin/python3 scripts/bootstrap-fonts.py
/usr/bin/python3 scripts/bootstrap-preview.py --check
/usr/bin/python3 scripts/bootstrap-portal.py --check
/usr/bin/python3 scripts/portal_frontend.py --check
/usr/bin/python3 scripts/portal_sandbox.py --check
cargo build --locked "$@"
/usr/bin/python3 scripts/qt_runtime.py
python -m compileall -q shell settings files
