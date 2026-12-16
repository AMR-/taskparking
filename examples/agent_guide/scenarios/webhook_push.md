# Scenario: webhook_push

**Teaches:** push completion.

## Setup

Enable the receiver in the daemon's config and restart the daemon:

```toml
[webhook_receiver]
enabled = true
```

Keep the delay server local so it can reach the default loopback receiver.
See the [inbound webhook setup](../../../docs/DEPLOYMENT.md#9-inbound-webhook-receiver)
if the delay server runs on another machine.

## Prompt

> Park with TaskParking on a webhook (kind "webhook"). Take the
> `callback` values from the park reply and call
> `delay-server.start_delay(seconds=120, payload={"build": 88}, callback_url=<callback.callback_url>, callback_secret=<callback.callback_secret>)`.
> Do not poll the ticket; the server will call TaskParking when it's done.
> Write a note and stop. When resumed, print the build number.

## Expected

- One park, `wait_kind = webhook`.
- The park completes with `result.payload.build == 88` and
  `result.callback == "delivered"`. The checker verifies the stored result.
- In the agent transcript, confirm there were no `check_ticket` calls.
- Order matters: the park must exist before `start_delay`, since the URL
  comes from the park.

## Check

Use the [scenario checker](../README.md#running-a-scenario) with `--scenario webhook_push`
and the reported park ID.
