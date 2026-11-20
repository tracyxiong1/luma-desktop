#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
cd "$LUMA_ROOT"
/usr/bin/python3 scripts/launcher_pinyin.py
/usr/bin/python3 scripts/bootstrap-smithay.py
/usr/bin/python3 scripts/bootstrap-fonts.py
/usr/bin/python3 scripts/bootstrap-preview.py --check
/usr/bin/python3 scripts/bootstrap-portal.py --check
/usr/bin/python3 scripts/portal_frontend.py --check
/usr/bin/python3 scripts/portal_sandbox.py --check
placement_dir="$LUMA_ROOT/.local/files-placement"
placement_build="$(mktemp -d "$LUMA_ROOT/.local/files-placement-build.XXXXXX")"
trap 'rm -rf -- "$placement_build"' EXIT
placement_sysroot="$LUMA_ROOT/.local/sysroot/usr"
scanner="$placement_sysroot/bin/wayland-scanner"
for protocol in luma-window-placement-v1 luma-folder-open-v1 ext-background-effect-v1; do
    "$scanner" client-header "protocols/$protocol.xml" "$placement_build/$protocol-client.h"
    "$scanner" private-code "protocols/$protocol.xml" "$placement_build/$protocol.c"
done
cc -fPIC -shared -Wall -Wextra -Wl,-z,defs -I"$placement_build" -I"$placement_sysroot/include" \
    files/window_placement_client.c "$placement_build/luma-window-placement-v1.c" "$placement_build/luma-folder-open-v1.c" \
    "$placement_build/ext-background-effect-v1.c" \
    -L"$placement_sysroot/lib/x86_64-linux-gnu" -lwayland-client -lm -o "$placement_build/libfiles-placement.so"
mkdir -p "$placement_dir"
mv -f -- "$placement_build/libfiles-placement.so" "$placement_dir/libfiles-placement.so"
scripts/build-session-lock.sh
cargo build --locked "$@"
/usr/bin/python3 scripts/qt_runtime.py
python -m compileall -q shell settings files
