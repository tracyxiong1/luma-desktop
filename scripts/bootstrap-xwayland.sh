#!/usr/bin/env bash
# Build a protocol-compatible software XWayland without changing the host desktop.
set -euo pipefail
source "$(dirname "$0")/env.sh"
cd "$LUMA_ROOT"
/usr/bin/python3 -m pip --python .local/venv/bin/python install -r dependencies/build-tools.txt
mkdir -p .local/downloads .local/xwayland-debs .local/xwayland-sysroot
cp -a .local/sysroot/. .local/xwayland-sysroot/
(
    cd .local/xwayland-debs
    mapfile -t xwayland_packages < "$LUMA_ROOT/dependencies/xwayland-build-packages.txt"
    apt-get download "${xwayland_packages[@]}"
    sha256sum --check "$LUMA_ROOT/dependencies/xwayland-build-packages.sha256"
    while read -r checksum package; do
        dpkg-deb -x "$package" ../xwayland-sysroot
    done < "$LUMA_ROOT/dependencies/xwayland-build-packages.sha256"
)
(
    cd .local/downloads
    if [[ ! -f xorgproto-2024.1.tar.xz ]]; then
        curl -fsSL --retry 3 --retry-all-errors https://xorg.freedesktop.org/archive/individual/proto/xorgproto-2024.1.tar.xz -o xorgproto-2024.1.tar.xz
    fi
    if [[ ! -f xwayland-24.1.14.tar.xz ]]; then
        curl -fsSL --retry 3 --retry-all-errors https://www.x.org/releases/individual/xserver/xwayland-24.1.14.tar.xz -o xwayland-24.1.14.tar.xz
    fi
    sha256sum --check "$LUMA_ROOT/dependencies/xwayland-sources.sha256"
)
tar -xf .local/downloads/xorgproto-2024.1.tar.xz -C .local
tar -xf .local/downloads/xwayland-24.1.14.tar.xz -C .local
meson setup --reconfigure .local/xorgproto-build .local/xorgproto-2024.1 --prefix=/usr -Dlegacy=false
DESTDIR="$LUMA_ROOT/.local/xwayland-sysroot" meson install -C .local/xorgproto-build
export PKG_CONFIG_SYSROOT_DIR="$LUMA_ROOT/.local/xwayland-sysroot"
export PKG_CONFIG_PATH="$PKG_CONFIG_SYSROOT_DIR/usr/lib/x86_64-linux-gnu/pkgconfig:$PKG_CONFIG_SYSROOT_DIR/usr/share/pkgconfig"
export PATH="$PKG_CONFIG_SYSROOT_DIR/usr/bin:$PATH"
export LD_LIBRARY_PATH="$PKG_CONFIG_SYSROOT_DIR/usr/lib/x86_64-linux-gnu:$LD_LIBRARY_PATH"
meson setup --reconfigure --clearcache .local/xwayland-build .local/xwayland-24.1.14 \
    --prefix="$LUMA_ROOT/.local/xwayland" -Dglamor=false -Dglx=false -Ddri3=false -Ddrm=false \
    -Dxwayland_ei=false -Dxvfb=false -Dlibdecor=false -Dxselinux=false -Dsecure-rpc=false \
    -Dxdmcp=false -Ddocs=false -Ddevel-docs=false -Dxkb_dir=/usr/share/X11/xkb -Dxkb_bin_dir=/usr/bin \
    -Dc_args=-I"$PKG_CONFIG_SYSROOT_DIR/usr/include/libdrm"
meson compile -C .local/xwayland-build -j 8
meson install --no-rebuild -C .local/xwayland-build
.local/xwayland/bin/Xwayland -version
