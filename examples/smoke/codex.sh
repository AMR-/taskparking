#!/usr/bin/env bash
# Smoke test: Codex parks via TaskParking, exits, gets resumed by `codex exec resume`.
#
# Sandbox and MCP keys: https://developers.openai.com/codex/config-reference/
source "$(dirname "${BASH_SOURCE[0]}")/common.sh" codex

original_codex_home="${CODEX_HOME:-$HOME/.codex}"
export CODEX_HOME="$STATE/codex-home"
mkdir -p "$CODEX_HOME"
if [[ -f "$original_codex_home/auth.json" ]]; then
  cp "$original_codex_home/auth.json" "$CODEX_HOME/auth.json"
  trap 'cleanup; rm -f -- "$CODEX_HOME/auth.json"' EXIT
fi

cat > "$CODEX_HOME/config.toml" <<EOF
sandbox_mode = "workspace-write"
approval_policy = "never"

[sandbox_workspace_write]
network_access = false
exclude_slash_tmp = true
exclude_tmpdir_env_var = true

[mcp_servers.taskparking]
command = "$TP_CMD"
args = $(json_array "${TP_ARGS[@]}")
required = true
env_vars = ["OPENAI_API_KEY", "CODEX_API_KEY"]

[mcp_servers.taskparking.env]
$(toml_env TASKPARKING_CONFIG TASKPARKING_HOME TASKPARKING_LOG CODEX_HOME)
EOF
cat >> "$TASKPARKING_CONFIG" <<'EOF'
codex = "codex exec -C {cwd} --sandbox workspace-write resume {session} {prompt}"
EOF

cd "$WORK"
git init --quiet --template=
echo "[smoke] running codex exec in $WORK"
codex exec -C "$WORK" --sandbox read-only "$PROMPT" | tee "$STATE/first-run.txt"

wait_for_result codex "$STATE/first-run.txt"
