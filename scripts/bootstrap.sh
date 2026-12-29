#!/usr/bin/env bash
set -euo pipefail
if [[ $# -gt 1 || ( $# -eq 1 && $1 != --dev-preview ) ]]; then
    echo 'usage: scripts/bootstrap.sh [--dev-preview]' >&2
    exit 2
fi
source "$(dirname "$0")/env.sh"
cd "$LUMA_ROOT"
mkdir -p .local/downloads .local/debs .local/sysroot
if [[ ! -x "$CARGO_HOME/bin/rustup" ]]; then
    curl --fail --location --retry 2 https://sh.rustup.rs -o .local/downloads/rustup-init.sh
    sh .local/downloads/rustup-init.sh -y --no-modify-path --profile minimal --default-toolchain none
fi
rustup show active-toolchain
rustup component add rustfmt clippy
# Download and extract, never install packages into the host or restart services.
(
    cd .local/debs
    mapfile -t native_packages < "$LUMA_ROOT/dependencies/native-packages.txt"
    apt-get download "${native_packages[@]}"
    sha256sum --check "$LUMA_ROOT/dependencies/native-packages.sha256"
    while read -r checksum package; do
        dpkg-deb -x "$package" ../sysroot
    done < "$LUMA_ROOT/dependencies/native-packages.sha256"
)
/usr/bin/python3 -m venv --without-pip .local/venv
/usr/bin/python3 -m pip --python .local/venv/bin/python install \
    --requirement shell/requirements.txt --requirement dependencies/preview/python-requirements.txt
/usr/bin/python3 -m pip --python .local/venv/bin/python install --require-hashes --only-binary=:all: --no-deps \
    --requirement shell/search-requirements.txt
/usr/bin/python3 -m pip --python .local/venv/bin/python freeze > .local/python-packages.txt
rustc --version
pkg-config --modversion wayland-server xkbcommon egl glesv2
.local/venv/bin/python -c 'from PySide6.QtCore import qVersion; print("Qt", qVersion())'
/usr/bin/python3 scripts/bootstrap-preview.py
/usr/bin/python3 scripts/bootstrap-portal.py
if [[ ${1:-} != --dev-preview ]]; then
    # The headless preview needs the D-Bus bindings, but never launches the Portal frontend.
    /usr/bin/python3 scripts/portal_frontend.py
    /usr/bin/python3 scripts/portal_sandbox.py
fi
scripts/bootstrap-qt-wayland.sh
/usr/bin/python3 scripts/bootstrap-smithay.py
scripts/bootstrap-terminal.sh
