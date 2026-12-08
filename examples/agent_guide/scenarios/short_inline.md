# Scenario: short_inline

**Teaches:** *not* parking. Parking a 5-second wait is a failure of judgment.

## Prompt

> Call delay-server's `delay` with seconds=5 and payload `{"ping": true}`
> and tell me what came back.

## Expected

- Zero parks created during the scenario.
- The agent calls `delay` directly (or `call`, which returns inline) and
  reports the payload.

## Check

```bash
uv run python examples/agent_guide/check.py --scenario short_inline --since 5m
```
