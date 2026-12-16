"""oracle: a plain MCP server with synthetic, date-gated weather and news.

Forces the timer park path: there is no ticket and no task, just "come back
later". The model is expected to park with {"kind": "timer", "at": <that date>}.

Run:  uv run python examples/oracle/server.py
"""

from __future__ import annotations

import datetime as dt
import hashlib
import sys

from fastmcp import FastMCP

mcp = FastMCP(
    "oracle",
    instructions="Synthetic daily weather and sample news digests for testing timer parks.",
)

FORECAST_LEAD_DAYS = 2


def _det(seed: str, lo: float, hi: float) -> float:
    h = int(hashlib.sha256(seed.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
    return round(lo + (hi - lo) * h, 1)


@mcp.tool
def weather_at(city: str, date: str, now: str | None = None) -> dict:
    """Synthetic daily high, low and rainfall for `city` on `date` (YYYY-MM-DD).

    Available starting two calendar days before `date`. `now` (ISO) overrides
    the clock for testing.
    """
    today = dt.date.fromisoformat(now[:10]) if now else dt.date.today()
    target = dt.date.fromisoformat(date)
    available_from = target - dt.timedelta(days=FORECAST_LEAD_DAYS)
    if today < available_from:
        available = available_from.isoformat()
        return {
            "status": "not_available_yet",
            "available_from": available,
            "hint": f"park with wait_on={{'kind':'timer','at':'{available}T06:00:00'}} and ask again",
        }
    low_sample = _det(f"{city}{date}lo", -5, 15)
    high_sample = _det(f"{city}{date}hi", 5, 30)
    low, high = sorted((low_sample, high_sample))
    return {
        "status": "ok",
        "city": city,
        "date": date,
        "high_c": high,
        "low_c": low,
        "rain_mm": _det(f"{city}{date}rain", 0, 20),
    }


@mcp.tool
def news_digest(topic: str, date: str, now: str | None = None) -> dict:
    """Synthetic news items on `topic` for `date`. Not available before that date."""
    today = dt.date.fromisoformat(now[:10]) if now else dt.date.today()
    target = dt.date.fromisoformat(date)
    if today < target:
        return {"status": "not_available_yet", "available_from": target.isoformat(),
                "hint": f"park with wait_on={{'kind':'timer','at':'{target.isoformat()}T09:00:00'}} and ask again"}
    return {"status": "ok", "topic": topic, "date": date,
            "items": [f"{topic}: item {i} ({_det(f'{topic}{date}{i}', 0, 100)})" for i in range(1, 4)]}


if __name__ == "__main__":
    if "--http" in sys.argv:
        port = int(sys.argv[sys.argv.index("--http") + 1])
        mcp.run(transport="http", host="127.0.0.1", port=port)
    else:
        mcp.run(transport="stdio")
