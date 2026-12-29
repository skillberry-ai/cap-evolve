#!/usr/bin/env bash
# Plain-assertion bash tests for bench_pins.sh's pin_checkout() — no test framework, no
# network, same style as the rest of ci/benchmarks/lib's test_*.sh. See issue #513.
#
# Uses a local bare repo as the "remote" so it needs no network and cannot drift with
# upstream. Covers: a fresh clone lands on the pin; a cache at a DIFFERENT commit (the old
# `tau2`/`skillsbench` hazard — frozen at whatever HEAD happened to be on first clone) gets
# moved to the pin; the override env var wins (the generalized BENCH_REF pattern); the
# resolved SHA is logged.
set -uo pipefail
LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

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

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# ---- build a local "upstream" with two commits -------------------------------------------
UP_WORK="$WORK/upstream-work"
UPSTREAM="$WORK/upstream.git"
git init -q "$UP_WORK"
git -C "$UP_WORK" config user.email t@example.com
git -C "$UP_WORK" config user.name t
echo one > "$UP_WORK/f"
git -C "$UP_WORK" add f
git -C "$UP_WORK" commit -q -m one
OLD_SHA="$(git -C "$UP_WORK" rev-parse HEAD)"
echo two > "$UP_WORK/f"
git -C "$UP_WORK" commit -q -am two
NEW_SHA="$(git -C "$UP_WORK" rev-parse HEAD)"
git clone -q --bare "$UP_WORK" "$UPSTREAM" >/dev/null

# shellcheck source=ci/benchmarks/lib/bench_pins.sh
. "$LIB_DIR/bench_pins.sh"

# ---- a fresh clone lands exactly on the pin ------------------------------------------------
DIR1="$WORK/fresh"
out="$(pin_checkout "$DIR1" "$UPSTREAM" "$OLD_SHA" testbench 2>&1)"
check "fresh clone: checked out at the pin" "$(git -C "$DIR1" rev-parse HEAD)" "$OLD_SHA"
case "$out" in
  *"testbench @ $OLD_SHA"*) echo "ok: fresh clone logs the resolved SHA" ;;
  *) echo "FAIL: fresh clone did not log the resolved SHA: $out"; fail=1 ;;
esac

# ---- a cache at a DIFFERENT commit gets moved to the pin -----------------------------------
# This is the old tau2/skillsbench hazard: `[ -d .git ] || git clone ...` never looked again,
# so a cache already on OLD_SHA stayed there forever even once the pin moved to NEW_SHA.
DIR2="$WORK/stale"
pin_checkout "$DIR2" "$UPSTREAM" "$OLD_SHA" testbench >/dev/null 2>&1
check "stale-cache setup: starts at the old commit" "$(git -C "$DIR2" rev-parse HEAD)" "$OLD_SHA"
out="$(pin_checkout "$DIR2" "$UPSTREAM" "$NEW_SHA" testbench 2>&1)"
check "stale cache: moved to the new pin, not reset to upstream HEAD independently of it" \
  "$(git -C "$DIR2" rev-parse HEAD)" "$NEW_SHA"
case "$out" in
  *"testbench @ $NEW_SHA"*) echo "ok: moving a stale cache logs the new resolved SHA" ;;
  *) echo "FAIL: moving a stale cache did not log the new SHA: $out"; fail=1 ;;
esac

# ---- an override env var wins (generalized BENCH_REF pattern) -----------------------------
DIR3="$WORK/override"
( SKILLSBENCH_REF="$NEW_SHA"
  # shellcheck source=ci/benchmarks/lib/bench_pins.sh
  . "$LIB_DIR/bench_pins.sh"
  pin_checkout "$DIR3" "$UPSTREAM" "$SKILLSBENCH_REF" skillsbench >/dev/null 2>&1
)
check "override env var is honoured" "$(git -C "$DIR3" rev-parse HEAD)" "$NEW_SHA"

