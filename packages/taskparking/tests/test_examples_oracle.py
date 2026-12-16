import runpy
from pathlib import Path

from fastmcp import Client


async def test_weather_is_date_gated_and_returns_ordered_daily_values():
    repo = Path(__file__).resolve().parents[3]
    oracle = runpy.run_path(str(repo / "examples/oracle/server.py"))["mcp"]
    # This input used to return high=10.8 and low=11.7.
    args = {"city": "Demo 13", "date": "2030-07-12"}
    async with Client(oracle) as client:
        early = await client.call_tool(
            "weather_at", {**args, "now": "2030-07-09T23:59:59"}
        )
        assert early.structured_content == {
            "status": "not_available_yet",
            "available_from": "2030-07-10",
            "hint": "park with wait_on={'kind':'timer','at':'2030-07-10T06:00:00'} and ask again",
        }

        for now in ("2030-07-10T06:00:00", "2030-07-12"):
            result = await client.call_tool("weather_at", {**args, "now": now})
            assert result.structured_content == {
                **args,
                "status": "ok",
                "high_c": 11.7,
                "low_c": 10.8,
                "rain_mm": 0.5,
            }
