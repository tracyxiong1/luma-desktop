#!/usr/bin/env bash
# Rebuild project Gui, WaylandClient and xdg-shell plugin; keep wheel/host Qt intact.
set -euo pipefail
source "$(dirname "$0")/env.sh"
cd "$LUMA_ROOT"
qt_activate=1
if [[ "${1:-}" == --no-activate && $# == 1 ]]; then
    qt_activate=0
elif [[ $# != 0 ]]; then
    printf 'Usage: %s [--no-activate]\n' "$0" >&2
    exit 2
fi
mkdir -p .local/qt-wayland-builds
qt_work_dir="$(mktemp -d "$LUMA_ROOT/.local/qt-wayland-builds/build-$(date +%Y%m%d-%H%M%S)-XXXXXX")"
exec > >(tee "$qt_work_dir/build.log") 2>&1
trap 'qt_build_status=$?; printf "%s\n" "$qt_build_status" > "$qt_work_dir/exit-code"' EXIT
printf 'Qt build directory: %s\n' "$qt_work_dir"
/usr/bin/python3 scripts/qt_runtime.py --check-lock > "$qt_work_dir/source-lock.json"
set -x
/usr/bin/python3 -m pip --python .local/venv/bin/python install -r dependencies/build-tools.txt
mkdir -p .local/downloads .local/qt-build-debs .local/qt-gui-build-debs .local/debs
mkdir -p "$qt_work_dir/tools" "$qt_work_dir/sysroot" "$qt_work_dir/sdk"
qt_unpack_packages() {
    local qt_cache_dir="$1" qt_lock_base="$2" qt_destination="$3"
    (
        cd "$qt_cache_dir"
        mapfile -t qt_packages < "$LUMA_ROOT/$qt_lock_base.txt"
        if ! sha256sum --check --status "$LUMA_ROOT/$qt_lock_base.sha256"; then
            apt-get download "${qt_packages[@]}"
        fi
        sha256sum --check "$LUMA_ROOT/$qt_lock_base.sha256"
        while read -r checksum package; do
            dpkg-deb -x "$package" "$qt_destination"
        done < "$LUMA_ROOT/$qt_lock_base.sha256"
    )
}
qt_unpack_packages .local/qt-build-debs dependencies/qt-build-packages "$qt_work_dir/tools"
qt_unpack_packages .local/debs dependencies/native-packages "$qt_work_dir/sysroot"
qt_unpack_packages .local/qt-gui-build-debs dependencies/qt-gui-build-packages "$qt_work_dir/sysroot"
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
    if [[ ! -f Vulkan-Headers-v1.4.309.tar.gz ]]; then
        curl -fsSL --retry 3 --retry-all-errors \
            https://codeload.github.com/KhronosGroup/Vulkan-Headers/tar.gz/952f776f6573aafbb62ea717d871cd1d6816c387 \
            -o Vulkan-Headers-v1.4.309.tar.gz.part
        mv Vulkan-Headers-v1.4.309.tar.gz.part Vulkan-Headers-v1.4.309.tar.gz
    fi
    sha256sum --check "$LUMA_ROOT/dependencies/qt-wayland-sources.sha256"
)
qt_runtime_libs="$(/usr/bin/python3 scripts/qt_runtime.py --libraries)"
export LD_LIBRARY_PATH="$qt_work_dir/tools/usr/lib/x86_64-linux-gnu:$qt_work_dir/sysroot/usr/lib/x86_64-linux-gnu:$qt_runtime_libs"
export LIBRARY_PATH="$qt_work_dir/sysroot/usr/lib/x86_64-linux-gnu:$qt_work_dir/tools/usr/lib/x86_64-linux-gnu"
export PATH="$qt_work_dir/sysroot/usr/bin:$PATH"
export PKG_CONFIG_SYSROOT_DIR="$qt_work_dir/sysroot"
export PKG_CONFIG_PATH="$qt_work_dir/sysroot/usr/lib/x86_64-linux-gnu/pkgconfig"
export PKG_CONFIG_LIBDIR="$PKG_CONFIG_PATH:$qt_work_dir/tools/usr/lib/x86_64-linux-gnu/pkgconfig"
unset CPATH C_INCLUDE_PATH CPLUS_INCLUDE_PATH OBJC_INCLUDE_PATH CFLAGS CXXFLAGS CPPFLAGS LDFLAGS
export CC=/usr/bin/cc CXX=/usr/bin/c++
"$qt_work_dir/tools/usr/bin/bsdtar" -xf .local/downloads/qtbase-6.11.3-sdk.7z -C "$qt_work_dir/sdk"
tar -xf .local/downloads/qtbase-everywhere-src-6.11.3.tar.xz -C "$qt_work_dir"
mkdir "$qt_work_dir/vulkan-headers"
tar -xf .local/downloads/Vulkan-Headers-v1.4.309.tar.gz --strip-components=1 -C "$qt_work_dir/vulkan-headers"
qt_source_dir="$qt_work_dir/qtbase-everywhere-src-6.11.3"
/usr/bin/python3 scripts/qt_runtime.py --patches > "$qt_work_dir/patches.txt"
while IFS= read -r qt_patch; do
    patch --batch --fuzz=0 -p1 -d "$qt_source_dir" < "$qt_patch"
done < "$qt_work_dir/patches.txt"
cmp protocols/luma-shell-input-v1.xml "$qt_source_dir/src/plugins/platforms/wayland/luma-shell-input-v1.xml"
/usr/bin/python3 scripts/qt_runtime.py --begin-build "$qt_source_dir" --build-record "$qt_work_dir/build-inputs.json"
"$qt_work_dir/tools/usr/bin/cmake" -S dependencies/qt-wayland -B "$qt_work_dir/build" -G Ninja \
    -DCMAKE_PREFIX_PATH="$qt_work_dir/sdk;$qt_work_dir/sysroot/usr;$qt_work_dir/tools/usr" \
    -DCMAKE_INSTALL_PREFIX="$qt_work_dir/runtime" -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_EXPORT_COMPILE_COMMANDS=ON \
    -DQT_BUILD_TESTS=OFF -DQT_BUILD_EXAMPLES=OFF -DQT_BUILD_DOCS=OFF -DQT_GENERATE_SBOM=OFF \
    -DVulkan_INCLUDE_DIR="$qt_work_dir/vulkan-headers/include" \
    -DX11_X11_LIB="$qt_work_dir/sysroot/usr/lib/x86_64-linux-gnu/libX11.so" \
    -DOpenGL_GL_PREFERENCE=LEGACY \
    -DOPENGL_gl_LIBRARY="$qt_work_dir/tools/usr/lib/x86_64-linux-gnu/libGL.so.1" \
    -DOPENGL_glx_LIBRARY="$qt_work_dir/tools/usr/lib/x86_64-linux-gnu/libGLX.so.0" \
    -DLUMA_QT_RUNTIME_LIBS="$qt_runtime_libs" -DLUMA_QT_SDK="$qt_work_dir/sdk" \
    -DLUMA_QT_SOURCE_DIR="$qt_source_dir"
qt_jobs="${LUMA_QT_BUILD_JOBS:-6}"
if [[ ! "$qt_jobs" =~ ^[1-9][0-9]*$ ]]; then
    printf 'LUMA_QT_BUILD_JOBS must be a positive integer\n' >&2
    exit 2
fi
ninja -C "$qt_work_dir/build" -j "$qt_jobs" Gui WaylandClient QWaylandXdgShellIntegrationPlugin
"$qt_work_dir/tools/usr/bin/cmake" --install "$qt_work_dir/build" --component LumaRuntime
bash scripts/build-gui-notify.sh "$qt_work_dir/sdk" "$qt_runtime_libs" "$qt_work_dir/runtime/lib"
mkdir -p "$qt_work_dir/runtime/licenses"
cp -a "$qt_source_dir/LICENSES/." "$qt_work_dir/runtime/licenses/"
cp "$qt_work_dir/vulkan-headers/LICENSE.md" "$qt_work_dir/runtime/licenses/Vulkan-Headers-LICENSE.md"
/usr/bin/python3 scripts/qt_runtime.py --seal --source-dir "$qt_source_dir" \
    --build-record "$qt_work_dir/build-inputs.json" --prefix "$qt_work_dir/runtime"
if [[ "$qt_activate" == 1 ]]; then
    /usr/bin/python3 scripts/qt_runtime.py --activate-prefix "$qt_work_dir/runtime"
    /usr/bin/python3 scripts/qt_runtime.py
else
    printf 'Candidate Qt runtime (not activated): %s\n' "$qt_work_dir/runtime"
fi
