#!/usr/bin/env bash
# The hosted job never needs a desktop, a display socket or browser credentials.
set -euo pipefail
cd "$(dirname "$0")/.."
export PYTHONDONTWRITEBYTECODE=1
case "$*" in
    --portable|--hosted)
        scanner=wayland-scanner
        ;;
    ""|--devbox)
        source scripts/env.sh
        export CARGO_NET_OFFLINE=true
        git diff --check "${LUMA_CI_BASE:-HEAD}"
        python scripts/check_changes.py "${LUMA_CI_BASE:-HEAD}"
        scanner=.local/sysroot/usr/bin/wayland-scanner
        (cd .local/debs && sha256sum --check --quiet ../../dependencies/native-packages.sha256)
        ;;
    *)
        echo 'usage: scripts/check-ci.sh [--portable | --devbox]' >&2
        exit 2
        ;;
esac

git rev-parse HEAD
sha256sum Cargo.lock rust-toolchain.toml dependencies/{smithay,smithay-client-toolkit,winit,portal}/source.json
rustc --version
python --version
node --version
python scripts/bootstrap-smithay.py --check
python scripts/bootstrap-portal.py --check
for protocol in protocols/*.xml; do
    echo "Checking $protocol"
    "$scanner" --strict server-header < "$protocol" > /dev/null
    "$scanner" --strict client-header < "$protocol" > /dev/null
done

cargo fmt --all --check
cargo clippy --locked --workspace --all-targets -- -D warnings
cargo build --locked --workspace
if [[ ${1:-} == --hosted ]]; then
    # Software EGL covers the pixel tests. Also exercise the Smithay compatibility probe.
    LIBGL_ALWAYS_SOFTWARE=1 cargo test --locked --workspace --all-targets -- --include-ignored
    python - <<'PY'
import unittest
suite = unittest.defaultTestLoader.discover('tests')
result = unittest.TextTestRunner(verbosity=2).run(suite)
if not result.wasSuccessful() or result.skipped:
    raise SystemExit('Hosted Python checks must pass without skips')
PY
else
    cargo test --locked --workspace --all-targets
    python -m unittest discover -s tests -v
fi
node --test tests/*.mjs

if [[ ${1:-} == --devbox ]]; then
    # Only on a trusted checkout with the project's isolated dependencies.
    # Keep generated links and browser state in each verifier's private directory.
    umask 077
    mkdir -p .local/verification
    (cd .local/remote-debs && sha256sum --check --quiet ../../dependencies/remote-packages.sha256)
    LIBGL_ALWAYS_SOFTWARE=1 cargo test --locked -p luma-compositor --bin luma-compositor \
        -- --ignored --exact render::shadow::pixels::compare_window_shadows --nocapture
    scripts/build.sh --release --offline
    /usr/bin/python3 scripts/build-headless-capture.py --check-scroll-copy
    python scripts/verify-image-cache.py
    python scripts/verify-transport.py
    python scripts/verify-capture-channel.py --profile release
    python scripts/verify-headless.py --profile release
    python scripts/verify-x11-glx.py
    python scripts/verify-x11-ime.py --remote-input
    python scripts/verify-xwayland-restart.py --remote-input --case ime
    python scripts/verify-x11-startup.py --remote-input
    python scripts/verify-x11-replacement.py
    python scripts/verify-launch-token.py --remote-input
    python scripts/verify-gtk3-runtime.py
    python scripts/ci_desktop.py --suite smoke
    python scripts/verify-chromium-paste-menu.py --direct-desktop --headless-viewer --with-ime \
        --desktop-browser google-chrome.desktop /opt/google/chrome/chrome --shortcut-smoke
    python scripts/verify-viewer-selection.py --headless-viewer chromium --scale 2 \
        --chrome /opt/google/chrome/chrome --find-copy --with-ime
    python scripts/verify-chrome-text-roundtrip.py --headless --remote-input --with-ime
    python scripts/verify-switcher-ime.py
    python scripts/verify-desktop-handoff.py --cycles 1
    python scripts/verify-viewer-tools.py
    python scripts/verify-codex-collaboration.py
    python scripts/verify-agent-desktop.py
    python scripts/verify-viewer-selection.py --profile release --scale 2
    python scripts/verify-files.py --profile release --remote-input --list-navigation
    python scripts/verify-preview-recovery.py
fi
