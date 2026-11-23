#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
mkdir -p "$LUMA_ROOT/.local/compat-debs" "$LUMA_ROOT/.local/compat"
cd "$LUMA_ROOT/.local/compat-debs"
mapfile -t compat_packages < "$LUMA_ROOT/dependencies/compat-packages.txt"
apt-get download "${compat_packages[@]}"
sha256sum --check "$LUMA_ROOT/dependencies/compat-packages.sha256"
while read -r checksum package; do
    dpkg-deb -x "$package" ../compat
done < "$LUMA_ROOT/dependencies/compat-packages.sha256"
bash "$LUMA_ROOT/scripts/bootstrap-fcitx-gtk4.sh"
bash "$LUMA_ROOT/scripts/bootstrap-fcitx-classicui.sh"
