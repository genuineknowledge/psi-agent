---
name: node-inspect-debugger
description: "Debug Node.js programs with Node's built-in `--inspect` / `node inspect` over the Chrome DevTools Protocol (CDP). LOAD whenever the user wants to: debug a Node/JS script (\"调试一下\"), see a variable/expression's value when execution reaches a line, find a bug that only shows at runtime, view the call stack, read values at a breakpoint, attach to an already-running Node process (--inspect / -p <pid>), or get the CDP WebSocket endpoint for Chrome DevTools. The core is the non-interactive probe mode `node inspect --probe <file>:<line> --expr <expr> --json`: no interactive REPL; one command evaluates at a given source location and prints the result, which suits an agent best. Everything runs the local `node` through the bash tool; no new Python dependencies, no changes to pyproject / nuitka / pyinstaller. NOT for browser front-end JS debugging (that is the page's DevTools), and NOT for installing node/nvm itself."
category: coding
---

# Node.js debugging: `--inspect` + Chrome DevTools Protocol (via `node inspect`)

Debug Node.js programs with **Node's built-in** inspector. Node exposes a
**Chrome DevTools Protocol (CDP)** endpoint through the `--inspect` family of switches, and the **`node inspect`** subcommand that ships with node
is itself a CDP client. The agent only needs to run the local `node` through the **bash** tool. **No Python tool wrapper, no new
dependencies, no changes to pyproject / nuitka / pyinstaller**, like the `codex`, `himalaya` and `huggingface-hub`
CLI-wrapper skills.

Answer in **Chinese** by default, unless the user clearly uses another language.

## When to use

- The user gives a Node/JS script and asks you to "调试一下 / 看看为什么结果不对" ("debug this / see why the result is wrong").
- You want **the value of a variable/expression when execution reaches a line** (cleaner than flooding `console.log`).
- The bug only shows at runtime, so you need to read values, inspect object structure and view the call stack on the real execution path.
- You need to **attach to an already-running Node process** (a service, a script) to inspect its state.
- You need the **CDP WebSocket endpoint** to hand to Chrome DevTools / VS Code for graphical debugging.

