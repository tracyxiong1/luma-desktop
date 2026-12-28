#!/usr/bin/env bash
# Run inside a disposable Bookworm container so Qt sees the supported GCC and sysroot.
set -euo pipefail
apt-get update -qq
apt-get install -y -qq --no-install-recommends build-essential ca-certificates curl patch \
    pkg-config python3-venv python3-pip libuv1 libxml2 libglib2.0-0 libdbus-1-3 \
    libgl1 libxkbcommon0 libwayland-client0 libwayland-cursor0 libegl1 libxcb1 libfontconfig1 libx11-6 libx11-xcb1 libxext6 libsm6 libice6
mkdir /build
cd /build
cp -a /source/{scripts,dependencies,shell,protocols,.github} .
mkdir -p .local
python3 -m venv .local/venv
.local/venv/bin/python -m pip install --only-binary=:all: -r shell/requirements.txt
python3 .github/ci/prepare-debs.py qt
LUMA_QT_BUILD_JOBS=4 scripts/bootstrap-qt-wayland.sh
cp -a .local/qt-wayland/. /out/
chmod -R a+rX /out
