---
name: comfyui
description: "Generate images, video and audio with ComfyUI: install, launch and manage ComfyUI, install custom nodes and models, then submit workflows through the HTTP + WebSocket API with parameter injection (change prompt, seed, size and so on), watch progress and fetch outputs. Lifecycle uses the official comfy-cli (comfy install/launch/node/model); execution uses ComfyUI's built-in REST (POST /prompt, GET /history, GET /view) + WebSocket (/ws) API. LOAD whenever the user wants a local or self-hosted ComfyUI to generate images, video or audio, run a workflow (API-format JSON), queue a prompt, manage nodes or models, check the queue or history, or download results. NOT for one-click cloud text-to-image (use the image-generation skill + generate_image tool), NOT for read-only understanding of an existing image (image-understanding)."
category: creative
---

# ComfyUI (images / video / audio)

Use this skill to drive **ComfyUI**, an open-source node-based generation engine that produces **images, video and audio**. It has two layers:

- **Lifecycle** uses the official **`comfy-cli`** (an external CLI, `pip install comfy-cli`): install ComfyUI, start and stop the server, install custom nodes, download models, inspect the environment. Run all of it through the `bash` tool.
- **Execution** uses ComfyUI's built-in **REST + WebSocket API**. Inject parameters into an **API-format workflow (node graph JSON)**, queue it with `POST /prompt`, connect to `ws://.../ws` to watch progress until done, then `GET /history/{id}` for output filenames and `GET /view` to download them to disk. This layer uses **inline Python** (`python -c` or a temporary script in `bash`, with the repo's installed `aiohttp`) or `curl`. **This skill wraps no Python tool and adds no dependency.**

> This is an operating guide, not the only source of truth. ComfyUI and comfy-cli change fast; nodes, flags and endpoints may all change. Before concluding that something does not exist, trust the live `comfy --help`, `/object_info` and the user's actual workflow JSON. Do not force things from memory.

## When to use

- The user wants to run a **ComfyUI workflow / prompt graph** to generate images, video or audio, especially with **parameter injection** (swap positive/negative prompts, change seed, width/height, steps, swap checkpoint/LoRA, batch generation).
- The user wants to **manage ComfyUI itself**: install, start/stop the server, install or update custom nodes, download models, check environment and paths.
- The user needs **queueing and retrieval**: check the queue (`/queue`), check history (`/history`), download outputs (`/view`), interrupt execution.

