"""Handoff notes: the template the model fills in, and validation."""

from __future__ import annotations

import re

TEMPLATE = """\
## Original request
<what the user asked for, in one or two sentences>

## Done so far
<what has been completed; decisions made>

## Where the work lives
<repo / branch / files / ticket / URL — enough for a fresh agent or a person to find it>

## Blocked on
<what this park is waiting for, and why it matters>

## What to do per outcome
- success: <next steps>
- failure / no answer: <fallback>

## How to verify
<command, test, or check that proves the work is done>
"""

MAX_WORDS = 400

# Deliberately coarse: we want to catch pastes, not be a DLP engine.
_SECRET_PATTERNS = [
    re.compile(r"AKIA[0-9A-Z]{16}"),                       # AWS access key
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),                   # OpenAI-style
    re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"),               # Anthropic
    re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"),              # GitHub tokens
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),            # Slack
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    # key = value where the value looks machine-generated (long, mixed classes, no spaces), and the key
    # isn't one of ours (webhook_token, ticket ids)
    re.compile(r"(?i)(?<![a-z_])(password|passwd|api[_-]?key|secret|access[_-]?token|auth[_-]?token)\s*[:=]\s*"
               r"(?=[^\s]*[0-9])(?=[^\s]*[A-Za-z])[^\s'\"]{16,}"),
]


class HandoffError(ValueError):
    pass


def validate(handoff: str) -> list[str]:
    """Return warnings (non-fatal). Raise HandoffError for hard failures."""
    if not handoff or not handoff.strip():
        raise HandoffError("handoff note is empty; a park must carry a note so someone can resume it")
    warnings: list[str] = []
    for pat in _SECRET_PATTERNS:
        if pat.search(handoff):
            raise HandoffError(
                "handoff note looks like it contains a secret (matched %r). Remove it; notes are stored "
                "in plain text and shown to whoever resumes." % pat.pattern
            )
    words = len(handoff.split())
    if words > MAX_WORDS:
        warnings.append(f"handoff note is {words} words; keep it under ~{MAX_WORDS} so the resumed agent reads it")
    for heading in ("request", "blocked", "outcome", "verify"):
        if heading not in handoff.lower():
            warnings.append(f"handoff note has no '{heading}' section (see the template)")
    return warnings
