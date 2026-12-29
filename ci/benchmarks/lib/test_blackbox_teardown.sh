#!/usr/bin/env bash
# No-network test for the blackbox arm's service lifecycle in run_suite.sh (#509):
#   1. a service already running on entry (adopted) is never torn down by this leg;
#   2. a service THIS leg started is torn down, by PID where one was captured;
#   3. an adopted tau2 Environment Manager that does not serve the "airline" domain is
#      refused with ::error::, rather than trusted on a bare liveness probe;
#   4. an Environment Manager THIS leg started but that never becomes healthy is still killed —
#      the trap must be live before the first service starts, not installed only after every
#      possible early `exit 1` (the domain check, this one, the stack-start failure).
#
# Exercises the real ENV_PORT/store/SPA block lifted verbatim out of run_suite.sh, as real bash,
# against a sandboxed $REPO (a fake blackbox_env.py) and fake curl/pkill/sleep on PATH — no tau2,
# no Skillberry stack, no network.
set -uo pipefail
LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_SUITE="$LIB_DIR/run_suite.sh"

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
check_contains() {
  local desc="$1" haystack="$2" needle="$3"
  case "$haystack" in
    *"$needle"*) echo "ok: $desc" ;;
    *) echo "FAIL: $desc — '$needle' not found"; fail=1 ;;
  esac
}
check_not_contains() {
  local desc="$1" haystack="$2" needle="$3"
  case "$haystack" in
    *"$needle"*) echo "FAIL: $desc — unexpected '$needle' found"; fail=1 ;;
    *) echo "ok: $desc" ;;
  esac
}

# --- Lift the block verbatim out of run_suite.sh (same technique as test_run_suite_split_hook.py,
# in bash): the same text this comment describes, run for real, not a paraphrase of it. By line
# range, not a "stop at the trap" marker: where exactly the trap sits relative to the service
# starts is the thing scenario 4 below is checking, so the extraction must not assume it. The
# range runs from ENV_PORT's default through the blackbox arm's EXTRA_YAML (its last line, not
# the "fi" right after — that "fi" closes the direct-vs-blackbox `if` OPENED before this range,
# so including it would leave a dangling `fi` with no matching `if` in the lifted text).
STARTLINE="$(grep -nF '      ENV_PORT="${ENV_PORT:-8004}"' "$RUN_SUITE" | head -1 | cut -d: -f1)"
ENDLINE=""
while IFS=: read -r _ln _; do
  if [ "$_ln" -gt "${STARTLINE:-0}" ]; then ENDLINE="$_ln"; break; fi
done < <(grep -nF 'runner_repo_path: \"$TAU2_DIR\""' "$RUN_SUITE")
[ -n "$STARTLINE" ] && [ -n "$ENDLINE" ] && [ "$ENDLINE" -gt "$STARTLINE" ] || {
  echo "FAIL: could not find the blackbox service block's start/end anchors in run_suite.sh"; exit 1; }
SNIPPET="$(mktemp)"
sed -n "${STARTLINE},${ENDLINE}p" "$RUN_SUITE" > "$SNIPPET"
[ -s "$SNIPPET" ] || { echo "FAIL: could not lift the blackbox service block out of run_suite.sh"; exit 1; }

# --- Sandbox: a fake $REPO with a stub blackbox_env.py, and fake curl/pkill/sleep/python on PATH. ----
TMPROOT="$(mktemp -d)"
trap 'rm -rf "$TMPROOT" "$SNIPPET"; rm -f /tmp/env_manager.log' EXIT
BIN="$TMPROOT/bin"; REPO_SANDBOX="$TMPROOT/repo"; OUT_DIR="$TMPROOT/out"
CALL_LOG="$TMPROOT/calls.log"
mkdir -p "$BIN" "$OUT_DIR" "$REPO_SANDBOX/skills/interventions/llm-proxies/blackbox/scripts"
: > "$CALL_LOG"

cat > "$REPO_SANDBOX/skills/interventions/llm-proxies/blackbox/scripts/blackbox_env.py" <<'PYEOF'
# Stub blackbox_env for test_blackbox_teardown.sh: records start/stop calls to CALL_LOG and
# reports health from SCENARIO_STORE_UP / SCENARIO_SPA_UP, instead of any real service.
import os

def _log(msg):
    with open(os.environ["CALL_LOG"], "a") as f:
        f.write(msg + "\n")

def load_env():
    pass

def store_port():
    return "8000"

SPA_PORT = "7000"

def health_ok(port):
    if port == store_port():
        return os.environ.get("SCENARIO_STORE_UP") == "1"
    if port == SPA_PORT:
        return os.environ.get("SCENARIO_SPA_UP") == "1"
    return False

