#!/usr/bin/env bash
# Executed as an ordinary user inside the Bookworm build container.
set -euo pipefail
export PATH="/opt/rust/bin:$PATH:/usr/games"
python3 -m venv .local/venv
source .local/venv/bin/activate
python -m pip install --only-binary=:all: -r shell/requirements.txt -r dependencies/remote-test-requirements.txt
python -m pip install --require-hashes --only-binary=:all: --no-deps -r shell/search-requirements.txt
bash .github/ci/build-release.sh
python3 .github/ci/prepare-debs.py applications
scripts/bootstrap-fcitx-backports.sh
if [[ ! -x .local/xwayland/bin/Xwayland ]]; then
    scripts/bootstrap-xwayland.sh
fi
.local/xwayland/bin/Xwayland -version
mkdir -p .local/verification
