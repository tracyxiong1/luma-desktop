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
        *) echo 'Use the installer from a published Luma release.' >&2; exit 1 ;;
    esac
    case "$(uname -s)/$(uname -m)" in
        Linux/x86_64) ;;
        *) echo 'Luma requires x86-64 Linux.' >&2; exit 1 ;;
    esac
    if ! /usr/bin/python3 -I - <<'PYTHON'
import ctypes
from pathlib import Path
import shutil
import sys

if sys.version_info[:2] != (3, 11):
    sys.exit('The system interpreter /usr/bin/python3 must be Python 3.11.')
libraries = {
    'libgtk-3.so.0': 'libgtk-3-0', 'libGL.so.1': 'libgl1', 'libEGL.so.1': 'libegl1',
    'libicuuc.so.72': 'libicu72', 'liblzo2.so.2': 'liblzo2-2', 'libX11-xcb.so.1': 'libx11-xcb1',
    'libwayland-server.so.0': 'libwayland-server0', 'libwayland-client.so.0': 'libwayland-client0',
    'libwayland-cursor.so.0': 'libwayland-cursor0', 'libwayland-egl.so.1': 'libwayland-egl1',
    'libxkbcommon.so.0': 'libxkbcommon0', 'libSM.so.6': 'libsm6', 'libICE.so.6': 'libice6',
    'libgnutls.so.30': 'libgnutls30', 'libgcrypt.so.20': 'libgcrypt20',
}
missing = []
for library, package in libraries.items():
    try:
        ctypes.CDLL(library)
    except OSError:
        missing.append(package)
for command, package in [('dbus-daemon', 'dbus-daemon'), ('dbus-send', 'dbus-bin'), ('flock', 'util-linux')]:
    if not shutil.which(command):
        missing.append(package)
if not Path('/usr/share/X11/xkb/rules/evdev').is_file():
    missing.append('xkb-data')
if missing:
    sys.exit('Missing Debian runtime packages: ' + ' '.join(missing))
PYTHON
    then
        echo "Luma requires a Debian 12 compatible desktop runtime. See https://github.com/tracyxiong1/luma-desktop/blob/$version/.github/ci/devbox-runtime.txt" >&2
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
