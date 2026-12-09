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
    exit 0
fi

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
