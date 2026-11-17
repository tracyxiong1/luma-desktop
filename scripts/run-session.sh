#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
cd "$LUMA_ROOT"
for luma_session_argument in "$@"; do
    if [[ "$luma_session_argument" == --with-document-portal ]]; then
        exec /usr/bin/python3 scripts/portal_documents.py --launch-session "$@"
    fi
done
exec dbus-run-session -- /usr/bin/python3 scripts/run-session.py "$@"
