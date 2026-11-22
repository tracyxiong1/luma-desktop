#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
runtime="$root/.local/webrtc"
if [[ $# == 0 ]]; then
    mkdir -p "$runtime/debs"
    cd "$runtime/debs"
    mapfile -t packages < "$root/dependencies/webrtc-packages.txt"
    apt-get download "${packages[@]}"
elif [[ $# == 2 && $1 == --from-debs ]]; then
    cd "$2"
else
    printf 'Usage: %s [--from-debs DIRECTORY]\n' "$0" >&2
    exit 2
fi
sha256sum --check --strict "$root/dependencies/webrtc-packages.sha256"
mkdir -p "$runtime/root" "$runtime/plugins"
while read -r digest archive; do
    dpkg-deb -x "$archive" "$runtime/root"
done < "$root/dependencies/webrtc-packages.sha256"
for name in coreelements webrtc vpx rtp rtpmanager nice dtls srtp videoconvertscale ximagesrc udp; do
    library="libgst${name}.so"
    target="../root/usr/lib/x86_64-linux-gnu/gstreamer-1.0/$library"
    test -f "$runtime/plugins/$target"
    ln -sfn "$target" "$runtime/plugins/$library"
done
