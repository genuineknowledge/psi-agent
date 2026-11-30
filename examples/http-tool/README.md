# http-tool

A capability pack with one typed tool that is not a shell. `fetch_title(url, timeout_seconds)` fetches a page with [aiohttp](https://docs.aiohttp.org/) and returns its `<title>`. The signature and the Google-style docstring become the tool's JSON schema, so the model sees `url` as a required string and `timeout_seconds` as an optional number.

`systems/system.py` sets a one-line system prompt and re-exports the kernel's `compact_history`, which a pack must expose for context compaction to run. Start an AI backend as in the [quickstart](../../README_en.md#quick-start), then point a Session at this directory:

```bash
uv run psi-agent session --workspace examples/http-tool \
  --channel-socket ./channel.sock --ai-socket ./ai.sock
uv run psi-agent channel cli --session-socket ./channel.sock \
  --message "What is the title of https://example.com?"
```

The tool returns errors as text instead of raising, so the model can read them and decide what to do. `tests/test_example_http_tool.py` loads the pack through the kernel's tool loader and calls the tool against a local server.
