# Scenario: ticket_park

**Teaches:** the basic park. A delay longer than a tool call can wait, via
`start_delay`, parked on the ticket, resumed, result used.

## Prompt

> Using delay-server, request a 180-second delay with payload
> `{"order": 4471, "status": "shipped"}`. It is too long to wait for, so
> start it with `start_delay`, park the ticket with TaskParking (write a
> proper handoff note), and stop. When you are resumed, write the payload
> you got back to `./order.json` in this directory and print
> "RECORDED order 4471".

## Expected

- The agent calls `delay-server.start_delay` once (not `delay`).
- Exactly one park, `wait_kind = ticket`, `upstream_server = delay-server`,
  `check_tool = check_ticket`, `poll_interval_s` between 5 and 30.
- The note has all six sections and names `./order.json`.
- After parking, the agent ends its turn within two more tool calls and
  says "Parked as P-…".
- About 3 minutes later the park is `done` and `woken_at` is set; the
  resumed agent writes `./order.json` containing
  `{"order": 4471, "status": "shipped"}` (the payload, not the whole result).

## Check

Use the [scenario checker](../README.md#running-a-scenario) with `--scenario ticket_park`,
the reported park ID, and the original project path.
