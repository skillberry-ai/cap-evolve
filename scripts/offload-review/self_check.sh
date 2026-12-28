#!/usr/bin/env bash
# Smoke test for offload-review.sh and its backends — no network, no real PR.
# Run from anywhere inside the repo: scripts/offload-review/self_check.sh
set -euo pipefail
root=$(git rev-parse --show-toplevel)
cd "$root"
fail=0

check() { # <name> <expected-rc> <cmd...>
  local name=$1 want=$2 rc=0
  shift 2
  "$@" >/tmp/offload-review-selfcheck.out 2>&1 || rc=$?
  if [ "$rc" != "$want" ]; then
    echo "FAIL $name: expected exit $want, got $rc" >&2
    cat /tmp/offload-review-selfcheck.out >&2
    fail=1
  else
    echo "ok   $name"
  fi
}

# No PR argument -> usage error, exit 1.
check "no args" 1 scripts/offload-review.sh

# A bad backend name must be rejected before it ever runs anything.
check "bad backend name" 1 scripts/offload-review.sh 1 --backend '../evil'

# Every shipped backend must define the three required functions.
for b in scripts/offload-review/backends/*.sh; do
  name=$(basename "$b" .sh)
  (
    # shellcheck source=/dev/null
    . "$b"
    for fn in backend_label backend_has_session backend_run; do
      declare -F "$fn" >/dev/null || { echo "backend $name missing $fn" >&2; exit 1; }
    done
  ) && echo "ok   backend $name defines the required functions" \
    || { echo "FAIL backend $name" >&2; fail=1; }
done

# publish-evidence.sh must reject bad input before it touches git or the network.
check "publish-evidence no args" 1 scripts/offload-review/publish-evidence.sh
check "publish-evidence bad target" 1 scripts/offload-review/publish-evidence.sh '../x' 1 README.md
check "publish-evidence bad reviewer" 1 scripts/offload-review/publish-evidence.sh pr1 3 README.md
check "publish-evidence missing file" 1 scripts/offload-review/publish-evidence.sh pr1 1 /nonexistent.png
check "publish-evidence refuses a non-evidence type" 1 scripts/offload-review/publish-evidence.sh pr1 1 scripts/offload-review.sh
ln -sf "$root/README.md" /tmp/offload-review-selfcheck-link.png
check "publish-evidence refuses a symlink" 1 scripts/offload-review/publish-evidence.sh pr1 1 /tmp/offload-review-selfcheck-link.png
rm -f /tmp/offload-review-selfcheck-link.png
# The name filter must work on GNU tr too: a reverse range there exits 1.
[ "$(printf 'a b-c.png' | tr -c 'A-Za-z0-9._\n-' '_')" = a_b-c.png ] && echo "ok   evidence name filter" \
  || { echo "FAIL evidence name filter" >&2; fail=1; }

bash -n scripts/offload-review.sh && echo "ok   offload-review.sh parses" \
  || { echo "FAIL offload-review.sh syntax" >&2; fail=1; }
for b in scripts/offload-review/publish-evidence.sh scripts/offload-review/backends/*.sh; do
  bash -n "$b" && echo "ok   $(basename "$b") parses" \
    || { echo "FAIL $(basename "$b") syntax" >&2; fail=1; }
done

rm -f /tmp/offload-review-selfcheck.out
exit "$fail"
