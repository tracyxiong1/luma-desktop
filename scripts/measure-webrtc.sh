#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
runtime="${LUMA_WEBRTC_RUNTIME:-$root/.local/webrtc}"
runtime="$(realpath "$runtime")"
libraries="$runtime/root/usr/lib/x86_64-linux-gnu"
test -f "$runtime/plugins/libgstwebrtc.so"
export LD_LIBRARY_PATH="$libraries"
export GI_TYPELIB_PATH="$libraries/girepository-1.0"
export PYTHONPATH="$runtime/root/usr/lib/python3/dist-packages"
export GST_PLUGIN_PATH=""
export GST_PLUGIN_SYSTEM_PATH="$runtime/plugins:/usr/lib/x86_64-linux-gnu/gstreamer-1.0"
export GST_REGISTRY="$runtime/registry.bin"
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
    if [ -n "$LUMA_WEBRTC_TEST_RATE_KBIT" ]; then
        tc qdisc add dev lo root netem delay 20ms loss 1% rate "${LUMA_WEBRTC_TEST_RATE_KBIT}kbit"
    fi
    exec "$@"
' luma-media "$root/.local/venv/bin/python" "$root/scripts/measure-webrtc.py" "$@"
