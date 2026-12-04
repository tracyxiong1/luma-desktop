#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
# Qt's library probe also imports from the selected bundle in the test namespace.
export PYTHONDONTWRITEBYTECODE=1
export LUMA_ORIGIN_NETNS="$(readlink /proc/self/ns/net)"
export LUMA_WEBRTC_TEST_RATE_KBIT="${LUMA_WEBRTC_TEST_RATE_KBIT:-}"
if [[ -n "$LUMA_WEBRTC_TEST_RATE_KBIT" && ! "$LUMA_WEBRTC_TEST_RATE_KBIT" =~ ^[1-9][0-9]*$ ]]; then
    printf '%s\n' 'LUMA_WEBRTC_TEST_RATE_KBIT must be a positive integer' >&2
    exit 2
fi

# The test peers have a route for ICE inside the namespace and no host-facing
# interface. The browser opens only the local test page and an owned profile.
exec unshare --user --map-root-user --net bash -euc '
    ip link set lo up
    ip link add luma-media type veth peer name luma-peer
    ip addr add 198.18.0.1/30 dev luma-media
    ip link set luma-media up
    ip link set luma-peer up
    ip route add default dev luma-media
    exec "$@"
' luma-media "$root/.local/venv/bin/python" "$root/scripts/measure-webrtc.py" "$@"
