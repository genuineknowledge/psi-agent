"""Run an agent from Python: one tool, no YAML and no separate processes.

export PSI_AI_API_KEY=sk-...
uv run python examples/python-api/weather.py
"""

import sys

import anyio

from psi_agent import Agent, tool

FORECASTS = {"hefei": "sunny, 18°C", "beijing": "windy, 6°C"}


@tool
async def get_weather(city: str) -> str:
    """Return today's forecast for a city.

    Args:
        city: City name in English, for example "Hefei".
    """
    return FORECASTS.get(city.lower(), f"no forecast for {city}")


async def main() -> None:
    async with Agent("gpt-4o-mini", tools=[get_weather], system_prompt="Answer in one sentence.") as agent:
        result = await agent.run("What is the weather in Hefei?")
        sys.stdout.write(result.output + "\n")
        async for chunk in agent.run_stream("And in Beijing?"):
            if chunk.content:
                sys.stdout.write(chunk.content)
                sys.stdout.flush()
        sys.stdout.write("\n")


if __name__ == "__main__":
    anyio.run(main)
