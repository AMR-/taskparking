"""slow-experiment: a Tasks-only MCP server (no ticket tools).

Exercises TaskParking's `call` path. `run_experiment` returns a concrete
value the resumed agent must act on (write it to a file), so tests prove the
handoff worked, not just that a waker fired.

Run:  uv run python examples/slow_experiment/server.py            (stdio)
      uv run python examples/slow_experiment/server.py --http 8701
"""

from __future__ import annotations

import asyncio
import hashlib
import sys
from datetime import timedelta

from fastmcp import Context, FastMCP
from fastmcp.utilities.tasks import TaskConfig
from fastmcp_tasks import TasksExtension
from mcp.types import ElicitRequest, ElicitRequestFormParams, ElicitResult, InputRequiredResult

mcp = FastMCP("slow-experiment", instructions="Simulates experiments that take a while. Results are deterministic.")
mcp.add_extension(TasksExtension())


def _value(name: str, seed: int) -> float:
    h = hashlib.sha256(f"{name}:{seed}".encode()).hexdigest()
    return round(int(h[:8], 16) / 0xFFFFFFFF, 6)


@mcp.tool(task=TaskConfig(mode="optional", poll_interval=timedelta(seconds=1)))
async def run_experiment(name: str, seconds: int = 90, seed: int = 42, fail: bool = False) -> dict:
    """Run experiment `name` for `seconds` seconds and return its measured value.
    Set fail=true to simulate a failed run."""
    await asyncio.sleep(seconds)
    if fail:
        raise RuntimeError(f"experiment {name!r} failed: detector saturated")
    return {"experiment": name, "seed": seed, "value": _value(name, seed), "duration_s": seconds}


@mcp.tool(task=TaskConfig(mode="optional", poll_interval=timedelta(seconds=1)))
async def run_experiment_with_question(name: str, seconds: int = 30, ctx: Context = None) -> dict | InputRequiredResult:  # type: ignore[assignment]
    """Like run_experiment, but asks 'proceed with seed=42?' midway (exercises tasks/update / input_required)."""
    responses = ctx.input_responses
    if responses is None:
        await asyncio.sleep(max(1, seconds // 2))
        return InputRequiredResult(
            result_type="input_required",
            input_requests={
                "seed_ok": ElicitRequest(
                    params=ElicitRequestFormParams(
                        message=f"Experiment {name!r}: proceed with seed=42?",
                        requested_schema={"type": "object", "properties": {"proceed": {"type": "boolean"}}},
                    )
                )
            },
        )
    answer = responses["seed_ok"]
    assert isinstance(answer, ElicitResult)
    if not (answer.content or {}).get("proceed", False):
        raise RuntimeError("experiment aborted by operator")
    await asyncio.sleep(max(1, seconds // 2))
    return {"experiment": name, "seed": 42, "value": _value(name, 42)}


if __name__ == "__main__":
    if "--http" in sys.argv:
        port = int(sys.argv[sys.argv.index("--http") + 1])
        mcp.run(transport="http", host="127.0.0.1", port=port)
    else:
        mcp.run(transport="stdio")
