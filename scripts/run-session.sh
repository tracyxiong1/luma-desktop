#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
cd "$LUMA_ROOT"
session_python=/usr/bin/python3
if [[ -f bundle.json ]]; then
    session_python="$LUMA_ROOT/.local/venv/bin/python"
fi
for luma_session_argument in "$@"; do
    if [[ "$luma_session_argument" == --with-document-portal || "$luma_session_argument" == --with-flatpak-document-portal ]]; then
        exec "$session_python" scripts/portal_documents.py --launch-session "$@"
    fi
done
exec "$session_python" scripts/session_entry.py scripts/run-session.py "$@"
