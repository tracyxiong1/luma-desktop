#!/bin/sh
# GitHub Actions replaces the three pins before publishing this file as install.sh.
# Keep all operations in one function so a partial download cannot start the install.
install_luma() {
    set -eu
    umask 077
    version='@VERSION@'
    launcher_sha='@LAUNCHER_SHA256@'
    archive_sha='@ARCHIVE_SHA256@'
    base="https://github.com/tracyxiong1/luma-desktop/releases/download/$version"
    archive=luma-linux-x86_64.tar.gz
    case "$version" in
        v[0-9]*) ;;
        *) echo 'Use the installer from a published Luma preview.' >&2; exit 1 ;;
    esac
    case "$(uname -s)/$(uname -m)" in
        Linux/x86_64) ;;
        *) echo 'This Luma preview requires x86-64 Linux.' >&2; exit 1 ;;
    esac
    if ! /usr/bin/python3 -I -c 'import sys; sys.exit(sys.version_info[:2] != (3, 11))'; then
        echo 'This build requires Debian 12 or compatible with /usr/bin/python3 (3.11).' >&2
        exit 1
    fi
    case "$#:${1:-}" in
        0:) offline= ;;
        2:--offline) offline=$(cd -- "$2" && pwd -P) ;;
        *) echo 'Usage: sh install.sh [--offline DIRECTORY]' >&2; exit 2 ;;
    esac
    work=$(mktemp -d "${TMPDIR:-/tmp}/luma-install.XXXXXXXX")
    trap 'rm -rf -- "$work"' EXIT
    trap 'exit 1' HUP INT TERM

    fetch_luma() {
        file=$1
        if [ -n "$offline" ]; then
            cp -- "$offline/$file" "$work/$file"
        else
            echo "Downloading $file ($version)..." >&2
            curl -q --proto '=https' -fsSL --retry 3 --connect-timeout 20 --max-time 1200 \
                "$base/$file" -o "$work/$file"
        fi
        (cd "$work" && printf '%s  %s\n' "$2" "$file" | sha256sum --check --strict)
    }
    fetch_luma luma.pyz "$launcher_sha"
    fetch_luma "$archive" "$archive_sha"
    /usr/bin/python3 -I "$work/luma.pyz" --install "$work/$archive" "$archive_sha" "$version"
}
install_luma "$@"
