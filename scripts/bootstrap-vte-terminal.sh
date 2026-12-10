#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
source "$LUMA_ROOT/scripts/terminal-package-cache.sh"

terminal_root="$LUMA_ROOT/.local/terminal-vte"
terminal_cache="$LUMA_ROOT/.local/terminal-debs"
terminal_lock="$LUMA_ROOT/dependencies/terminal-vte-packages"
mkdir -p "$terminal_cache"
exec 9>"$terminal_cache/install.lock"
flock 9
cd "$terminal_cache"
restore_terminal_debs "$terminal_lock"
if [[ -f "$terminal_root/usr/lib/x86_64-linux-gnu/libvte-2.91.so.0" &&
      -f "$terminal_root/usr/lib/x86_64-linux-gnu/girepository-1.0/Vte-2.91.typelib" ]] &&
   cmp -s "$terminal_lock.sha256" "$terminal_root/packages.sha256"; then
    exit 0
fi
if [[ -e "$terminal_root" || -L "$terminal_root" ]]; then
    printf 'Invalid VTE runtime at %s\n' "$terminal_root" >&2
    exit 1
fi
terminal_stage=$(mktemp -d "$LUMA_ROOT/.local/terminal-vte.XXXXXXXX")
trap 'rm -rf -- "$terminal_stage"' EXIT
while read -r checksum archive; do
    dpkg-deb -x "$archive" "$terminal_stage"
done < "$terminal_lock.sha256"
cp "$terminal_lock.sha256" "$terminal_stage/packages.sha256"
mv -T -- "$terminal_stage" "$terminal_root"
