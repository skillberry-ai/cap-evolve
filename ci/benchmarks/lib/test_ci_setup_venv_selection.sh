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

# Run in a subshell so a declaration the script rejects can `exit 1` without ending the test.
pick_venv() {
  local BENCH="$1" CACHE="$2" REPO="$3"
  ( eval "$venv_src"; printf '%s' "$VENV" )
}

CACHE=/stub/cache

# Every leg either benchmarks.yml or integration-tests.yml can pass as <bench>.
for bench in tau2 tau2_harness swebench skillsbench spreadsheetbench rfe-creator; do
  check "no ci_venv declared for $bench -> the shared venv" \
    "$(pick_venv "$bench" "$CACHE" "$REPO")" "$CACHE/venv"
done

check "tau2_sierra declares its own venv" \
  "$(pick_venv tau2_sierra "$CACHE" "$REPO")" "$CACHE/venv-tau2-sierra"
check "tau2_sierra_blackbox shares tau2_sierra's venv (same checkout, comparable arms)" \
  "$(pick_venv tau2_sierra_blackbox "$CACHE" "$REPO")" "$CACHE/venv-tau2-sierra"
check "appworld nests its venv inside its own cache dir" \
  "$(pick_venv appworld "$CACHE" "$REPO")" "$CACHE/appworld/venv-aw"

# The two tau2-sierra arms are measured against each other, not against plain tau2 (see
# ci/benchmarks/README.md, "The two tau2-airline delivery arms"); they must share the exact
# same venv, so their declarations must agree even as plain text.
direct="$(cat "$REPO/ci/benchmarks/tau2_sierra/ci_venv")"
blackbox="$(cat "$REPO/ci/benchmarks/tau2_sierra_blackbox/ci_venv")"
check "tau2_sierra and tau2_sierra_blackbox ci_venv files agree" "$blackbox" "$direct"

# A declared value must not be able to put the venv outside $CACHE, nor inject shell-special
# characters — it lands straight in a path on the self-hosted runner.
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
declare_bad() {  # declare_bad <name> <ci_venv content>
  mkdir -p "$WORK/ci/benchmarks/$1"
  printf '%s' "$2" > "$WORK/ci/benchmarks/$1/ci_venv"
}
assert_rejected() {  # assert_rejected <desc> <bench>
  local desc="$1" bench="$2" out rc
  out="$(pick_venv "$bench" "$CACHE" "$WORK" 2>&1)"; rc=$?
  if [ "$rc" = 0 ]; then
    echo "FAIL: $desc — expected rejection (::error:: + exit 1), got VENV='$out'"
    fail=1
  else
    echo "ok: $desc (rejected: ${out##*::error:: })"
  fi
}

declare_bad dotdot ".."
assert_rejected "bare '..' is rejected" dotdot
declare_bad traversal "../../somewhere"
assert_rejected "'../../somewhere' traversal is rejected" traversal
declare_bad absolute "/etc/passwd"
assert_rejected "an absolute path is rejected" absolute
declare_bad spaced "venv foo"
assert_rejected "a value with a space is rejected" spaced
declare_bad semicolon "venv;rm -rf /"
assert_rejected "a value with a semicolon is rejected" semicolon

exit "$fail"
