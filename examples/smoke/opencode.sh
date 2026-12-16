#!/usr/bin/env bash
# Smoke test: OpenCode parks via TaskParking, exits, gets resumed by `opencode run --session`.
#
# V2 schema: https://opencode.ai/docs/mcp-servers/ and https://opencode.ai/docs/permissions/
source "$(dirname "${BASH_SOURCE[0]}")/common.sh" opencode

export XDG_CONFIG_HOME="$STATE/xdg-config"
export XDG_DATA_HOME="$STATE/xdg-data"
export XDG_STATE_HOME="$STATE/xdg-state"
export XDG_CACHE_HOME="$STATE/xdg-cache"
unset OPENCODE_CONFIG OPENCODE_CONFIG_CONTENT OPENCODE_CONFIG_DIR OPENCODE_PERMISSION OPENCODE_DB
version="$(opencode --version)"
if [[ ! "$version" =~ ^v?([12])\.[0-9]+\.[0-9]+ ]]; then
  echo "[smoke] Unsupported OpenCode version: $version" >&2
  exit 2
fi
major="${BASH_REMATCH[1]}"
echo "[smoke] OpenCode version: $version"

oc_args=()
if [[ "$major" == 2 ]]; then
  # V2 otherwise connects to the user's shared background service.
  oc_args=(--standalone)
  cat >> "$TASKPARKING_CONFIG" <<'EOF'
opencode = "opencode --standalone run --session {session} {prompt}"
EOF
fi

python3 - "$WORK/opencode.json" "$major" "$WORK" "$TP_CMD" "${TP_ARGS[@]}" <<'PY'
import json
import os
import sys

path, major, work, *command = sys.argv[1:]
environment = {key: os.environ[key] for key in (
    "TASKPARKING_CONFIG", "TASKPARKING_HOME", "TASKPARKING_LOG", "XDG_DATA_HOME",
    "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME",
)}
servers = {
    "taskparking": {"type": "local", "command": command, "environment": environment},
}
artifact = {"alpha.result.json": "allow", f"{work}/alpha.result.json": "allow"}
if major == "2":
    config = {
        "mcp": {"servers": servers},
        "permissions": [
            {"action": "*", "resource": "*", "effect": "deny"},
            *({"action": f"taskparking_{name}", "resource": "*", "effect": "allow"}
              for name in ("call", "resume")),
            *({"action": action, "resource": target, "effect": "allow"}
              for action in ("read", "edit") for target in artifact),
        ],
    }
else:
    config = {
        "mcp": {name: {**server, "enabled": True} for name, server in servers.items()},
        "permission": {
            "*": "deny", "taskparking_call": "allow", "taskparking_resume": "allow",
            "read": artifact, "edit": artifact,
        },
    }
with open(path, "w", encoding="utf-8") as f:
    json.dump({"share": "disabled", **config}, f, indent=2)
PY

cd "$WORK"
echo "[smoke] running opencode run in $WORK"
opencode "${oc_args[@]}" run "$PROMPT" | tee "$STATE/first-run.txt"

wait_for_result opencode "$STATE/first-run.txt"
