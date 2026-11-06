#!/usr/bin/env bash
# Rebuild only Qt Wayland Client; leave the PySide wheel and host Qt untouched.
set -euo pipefail
source "$(dirname "$0")/env.sh"
cd "$LUMA_ROOT"
/usr/bin/python3 -m pip --python .local/venv/bin/python install -r dependencies/build-tools.txt
mkdir -p .local/downloads .local/qt-build-debs .local/qt-build-tools .local/qt-sdk
(
    cd .local/qt-build-debs
    mapfile -t qt_packages < "$LUMA_ROOT/dependencies/qt-build-packages.txt"
    apt-get download "${qt_packages[@]}"
    sha256sum --check "$LUMA_ROOT/dependencies/qt-build-packages.sha256"
    while read -r checksum package; do
        dpkg-deb -x "$package" ../qt-build-tools
    done < "$LUMA_ROOT/dependencies/qt-build-packages.sha256"
)
(
    cd .local/downloads
    if [[ ! -f qtbase-everywhere-src-6.11.3.tar.xz ]]; then
        curl -fsSL --retry 3 --retry-all-errors \
            https://download.qt.io/official_releases/qt/6.11/6.11.3/submodules/qtbase-everywhere-src-6.11.3.tar.xz \
            -o qtbase-everywhere-src-6.11.3.tar.xz.part
        mv qtbase-everywhere-src-6.11.3.tar.xz.part qtbase-everywhere-src-6.11.3.tar.xz
    fi
    if [[ ! -f qtbase-6.11.3-sdk.7z ]]; then
        curl -fsSL --retry 3 --retry-all-errors \
            https://download.qt.io/online/qtsdkrepository/linux_x64/desktop/qt6_6113/qt6_6113/qt.qt6.6113.linux_gcc_64/6.11.3-0-202610220312qtbase-Linux-RHEL_9_6-GCC-Linux-RHEL_9_6-X86_64.7z \
            -o qtbase-6.11.3-sdk.7z.part
        mv qtbase-6.11.3-sdk.7z.part qtbase-6.11.3-sdk.7z
    fi
    sha256sum --check "$LUMA_ROOT/dependencies/qt-wayland-sources.sha256"
)
qt_runtime_libs="$(/usr/bin/python3 scripts/qt_runtime.py --libraries)"
export LD_LIBRARY_PATH="$LUMA_ROOT/.local/qt-build-tools/usr/lib/x86_64-linux-gnu:$qt_runtime_libs:$LD_LIBRARY_PATH"
export PATH="$LUMA_ROOT/.local/sysroot/usr/bin:$PATH"
.local/qt-build-tools/usr/bin/bsdtar -xf .local/downloads/qtbase-6.11.3-sdk.7z -C .local/qt-sdk
tar -xf .local/downloads/qtbase-everywhere-src-6.11.3.tar.xz -C .local
patch --batch --fuzz=0 -p1 -d .local/qtbase-everywhere-src-6.11.3 \
    < dependencies/qt-wayland/0001-order-native-keys-before-ime.patch
patch --batch --fuzz=0 -p1 -d .local/qtbase-everywhere-src-6.11.3 \
    < dependencies/qt-wayland/0002-order-text-input-focus-activation.patch
patch --batch --fuzz=0 -p1 -d .local/qtbase-everywhere-src-6.11.3 \
    < dependencies/qt-wayland/0003-order-pointer-after-focus-activation.patch
.local/qt-build-tools/usr/bin/cmake -S dependencies/qt-wayland -B .local/qt-wayland-final-build -G Ninja \
    -DCMAKE_PREFIX_PATH="$LUMA_ROOT/.local/qt-sdk;$LUMA_ROOT/.local/sysroot/usr;$LUMA_ROOT/.local/qt-build-tools/usr" \
    -DCMAKE_INSTALL_PREFIX="$LUMA_ROOT/.local/qt-wayland" -DCMAKE_BUILD_TYPE=Release \
    -DQT_BUILD_TESTS=OFF -DQT_BUILD_EXAMPLES=OFF -DQT_BUILD_DOCS=OFF -DQT_GENERATE_SBOM=OFF \
    -DOpenGL_GL_PREFERENCE=LEGACY \
    -DOPENGL_gl_LIBRARY="$LUMA_ROOT/.local/qt-build-tools/usr/lib/x86_64-linux-gnu/libGL.so.1" \
    -DOPENGL_glx_LIBRARY="$LUMA_ROOT/.local/qt-build-tools/usr/lib/x86_64-linux-gnu/libGLX.so.0" \
    -DLUMA_QT_RUNTIME_LIBS="$qt_runtime_libs" \
    -DLUMA_QT_SOURCE_DIR="$LUMA_ROOT/.local/qtbase-everywhere-src-6.11.3"
ninja -C .local/qt-wayland-final-build -j 6 WaylandClient
.local/qt-build-tools/usr/bin/cmake --install .local/qt-wayland-final-build --component LumaRuntime
mkdir -p .local/qt-wayland/licenses
cp -a .local/qtbase-everywhere-src-6.11.3/LICENSES/. .local/qt-wayland/licenses/
/usr/bin/python3 scripts/qt_runtime.py --seal
/usr/bin/python3 scripts/qt_runtime.py
