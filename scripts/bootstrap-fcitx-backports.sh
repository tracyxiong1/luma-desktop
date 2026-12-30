#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
source "$root/scripts/terminal-package-cache.sh"

runtime="$root/.local/fcitx-backports"
cache="$root/.local/fcitx-backports-debs"
mkdir -p "$cache"
exec 9>"$cache/install.lock"
flock 9

if [[ -e "$runtime" || -L "$runtime" ]]; then
    /usr/bin/python3 -B "$root/scripts/stock_ime_runtime.py" "$runtime"
else
    cd "$cache"
    lock="$root/dependencies/ime-backports-packages"
    restore_terminal_debs "$lock"
    staged=$(mktemp -d "$root/.local/fcitx-backports.XXXXXXXX")
    trap 'rm -rf -- "$staged"' EXIT
    while read -r checksum archive; do
        dpkg-deb -x "$archive" "$staged"
    done < "$lock.sha256"
    /usr/bin/python3 -B "$root/scripts/stock_ime_runtime.py" "$staged"
    mv -T -- "$staged" "$runtime"
fi

# Keep the distribution tree unmodified. Only the private XWayland session
# enables the extra frontend, linked against this exact Fcitx and imdkit.
frontend="$root/scripts/fcitx_xim.py"
bundle=$(/usr/bin/python3 -B "$frontend")
if [[ ! -e "$bundle" ]]; then
    cd "$cache"
    lock="$root/dependencies/fcitx5/xim-build-packages"
    restore_terminal_debs "$lock"
    mkdir -p "$(dirname "$bundle")"
    stage=$(mktemp -d "$(dirname "$bundle")/.stage.XXXXXXXX")
    trap 'rm -rf -- "$stage"' EXIT
    while read -r checksum archive; do
        dpkg-deb -x "$archive" "$stage/sdk"
    done < "$lock.sha256"
    inc="$stage/sdk/usr/include"
    sdk="$inc/Fcitx5"
    out="$stage/package"
    install -Dm644 "$root/ime/lumaxim.conf" "$out/addon/lumaxim.conf"
    c++ -std=c++17 -O2 -fPIC -fvisibility=hidden -Wall -Wextra -Werror \
        -isystem "$inc" -isystem "$sdk/Core" -isystem "$sdk/Module" \
        -isystem "$sdk/Config" -isystem "$sdk/Utils" \
        -shared -Wl,-z,defs,-z,relro,-z,now "$root/ime/xim.cpp" \
        -L"$runtime/usr/lib/x86_64-linux-gnu" -l:libFcitx5Core.so.7 \
        -l:libFcitx5Utils.so.2 -l:libFcitx5Config.so.6 -l:libxcb-imdkit.so.1 \
        -l:libxcb.so.1 -l:libxkbcommon.so.0 -o "$out/liblumaxim.so"
    sha256sum "$out/liblumaxim.so" | cut -d' ' -f1 > "$out/module.sha256"
    mv -T -- "$out" "$bundle"
fi
/usr/bin/python3 -B "$frontend" --check

bash "$root/scripts/build-fcitx-qt5.sh"
