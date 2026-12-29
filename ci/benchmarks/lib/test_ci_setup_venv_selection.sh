#!/usr/bin/env bash
# Plain-assertion bash test for ci_setup.sh's venv selection (#514): which venv a benchmark
# uses must come from that benchmark's own ci/benchmarks/<bench>/ci_venv declaration, not from
# a per-name branch hardcoded in the shared setup script. Mirrors test_ci_setup_probe_model.sh's
# style of extracting the real logic out of the live file rather than hand-copying it.
set -uo pipefail
LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$LIB_DIR/../../.." && pwd)"

fail=0
check() {
  local desc="$1" got="$2" want="$3"
  if [ "$got" != "$want" ]; then
    echo "FAIL: $desc — got '$got', want '$want'"
    fail=1
  else
    echo "ok: $desc"
  fi
}

# Extract ci_setup.sh's VENV selection (the VENV_DECL/if/else block) so the test runs the real
# shipped code, not a hand-copied duplicate. Stops at the FIRST "fi" (the VENV if/else).
venv_src="$(awk '/^VENV_DECL=/,/^fi$/{print; if ($0 == "fi") exit}' "$LIB_DIR/ci_setup.sh")"
[ -n "$venv_src" ] || { echo "FAIL: could not extract the VENV selection block from ci_setup.sh"; exit 1; }

pick_venv() {
  local BENCH="$1" CACHE="$2"
  eval "$venv_src"
  printf '%s' "$VENV"
}

CACHE=/stub/cache

# Every leg either benchmarks.yml or integration-tests.yml can pass as <bench>.
for bench in tau2 tau2_harness swebench skillsbench spreadsheetbench rfe-creator; do
  check "no ci_venv declared for $bench -> the shared venv" \
    "$(pick_venv "$bench" "$CACHE")" "$CACHE/venv"
done

check "tau2_sierra declares its own venv" \
  "$(pick_venv tau2_sierra "$CACHE")" "$CACHE/venv-tau2-sierra"
check "tau2_sierra_blackbox shares tau2_sierra's venv (same checkout, comparable arms)" \
  "$(pick_venv tau2_sierra_blackbox "$CACHE")" "$CACHE/venv-tau2-sierra"
check "appworld nests its venv inside its own cache dir" \
  "$(pick_venv appworld "$CACHE")" "$CACHE/appworld/venv-aw"

# The two tau2-sierra arms are measured against each other, not against plain tau2 (see
# ci/benchmarks/README.md, "The two tau2-airline delivery arms"); they must share the exact
# same venv, so their declarations must agree even as plain text.
direct="$(cat "$REPO/ci/benchmarks/tau2_sierra/ci_venv")"
blackbox="$(cat "$REPO/ci/benchmarks/tau2_sierra_blackbox/ci_venv")"
check "tau2_sierra and tau2_sierra_blackbox ci_venv files agree" "$blackbox" "$direct"

exit "$fail"
