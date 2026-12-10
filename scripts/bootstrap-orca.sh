#!/usr/bin/env bash
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd -P)
source "$root/scripts/terminal-package-cache.sh"

cache="$root/.local/orca-debs"
lock="$root/dependencies/orca-packages"
runtime="$root/.local/orca"
mkdir -p "$cache"
exec 9>"$cache/install.lock"
flock 9
if [[ -e "$runtime" || -L "$runtime" ]]; then
    PYTHONPATH="$root/scripts" /usr/bin/python3 -B -c \
        'from pathlib import Path; import sys; from orca_runtime import verify_stock_orca; verify_stock_orca(Path(sys.argv[1]))' "$root"
    exit 0
fi

cd "$cache"
orca_deb=orca_50.0-1_all.deb
orca_pin=$(awk -v archive="$orca_deb" '$2 == archive' "$lock.sha256")
if ! printf '%s\n' "$orca_pin" | sha256sum --check --status 2>/dev/null; then
    trap 'rm -f -- "$orca_deb.part"' EXIT
    curl --fail --location --retry 2 --connect-timeout 10 --max-time 120 \
        https://snapshot.debian.org/file/359457f219c69ab3e2393e548063b92091c74b7c -o "$orca_deb.part"
    printf '%s  %s\n' "${orca_pin%% *}" "$orca_deb.part" | sha256sum --check
    mv -T -- "$orca_deb.part" "$orca_deb"
fi
restore_terminal_debs "$lock"
sha256sum --check --strict --status "$lock.sha256"

stage=$(mktemp -d "$root/.local/orca-stage.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
while read -r _ archive; do
    if [[ "$archive" == libglib2.0-0_* ]]; then
        dpkg-deb -x "$archive" "$stage/compiler"
    else
        dpkg-deb -x "$archive" "$stage/runtime"
    fi
done < "$lock.sha256"
compiler="$stage/compiler/usr/lib/x86_64-linux-gnu"
LD_LIBRARY_PATH="$compiler" "$compiler/glib-2.0/glib-compile-schemas" --strict \
    "$stage/runtime/usr/share/glib-2.0/schemas"
cp "$lock.sha256" "$stage/runtime/packages.sha256"
mv -T -- "$stage/runtime" "$runtime"
