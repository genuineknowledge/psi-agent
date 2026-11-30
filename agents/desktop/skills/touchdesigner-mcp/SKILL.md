---
name: touchdesigner-mcp
description: "Control a running TouchDesigner instance through twozero MCP: create operators (create_operator), set parameters (set_operator_pars), wire them (outputConnectors/inputConnectors), run Python (execute_python), inspect the network, errors and performance, and take preview screenshots to build real-time visuals. 36 native tools over Streamable HTTP to the local TD (default 127.0.0.1:40404). LOAD whenever the user wants AI to operate or build a TouchDesigner project: create, edit or wire operators, inject parameters, run TD Python, inspect network structure or operator errors, screenshot the output, record output, or make audio-reactive, generative, particle, 3D or feedback real-time visuals. NOT for read-only understanding of an existing image (image-understanding), one-click cloud text-to-image (image-generation), local pixel or geometry processing (media-graphics), or rendering with a ComfyUI node graph (comfyui)."
category: creative
---

# TouchDesigner (twozero MCP)

Use this skill to drive **twozero MCP**, a free plugin installed into a **running TouchDesigner instance**. It exposes **36 native tools** to the agent: create operators, set parameters, wire them, run TD Python, read and write DAT/CHOP, take preview screenshots, and inspect the network, errors and performance. With these you build real-time visuals (audio-reactive, generative, particles, 3D, feedback).

Architecture in one line:

```
haitun agent  ──Streamable HTTP──▶  twozero.tox(inside TD, 127.0.0.1:40404)  ──▶  TD Python environment
```

- The **connection layer** is a `.tox` component in TouchDesigner (`twozero.tox`). It starts an MCP server inside the TD process, listening on local port **40404** (Streamable HTTP). It is **not** a pip package, **not** a standalone executable, and **cannot** be started by the agent. The user must have TD open with the plugin installed.
- The **execution layer** is the 36 `td_*` tools. This skill exposes them as agent tools through the repo's existing `_mcp.py` MCP bridge (see "Wire into psi-agent" below), or the user uses them directly in another MCP client.

> This is an operating guide, not the only source of truth. TouchDesigner and twozero change fast; operator types, parameter names and tool signatures may all change. Before concluding that something does not exist, trust what `td_get_par_info`, `td_get_operators_info` and `td_get_docs` actually return on the live instance. Do not force names from memory (especially parameter names from old TD versions).

## Call-surface rules (avoid spinning)

- Accept only tool names that really exist in this turn's `tools` list (the entry points this skill names, such as `td_*`). **Never** invent variants or a fake dispatcher from the docs and retry under new names.
- Parameter names follow this skill and the tool schema. Do not guess keywords.
- If the call returns `Tool … not found`, invalid JSON arguments, `unexpected keyword` / missing required: **stop retrying with renamed tools or tweaked arguments at once**. Rescan this turn's `tools` and the target parameter schema, then call again. After two such failures in a row, the runtime refuses further calls and sends an explanation.

## When to use

- The user wants **AI to operate or build a TouchDesigner project**: create operators (TOP/CHOP/SOP/DAT/COMP/MAT), change parameters, wire them into a network, run TD Python scripts.
- The user wants to **inspect or debug** a TD network: view structure (`td_get_network`), check operator errors (`td_get_errors`), check performance (`td_get_perf`), screenshot the current output (`td_get_screenshot`).
- The user wants **real-time visuals**: audio-reactive, generative, particles, 3D, feedback loops; or wants to **record output** (`moviefileoutTOP`).

**Do not use this skill when:**

- The user only wants to **understand or describe an existing image** → `skills/image-understanding` (`describe_image`).
- The user only wants **one-click cloud text-to-image** → `skills/image-generation` (`generate_image` tool).
- The user only wants **local pixel, geometry or frame-extraction processing** → `skills/media-graphics`.
- The user wants a **ComfyUI node graph** to render images, video or audio → `skills/comfyui` (a separate engine).

## Safety model (highest priority)

