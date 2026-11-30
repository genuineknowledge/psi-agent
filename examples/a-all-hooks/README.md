# a-all-hooks

A minimal agent pack that implements all seven pack hooks the kernel looks
for in `systems/system.py`. Each hook does one observable thing, so you can see
when it runs. The table of hooks, their call signatures and their failure
behavior is the module docstring of [`systems/system.py`](systems/system.py).

Run it against any AI backend (on Windows, use named-pipe addresses instead of
`.sock` paths; see [Transports](../../docs/reference_en.md#transports) in the reference):

```bash
uv run psi-agent session --agent examples/a-all-hooks --workspace . \
  --channel-socket ./channel.sock --ai-socket ./ai.sock
```

Then send two messages. On the first turn the system prompt starts with
`[a-all-hooks prompt]`; every turn's user message carries a
`[a-all-hooks turn]` line with the time. The hooks append `before_turn`,
`checker` and `after_turn` lines to `examples/a-all-hooks/hook-calls.log` (user-created).
Say "rebuild prompt" to make the checker return `True`.

`tests/psi_agent/session/test_all_hooks_example.py` loads this pack through the
kernel and checks every hook.
