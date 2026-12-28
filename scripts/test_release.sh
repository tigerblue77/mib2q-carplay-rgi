#!/usr/bin/env bash
# Full pre-release verification gate for mhi2-carplay:
#   1. All host test groups via scripts/test_all.sh, ASan + UBSan and fuzzing included
#   2. MU1316 QEMU headless UI smoke test
# A test that is skipped fails the gate, unless scripts/known_skips.txt lists it.
#
# Usage:
#   ./scripts/test_release.sh --installer build/install_*.zip
# Without --installer (no QEMU) or with --fast (no libFuzzer), it runs the rest and then
# reports the gate as incomplete.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

FAST_ARG=()
INSTALLER=""

while [ "$#" -gt 0 ]; do
    case "$1" in
        --fast)
            FAST_ARG=(--fast)
            ;;
        --installer)
            shift
            INSTALLER="${1:?--installer requires a ZIP path}"
            ;;
        -h|--help)
            echo "Usage: $0 [--fast] [--installer <install.zip>]"
            exit 0
            ;;
        *)
            echo "error: unknown option '$1'" >&2
            exit 2
            ;;
    esac
    shift
done

# A release run must exercise the stock files, even on a clean checkout.
export CARPLAY_REQUIRE_FIRMWARE_TESTS=1
export CARPLAY_UNPACKED_ROOT="${CARPLAY_UNPACKED_ROOT:-$ROOT/../../Tools/mhi2q-qemu/out/unpacked}"
for fw in MHI2Q_US_AUG22_P5087_MU1316 MHI2Q_ER_AUG22_P5092_MU1329 MHI2Q_CN_AUG22_K1004_MU1003_4M0906961EG; do
    if [ ! -d "$CARPLAY_UNPACKED_ROOT/$fw" ]; then
        echo "Missing $fw under CARPLAY_UNPACKED_ROOT=$CARPLAY_UNPACKED_ROOT" >&2
        exit 1
    fi
done
[ -f build/release/install/mod/custom.sh ] || { echo "Run make build before test-release" >&2; exit 1; }

echo "=== [release 1/2] Unified host test suite ==="
./scripts/test_all.sh --no-skip ${FAST_ARG[@]+"${FAST_ARG[@]}"}

if [ -n "$INSTALLER" ]; then
    echo "=== [release 2/2] MU1316 QEMU headless ui-e2e ==="
    ./tests/carplay_lab/mhi2q/lab.sh ui-e2e --installer "$INSTALLER"
else
    echo "=== [release 2/2] MU1316 QEMU ui-e2e skipped (pass --installer <zip> to enable) ==="
fi

# A part that was left out must not look like a pass.
if [ "${#FAST_ARG[@]}" -ne 0 ] || [ -z "$INSTALLER" ]; then
    echo "=== RELEASE GATE INCOMPLETE: run it without --fast and with --installer ===" >&2
    exit 1
fi
echo "=== RELEASE GATE PASSED ==="
