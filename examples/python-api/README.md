# python-api

Builds an agent in Python with `psi_agent.Agent` and one `@tool`. Nothing else is needed: no YAML, no `tools/` directory and no separate AI or Session process. `Agent` runs the model forwarder inside the same process on a private loopback port, so the turn loop, tool calls, history and compaction are the same code `psi-agent run` uses.

```bash
export PSI_AI_API_KEY=sk-...
uv run python examples/python-api/weather.py
```

`Agent("gpt-4o-mini")` reads the provider and base URL from `PSI_AI_PROVIDER` and `PSI_AI_BASE_URL` when they are set, and defaults to OpenAI otherwise. Pass `Model(model=..., provider=..., api_key=..., base_url=...)` to set them in code. `history_path=` keeps the conversation in a JSONL file, and `hooks=` takes an object with any of the async `Hooks` methods.
