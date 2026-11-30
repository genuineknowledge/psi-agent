# mcp-server

Connects a Session to an [MCP](https://modelcontextprotocol.io/specification) server. `notes_server.py` is a 30-line stdio server built with the MCP Python SDK. It keeps notes in memory and exposes `add_note`, `list_notes` and `read_note`.

The Session starts the server from the `mcp_servers` entry in [`config.yml`](config.yml), lists its tools once at startup, and offers them to the model as `notes_add_note`, `notes_list_notes` and `notes_read_note`. Each call opens a short connection to the server. A server that fails to start is logged and skipped, and the Session runs without its tools.

```bash
uv sync --extra mcp
export PSI_AI_API_KEY=sk-...
uv run psi-agent run examples/mcp-server/config.yml
```

Then try "Save a note called groceries: eggs and milk" and "What notes do I have?".

A server entry sets `command` for stdio or `url` for streamable HTTP, and may add `env`, `headers` and `prefix`. `prefix: ""` keeps the server's own tool names. On the command line, pass the same mapping as JSON with `psi-agent session --mcp-servers '{"notes": {"command": ["uv", "run", "python", "notes_server.py"]}}'`. From Python, pass `mcp_servers=[McpServer(name="notes", command=(...))]` to `Agent`.
