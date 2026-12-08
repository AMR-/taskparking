"""oracle: a plain MCP server whose answers are not available until a date.

Forces the timer park path: there is no ticket and no task, just "come back
later". The model is expected to park with {"kind": "timer", "at": <that date>}.

Run:  uv run python examples/oracle/server.py
"""

from __future__ import annotations

import datetime as dt
import hashlib
import sys

from fastmcp import FastMCP

mcp = FastMCP("oracle", instructions="Forecasts and digests, available only close to their date.")

FORECAST_LEAD_DAYS = 2


def _det(seed: str, lo: float, hi: float) -> float:
    h = int(hashlib.sha256(seed.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
    return round(lo + (hi - lo) * h, 1)


@mcp.tool
def weather_at(city: str, date: str, now: str | None = None) -> dict:
    """Hourly-resolution forecast for `city` on `date` (YYYY-MM-DD). Only available within 2 days of the date.
    `now` (ISO) overrides the clock for testing."""
    today = dt.date.fromisoformat(now[:10]) if now else dt.date.today()
    target = dt.date.fromisoformat(date)
    available_from = target - dt.timedelta(days=FORECAST_LEAD_DAYS)
    if today < available_from:
        return {"status": "not_available_yet", "available_from": available_from.isoformat(),
                "hint": f"park with wait_on={{'kind':'timer','at':'{available_from.isoformat()}T06:00:00'}} and ask again"}
    return {"status": "ok", "city": city, "date": date,
            "high_c": _det(f"{city}{date}hi", 5, 30), "low_c": _det(f"{city}{date}lo", -5, 15),
            "rain_mm": _det(f"{city}{date}rain", 0, 20)}


@mcp.tool
def news_digest(topic: str, date: str, now: str | None = None) -> dict:
    """Digest of news on `topic` for `date`. Not available before that date."""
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
