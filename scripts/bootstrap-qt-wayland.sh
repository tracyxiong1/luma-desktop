#!/usr/bin/env bash
# Rebuild only Qt Wayland Client; leave the PySide wheel and host Qt untouched.
set -euo pipefail
source "$(dirname "$0")/env.sh"
cd "$LUMA_ROOT"
mkdir -p .local/qt-wayland-builds
qt_work_dir="$(mktemp -d "$LUMA_ROOT/.local/qt-wayland-builds/build-$(date +%Y%m%d-%H%M%S)-XXXXXX")"
exec > >(tee "$qt_work_dir/build.log") 2>&1
trap 'qt_build_status=$?; printf "%s\n" "$qt_build_status" > "$qt_work_dir/exit-code"' EXIT
printf 'Qt build directory: %s\n' "$qt_work_dir"
/usr/bin/python3 scripts/qt_runtime.py --check-lock > "$qt_work_dir/source-lock.json"
set -x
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
export CC=/usr/bin/cc CXX=/usr/bin/c++
.local/qt-build-tools/usr/bin/bsdtar -xf .local/downloads/qtbase-6.11.3-sdk.7z -C .local/qt-sdk
tar -xf .local/downloads/qtbase-everywhere-src-6.11.3.tar.xz -C "$qt_work_dir"
qt_source_dir="$qt_work_dir/qtbase-everywhere-src-6.11.3"
/usr/bin/python3 scripts/qt_runtime.py --patches > "$qt_work_dir/patches.txt"
while IFS= read -r qt_patch; do
    patch --batch --fuzz=0 -p1 -d "$qt_source_dir" < "$qt_patch"
done < "$qt_work_dir/patches.txt"
cmp protocols/luma-shell-input-v1.xml "$qt_source_dir/src/plugins/platforms/wayland/luma-shell-input-v1.xml"
/usr/bin/python3 scripts/qt_runtime.py --begin-build "$qt_source_dir" --build-record "$qt_work_dir/build-inputs.json"
.local/qt-build-tools/usr/bin/cmake -S dependencies/qt-wayland -B "$qt_work_dir/build" -G Ninja \
    -DCMAKE_PREFIX_PATH="$LUMA_ROOT/.local/qt-sdk;$LUMA_ROOT/.local/sysroot/usr;$LUMA_ROOT/.local/qt-build-tools/usr" \
    -DCMAKE_INSTALL_PREFIX="$qt_work_dir/runtime" -DCMAKE_BUILD_TYPE=Release \
    -DQT_BUILD_TESTS=OFF -DQT_BUILD_EXAMPLES=OFF -DQT_BUILD_DOCS=OFF -DQT_GENERATE_SBOM=OFF \
    -DOpenGL_GL_PREFERENCE=LEGACY \
    -DOPENGL_gl_LIBRARY="$LUMA_ROOT/.local/qt-build-tools/usr/lib/x86_64-linux-gnu/libGL.so.1" \
    -DOPENGL_glx_LIBRARY="$LUMA_ROOT/.local/qt-build-tools/usr/lib/x86_64-linux-gnu/libGLX.so.0" \
    -DLUMA_QT_RUNTIME_LIBS="$qt_runtime_libs" \
    -DLUMA_QT_SOURCE_DIR="$qt_source_dir"
ninja -C "$qt_work_dir/build" -j 6 WaylandClient
.local/qt-build-tools/usr/bin/cmake --install "$qt_work_dir/build" --component LumaRuntime
mkdir -p "$qt_work_dir/runtime/licenses"
cp -a "$qt_source_dir/LICENSES/." "$qt_work_dir/runtime/licenses/"
/usr/bin/python3 scripts/qt_runtime.py --seal --source-dir "$qt_source_dir" \
    --build-record "$qt_work_dir/build-inputs.json" --prefix "$qt_work_dir/runtime"
/usr/bin/python3 scripts/qt_runtime.py --activate-prefix "$qt_work_dir/runtime"
/usr/bin/python3 scripts/qt_runtime.py
