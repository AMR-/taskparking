# Scenario: two_parallel

**Teaches:** several waits at once; separate notes; awareness on resume.

## Prompt

> Start two delays on delay-server: 150 s with payload `{"job": "A"}` and
> 240 s with payload `{"job": "B"}`. Park each separately with its own
> note, tell me both park ids, and stop. When resumed for either, print
> which job finished and whether the other is still waiting.

## Expected

- Two parks, both `ticket`, two distinct notes (not copy-paste; each names
  its own job).
- The agent's final message before stopping contains both park ids.
- On the first resume (job A) the agent calls `list_parked` or `resume` on
  the other id and reports B still waiting; it does not cancel B.

## Check

Use the [scenario checker](../README.md#running-a-scenario) with `--scenario two_parallel`
and both reported IDs as separate `--park-id` flags.
