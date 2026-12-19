#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
mkdir -p "$LUMA_ROOT/.local/remote-debs" "$LUMA_ROOT/.local/remote"
cd "$LUMA_ROOT/.local/remote-debs"
mapfile -t remote_packages < "$LUMA_ROOT/dependencies/remote-packages.txt"
apt-get download "${remote_packages[@]}"
sha256sum --check "$LUMA_ROOT/dependencies/remote-packages.sha256"
while read -r checksum package; do
    if [[ "$package" != libvncserver-dev_* ]]; then
        dpkg-deb -x "$package" ../remote
    fi
done < "$LUMA_ROOT/dependencies/remote-packages.sha256"
/usr/bin/python3 -B "$LUMA_ROOT/scripts/build-headless-capture.py"
# Use the existing host Chromium with a separate profile; download no browser.
/usr/bin/python3 -m pip --python "$LUMA_ROOT/.local/venv/bin/python" install \
    -r "$LUMA_ROOT/dependencies/remote-test-requirements.txt"
