#!/usr/bin/env bash
# Smoke test: Claude Code CLI parks via TaskParking, exits, gets resumed by `claude --print --resume`.
#
# Notes (verified 2026-12-03 against Claude Code docs; re-verify on upgrade):
#   - `claude -p` runs headless and gets NO MCP Tasks, so even though Claude Code >= 2.1.304
#     speaks Tasks interactively, this path relies entirely on TaskParking. That is the point.
#   - --mcp-config loads servers for this run only; --strict-mcp-config ignores user/project ones.
#     An exclusive managed MCP config rejects both flags. Don't retry without them.
#   - CLAUDE_CODE_SESSION_ID is passed to stdio MCP servers (>= 2.1.154), so the front captures
#     the session id directly. The waker then runs `claude --print --resume <id> "<prompt>"`.
#   - --dangerously-skip-permissions: the smoke test runs in a throwaway temp dir and needs to
#     write a file without a human approving. Don't copy this into real configs.
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

cat > "$WORK/mcp.json" <<EOF
{
  "mcpServers": {
    "taskparking": {"command": "$TP_CMD", "args": $(json_array "${TP_ARGS[@]}")},
    "slow-experiment": {"command": "$EXP_CMD", "args": $(json_array "${EXP_ARGS[@]}")}
  }
}
EOF

# Write it as project .mcp.json BEFORE the first run: the daemon discovers upstreams from the
# origin cwd's .mcp.json (it can't see --mcp-config), and the resumed session reads it too.
cp "$WORK/mcp.json" "$WORK/.mcp.json"

cd "$WORK"
echo "[smoke] running claude -p in $WORK"
first_run_status=0
claude -p "$PROMPT" \
  --mcp-config "$WORK/mcp.json" --strict-mcp-config \
  --dangerously-skip-permissions \
  --output-format json 2>"$WORK/first-run.stderr" | tee "$WORK/first-run.json" || first_run_status=$?
cat "$WORK/first-run.stderr" >&2
if (( first_run_status != 0 )); then
  first_run_output=$(<"$WORK/first-run.stderr")$'\n'$(<"$WORK/first-run.json")
  if [[ "$first_run_output" == *"enterprise MCP config is present"* ]]; then
    echo "[smoke] BLOCKED: Claude's managed MCP policy disallows the test's temporary MCP configuration." >&2
    echo "[smoke] Run this test in an approved test environment that allows per-run MCP servers." >&2
  fi
  exit "$first_run_status"
fi

echo "[smoke] first run finished (should say 'Parked as P-...')."
TASKPARKING_HOME="$TASKPARKING_HOME" uv --directory "$REPO_ROOT" run taskparking list

wait_for_result
