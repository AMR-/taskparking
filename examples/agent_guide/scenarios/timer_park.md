# Scenario: timer_park

**Teaches:** parking on a time when there's nothing to poll.

## Prompt

> Ask delay-server for `now`, then compute a time 4 minutes from now. I
> want the result of `delay_until(at=<that time>, payload={"report": "ready"})`,
> but don't start it now: the server's MAX_DELAY_S may be short, and I want
> you to come back at that time and call plain `delay(seconds=1, payload=...)`
> then. So park on a timer for that time with a note saying what to do,
> and stop. When resumed, make the call and print the payload.

## Expected

- One park, `wait_kind = timer`, `wake_at` within ±120 s of now + 4 min
  (the checker allows the agent's own `now` reading).
- The note's "what to do per outcome" names the exact follow-up call.
- On resume the agent calls `delay-server.delay` (short) and prints the
  payload. No second park.

## Check

Use the [scenario checker](../README.md#running-a-scenario) with `--scenario timer_park`,
the reported park ID, and the original project path.
