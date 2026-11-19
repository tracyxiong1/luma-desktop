#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"

ocr_verify="$LUMA_ROOT/scripts/ocr_runtime.py"
ocr_root=$(/usr/bin/python3 "$ocr_verify" --destination)
ocr_cache="$LUMA_ROOT/.local/ocr-debs"
ocr_lock="$LUMA_ROOT/dependencies/ocr/packages.sha256"
mkdir -p "$ocr_cache" "${ocr_root%/*}"
exec 9>"$ocr_cache/install.lock"
flock 9
if [[ -e "$ocr_root" ]]; then
    exec /usr/bin/python3 "$ocr_verify" "$ocr_root"
fi

cd "$ocr_cache"
if ! sha256sum --check --status "$ocr_lock" 2>/dev/null; then
    mapfile -t ocr_packages < "$LUMA_ROOT/dependencies/ocr/packages.txt"
    apt-get download "${ocr_packages[@]}"
fi
sha256sum --check "$ocr_lock"
ocr_stage=$(mktemp -d "${ocr_root%/*}/prepare.XXXXXXXX")
trap 'rm -rf -- "$ocr_stage"' EXIT
while read -r checksum archive; do
    dpkg-deb -x "$archive" "$ocr_stage"
done < "$ocr_lock"
/usr/bin/python3 "$ocr_verify" "$ocr_stage"
mv -T -- "$ocr_stage" "$ocr_root"
/usr/bin/python3 "$ocr_verify" "$ocr_root"
