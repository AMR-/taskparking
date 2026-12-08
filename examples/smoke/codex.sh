#!/usr/bin/env bash
# Smoke test: Codex parks via TaskParking, exits, gets resumed by `codex exec resume`.
#
# Notes (verified 2026-12-07 against developers.openai.com/codex; re-verify on upgrade):
#   - Codex has no MCP Tasks support, so TaskParking is the only way to park here.
#   - MCP servers: [mcp_servers.<name>] in $CODEX_HOME/config.toml. We use an isolated CODEX_HOME
#     so your real config is untouched, and copy auth.json into it. The daemon is started by the
#     TaskParking front that Codex spawns, so it inherits this CODEX_HOME and discovers the same
#     servers; the resumed `codex exec resume` reads the same config.
#   - Permissions: `codex exec` is non-interactive and the default sandbox is read-only, so the
#     resumed run could not write the result file. The isolated config sets
#     sandbox_mode = "workspace-write" and approval_policy = "never" (the old --full-auto flag is
#     deprecated). Safe only because this runs in a throwaway directory.
#   - Session id: read from $CODEX_HOME/state_5.sqlite or session_index.jsonl; if that fails the
#     waker falls back to `codex exec resume --last`.
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

export CODEX_HOME="$WORK/codex-home"
mkdir -p "$CODEX_HOME"
[ -f "$HOME/.codex/auth.json" ] && cp "$HOME/.codex/auth.json" "$CODEX_HOME/auth.json"

python3 - "$CODEX_HOME/config.toml" "$TP_CMD" "$EXP_CMD" "${TP_ARGS[*]}" "${EXP_ARGS[*]}" "$WORK" <<'PY'
import sys, shlex, json
path, tp_cmd, exp_cmd, tp_args, exp_args, work = sys.argv[1:7]
q = json.dumps  # TOML basic strings accept JSON string escaping for our paths
def toml_list(s): return "[" + ", ".join(q(a) for a in shlex.split(s)) + "]"
open(path, "w").write(f'''
sandbox_mode = "workspace-write"
approval_policy = "never"

[projects.{q(work)}]
trust_level = "trusted"

[mcp_servers.taskparking]
command = {q(tp_cmd)}
args = {toml_list(tp_args)}

[mcp_servers.slow-experiment]
command = {q(exp_cmd)}
args = {toml_list(exp_args)}
''')
PY

cd "$WORK"
echo "[smoke] running codex exec in $WORK"
codex exec -C "$WORK" "$PROMPT" | tee "$WORK/first-run.txt"

echo "[smoke] first run finished (should say 'Parked as P-...')."
TASKPARKING_HOME="$TASKPARKING_HOME" uv --directory "$REPO_ROOT" run taskparking list

wait_for_result