# ---- an already-correct checkout makes no network call ------------------------------------
DIR4="$WORK/already-pinned"
pin_checkout "$DIR4" "$UPSTREAM" "$OLD_SHA" testbench >/dev/null 2>&1
# Point origin at a bogus URL: a second call that still needs no fetch must not fail.
git -C "$DIR4" remote set-url origin "file:///nonexistent-$RANDOM"
if pin_checkout "$DIR4" "file:///nonexistent-$RANDOM" "$OLD_SHA" testbench >/dev/null 2>&1; then
  echo "ok: already-at-the-pin checkout needs no fetch (bogus URL doesn't matter)"
else
  echo "FAIL: pin_checkout re-fetched even though the cache was already at the pin"
  fail=1
fi

# ---- a bad ref fails loudly ------------------------------------------------------------
DIR5="$WORK/badref"
if pin_checkout "$DIR5" "$UPSTREAM" "0000000000000000000000000000000000000000" testbench >/tmp/bp_err.$$ 2>&1; then
  echo "FAIL: pin_checkout should have failed on a nonexistent commit"
  fail=1
else
  grep -q "::error::" /tmp/bp_err.$$ && echo "ok: a nonexistent pin fails with an ::error::" \
    || { echo "FAIL: no ::error:: on a nonexistent pin"; fail=1; }
fi
rm -f /tmp/bp_err.$$

# ---- a ref crafted as a git-fetch option must not run arbitrary commands ------------------
# `git fetch origin <ref>` treats a <ref> starting with "-" as an option of its own:
# --upload-pack=<cmd> makes git exec <cmd> as the remote helper. A *_REF override is
# attacker-reachable (e.g. a PR setting repo/workflow env), so pin_checkout must refuse this
# outright, not rely on "--" alone (which --upload-pack, parsed by `git fetch` itself before
# the refspec/`--`, is not protected against).
PWNFILE="$WORK/pwned"
rm -f "$PWNFILE"
DIR6="$WORK/injection"
if pin_checkout "$DIR6" "$UPSTREAM" "--upload-pack=touch $PWNFILE" testbench >/tmp/bp_err.$$ 2>&1; then
  echo "FAIL: pin_checkout accepted an --upload-pack= ref instead of refusing it"
  fail=1
else
  echo "ok: an --upload-pack= ref is refused"
fi
if [ -e "$PWNFILE" ]; then
  echo "FAIL: --upload-pack= ref executed its command — $PWNFILE was created"
  fail=1
else
  echo "ok: --upload-pack= ref's command did NOT run (no $PWNFILE)"
fi
grep -q "::error::" /tmp/bp_err.$$ && echo "ok: the --upload-pack= refusal is an ::error::" \
  || { echo "FAIL: no ::error:: on the --upload-pack= ref"; fail=1; }
rm -f /tmp/bp_err.$$

# ---- any ref starting with "-" is refused, not just --upload-pack= specifically -----------
DIR7="$WORK/dashref"
if pin_checkout "$DIR7" "$UPSTREAM" "--depth=1" testbench >/tmp/bp_err.$$ 2>&1; then
  echo "FAIL: pin_checkout accepted a ref starting with '-'"
  fail=1
else
  grep -q "::error::" /tmp/bp_err.$$ && echo "ok: a ref starting with '-' is refused with an ::error::" \
    || { echo "FAIL: no ::error:: on a ref starting with '-'"; fail=1; }
fi
rm -f /tmp/bp_err.$$

# ---- a url starting with "-" is refused too ------------------------------------------------
DIR8="$WORK/dashurl"
if pin_checkout "$DIR8" "--upload-pack=touch $PWNFILE" "$OLD_SHA" testbench >/tmp/bp_err.$$ 2>&1; then
  echo "FAIL: pin_checkout accepted a url starting with '-'"
  fail=1
else
  grep -q "::error::" /tmp/bp_err.$$ && echo "ok: a url starting with '-' is refused with an ::error::" \
    || { echo "FAIL: no ::error:: on a url starting with '-'"; fail=1; }
fi
[ -e "$PWNFILE" ] && { echo "FAIL: the malicious url's command ran — $PWNFILE was created"; fail=1; } \
  || echo "ok: the malicious url's command did NOT run"
rm -f /tmp/bp_err.$$

exit $fail
