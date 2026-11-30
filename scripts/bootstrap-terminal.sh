#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
source "$LUMA_ROOT/scripts/terminal-package-cache.sh"

install_base_terminal() (
    terminal_root="$LUMA_ROOT/.local/terminal"
    terminal_cache="$LUMA_ROOT/.local/terminal-debs"
    mkdir -p "$terminal_cache"
    exec 9>"$terminal_cache/install.lock"
    flock 9
    if [[ -e "$terminal_root" ]]; then
        "$terminal_root/bin/foot" --version
        return
    fi

    cd "$terminal_cache"
    terminal_lock="$LUMA_ROOT/dependencies/terminal-packages"
    restore_terminal_debs "$terminal_lock"
    terminal_stage=$(mktemp -d "$LUMA_ROOT/.local/terminal.XXXXXXXX")
    trap 'rm -rf -- "$terminal_stage"' EXIT
    while read -r checksum archive; do
        dpkg-deb -x "$archive" "$terminal_stage"
    done < "$terminal_lock.sha256"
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
)

install_base_terminal
exec "$LUMA_ROOT/scripts/bootstrap-terminal-ime.sh"
