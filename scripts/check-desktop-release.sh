#!/usr/bin/env bash
# Trusted release check. The only activation and rollback happen inside a new test store.
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ $# -ne 1 || $1 == --help ]]; then
    echo "usage: scripts/check-desktop-release.sh PREVIOUS_TRUSTED_REVISION" >&2
    exit 2
fi
umask 077
before=$(git rev-parse --verify --end-of-options "$1^{commit}")
after=$(git rev-parse HEAD)
status=$(git status --porcelain)
if [[ "$before" == "$after" || -n "$status" ]]; then
    echo "Use a clean checkout and a previous revision distinct from HEAD." >&2
    exit 1
fi
source scripts/env.sh
unset PYTHONOPTIMIZE
export PYTHONDONTWRITEBYTECODE=1
mkdir -p .local/verification
store=$(mktemp -d "$PWD/.local/verification/desktop-release-XXXXXXXX")
echo "Testing $before -> $after in $store"
/usr/bin/python3 scripts/releasectl.py --store "$store" stage before --revision "$before" --with-remote
/usr/bin/python3 scripts/releasectl.py --store "$store" stage after --revision "$after" --with-remote
python scripts/verify-desktop-handoff.py --installed-bundle "$store" after --cross-browser --cycles 1
python scripts/verify-codex-collaboration.py --installed-bundle "$store" after
python scripts/verify-remote-release-bundle.py --store "$store"
echo "Verified installed handoff, collaboration, upgrade, reconnect and rollback for $after"
