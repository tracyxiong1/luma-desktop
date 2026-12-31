#!/usr/bin/env bash
# Assemble the headless session used here. The optional Portal frontend is not started.
set -euo pipefail
source scripts/env.sh
python3 .github/ci/prepare-debs.py desktop
scripts/bootstrap-vte-terminal.sh
python scripts/bootstrap-smithay.py
python scripts/bootstrap-portal.py
python scripts/bootstrap-preview.py
python scripts/bootstrap-fonts.py
/usr/bin/python3 scripts/launcher_pinyin.py
/usr/bin/python3 scripts/qt_runtime.py
/usr/bin/python3 scripts/build_native_helpers.py files-placement
scripts/build-session-lock.sh
# Match the launcher's private library path for the linker and the capture probe.
remote_lib="$PWD/.local/remote/usr/lib/x86_64-linux-gnu"
LD_LIBRARY_PATH="$remote_lib" /usr/bin/python3 scripts/build-headless-capture.py --check-scroll-copy
LD_LIBRARY_PATH="$remote_lib" ldd .local/remote/headless-capture | grep -F "libjpeg.so.62 => $remote_lib/libjpeg.so.62 "
cargo build --release --locked --workspace
python -m compileall -q shell settings files
python -IB scripts/workspace_qml.py
