---
name: tmux
description: "Create and control persistent terminal sessions with `tmux` for long-running command-line work: servers, builds, training, REPLs, interactive TUIs, anything that must outlive a single command. LOAD whenever the user wants to start a background or long-running command-line process and come back to it repeatedly, attach to an existing session, open several panes or windows, send keys to a session, grab the current screen (capture-pane), or keep a process alive after the command returns. The core is a non-interactive recipe that suits the agent's one-shot bash: run detached, feed commands with `send-keys`, read the screen with `capture-pane`. Everything runs the local `tmux` through the bash tool. No Python tool wrapper, no new dependencies, no changes to pyproject / nuitka / pyinstaller. ⚠️ Windows has no native tmux: use tmux inside WSL (see below); if WSL cannot be installed, fall back to the workspace's built-in `background_start`/`background_stop`. NOT for an ordinary command that returns in seconds (use bash directly), NOT for a background process that needs no interaction or screen reading (use background_start)."
category: coding
---

# tmux: persistent terminal sessions (via the `tmux` CLI)

Use [`tmux`](https://github.com/tmux/tmux) (a terminal multiplexer) to create sessions that **outlive a single command**. The process keeps running
in a detached session, and you can come back at any time to send it keys or grab the screen to read output. The agent runs the local `tmux` only through the **bash** tool.
**No Python tool wrapper, no new dependencies, no changes to pyproject / nuitka / pyinstaller.**
This matches the other CLI-wrapper skills such as `node-inspect-debugger`, `codex` and `himalaya`.

Reply in **Chinese** by default, unless the user is clearly writing in another language.

## When to use it (versus bash / background_*)

| Situation | Use |
|------|--------|
| A command that returns within seconds to tens of seconds | The **`bash`** tool directly (default 30s timeout) |
| A background process that needs **no** interaction and no live screen | **`background_start`** / `background_stop` (built into the workspace, cross-platform) |
| A long-running process you **return to repeatedly to read the screen, feed commands, or use several panes** | **`tmux`** (this skill) |
| Scripting an interactive TUI / REPL (vim, python, psql, top…) | **`tmux`** send-keys + capture-pane |
| A service that must stay alive while you do other work and check later | **`tmux`** (detached session) |

In short: **if you need a session you can return to and send keys to, use tmux. If you only need to run something in the background and collect the result, use background_*.
If you need to run it and get the output immediately, use bash.**

## ⚠️ Iron rule for the agent: never attach, everything non-interactive

`tmux attach` takes over an **interactive live TTY session**. In the agent's one-shot, non-interactive bash it will
**hang or time out** (the same trap as the `node inspect` interactive REPL). So the agent **never runs `tmux attach`**.
It drives a detached session non-interactively with these three moves:

1. **`new-session -d`** creates a session in the background (`-d` = detached, no TTY, returns immediately).
2. **`send-keys`** feeds commands or keystrokes into the session (it only executes with `Enter`).
3. **`capture-pane -p`** prints the current screen to stdout for you to read.

When a human really needs to attach and interact, **give the attach command to the user to run in their own terminal**. Do not attach inside the bash tool.

## Core recipe (use this)

Give sessions **stable, predictable** names (such as `build`, `train`, `srv`) so later calls can find them by name.

### 1. Create a session and start a long-running process

```bash
# Create a detached session "srv" running a long-lived server
tmux new-session -d -s srv 'python -m http.server 8000'

# Or: create an empty session first, then feed commands (more flexible, step by step)
tmux new-session -d -s build
tmux send-keys -t srv 'npm run build 2>&1 | tee build.log' Enter
```

- `-d` is detached and **returns immediately**; the process keeps running in the session.
- `-s <name>` sets the session name. If a session with that name exists you get `duplicate session` → check with `has-session` first.
- The `send-keys` string is **the keys to type**. The command **must** be followed by a literal `Enter` argument (a carriage return),
  or the command is only typed, not run. Special keys: `C-c` (Ctrl-C), `C-d`, `Escape`, `Space` and so on.

### 2. Read the screen (get output): `capture-pane`

```bash
tmux capture-pane -t srv -p              # print the visible screen to stdout
tmux capture-pane -t srv -p -S -1000     # also grab 1000 lines of history (-S = start line)
tmux capture-pane -t srv -p -S -         # grab the whole history (may be long)
```

- `-p` prints to stdout (without `-p` it goes to a buffer). `-t <target>` is the target session or pane.
- **Poll** long-running processes: after `send-keys`, `sleep` a second or two before `capture-pane`. Do not expect output instantly.
- If you only care about the tail, pipe the capture through `| tail -n 40`.

### 3. Check whether the session or process is still alive

```bash
tmux has-session -t srv 2>/dev/null && echo alive || echo gone   # does the session exist
tmux list-sessions                                                # list all sessions (alias ls)
tmux list-panes -t srv -F '#{pane_pid} #{pane_current_command}'   # what is running in the pane
```

### 4. Feed commands to an interactive program (REPL / TUI)

```bash
tmux new-session -d -s py 'python3'
tmux send-keys -t py '2 + 40' Enter
sleep 1
tmux capture-pane -t py -p | tail -n 5     # shows 42
tmux send-keys -t py 'exit()' Enter        # leave the REPL
```

To stop a stuck foreground process: `tmux send-keys -t <s> C-c` (sends Ctrl-C). Do not rush to kill the session.

### 5. Multiple windows / panes (several things in one session)

```bash
tmux new-window   -t srv -n logs 'tail -f build.log'   # new window (its own full screen)
tmux split-window -t srv -h 'htop'                     # split off a pane horizontally
# Target a specific window/pane: -t srv:logs or -t srv:0.1 (session:window.pane)
tmux capture-pane -t srv:logs -p
```

### 6. Clean up: end the session

```bash
tmux kill-session -t srv        # end one session (and its processes)
tmux kill-server                # ⚠️ ends ALL sessions (affects other people and tasks; use with care)
```

**When done, run `kill-session`.** Do not leave sessions and processes behind. **Do not** casually run `kill-server`:
it kills **every** tmux session on the machine and may hit the user's or other tasks' sessions.

## ⚠️ Windows: no native tmux, alternatives

tmux is a Unix program. **There is no native Windows version** (not in Git-Bash or MSYS2 either). Probe first:

```bash
command -v tmux >/dev/null && tmux -V || echo "no native tmux"
```

Pick a route in this order and **use the first that works**:

### First choice: tmux inside WSL (real tmux semantics)

A Windows machine with WSL can run real tmux in a Linux distribution, behaving exactly as on macOS/Linux.

```bash
command -v wsl >/dev/null && echo "wsl present"        # confirm wsl exists
wsl -e tmux -V                                          # tmux version inside WSL
wsl -e tmux new-session -d -s srv 'python3 -m http.server 8000'
wsl -e tmux send-keys -t srv 'echo hi' Enter
wsl -e tmux capture-pane -t srv -p
wsl -e tmux kill-session -t srv
```

- Pattern: prefix each `tmux …` command above with `wsl -e`; keep the other arguments as they are.
- If tmux is not installed in WSL, guide the user to install it in the distribution (**a user action; the agent does not run it**):
  Ubuntu/Debian `sudo apt install tmux`, Fedora `sudo dnf install tmux`, Alpine `apk add tmux`.
- ⚠️ **Paths and processes cross a boundary**: tmux in WSL sees the **Linux file system**; Windows drives are at
  `/mnt/c/...`. Processes in the session live in the WSL namespace, and Windows `tasklist` cannot see them. To work on
  Windows files, convert paths to `/mnt/c/Users/...`.
- A tmux server started in WSL stays resident, and **sessions persist** across separate `wsl -e` calls (same server).
  So the `srv` session made by `new-session` is still found by a later `wsl -e tmux capture-pane -t srv`.

### Fallback: no WSL possible, use the workspace's built-in `background_start` / `background_stop`

If there is no WSL either and a process must outlive a single command, fall back to the workspace's **native cross-platform background process tools**
(on Windows they go through PowerShell / Git-Bash, with no external dependencies):

```
background_start(command="python -m http.server 8000", process_id="srv")
  → returns process_id; the process keeps running detached
background_list()                        # see live background processes (process_id/pid/alive/command)
background_stop(process_id="srv")        # end it
```

**Capability comparison (be clear about what is missing; do not pretend they are equivalent):**

| Capability | tmux / WSL-tmux | background_start |
|------|-----------------|------------------|
| Process outlives a single command | ✅ | ✅ |
| Cross-platform, zero external dependencies | ❌ (needs tmux/WSL) | ✅ |
| Read the live screen with `capture-pane` | ✅ | ❌ (only if the process redirects to a log file, read later with bash) |
| Send keys / drive a TUI or REPL | ✅ `send-keys` | ❌ |
| Multiple windows / panes | ✅ | ❌ |
| Attach back for manual takeover | ✅ (user's terminal) | ❌ |

So: **reading the screen, sending keys, multiple panes or interaction → tmux only (WSL-tmux on Windows). A process that just needs to run quietly in the background
and give a result later → background_start is simpler and cross-platform.** When falling back to background_start, have the command
redirect its output to a log file (`… > run.log 2>&1`), then read `run.log` with bash as your "screen".

## Common pitfalls

| Symptom | Cause / fix |
|------|-------------|
| `tmux: command not found` | Not installed. macOS `brew install tmux`; Linux via the package manager; **Windows has no native version** → use WSL as above, or fall back to `background_start` |
| bash tool **hangs / times out** | Ran `tmux attach` or a bare interactive command in one-shot bash → **never attach**; use `new-session -d` + `send-keys` + `capture-pane` |
| `send-keys` command did not run | Missing trailing literal `Enter` → follow the command string with an `Enter` argument |
| `duplicate session: <name>` | A session with that name exists → check with `tmux has-session -t <name>` first, then reuse, rename or `kill-session` |
| `capture-pane` output is empty or stale | The command has not produced output yet / captured too early → `sleep` a second or two after `send-keys`; add `-S -1000` for history |
| `can't find session` / `no server running` | The session ended or the server is not running → check with `list-sessions`; under WSL make sure it is the **same** `wsl -e` server |
| `no current client` / `open terminal failed: not a terminal` | Ran a command that needs a client (such as attach) without a TTY → create sessions only with `-d` and target with `-t`; do not rely on a "current client" |
| `tmux -V` in WSL says not installed | tmux is missing **inside the WSL distribution** (unrelated to Windows) → guide the user to install it there with `apt/dnf/apk` |
| Cannot see Windows files from WSL | Windows drives are at `/mnt/c/...`; WSL and Windows have separate file systems and process spaces → convert paths to `/mnt/<drive letter>/...` |
| Sessions or processes left behind | Forgot to clean up → `kill-session -t <name>` when done; do not use `kill-server` (kills all sessions) |
| Need older scrollback content | Only the visible screen is captured by default → `capture-pane -p -S -<N>` (or `-S -` for the whole history) |

## Related skills

- **Just run in the background and collect the result, no interaction**: the workspace's built-in `background_start` / `background_stop` (see the table above).
- **Debug Node runtime values**: `skills/node-inspect-debugger/SKILL.md`.
- **Delegate a whole coding task to another agent**: `skills/codex/SKILL.md`, `skills/claude-code/SKILL.md`.