def start_store():
    # Mirrors the real start_store(): a no-op (no log) when already healthy — it is the SHELL
    # block's job to notice that and set STORE_STARTED accordingly, not this function's.
    if not health_ok(store_port()):
        _log("start_store")

def start_spa(skill_name):
    if not health_ok(SPA_PORT):
        _log("start_spa:" + skill_name)

def stop_store():
    _log("stop_store")

def stop_spa():
    _log("stop_spa")

def status():
    return {"stub": True}

def rotate_if_large(path):
    pass
PYEOF

cat > "$BIN/curl" <<'SHEOF'
#!/usr/bin/env bash
# Fake curl: records every call, and answers only the three routes the snippet hits.
echo "CURL $*" >> "$CALL_LOG"
args="$*"
case "$args" in
  *"/status"*)
    if [ -n "${ENV_STARTED_SENTINEL:-}" ] && [ -f "$ENV_STARTED_SENTINEL" ]; then
      exit 0
    fi
    [ "${SCENARIO_ENV_UP:-0}" = "1" ] && exit 0 || exit 1
    ;;
  *"/start_environment"*)
    if [ "${SCENARIO_DOMAIN_OK:-1}" = "1" ]; then
      echo '{"env_id":"fake-env-123"}'
      exit 0
    fi
    exit 22   # curl -f's exit code for an HTTP error response
    ;;
  *"/stop_environment"*)
    exit 0
    ;;
esac
exit 0
SHEOF

cat > "$BIN/pkill" <<'SHEOF'
#!/usr/bin/env bash
# Fake pkill: records the call rather than signalling real processes (the scenarios below
# never need it to actually fire — it is only the PID-less fallback).
echo "PKILL $*" >> "$CALL_LOG"
exit 0
SHEOF

cat > "$BIN/sleep" <<'SHEOF'
#!/usr/bin/env bash
# Fake sleep: the snippet's own poll loop sleeps 1s up to 60 times when a started env manager
# never becomes healthy — make that instant so the test doesn't take a real minute. The
# "persistent process" fakepy stands in for the env manager is NOT built on this command (see
# fakepy below), so stubbing sleep here does not also kill that process early.
exit 0
SHEOF

cat > "$BIN/fakepy" <<'SHEOF'
#!/usr/bin/env bash
# Fake "$PY": for the one call that would really import tau2 (starting the Environment
# Manager), touch a sentinel (if the scenario wants it to become healthy), record this
# process's PID (so the test can confirm it was actually killed), then stand in for the
# long-running process with `tail -f /dev/null` — not `sleep`, which this test also stubs out
# for the poll loop above; same PID throughout, via exec, so $! / kill target the right thing.
# Every other call (the json one-liners, the blackbox_env heredocs) is real python3 — safe,
# since it only touches the stub module above or the standard library.
if [ "$1" = "-c" ] && printf '%s' "$2" | grep -q "EnvironmentManager(host="; then
  [ -n "${ENV_STARTED_SENTINEL:-}" ] && touch "$ENV_STARTED_SENTINEL"
  [ -n "${ENV_PID_FILE:-}" ] && echo "$$" > "$ENV_PID_FILE"
  exec tail -f /dev/null
fi
exec python3 "$@"
SHEOF
chmod +x "$BIN/curl" "$BIN/pkill" "$BIN/sleep" "$BIN/fakepy"

assemble_scenario() {
  # Preamble (our test harness's variables, expanded now) + the lifted snippet (untouched, so
  # its own $ENV_PORT/$OUT/etc. are only expanded when the scenario actually runs).
  {
    printf 'set -uo pipefail\n'
    printf 'REPO=%q\n' "$REPO_SANDBOX"
    printf 'PY=%q\n' "$BIN/fakepy"
    printf 'OUT=%q\n' "$OUT_DIR"
    printf 'SPA_LOGS=""\n'
    printf 'TAU2_DIR=""\n'   # only interpolated into EXTRA_YAML's trailing line; unused otherwise
    cat "$SNIPPET"
  } > "$TMPROOT/scenario.sh"
}
assemble_scenario

run_scenario() {
  : > "$CALL_LOG"
  PATH="$BIN:$PATH" CALL_LOG="$CALL_LOG" "$@" bash "$TMPROOT/scenario.sh"
}

# A started env-manager PID is gone (reaped by its parent or just dead) within a couple seconds
# of the script exiting — poll briefly rather than asserting an exact instant.
pid_is_gone() {
  local pid="$1" i
  for i in 1 2 3 4 5 6 7 8 9 10; do
    kill -0 "$pid" 2>/dev/null || return 0
    sleep 0.2
  done
  return 1
}

