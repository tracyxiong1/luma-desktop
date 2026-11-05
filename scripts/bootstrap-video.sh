#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
mkdir -p "$LUMA_ROOT/.local/video-debs" "$LUMA_ROOT/.local/video"
cd "$LUMA_ROOT/.local/video-debs"
mapfile -t video_packages < "$LUMA_ROOT/dependencies/video-packages.txt"
apt-get download "${video_packages[@]}"
sha256sum --check "$LUMA_ROOT/dependencies/video-packages.sha256"
while read -r checksum package; do
    dpkg-deb -x "$package" ../video
done < "$LUMA_ROOT/dependencies/video-packages.sha256"
LD_LIBRARY_PATH="$LUMA_ROOT/.local/video/usr/lib/x86_64-linux-gnu" \
    "$LUMA_ROOT/.local/video/usr/bin/ffmpeg" -hide_banner -version
