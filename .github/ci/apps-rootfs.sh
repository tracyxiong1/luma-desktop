#!/usr/bin/env bash
# Use the exact Debian filesystem from the build. Do not unpack software on
# the host PATH or put vendor packages in an image layer or shared cache.
set -euo pipefail
tree="$RUNNER_TEMP/apps-root"
mkdir -m 700 "$tree"
container=$(docker create luma-apps /bin/true)
trap 'docker rm "$container" >/dev/null' EXIT
docker export "$container" | tar -x -C "$tree" --no-same-owner --no-same-permissions

# Debian packages were checked before extraction. Only the disposable tree
# is writable here. No maintainer scripts or package repositories are run.
docker run --rm --read-only --network=none --tmpfs /tmp \
    -v "$RUNNER_TEMP/image:/input:ro" -v "$tree:/tree" luma-apps bash -euc '
        for archive in /input/*.deb; do
            if [[ -f "$archive" ]]; then dpkg-deb -x "$archive" /tree; fi
        done
        cd /tree
        for pair in opt/wechat/wechat:wechat \
                    opt/bytedance/feishu/bytedance-feishu:bytedance-feishu-stable \
                    opt/google/chrome/google-chrome:google-chrome; do
            binary=${pair%:*}
            if [[ -x "$binary" ]]; then ln -sf "/$binary" "usr/bin/${pair#*:}"; fi
        done
        update-desktop-database usr/share/applications
    '
