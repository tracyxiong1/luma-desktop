#!/usr/bin/env bash
set -euo pipefail
source "$(dirname "$0")/env.sh"
cd "$LUMA_ROOT"
/usr/bin/python3 scripts/launcher_pinyin.py
/usr/bin/python3 scripts/bootstrap-smithay.py
/usr/bin/python3 scripts/bootstrap-fonts.py
/usr/bin/python3 scripts/bootstrap-preview.py --check
/usr/bin/python3 scripts/bootstrap-portal.py --check
if [[ -n ${LUMA_RELEASE_PORTAL_VERSION:-} ]]; then
    /usr/bin/python3 scripts/portal_frontend.py --check --upstream-version "$LUMA_RELEASE_PORTAL_VERSION"
else
    /usr/bin/python3 scripts/portal_frontend.py
fi
/usr/bin/python3 scripts/portal_sandbox.py --check
if [[ -n ${LUMA_RELEASE_CARGO_CACHE:-} ]]; then
    /usr/bin/python3 -B scripts/build_release_cargo.py --cache "$LUMA_RELEASE_CARGO_CACHE" "$@"
else
    /usr/bin/python3 -B scripts/build_native_helpers.py files-placement
    scripts/build-session-lock.sh
    cargo build --locked "$@"
fi
/usr/bin/python3 scripts/qt_runtime.py
python -m compileall -q shell settings files
case " $* " in
    *' --release '*|*' -r '*|*' --profile release '*|*' --profile=release '*)
        python -IB scripts/workspace_qml.py ;;
esac
