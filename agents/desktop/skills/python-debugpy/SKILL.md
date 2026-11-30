---
name: python-debugpy
description: "Debug Python programs two ways — the standard-library pdb REPL for interactive/post-mortem inspection, and debugpy for remote DAP (Debug Adapter Protocol) attach over a socket. Use whenever a task needs to step through Python code, inspect variables/stack at a crash, set breakpoints, or drive a debug session on a running/remote process (containers, servers, another venv). Covers non-interactive pdb via `-c`/commands file, post-mortem `pdb.pm()`, `python -m debugpy --listen/--connect/--wait-for-client/--pid`, SSH-tunnelled remote attach, and driving a minimal DAP client from bash with anyio (already a core dep — no new packages). NOT for Node.js (use node-inspect) or static analysis (use python-static-analysis)."
category: coding
---

# Python debugging: pdb REPL + debugpy remote (DAP)

Use this skill to debug Python programs. The two paths complement each other:

1. **pdb**: the interactive debugger in the standard library. Zero dependencies, available everywhere. Suited to a single local process:
   set breakpoints, step, inspect variables and the call stack, and do post-mortem analysis after a crash.
2. **debugpy**: Microsoft's debug backend. It turns the debugged process into a **DAP (Debug Adapter
   Protocol) server** that a debug client connects to over a socket. Suited to: inside containers, remote hosts,
   another venv or Python version, an already-running process (attach by PID), or when the debugged process cannot stop in a terminal.

**Mental model**: pdb means "I am on this machine, in this terminal, and I stop right here to look". debugpy means "the process is elsewhere
(or cannot hold the terminal), and I connect to it from outside". If pdb solves it, do not reach for debugpy; debugpy exists for cross-process and cross-machine work.

## Dependencies and boundaries (important)

- **pdb is in the standard library.** Wherever `python` is, pdb is; it **never needs installing**.
- **debugpy is injected into the process of the target program being debugged, not into the agent itself.** The target often runs in its own
  venv / Python version / container, so debugpy must be **installed in that target environment**, not in psi-agent's dependency list.
  So this skill **does not change** `pyproject.toml` / `nuitka` / `pyinstaller`; those only cover libraries the agent imports at runtime.
  Install debugpy into the target environment temporarily or in place (see below):
  ```bash
  # Preferred: a temporary install that does not pollute the target env (when the target uses uv)
  uv run --with debugpy python -m debugpy --listen 5678 --wait-for-client target.py
  # Or install in place into the target env
  python -m pip install debugpy        # the target's python/venv
  ```
- **Driving a DAP client needs no new dependency.** The repo already has `anyio` (a core dependency); a one-off DAP client script with it
  can send and receive protocol messages asynchronously (see "Drive a DAP client from bash"). **Do not** add packages to `pyproject.toml` for this.
  Only when you truly add a third-party runtime library do you need to sync three places: `pyproject.toml` + `.github/workflows/nuitka.yml`
  (`--include-package`) + `.github/workflows/pyinstaller.yml` (`--collect-submodules`).
  This skill does not involve that.

## Which path when

| Scenario | Use |
|------|-----|
| A local script crashed and you need the stack/variables | pdb post-mortem `pdb.pm()` |
| Stop at a line and step | pdb `breakpoint()` / `break` |
| Process in a container or on a remote host | debugpy `--listen` + SSH tunnel |
| Process already running and cannot restart | debugpy `--pid <PID>` attach |
| Target in another venv/Python version | debugpy (installed in that env) |
| Web service / long-running process cannot hold the terminal | debugpy `--listen`, without `--wait-for-client` |
| Node.js program | Not this skill; use node-inspect |
| Only static problems / types | Not this skill; use python-static-analysis |

## Part 1 — pdb REPL

### Key point: the agent is non-interactive, so never run bare `python -m pdb`

pdb is **interactive**. A plain `python -m pdb foo.py` stops at the `(Pdb)` prompt waiting for commands,
while the agent runs **non-interactive** subprocesses through the `bash` tool with no stdin, so it hangs or times out.
So with pdb you **must feed it the commands up front**. Three reliable ways:

**(a) Feed commands with a heredoc (most common)**: send the pdb commands line by line on stdin:
```bash
python -m pdb target.py <<'PDB'
break target.py:42
continue
print(some_var)
where
continue
quit
PDB
```
Always end with `continue` (run to the end) or `quit`; otherwise the process sits at the prompt and never exits.

