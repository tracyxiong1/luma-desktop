#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"

ocr_root="$LUMA_ROOT/.local/document-ocr"
ocr_cache="$LUMA_ROOT/.local/ocr-debs"
ocr_lock="$LUMA_ROOT/dependencies/ocr/packages.sha256"
mkdir -p "$ocr_cache"
exec 9>"$ocr_cache/install.lock"
flock 9
if [[ -e "$ocr_root" ]]; then
    exec /usr/bin/python3 "$LUMA_ROOT/scripts/ocr_runtime.py"
fi

cd "$ocr_cache"
if ! sha256sum --check --status "$ocr_lock" 2>/dev/null; then
    mapfile -t ocr_packages < "$LUMA_ROOT/dependencies/ocr/packages.txt"
    apt-get download "${ocr_packages[@]}"
fi
sha256sum --check "$ocr_lock"
ocr_stage=$(mktemp -d "$LUMA_ROOT/.local/document-ocr.XXXXXXXX")
trap 'rm -rf -- "$ocr_stage"' EXIT
while read -r checksum archive; do
    dpkg-deb -x "$archive" "$ocr_stage"
done < "$ocr_lock"
/usr/bin/python3 "$LUMA_ROOT/scripts/ocr_runtime.py" "$ocr_stage"
mv -T -- "$ocr_stage" "$ocr_root"
/usr/bin/python3 "$LUMA_ROOT/scripts/ocr_runtime.py"
