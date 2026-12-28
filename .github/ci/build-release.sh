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
/usr/bin/python3 scripts/build-headless-capture.py --check-scroll-copy
cargo build --release --locked --workspace
python -m compileall -q shell settings files