**(b) `-c` preset commands + `.pdbrc`**: put common commands in `.pdbrc`, or use `-c`:
```bash
# Put .pdbrc in the current directory; pdb runs each line on startup
printf 'break target.py:42\ncontinue\npp locals()\n' > .pdbrc
python -m pdb target.py <<<'continue'
```

**(c) Breakpoints in code, with `PYTHONBREAKPOINT`**: `breakpoint()` enters pdb when hit.
In non-interactive settings, change the behavior with the environment variable or go straight to debugpy (see Part 2):
```bash
# Disable breakpoints (quickly skip every breakpoint())
PYTHONBREAKPOINT=0 python target.py
```

### Post-mortem: inspect the scene after a crash (most useful)

After the program raises an uncaught exception, jump straight into the stack at the moment of failure, with no code changes and no rerun:
```bash
# Make the script enter post-mortem pdb on crash (feed it commands to look around)
python -m pdb -c continue target.py <<'PDB'
where
up
print(locals())
quit
PDB
```
`-c continue` makes pdb run the script normally first. On a crash it stops at the exception frame, and the `where`/`up`/`print` you fed
run **at the scene of the error**. You can also do it in code:
```python
import pdb, sys
try:
    main()
except Exception:
    pdb.post_mortem(sys.exc_info()[2])   # or pdb.pm() directly when interactive
```

### Common pdb commands

| Command | Purpose |
|------|------|
| `break file:line` / `b` | Set a breakpoint (conditions allowed: `b 42, x>10`) |
| `continue` / `c` | Continue to the next breakpoint |
| `next` / `n` | Next line (do not enter functions) |
| `step` / `s` | Step into a function |
| `return` / `r` | Run until the current function returns |
| `where` / `w` / `bt` | Print the call stack |
| `up` / `down` / `u` `d` | Move up and down stack frames |
| `print expr` / `pp expr` | Evaluate / pretty-print |
| `args` / `a` | Arguments of the current frame |
| `list` / `l` | Show source at the current position |
| `!stmt` | Run any Python statement in the current frame |
| `quit` / `q` | Exit the debugger |

### Debugging tests

Enter pdb when pytest hits a failure or breakpoint:
```bash
pytest --pdb            # post-mortem on failure
pytest --trace          # stop at the start of every test
pytest -x --pdb -s      # stop at the first failure; -s lets stdin through
```
The same non-interactive caveat applies: in CI/agent environments `--pdb` needs fed commands, or locate the problem with logging/assertions instead.

## Part 2 — debugpy remote debugging (DAP)

### Server: make the target process wait for a connection

`--listen` = the target process acts as the **server**, waiting on host:port for a client to connect (most common):
```bash
# host defaults to 127.0.0.1 if omitted; --wait-for-client holds the code at the first line until a client connects
python -m debugpy --listen 5678 --wait-for-client target.py

# Debug a module instead of a file
python -m debugpy --listen 5678 -m mypackage.main

# Long-running service: without --wait-for-client the process starts normally and can be attached any time
python -m debugpy --listen 127.0.0.1:5678 -m uvicorn app:api
```

`--connect` = the reverse: the target process acts as a **client** and connects to a debugger that is **already listening** (for targets behind
NAT/firewalls that can only connect outward). The two ends always use opposite verbs: one side `--listen`, the other `connect`.

**Attach to an already-running process** (no target restart):
```bash
python -m debugpy --listen 5678 --pid 12345
```

### Security: bind only to 127.0.0.1 by default; go remote through an SSH tunnel

`--listen` on `0.0.0.0` or a public IP = **anyone who can reach that port can run arbitrary code in the target process**.
So:
- Bind only to `127.0.0.1` by default.
- For cross-machine debugging **never open a public port**. Use SSH port forwarding to map the remote 5678 to local:
  ```bash
  # Inside the remote container/host: bind locally only
  python -m debugpy --listen 127.0.0.1:5678 --wait-for-client target.py
  # Locally: tunnel remote 5678 to local 5678; the client connects to localhost:5678
  ssh -N -L 5678:127.0.0.1:5678 user@remote-host
  ```

### In-code API (when editing the script)

```python
import debugpy
debugpy.listen(5678)          # start the DAP server, same as --listen
debugpy.wait_for_client()     # block until a client connects (same as --wait-for-client)
debugpy.breakpoint()          # break here explicitly (the client stops here)
```
If the CLI (`python -m debugpy ...`) works, do not edit the script; the CLI's advantage is exactly that no debug import goes into the code.

