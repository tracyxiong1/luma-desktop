#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
cd "$LUMA_ROOT"
cache=.local/downloads/locker-headers
mkdir -p "$cache" .local/session-lock
build="$(mktemp -d "$LUMA_ROOT/.local/session-lock-build.XXXXXX")"
trap 'rm -rf -- "$build"' EXIT
(
    cd "$cache"
    for package in libcairo2-dev=1.16.0-7 libpam0g-dev=1.5.2-6+deb12u2; do
        archive="${package/=/_}_amd64.deb"
        if [[ ! -f "$archive" ]]; then
            apt-get download "$package"
        fi
    done
    sha256sum --check "$LUMA_ROOT/dependencies/locker-build-packages.sha256"
    while read -r _ package; do
        dpkg-deb -x "$package" "$build/headers"
    done < "$LUMA_ROOT/dependencies/locker-build-packages.sha256"
)
sysroot="$LUMA_ROOT/.local/sysroot/usr"
scanner="$sysroot/bin/wayland-scanner"
"$scanner" client-header protocols/ext-session-lock-v1.xml "$build/ext-session-lock-v1-client.h"
"$scanner" private-code protocols/ext-session-lock-v1.xml "$build/ext-session-lock-v1.c"
cc -std=c11 -O2 -Wall -Wextra -Werror -D_FORTIFY_SOURCE=2 -fstack-protector-strong \
    -Wl,-z,relro,-z,now -pthread -I"$build" -I"$sysroot/include" \
    -I"$build/headers/usr/include" -I"$build/headers/usr/include/cairo" \
    session-lock/main.c session-lock/accessibility.c session-lock/auth.c session-lock/view.c \
    "$build/ext-session-lock-v1.c" \
    -L"$sysroot/lib/x86_64-linux-gnu" -lwayland-client -lxkbcommon -l:libcairo.so.2 -l:libpam.so.0 -lm \
    -o "$build/luma-lock"
mv -f -- "$build/luma-lock" .local/session-lock/luma-lock