- **No auth, local only.** twozero MCP listens only on `127.0.0.1:40404` and has **no authentication at all**; any local process can send commands. Confirm you are connected to the user's own local TD. Never expose the port to the network or put a reverse proxy in front of it.
- **`td_execute_python` = arbitrary code execution.** It runs as the TD process user, with **unrestricted** access to TD's full Python environment and the file system. Think through side effects before running Python (it can delete files, write to disk, change the project, send data out). **Prefer native `td_*` tools**; fall back to `td_execute_python` only for complex multi-step logic.
- **Announce destructive actions first.** `td_project_quit` (closes the user's project; unsaved changes are lost), bulk creating or deleting operators, overwriting the user's existing nodes, writing files on the user's disk: state the impact before acting. Never delete, close or overwrite unattended.
- **Long tasks / GPU load.** Recording video or running heavy networks keeps the GPU saturated for a long time. Tell the user before starting.
- **Write artifacts to disk, then deliver.** Save screenshots and recordings to the workspace, then deliver them with `[SEND:<absolute-path>]`. Do not stuff large files into the chat.

## Setup / connection (one-time)

twozero is a **plugin inside TD**. The agent cannot start TD; it can only guide the user through the one-time setup, then probe the port.

**One-time steps on the user's side (guide the user; the agent cannot do them):**

1. Open the **TouchDesigner** project to operate on (TD 2025.32+ recommended; older versions use different parameter names).
2. Get `twozero.tox`, drag it into the TD network editor, and click **Install**.
3. Click the twozero icon → **Settings → mcp → "auto start MCP" → Yes**, so MCP starts automatically.
4. Confirm MCP is running locally on **40404**.

**Agent-side probe (with `bash`):**

```bash
# Is the port open (fastest liveness probe)
nc -z 127.0.0.1 40404 && echo "twozero MCP: READY" || echo "twozero MCP: not ready (have the user install twozero.tox in TD and enable MCP)"

# Health check: returns JSON with instance PID, project name, TD version
curl -s http://127.0.0.1:40404/mcp | head -c 400
```

When the probe fails, **tell the user plainly** that TD is not open, twozero is not installed, or MCP is not enabled. Do not pretend you are connected. When TD is not running, none of this skill's tools work. That is why it is a **skill rather than a resident tool**: a resident tool connects to the server at import time, so a closed TD would break the whole tool registration (`_mcp` discovers tools at import time).

## Wire into psi-agent (expose the 36 tools to the agent)

The repo ships a `tools/_mcp.py` bridge. Write a declaration function decorated with `@mcp` that returns an MCP server config. At **import time** it connects to the server, calls `list_tools()`, and generates an agent-callable function for each tool (tool names get a `<function-name>_` prefix by default). twozero uses Streamable HTTP; example config:

```python
# tools/touchdesigner.py  — add only if the user wants td_* tools resident; by default use this skill on demand
from tools._mcp import mcp

@mcp
def td():
    """Control the local TouchDesigner through twozero MCP. Requires TD running with twozero MCP enabled on 127.0.0.1:40404."""
    return {"transport": "http", "url": "http://127.0.0.1:40404/mcp", "prefix": ""}
```

**Two caveats:**

- twozero tool names already carry the `td_` prefix (`td_create_operator` and so on). `_mcp.py` adds `<function-name>_` by default (here `td_`), producing the double prefix `td_td_create_operator`. **You must pass `prefix=""`** (the `_mcp.py` declaration supports a `prefix` key; an empty string adds no prefix).
- **It connects to the server at import time.** `@mcp` calls `_discover()` against 40404 when the module imports. If TD is not open it raises and drags down tool registration. twozero is by nature an optional backend that exists only while the user has TD open, so **resident registration is not recommended by default**. Prefer using this skill on demand (probe the port when needed, then call the tools). If you make it resident, accept that the module fails to load and the registry skips it when TD is closed.

> In short: **default to the skill** (guide, probe, call by tool name). Add `tools/touchdesigner.py` only when the user explicitly wants `td_*` as always-present agent tools, and handle both `prefix=""` and the import-time connection.

## The 36 native tools (by category)

These are the tools twozero exposes (names include the `td_` prefix). **Do not memorize parameter names.** Before use, check the exact signature for the current version with `td_get_par_info` / `td_get_docs`.

| Category | Tools |
|------|------|
| **Core** | `td_execute_python`, `td_create_operator`, `td_set_operator_pars`, `td_get_operator_info`, `td_get_operators_info`, `td_get_network`, `td_get_errors`, `td_get_par_info`, `td_get_hints`, `td_get_focus` |
| **R/W** | `td_read_dat`, `td_write_dat`, `td_read_chop`, `td_read_textport` |
| **Visual** | `td_get_screenshot`, `td_get_screenshots`, `td_get_screen_screenshot`, `td_navigate_to` |
| **Search** | `td_find_op`, `td_search` |
| **System** | `td_get_perf`, `td_list_instances`, `td_get_docs`, `td_agents_md`, `td_reinit_extension`, `td_clear_textport` |
| **Input automation** | `td_input_execute`, `td_input_status`, `td_input_clear`, `td_op_screen_rect`, `td_click_screen_point`, `td_screen_point_to_global` |
| **Admin / dev** | `td_project_quit`, `td_test_session`, `td_dev_log`, `td_clear_dev_log` |

## Core workflow

### 1. Create operators (prefer native tools)

```text
td_create_operator(type="noiseTOP",  parent="/project1", name="bg",  parameters={"resolutionw": 1280, "resolutionh": 720})
td_create_operator(type="levelTOP",  parent="/project1", name="brightness")
td_create_operator(type="nullTOP",   parent="/project1", name="out")
```

- **Operator types** use TD class names (`noiseTOP`, `levelTOP`, `nullTOP`, `moviefileoutTOP`, `constantCHOP`…). If unsure, look them up with `td_search` / `td_get_docs`.
- **NEVER guess parameter names.** First call `td_get_par_info(type=...)` for that operator type to get the real parameters, then pass `parameters={...}`. Old training data is often wrong for TD 2025.32.

### 2. Set parameters

```text
td_set_operator_pars(path="/project1/bg", parameters={"roughness": 0.6, "monochrome": true})
```

### 3. Wire operators (no native tool; go through `td_execute_python`)

twozero has **no** dedicated wiring tool. Wire with TD Python's `outputConnectors` / `inputConnectors`:

```text
# td_execute_python:
op('/project1/bg').outputConnectors[0].connect(op('/project1/fx').inputConnectors[0])
```

### 4. Bulk create and wire in one go (td_execute_python)

For multi-step logic (create a chain of operators, then connect them in order), fall back to a Python script:

```python
# td_execute_python script:
root = op('/project1')
nodes = []
for name, optype in [('bg', noiseTOP), ('fx', levelTOP), ('out', nullTOP)]:
    n = root.create(optype, name)
    nodes.append(n.path)
# Connect in order as a chain
for i in range(len(nodes) - 1):
    op(nodes[i]).outputConnectors[0].connect(op(nodes[i + 1]).inputConnectors[0])
result = {'created': nodes}
```

### 5. Verify / capture output

```text
td_get_errors(path="/project1", recursive=true)     # check errors first; do not assume success
td_get_perf()                                       # frame rate / cook time
td_get_operator_info(path="/project1/out", detail="full")
td_get_screenshot(path="/project1/out")             # capture an operator's output; save to disk, then deliver with [SEND:]
```

**Convention:** after building or changing a network, first confirm with `td_get_errors` that there are no red-box errors, then send the user a screenshot. Do not declare success just because the tool reported no error; operators in TD can carry their own errors and warnings.

### 6. Record video (td_execute_python)

```python
# td_execute_python script:
root = op('/project1')
rec = root.create(moviefileoutTOP, 'recorder')
op('/project1/out').outputConnectors[0].connect(rec.inputConnectors[0])
rec.par.type = 'movie'
rec.par.file = '/tmp/output.mov'
rec.par.videocodec = 'prores'     # macOS; or 'mjpa' as fallback. H.264/H.265/AV1 need a Commercial license
rec.par.record = True
```

## Version / license notes

- **NEVER guess parameter names**: call `td_get_par_info` first. twozero stresses this as its top rule (old TD parameter names differ from 2025.32).
- **Prefer native tools; use Python only for complex work.** Do not write `td_execute_python` for anything `td_create_operator` / `td_set_operator_pars` can do.
- **Non-Commercial TD** caps resolution at **1280×1280**. For larger output use `outputresolution = 'custom'` (and the matching license).
- **Codecs**: `prores` (macOS) / `mjpa` fallback work; H.264 / H.265 / AV1 need a **Commercial** license.

## Troubleshooting

| Symptom | Cause / fix |
|------|-------------|
| `nc` / `curl` cannot reach 40404 | TD not open / twozero.tox not installed / MCP not enabled → guide the user through the four Setup steps above; confirm the project is running. |
| An operator `type` is reported as nonexistent | Misspelled class name, or this TD version lacks the operator → look up the real class name with `td_search` / `td_get_docs`. |
| `set_operator_pars` reports an invalid parameter name | The name was guessed → get real names with `td_get_par_info(type=...)`, then pass them. |
| Operators created but the output does not change | Most likely **not wired**, or not wired into the output chain → connect with `outputConnectors/inputConnectors`; inspect with `td_get_network`. |
| Operator shows a red box but the tool reported no error | Tool success ≠ error-free network → call `td_get_errors(recursive=true)` explicitly. |
| Resolution clipped to 1280 | Non-Commercial cap → `outputresolution='custom'` (needs a license). |
| Recording is empty / encoding fails | Codec needs a license (H.264/H.265/AV1) → switch to `prores`/`mjpa`; confirm `rec.par.record=True` and an input is connected. |
| Tool names become `td_td_*` after wiring into psi-agent | `_mcp` double prefix → pass `prefix=""` in the declaration (see "Wire into psi-agent"). |

## Related skills

- **`comfyui`**: a separate generation engine (node-based image, video and audio; HTTP+WS API). Use this skill for **real-time visuals or operating a TD project**; use `comfyui` to run a ComfyUI workflow.
- **`image-generation`** (`generate_image`): one-click cloud text-to-image, zero ops.
- **`image-understanding`** / **`media-graphics`**: read-only image understanding / local pixel and geometry processing; no TD involved.

This skill belongs to **creative**: creative output such as real-time visuals built with TouchDesigner.
