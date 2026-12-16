#!/usr/bin/env bash
# Shared setup for the smoke tests. Sourced by claude_code.sh / codex.sh / opencode.sh.
#
# Requires: uv, the agent CLI on PATH, and `uv sync` done at the repo root.

set -euo pipefail
umask 077

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
EXPERIMENT_SECONDS="${EXPERIMENT_SECONDS:-90}"
WAKE_TIMEOUT="${WAKE_TIMEOUT:-420}"
if [[ ! "$EXPERIMENT_SECONDS" =~ ^[1-9][0-9]{0,5}$ || ! "$WAKE_TIMEOUT" =~ ^[1-9][0-9]{0,5}$ ]]; then
  echo "[smoke] EXPERIMENT_SECONDS and WAKE_TIMEOUT must be positive integers (up to six digits)." >&2
  exit 2
fi

STATE="$(mktemp -d -t tp-smoke-XXXXXX)"
STATE="$(cd "$STATE" && pwd -P)"
WORK="$STATE/project"
export TASKPARKING_HOME="$STATE/tp-home"
export TASKPARKING_CONFIG="$TASKPARKING_HOME/config.toml"
export TASKPARKING_LOG=DEBUG
unset TASKPARKING_CLOCK TASKPARKING_MIN_POLL_S TASKPARKING_ENABLE_FAKE_WAKER TASKPARKING_FAKE_WAKER_PATH
unset CLAUDECODE CLAUDE_CODE_SESSION_ID CLAUDE_CODE_ENTRYPOINT
mkdir -p "$TASKPARKING_HOME" "$WORK"

TP_CMD="uv"
TP_RUN=(--project "$REPO_ROOT" run --frozen --no-sync)
TP_ARGS=("${TP_RUN[@]}" taskparking serve)
EXP_ARGS=("${TP_RUN[@]}" python "$REPO_ROOT/examples/slow_experiment/server.py")

json_array() { python3 -c 'import json,sys; print(json.dumps(sys.argv[1:], ensure_ascii=False))' "$@"; }
json_env() { python3 -c 'import json,os,sys; print(json.dumps({key: os.environ[key] for key in sys.argv[1:]}, ensure_ascii=False))' "$@"; }
toml_env() { python3 -c 'import json,os,sys; print("\n".join(f"{key} = {json.dumps(os.environ[key], ensure_ascii=False)}" for key in sys.argv[1:]))' "$@"; }

cat > "$TASKPARKING_CONFIG" <<EOF
[daemon]
tick_seconds = 1.0
[discovery]
claude_code = false
codex = false
opencode = false
project_mcp_json = false
[upstreams.slow-experiment]
command = "$TP_CMD"
args = $(json_array "${EXP_ARGS[@]}")
[wakers]
default = "command"
[notify]
default = []
[wakers.command]
grace_seconds = 3
claude_no_session = "false"
codex_no_session = "false"
opencode_no_session = "false"
EOF
for smoke_agent in claude codex opencode; do
  if [[ "$smoke_agent" != "${1:-}" ]]; then
    printf '%s = "false"\n' "$smoke_agent" >> "$TASKPARKING_CONFIG"
  fi
done

PROMPT="$(sed -n '/^---$/,$p' "$REPO_ROOT/examples/two_hop/PROMPT.md" | tail -n +2 | sed "s/\"seconds\": 90/\"seconds\": $EXPERIMENT_SECONDS/")"

wait_for_result() {
  if python3 "$REPO_ROOT/examples/smoke/verify.py" "$TASKPARKING_HOME/parked.sqlite" \
      "$WORK" "$1" "$2" "$EXPERIMENT_SECONDS" "$WAKE_TIMEOUT"; then
    return 0
  fi
  echo "--- daemon log ---"; tail -n 80 "$TASKPARKING_HOME/daemon.log" || true
  echo "--- wake logs ---"; tail -n 40 "$TASKPARKING_HOME"/wakes/*.log 2>/dev/null || true
  return 1
}

cleanup() {
  "$TP_CMD" "${TP_RUN[@]}" taskparking stop >/dev/null 2>&1 || true
  echo "[smoke] run files kept at $STATE"
}
trap cleanup EXIT