**Do not use this skill when:**
- The user only wants **one-click cloud text-to-image** → use the `generate_image` tool + `skills/image-generation/SKILL.md`; no server to run.
- The user only wants to **understand or describe an existing image** → `skills/image-understanding/SKILL.md` (`describe_image`).
- The user only wants **local pixel or graphics processing** (rendering, segmentation, frame extraction, gcode) → `skills/media-graphics`.
- Speech synthesis and recognition have dedicated tools → `text-to-speech` / `speech-to-text` (unless you specifically want ComfyUI's audio nodes to run a workflow).

## Safety model (highest priority)

- **Leave no trace of credentials.** CivitAI / HuggingFace tokens (`CIVITAI_API_TOKEN` / `HF_API_TOKEN`) and the ComfyUI server address are **never printed, written into a workflow or committed**. When downloading models, prefer passing the token as an environment variable (comfy-cli states that env-var tokens are not persisted to config). Do not use `--set-*-token` to write tokens into the user's config unless the user asks.
- **Connect only to the ComfyUI host the user specified** (default `127.0.0.1:8188`). Never send workflows, prompts or outputs to third-party services.
- **Write outputs to the workspace**, then deliver with `[SEND:<absolute-path>]` (see below). Do not stuff large files into the chat.
- **Be careful with destructive actions**: `comfy model remove`, deleting a workspace, bulk model downloads (tens of GB of disk), installing custom nodes of unknown origin (a custom node is arbitrary Python, i.e. running third-party code). Tell the user the impact before acting. Never delete or install unattended.
- **Announce long tasks first.** A large workflow can saturate the GPU for a long time. Tell the user before queueing a big batch or video generation.
- **Server exposure.** `comfy launch -- --listen 0.0.0.0` exposes ComfyUI to the network with **no auth by default**. Unless the user explicitly wants it, listen only on `127.0.0.1`. If it must be exposed, remind the user to add a reverse proxy or auth.

## Setup / lifecycle (comfy-cli)

`comfy-cli` is an external CLI (PyPI package `comfy-cli`, needs Python ≥3.10), not a dependency of this repo. When it is missing, `bash` reports `comfy: command not found`. Pass that on to the user truthfully; do not pretend it worked. Installing ComfyUI and downloading models are **user-level, resource-heavy** operations; the agent only guides.

```bash
comfy --version 2>&1 || echo "comfy-cli not installed"     # probe first
pip install comfy-cli                               # install the CLI
comfy --help 2>&1 | head -40                        # exact commands/flags for this version (changes fast; trust this)

# Install ComfyUI (default ~/comfy; -y non-interactive). Or pick a location with --workspace=<path>
comfy install                                       # includes ComfyUI-Manager; --skip-manager skips it
comfy --workspace=/path/to/comfy install            # install into a given workspace

# Workspace selection: one of --workspace=<path> / --recent / --here; or set a default first
comfy set-default /path/to/comfy
comfy which                                         # show the current target workspace path
comfy env                                           # show environment, background instances, run state
```

### Start / stop the server

```bash
comfy launch                                        # start in foreground (default 127.0.0.1:8188)
comfy launch --background                           # start in background (manage in comfy env, stop with comfy stop)
comfy launch --background -- --port 8188 --listen 127.0.0.1   # everything after `--` passes through to ComfyUI
comfy stop                                          # stop the background instance

# Wait until ready (submit only once REST responds)
curl -s http://127.0.0.1:8188/system_stats >/dev/null && echo "ComfyUI ready" || echo "ComfyUI not up yet"
```

Everything after `--` is a native ComfyUI flag (such as `--cpu`, `--lowvram`, `--port`, `--listen`). **Only `--listen 0.0.0.0` exposes it externally, with no auth**; see the safety model.

### Custom nodes

```bash
comfy node show all --channel recent                # list installable nodes
comfy node simple-show installed                    # list installed
comfy node install comfyui-impact-pack              # install (custom node = arbitrary Python; confirm it is trusted first)
comfy node update all                               # update all
comfy node save-snapshot                            # save a snapshot; restore-snapshot <name> restores
```

After installing nodes you usually **must restart ComfyUI** (`comfy stop`, then `comfy launch --background`) for them to load.

### Models

```bash
# URL can be a CivitAI page / HuggingFace file URL / direct link; --relative-path picks the subdirectory
comfy model download --url <URL> --relative-path models/checkpoints
CIVITAI_API_TOKEN=xxx comfy model download --url <civitai-url> --relative-path models/loras
HF_API_TOKEN=xxx      comfy model download --url <hf-file-url> --relative-path models/checkpoints
comfy model list                                    # list installed models
```

Prefer passing tokens temporarily as **environment variables** (not persisted). `--set-civitai-api-token` / `--set-hf-api-token` write into the user's config; do not use them unless the user asks.

## Core workflow: run a workflow through the API (parameter injection)

The ComfyUI server runs on aiohttp, with a REST API and one WebSocket. **Key prerequisite: the workflow must be "API format" JSON** (a dict of node id → `{class_type, inputs}`), not the regular workflow saved from the canvas. In the ComfyUI web UI, **enable "Enable Dev mode Options" in Settings → use "Save (API Format)"** to export. If the user gives a regular-format workflow, ask them to export the API format first.

**Parameter injection = editing the `inputs` field of the relevant node in this JSON**, then submitting:

- Positive/negative prompt: edit `inputs.text` on the `CLIPTextEncode` node.
- Random seed: edit `inputs.seed` on the `KSampler` node.
- Size/batch: edit `inputs.width/height/batch_size` on `EmptyLatentImage`.
- Swap model: edit `inputs.ckpt_name` on `CheckpointLoaderSimple` (the name must match an installed model; see Troubleshooting).

### Endpoint reference

| Method | Endpoint | Purpose |
|------|------|------|
| POST | `/prompt` | Submit a workflow, body `{"prompt": <api_json>, "client_id": <id>}`, returns `{"prompt_id": ...}` |
| WS | `/ws?clientId=<id>` | Live progress: `executing` (`data.node == null` with a matching `prompt_id` means **that prompt has finished**), `progress` (`value/max`), `executed` (carries output) |
| GET | `/history/{prompt_id}` | Execution result: `images` / `gifs` / `audio` etc. under `[id]["outputs"][node_id]`, each with `filename` `subfolder` `type` |
| GET | `/view?filename=&subfolder=&type=output` | Download one output file (works for image, video and audio) |
| GET | `/queue` `/history` | Check the queue / all history |
| POST | `/interrupt` | Interrupt the current execution |
| GET | `/object_info` | List all nodes and their input definitions (for debugging nodes and inputs) |

Progress **must go through the WebSocket**. `/prompt` queues asynchronously and returns `prompt_id` immediately; that does not mean it finished. The authoritative completion signal is a WS message with `type=="executing"` and `data["node"] is None and data["prompt_id"]==<your id>`.

### Recommended: inline Python (aiohttp, already installed)

The repo already has **`aiohttp`** installed (async, supports HTTP + `ws_connect`; see the `ws_connect` usage in `tools/_xfyun_tts.py`), so no new library is needed. Save the following as a temporary script and run it. It does **inject → submit → wait for completion over WS → download to disk** in one go:

```bash
cat > /tmp/comfy_run.py <<'PY'
import asyncio, json, sys, uuid, os
import aiohttp

SERVER = os.environ.get("COMFY_SERVER", "127.0.0.1:8188")

async def main(wf_path, out_dir):
    with open(wf_path, encoding="utf-8") as f:
        prompt = json.load(f)                       # API-format workflow
    # === Parameter injection example: edit the relevant node's inputs as needed ===
    # prompt["6"]["inputs"]["text"] = "a red fox in snow, masterpiece"
    # prompt["3"]["inputs"]["seed"] = 12345
    client_id = str(uuid.uuid4())
    async with aiohttp.ClientSession() as s:
        async with s.post(f"http://{SERVER}/prompt",
                          json={"prompt": prompt, "client_id": client_id}) as r:
            r.raise_for_status()
            prompt_id = (await r.json())["prompt_id"]
        # Wait over WS until this prompt finishes
        async with s.ws_connect(f"ws://{SERVER}/ws?clientId={client_id}") as ws:
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    continue                         # binary frames are latent previews; skip
                m = json.loads(msg.data)
                if m.get("type") == "progress":
                    d = m["data"]; print(f"progress {d['value']}/{d['max']}", file=sys.stderr)
                if m.get("type") == "executing":
                    d = m["data"]
                    if d.get("node") is None and d.get("prompt_id") == prompt_id:
                        break                        # finished
        # Get output filenames
        async with s.get(f"http://{SERVER}/history/{prompt_id}") as r:
            hist = (await r.json())[prompt_id]
        os.makedirs(out_dir, exist_ok=True)
        saved = []
        for node in hist["outputs"].values():
            for key in ("images", "gifs", "audio", "videos"):   # image/video/audio output keys
                for item in node.get(key, []):
                    params = {"filename": item["filename"],
                              "subfolder": item.get("subfolder", ""),
                              "type": item.get("type", "output")}
                    async with s.get(f"http://{SERVER}/view", params=params) as r:
                        data = await r.read()
                    dest = os.path.join(out_dir, item["filename"])
                    with open(dest, "wb") as f:
                        f.write(data)
                    saved.append(os.path.abspath(dest))
    for p in saved:
        print(p)                                     # print the absolute paths written

asyncio.run(main(sys.argv[1], sys.argv[2]))
PY
python /tmp/comfy_run.py /path/to/workflow_api.json ./generated/comfyui
```

Once you have the saved paths, deliver them to the user with `[SEND:<absolute-path>]` on the last line (the same delivery convention as `image-generation`).

### Lightweight: plain curl (no progress)

When you only want to queue a prompt quickly and fetch it later (no live progress):

```bash
# Submit
curl -s -X POST http://127.0.0.1:8188/prompt \
  -H 'Content-Type: application/json' \
  -d "{\"prompt\": $(cat workflow_api.json)}" 
# Poll history (non-empty with outputs means done), then download via /view
curl -s "http://127.0.0.1:8188/history/<prompt_id>"
curl -s "http://127.0.0.1:8188/view?filename=ComfyUI_00001_.png&subfolder=&type=output" -o out.png
```

Progress and completion detection are less precise than with the WebSocket. For batches or long tasks, prefer the Python version above.

## Troubleshooting

| Symptom | Cause / fix |
|------|-------------|
| `comfy: command not found` | comfy-cli not installed → `pip install comfy-cli` (Python ≥3.10). |
| `curl` cannot reach `/system_stats` | Server not up, or wrong port/address → run `comfy launch --background` and wait until ready; check `COMFY_SERVER`. |
| `POST /prompt` returns 400 / `invalid prompt` | Most likely a **canvas-format** workflow instead of **API format** → enable Dev mode in the ComfyUI web UI and re-export with "Save (API Format)". |
| A `class_type` is reported as nonexistent | The workflow depends on an **uninstalled custom node** → `comfy node install <pack>`, then restart; check existing nodes with `GET /object_info`. |
| `ckpt_name` / LoRA / VAE not found | Model not downloaded or name mismatch → check real filenames with `comfy model list` and inject the **real filename**; if missing, `comfy model download`. |
| WS never sends `executing node=null` | Possibly queued behind others or stuck on a node → check `GET /queue`; if `progress` stalls, look at the ComfyUI console errors. |
| Out of VRAM (CUDA OOM) | Lower size/batch, or `comfy launch -- --lowvram` / `--cpu` (slow). |
| Binary WS frames arrive | Those are latent previews, not errors → handle only `WSMsgType.TEXT` and skip binary (the script already does). |
| Installed nodes have no effect | Custom nodes load only after a **server restart** → `comfy stop && comfy launch --background`. |

## Related skills

- **`image-generation`** (`generate_image` tool): one-click cloud API image generation, zero ops, low control. Use this skill only when you need **your own server, arbitrary workflows, image/video/audio output, or fine-grained parameter injection**.
- **`media-graphics`**: local rendering, segmentation, frame extraction, geometry; no ComfyUI server involved.
- **`text-to-speech` / `speech-to-text`**: dedicated speech tools; this skill applies only when you want ComfyUI's audio nodes to run a workflow.

This skill belongs to **creative**: creative output such as images, video and audio from a generative engine.
