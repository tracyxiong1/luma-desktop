#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
runtime="$root/.local/webrtc"
mkdir -p "$runtime/debs" "$runtime/root" "$runtime/plugins"
cd "$runtime/debs"
mapfile -t packages < "$root/dependencies/webrtc-packages.txt"
apt-get download "${packages[@]}"
sha256sum --check --strict "$root/dependencies/webrtc-packages.sha256"
while read -r digest archive; do
    dpkg-deb -x "$archive" "$runtime/root"
done < "$root/dependencies/webrtc-packages.sha256"
for name in webrtc vpx rtp rtpmanager nice dtls srtp videoconvertscale ximagesrc udp; do
    library="libgst${name}.so"
    target="../root/usr/lib/x86_64-linux-gnu/gstreamer-1.0/$library"
    test -f "$runtime/plugins/$target"
    ln -sfn "$target" "$runtime/plugins/$library"
done