### Drive a DAP client from bash (no IDE)

The agent has no DAP frontend like VS Code. Two ways to connect to the debugpy server:

**Preferred: an interactive client.** If the host has a debug frontend with DAP attach (such as VS Code + the Python extension,
nvim-dap), connect with `"request": "attach"` + `"connect": {"port": 5678}`. In most delivery scenarios this is where
breakpoints and stepping are handed to the frontend.

**Scripted: a one-off DAP client with anyio** (the repo already has `anyio`; **no new dependency**). DAP runs over TCP,
with messages framed as `Content-Length: N\r\n\r\n<json>`. Minimal skeleton: connect, initialize, set breakpoints, continue,
read events:
```python
# dap_probe.py — one-off script, run with uv run python dap_probe.py
import anyio, json

async def send(stream, seq, cmd, args=None):
    body = json.dumps({"seq": seq, "type": "request",
                       "command": cmd, "arguments": args or {}}).encode()
    await stream.send(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)

async def recv(stream, buf):
    while b"\r\n\r\n" not in buf[0]:
        buf[0] += await stream.receive()
    head, buf[0] = buf[0].split(b"\r\n\r\n", 1)
    n = int(dict(h.split(b": ") for h in head.split(b"\r\n"))[b"Content-Length"])
    while len(buf[0]) < n:
        buf[0] += await stream.receive()
    msg, buf[0] = buf[0][:n], buf[0][n:]
    return json.loads(msg)

async def main():
    stream = await anyio.connect_tcp("127.0.0.1", 5678)
    buf = [b""]
    seq = 1
    await send(stream, seq, "initialize", {"adapterID": "debugpy"}); seq += 1
    await send(stream, seq, "attach", {}); seq += 1
    await send(stream, seq, "setBreakpoints",
               {"source": {"path": "target.py"}, "breakpoints": [{"line": 42}]}); seq += 1
    await send(stream, seq, "configurationDone", {}); seq += 1
    for _ in range(20):                     # read a number of responses/events
        print(await recv(stream, buf))

anyio.run(main)
```
This is only a skeleton. Real step-by-step debugging must follow the DAP sequence: handle `stopped` events and send `stackTrace`/`scopes`/
`variables`/`continue`. **Unless the task truly needs scripted remote stepping, prefer pdb or an interactive frontend.**
Do not build a complex DAP client for one-off debugging.

## Recommended flow

1. **Decide where to debug first**: same machine, same process, can hold the terminal → pdb; cross-process, cross-machine, or cannot hold the terminal → debugpy.
2. **For crashes, prefer post-mortem**: `python -m pdb -c continue` lands right on the failing frame at the lowest cost.
3. **To set breakpoints and step**: locally, feed commands to pdb (heredoc/`.pdbrc`); remotely, use debugpy `--listen` + (when needed)
   an SSH tunnel, then hand off to an interactive frontend or a scripted DAP client.
4. **Install debugpy into the target temporarily or in place** (`uv run --with debugpy` or `pip install` in the target env).
   **Never touch psi-agent's `pyproject.toml` or packaging config.**
5. **Clean up**: make sure pdb sessions exit with `continue`/`quit`, close the debugpy server port when done, and `Ctrl-C` the SSH tunnel.

## Common pitfalls

- **`python -m pdb` hangs**: no commands were fed in a non-interactive environment, so the process waits on stdin at `(Pdb)`. → Preset commands with a heredoc/`.pdbrc`
  and end with `continue`/`quit`.
- **debugpy "stuck" after `--wait-for-client`**: this is **expected**; it is waiting for a client. Either connect a client,
  or drop the flag so the process runs normally (use the latter for long-running services).
- **Cannot reach remote 5678**: most likely it binds only to `127.0.0.1` (correct; do not change it to 0.0.0.0). Map the port to local through an SSH tunnel.
- **Binding `0.0.0.0`/a public IP = remote code execution risk**: do not. Open it only on a trusted isolated network when explicitly needed; prefer a tunnel.
- **`--pid` attach fails**: the target and debugpy must match in Python version and bitness, and you need the right permissions (same user / ptrace allowed).
- **Wanting to install debugpy into the agent's dependencies**: unnecessary; it belongs to the target environment being debugged, not the agent runtime.