# ---------------------------------------------------------------------------------------------
# Scenario 1: everything already up on entry (adopted) and serving the right domain.
# Expect: no start_store/start_spa/stop_store/stop_spa, no kill/pkill of the env manager.
# ---------------------------------------------------------------------------------------------
out1="$(run_scenario env SCENARIO_ENV_UP=1 SCENARIO_DOMAIN_OK=1 SCENARIO_STORE_UP=1 SCENARIO_SPA_UP=1 2>&1)"
rc1=$?
check "scenario 1 (fully adopted): exits 0" "$rc1" "0"
calls1="$(cat "$CALL_LOG")"
check_not_contains "scenario 1: store never started"  "$calls1" "start_store"
check_not_contains "scenario 1: SPA never started"    "$calls1" "start_spa"
check_not_contains "scenario 1: adopted store never stopped" "$calls1" "stop_store"
check_not_contains "scenario 1: adopted SPA never stopped"   "$calls1" "stop_spa"
check_not_contains "scenario 1: adopted env manager never pkilled" "$calls1" "PKILL"
check_contains "scenario 1: confirms the adopted domain" "$out1" "confirmed"

# ---------------------------------------------------------------------------------------------
# Scenario 2: nothing up on entry — this leg starts all three, and must tear down all three,
# killing the env manager by its captured PID (not pkill), and the process actually dies.
# ---------------------------------------------------------------------------------------------
SENTINEL="$TMPROOT/env.started"; PIDFILE2="$TMPROOT/env.pid.2"
rm -f "$SENTINEL" "$PIDFILE2"
out2="$(run_scenario env SCENARIO_ENV_UP=0 SCENARIO_STORE_UP=0 SCENARIO_SPA_UP=0 \
          ENV_STARTED_SENTINEL="$SENTINEL" ENV_PID_FILE="$PIDFILE2" 2>&1)"
rc2=$?
check "scenario 2 (this leg starts everything): exits 0" "$rc2" "0"
calls2="$(cat "$CALL_LOG")"
check_contains "scenario 2: store started"        "$calls2" "start_store"
check_contains "scenario 2: SPA started"          "$calls2" "start_spa:my_skill"
check_contains "scenario 2: started store stopped" "$calls2" "stop_store"
check_contains "scenario 2: started SPA stopped"   "$calls2" "stop_spa"
check_not_contains "scenario 2: env manager stopped by PID, not pkill" "$calls2" "PKILL"
check_contains "scenario 2: this leg reports starting the env manager" "$out2" "starting tau2 environment service"
if [ -s "$PIDFILE2" ] && pid_is_gone "$(cat "$PIDFILE2")"; then
  echo "ok: scenario 2: the started env manager process was actually killed"
else
  echo "FAIL: scenario 2: the started env manager process is still alive"; fail=1
fi

# ---------------------------------------------------------------------------------------------
# Scenario 3: something is listening on the port but does not serve "airline" — must refuse it
# loudly instead of adopting it, and must never start the store/SPA stack against it.
# ---------------------------------------------------------------------------------------------
out3="$(run_scenario env SCENARIO_ENV_UP=1 SCENARIO_DOMAIN_OK=0 2>&1)"
rc3=$?
check "scenario 3 (adopted manager lacks the domain): exits non-zero" "$([ "$rc3" -ne 0 ] && echo nonzero || echo 0)" "nonzero"
check_contains "scenario 3: fails loudly with ::error::" "$out3" "::error::"
check_contains "scenario 3: names the missing domain" "$out3" "does not serve domain 'airline'"
calls3="$(cat "$CALL_LOG")"
check_not_contains "scenario 3: never starts the store against the wrong manager" "$calls3" "start_store"
check_not_contains "scenario 3: never starts SPA against the wrong manager"       "$calls3" "start_spa"

# ---------------------------------------------------------------------------------------------
# Scenario 4 (#509 follow-up): this leg starts the env manager, but it never becomes healthy.
# The script exits 1 from inside the "starting" branch — BEFORE the store/SPA start, and (on
# 59285153) before the trap was installed. The started process must still be killed: the trap
# has to be live from the moment the per-service flags are initialized, not installed only once
# every earlier failure path is past.
# ---------------------------------------------------------------------------------------------
PIDFILE4="$TMPROOT/env.pid.4"
rm -f "$PIDFILE4"
out4="$(run_scenario env SCENARIO_ENV_UP=0 ENV_PID_FILE="$PIDFILE4" 2>&1)"
rc4=$?
check "scenario 4 (started env manager never healthy): exits non-zero" "$([ "$rc4" -ne 0 ] && echo nonzero || echo 0)" "nonzero"
check_contains "scenario 4: fails loudly" "$out4" "::error:: tau2 environment service did not come up"
if [ -s "$PIDFILE4" ] && pid_is_gone "$(cat "$PIDFILE4")"; then
  echo "ok: scenario 4: the never-healthy env manager was still killed on the way out"
else
  echo "FAIL: scenario 4: the never-healthy env manager was left running — trap installed too late"
  fail=1
fi

exit $fail
