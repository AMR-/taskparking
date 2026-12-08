---
name: taskparking-handoff
description: Write a handoff note before parking slow work with TaskParking, so a new chat, another agent or a person can continue it later. Use whenever you are about to call TaskParking's park or call(..., handoff).
---

# Writing a TaskParking handoff note

The note is the only thing the next reader gets. It may be you in a new
conversation, a different agent, or a person reading it in a list. Assume
they have never seen this conversation.

## Steps

1. Gather: the user's request, what is finished, where the work lives
   (files, documents, links, ticket ids), what exactly you are waiting for,
   and what should happen next in each case.
2. Fill this template. Every section, in this order. Under 400 words.

```markdown
## Original request
<the user's ask, in one or two sentences, in their words where possible>

## Done so far
<what is finished; decisions made; anything the user confirmed>

## Where the work lives
<links, file paths, document names, ticket or request ids: enough to find it cold>

## Blocked on
<what this park waits for (whose answer, which job, what time) and the park's wait_on>

## What to do per outcome
- success: <concrete next steps, including what to tell the user>
- failure / no answer: <the fallback, and whether to tell the user>

## How to verify
<how the next reader can tell the work is really done>
```

3. Check before parking:
   - No passwords, API keys, tokens, or personal data the next step doesn't need.
   - Every "it" and "that" names its thing. "Continue when done" is not a note.
   - The success branch says what the user should end up with.
4. Pick a `label` of a few words the user will recognise in a notification.
5. Call `park(handoff=<note>, wait_on=..., label=...)`, tell the user the
   park id and label, and stop.

## Example

```markdown
## Original request
Get Legal's sign-off on the Acme renewal contract and send it to Dana.

## Done so far
Uploaded the contract to the Legal review queue as request R-4471.

## Where the work lives
Contract: SharePoint > Sales > Acme > Renewal-2027.docx. Legal request R-4471.

## Blocked on
Legal's answer on R-4471 (webhook park; Legal's tool posts back).

## What to do per outcome
- success: if approved, email Dana (dana@acme.example) the signed-off file and
  their comments; if changes are requested, list them for the user.
- failure / no answer: tell the user Legal didn't respond and suggest pinging
  the Legal channel.

## How to verify
The email to Dana is in Sent with the approved file attached.
```
