#!/usr/bin/env bash
# Smoke test: OpenCode parks via TaskParking, exits, gets resumed by `opencode run --session`.
#
# Notes (verified 2026-12-07 against opencode.ai/docs; re-verify on upgrade):
#   - OpenCode has no MCP Tasks client support; TaskParking is the parking path.
#   - Project config ./opencode.json. OpenCode v2 puts servers under "mcp": {"servers": {...}};
#     v1 put them directly under "mcp". This script picks the shape from `opencode --version`.
#     TaskParking's discovery reads both.
#   - Headless resume is `opencode run --session <id> "<prompt>"` (the TaskParking default
#     template). `opencode --session X --prompt P` opens the TUI and can't run under the daemon.
#   - Session id: the front reads the newest row of the `session` table in
#     ~/.local/share/opencode/*.db for this directory; fallback `opencode run --continue`.
#   - Permissions: if the resumed run stops on a permission prompt (see the wake log), allow
#     edits for this project in opencode.json; the permission schema differs between v1 and v2.
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

OC_MAJOR="$(opencode --version 2>/dev/null | grep -oE '[0-9]+' | head -1 || echo 1)"
echo "[smoke] opencode major version: ${OC_MAJOR:-unknown}"

python3 - "$WORK/opencode.json" "$TP_CMD" "$EXP_CMD" "${TP_ARGS[*]}" "${EXP_ARGS[*]}" "${OC_MAJOR:-1}" <<'PY'
import sys, json, shlex
path, tp_cmd, exp_cmd, tp_args, exp_args, major = sys.argv[1:7]
servers = {
    "taskparking": {"type": "local", "command": [tp_cmd, *shlex.split(tp_args)]},
    "slow-experiment": {"type": "local", "command": [exp_cmd, *shlex.split(exp_args)]},
}
mcp = {"servers": servers} if int(major or 1) >= 2 else {k: {**v, "enabled": True} for k, v in servers.items()}
json.dump({"$schema": "https://opencode.ai/config.json", "mcp": mcp}, open(path, "w"), indent=2)
PY

cd "$WORK"
echo "[smoke] running opencode run in $WORK"
opencode run "$PROMPT" | tee "$WORK/first-run.txt"

echo "[smoke] first run finished (should say 'Parked as P-...')."
TASKPARKING_HOME="$TASKPARKING_HOME" uv --directory "$REPO_ROOT" run taskparking list

wait_for_result
