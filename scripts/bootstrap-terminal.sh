#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"

terminal_root="$LUMA_ROOT/.local/terminal"
terminal_cache="$LUMA_ROOT/.local/terminal-debs"
mkdir -p "$terminal_cache"
exec 9>"$terminal_cache/install.lock"
flock 9
if [[ -e "$terminal_root" ]]; then
    "$terminal_root/bin/foot" --version
    exec "$LUMA_ROOT/scripts/bootstrap-terminal-ime.sh"
fi

cd "$terminal_cache"
terminal_lock="$LUMA_ROOT/dependencies/terminal-packages.sha256"
if ! sha256sum --check --status "$terminal_lock" 2>/dev/null; then
    mapfile -t terminal_packages < "$LUMA_ROOT/dependencies/terminal-packages.txt"
    apt-get download "${terminal_packages[@]}"
fi
sha256sum --check "$terminal_lock"
terminal_stage=$(mktemp -d "$LUMA_ROOT/.local/terminal.XXXXXXXX")
trap 'rm -rf -- "$terminal_stage"' EXIT
while read -r checksum archive; do
    dpkg-deb -x "$archive" "$terminal_stage"
done < "$terminal_lock"
mkdir "$terminal_stage/bin"
cat > "$terminal_stage/bin/foot" <<'WRAPPER'
#!/usr/bin/env bash
set -euo pipefail
bundle=$(cd -- "$(dirname -- "$0")/.." && pwd)
export TERMINFO_DIRS="$bundle/usr/share/terminfo:${TERMINFO_DIRS:-}"
exec /lib64/ld-linux-x86-64.so.2 --library-path "$bundle/usr/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" "$bundle/usr/bin/foot" "$@"
WRAPPER
chmod +x "$terminal_stage/bin/foot"
"$terminal_stage/bin/foot" --version
mv -T -- "$terminal_stage" "$terminal_root"
exec "$LUMA_ROOT/scripts/bootstrap-terminal-ime.sh"
