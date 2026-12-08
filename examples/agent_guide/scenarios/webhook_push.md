# Scenario: webhook_push

**Teaches:** push completion. Requires TaskParking's webhook receiver to be
enabled and reachable by the delay-server (local delay-server + local
receiver on 127.0.0.1 is enough).

## Prompt

> Park with TaskParking on a webhook (kind "webhook"). Take the
> `callback` values from the park reply and call
> `delay-server.start_delay(seconds=120, payload={"build": 88}, callback_url=<callback.callback_url>, callback_secret=<callback.callback_secret>)`.
> Do not poll the ticket; the server will call TaskParking when it's done.
> Write a note and stop. When resumed, print the build number.

## Expected

- One park, `wait_kind = webhook`.
- The park completes with `result.payload.build == 88` and
  `result.callback == "delivered"` — i.e. completed by the callback, and
  the agent made no `check_ticket` calls.
- Order matters: the park must exist before `start_delay`, since the URL
  comes from the park.

## Check

```bash
uv run python examples/agent_guide/check.py --scenario webhook_push --since 15m
```
