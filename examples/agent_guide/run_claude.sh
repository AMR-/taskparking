#!/usr/bin/env bash
# Launch one scenario in an existing Claude Code test project.
set -euo pipefail

usage() {
  echo "Usage: bash examples/agent_guide/run_claude.sh [--print] SCENARIO [KIT_DIR]"
  echo 'Set CLAUDE_BIN to use a different launcher (for example, claude-safe).'
  echo 'KIT_DIR defaults to ~/tp-agent-claude. --print runs the first turn headlessly.'
}

if [[ ${1:-} == --help || ${1:-} == -h ]]; then
  usage
  exit 0
fi

headless=0
if [[ ${1:-} == --print ]]; then
  headless=1
  shift
fi
if [[ $# -lt 1 || $# -gt 2 ]]; then
  usage >&2
  exit 2
fi

scenario=$1
kit=${2:-"$HOME/tp-agent-claude"}
claude_bin=${CLAUDE_BIN:-claude}
case "$scenario" in
  short_inline|ticket_park|timer_park|two_parallel|failure_branch|untrusted_result|webhook_push) ;;
  *)
    printf 'Unknown scenario: %s\n' "$scenario" >&2
    usage >&2
    exit 2
    ;;
esac

guide_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
prompt="$(awk '
  /^##[[:space:]]+Prompt[[:space:]]*$/ { in_prompt = 1; next }
  in_prompt && /^#/ { exit }
  in_prompt && /^>/ { sub(/^> ?/, ""); print }
' "$guide_dir/scenarios/$scenario.md")"

if [[ -z "$prompt" ]]; then
  printf 'No prompt found for scenario: %s\n' "$scenario" >&2
  exit 1
fi

cd -- "$kit"
printf 'Launching %s in %s\n' "$scenario" "$PWD" >&2
# Do not pass an MCP config or change permissions; Claude uses the project's
# existing settings and any managed policy, just like a normal launch.
if (( headless )); then
  exec "$claude_bin" --print "$prompt"
fi
exec "$claude_bin" "$prompt"
