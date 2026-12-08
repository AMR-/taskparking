#!/usr/bin/env bash
# Shared setup for the smoke tests. Sourced by claude_code.sh / codex.sh / opencode.sh.
#
# Each smoke test:
#   1. uses an isolated TASKPARKING_HOME so a fresh daemon starts from the agent's env,
#   2. configures the command waker as default,
#   3. registers `taskparking` + `slow-experiment` with the agent in a temp project dir,
#   4. runs the two-hop prompt headless; the agent should park and exit,
#   5. waits for the daemon to wake the agent, which must write alpha.result.json,
#   6. asserts the file.
#
# Requires: uv, the agent CLI on PATH, and `uv sync` done at the repo root.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
EXPERIMENT_SECONDS="${EXPERIMENT_SECONDS:-90}"   # > 60 so a plain call would time out
WAKE_TIMEOUT="${WAKE_TIMEOUT:-420}"              # seconds to wait for alpha.result.json

WORK="$(mktemp -d -t tp-smoke-XXXXXX)"
export TASKPARKING_HOME="$WORK/tp-home"
export TASKPARKING_LOG=DEBUG
mkdir -p "$TASKPARKING_HOME"

cat > "$TASKPARKING_HOME/config.toml" <<EOF
[daemon]
tick_seconds = 1.0
[wakers]
default = "command"
[wakers.command]
grace_seconds = 3
[notify]
default = ["log"]   # notifications go to the daemon log, not desktop toasts
EOF

TP_CMD="uv"
TP_ARGS=(--directory "$REPO_ROOT" run taskparking serve)
EXP_CMD="uv"
EXP_ARGS=(--directory "$REPO_ROOT" run python "$REPO_ROOT/examples/slow_experiment/server.py")

PROMPT="$(sed -n '/^---$/,$p' "$REPO_ROOT/examples/two_hop/PROMPT.md" | tail -n +2 | sed "s/\"seconds\": 90/\"seconds\": $EXPERIMENT_SECONDS/")"

json_array() { python3 -c 'import json,sys; print(json.dumps(sys.argv[1:]))' "$@"; }

wait_for_result() {
  local deadline=$(( $(date +%s) + WAKE_TIMEOUT ))
  echo "[smoke] waiting up to ${WAKE_TIMEOUT}s for $WORK/alpha.result.json ..."
  while [ "$(date +%s)" -lt "$deadline" ]; do
    if [ -s "$WORK/alpha.result.json" ]; then
      echo "[smoke] PASS: result recorded:"; cat "$WORK/alpha.result.json"; echo
      return 0
    fi
    sleep 3
  done
  echo "[smoke] FAIL: no alpha.result.json after ${WAKE_TIMEOUT}s"
  echo "--- parks ---"; TASKPARKING_HOME="$TASKPARKING_HOME" uv --directory "$REPO_ROOT" run taskparking list || true
  echo "--- daemon log ---"; tail -n 80 "$TASKPARKING_HOME/daemon.log" || true
  echo "--- wake logs ---"; tail -n 40 "$TASKPARKING_HOME"/wakes/*.log 2>/dev/null || true
  return 1
}

cleanup() {
  TASKPARKING_HOME="$TASKPARKING_HOME" uv --directory "$REPO_ROOT" run taskparking stop >/dev/null 2>&1 || true
  echo "[smoke] workdir kept at $WORK"
}
trap cleanup EXIT