**Not for**: front-end JS in a browser page (use the page's own DevTools); installing node / nvm itself;
pure static code review (just read the code; no debugger needed).

## Preferred path: `--probe` non-interactive probe mode (the agent uses this)

Newer Node (from v22 on) ships a **non-interactive** mode in `node inspect`: place "probes" at given source
locations; each time execution reaches one it evaluates and prints, then exits on its own. **No interactive REPL; one bash command
does it.** This is the way an agent should use most.

```bash
node inspect \
  --probe app.js:10   --expr "user" \
  --probe utils.js:5  --expr "config.options" \
  --json --preview --timeout 15000 \
  -- app.js --arg-for-app=foo
```

- `--probe <file>:<line>[:<col>]` **must be immediately followed** by one `--expr <expr>`; they come in pairs.
- `<line>` / `<col>` are **1-based**. When the column is omitted, the probe binds to the **first executable column** of that line.
- You may put several `--probe`s at one location (they share one pause and scope); `--expr`s are evaluated in command-line order.
- `--json` gives machine-readable JSON; `--preview` adds V8 object previews (so you can see object/array fields).
- `--timeout <ms>` is a global timeout (default 30000). Set it lower for scripts that may hang, so bash does not wait idle.
- Everything after `--` is **Node flags / arguments for the script being debugged**.
- The probe process **exits normally with code 0** (unless it errors itself). Errors in the debugged target appear as a terminal
  `error` event in the report instead of crashing the process.

Reading results: `results` in the JSON is an array of events. A hit is `{"event":"hit", "result":{...}}`,
with the value in `result.value` / `result.preview.properties`. A miss is `{"event":"miss"}`.
There is usually a final `{"event":"completed"}`.

## ⚠️ Windows path matching pitfall (the easiest to hit)

The `<file>` in `--probe` is **matched as a path suffix against the script URL Node actually loads** (anchored at a path separator),
**not** the path string you passed on the command line. On Windows / Git-Bash:

- Passing `--probe /tmp/foo.js:3` often **misses everything**, because Node loads the URL
  `file:///C:/Users/.../Temp/foo.js`, and the POSIX `/tmp/...` suffix does not match.
- **Fix: use the bare filename** as the suffix, e.g. `--probe foo.js:3`. It almost always hits.
- If several files share the name and you need to narrow it, use **a suffix fragment of the real Windows path**:
  get `C:\Users\...\foo.js` with `cygpath -w /tmp/foo.js` first, then take a tail (such as `Temp/foo.js`;
  forward slashes are fine) as the `--probe` file.
- The line must match the **real source line number**. If a line misses, try an adjacent executable line (declaration lines sometimes do not bind;
  see the next point).

**Do not put a probe on the declaration line of a `let`/`const` variable** to read it; it may throw `ReferenceError` (TDZ).
To read a `const x = ...`, put the probe on a line **after it**.

## Traditional path: `--inspect` + CDP endpoint (when you need a GUI / attach)

Start a Node process with the inspector and get the CDP WebSocket endpoint:

```bash
# --inspect-brk stops on the first line and waits for a debugger; --inspect runs normally
node --inspect-brk=127.0.0.1:9229 app.js &
sleep 1
# get the CDP endpoint (webSocketDebuggerUrl is the CDP ws address)
curl -s http://127.0.0.1:9229/json/list
```

- `--inspect[=host:port]`: run normally with the inspector open (default `127.0.0.1:9229`).
- `--inspect-brk`: **break** on the first line of user code and wait for a client to connect before continuing (good for debugging from the start).
- `--inspect-wait`: wait for a debugger to connect before starting to run (does not necessarily break on the first line).
- **If the port is taken, it increments from 9229.** With several processes, set different ports or use `:0` to let the OS pick one.
- The `webSocketDebuggerUrl` (`ws://...`) returned by `curl http://host:port/json/list` is the
  CDP endpoint. Hand it to Chrome (`chrome://inspect`), VS Code or any CDP client.
- **Security**: an inspector port = an entry point for arbitrary local code execution. **Bind only to `127.0.0.1`; never bind `0.0.0.0` /
  a public interface.** When done, **end the process promptly** to close the port.

### Attaching to a running process

```bash
node inspect -p <pid>              # attach by PID (signals the target to open the inspector)
node inspect 127.0.0.1:9229        # connect to an endpoint already started with --inspect
```

Combined with `--probe`/`--expr`, you can also read values non-interactively from an attached target.

## ⚠️ Do not run the interactive `node inspect` REPL in a one-shot bash

Running `node inspect app.js` without `--probe` enters the **interactive debugging REPL** (commands such as `cont`/`next`/`step`/
`repl`/`exec`). It needs a live TTY session and **hangs/times out in the agent's one-shot, non-interactive bash**
(feeding commands with a heredoc stalls until the timeout).

- **Prefer the `--probe` non-interactive mode** for questions like "what is the value at this point".
- When a human needs to step interactively, **give the command to the user to run in their own terminal**. Do not start a REPL in the bash tool.
- If you must script interaction, start an endpoint with `--inspect` and use a real CDP client instead of feeding the REPL.

## Cleanup

- `node --inspect*` processes started in the background **must be ended after use** (note the PID and `kill` it, or on Windows
  `taskkill //F //PID <pid>`). **Do not** run a blanket `taskkill //F //IM node.exe`; it kills the user's
  other node programs.
- Clean up temporary debug scripts and log files when done.

## TypeScript / transpiled code

What gets debugged is **the JS that actually runs**. If you run `ts-node`/compiled output, `--probe` line numbers must match **the file actually loaded
at runtime** (the compiled `.js`, or the URL Node loads when there is a source map), not the lines of your hand-written
`.ts` source. When unsure, start an endpoint with `--inspect` first and check the `url` in `/json/list` to confirm which file is loaded.
