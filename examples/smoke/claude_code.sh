#!/usr/bin/env bash
# Smoke test: Claude Code CLI parks via TaskParking, exits, gets resumed by `claude --print --resume`.
#
# Flags and tool rules: https://code.claude.com/docs/en/cli-reference
# Requires --restricted (Claude Code 2.1.248 or later); managed settings still apply.
source "$(dirname "${BASH_SOURCE[0]}")/common.sh" claude

cat > "$STATE/mcp.json" <<EOF
{
  "mcpServers": {
    "taskparking": {
      "command": "$TP_CMD",
      "args": $(json_array "${TP_ARGS[@]}"),
      "env": $(json_env TASKPARKING_CONFIG TASKPARKING_HOME TASKPARKING_LOG)
    }
  }
}
EOF

cat >> "$TASKPARKING_CONFIG" <<'EOF'
claude = "claude --restricted --strict-mcp-config --mcp-config ../mcp.json --permission-mode dontAsk --tools Read,Write --allowedTools mcp__taskparking__resume 'Edit(./alpha.result.json)' --print --resume {session} {prompt}"
EOF

cd "$WORK"
echo "[smoke] running claude -p in $WORK"
first_run_status=0
claude -p "$PROMPT" \
  --restricted --mcp-config "$STATE/mcp.json" --strict-mcp-config \
  --permission-mode dontAsk --tools "" --allowedTools "mcp__taskparking__call" \
  --output-format json 2>"$STATE/first-run.stderr" | tee "$STATE/first-run.json" || first_run_status=$?
cat "$STATE/first-run.stderr" >&2
if (( first_run_status != 0 )); then
  first_run_output=$(<"$STATE/first-run.stderr")$'\n'$(<"$STATE/first-run.json")
  if [[ "$first_run_output" == *"enterprise MCP config is present"* ]]; then
    echo "[smoke] BLOCKED: Claude's managed MCP policy disallows the test's temporary MCP configuration." >&2
    echo "[smoke] Run this test in an approved test environment that allows per-run MCP servers." >&2
  fi
  exit "$first_run_status"
fi

wait_for_result claude "$STATE/first-run.json"
