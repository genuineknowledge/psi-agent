---
name: macos-computer-use
description: Drive the macOS desktop in the background — screenshots, mouse, keyboard, scroll, drag — without stealing the user's cursor, keyboard focus, or Space. Works with any tool-capable model. LOAD whenever the computer_use tool is available and the task needs a native Mac app (Mail, Messages, Finder, Figma, games, non-web GUIs).
category: apple
---

# macOS computer use (driving the Mac desktop in the background)

## What it is

**computer_use = the `computer_use` tool**, wrapping the external `cua-driver` (macOS app + CLI).
It drives the target app through the macOS accessibility tree (Accessibility / AX) plus synthetic input events (based on the private SkyLight
framework). It **does not move the user's cursor, take keyboard focus or switch Spaces**. Any model
that can call tools can use it.

| You do | The tool does |
|------|---------|
| Choose an action + target (prefer the `element` number) | Builds `cua-driver call <tool> '<json>'` |
| Read the returned AX index / screenshot path | Saves screenshots to `generated/computer_use/` |
| Deliver the screenshot to the user with `MEDIA:` / `[SEND:]` | Returns JSON/text + an absolute path |

**macOS only.** `cua-driver` must be installed and granted **Accessibility + Screen
Recording** permissions (see Setup below).

---

## When to use

- The task needs a **native Mac app**: Mail, Messages, Finder, Figma, Logic, games,
  and any non-web GUI.
- You need to view the screen, click and type **in the background** without interrupting what the user is doing (the cursor, the foreground app
  and the Space must not change).

**Do not use this skill:**
- Web automation → use the browser tools.
- Editing files → use `read` / `write` / `edit`.
- Running commands → use `bash` / `powershell`.

---

## Setup (first run, or on errors)

`computer_use(action="setup")` prints a one-line install script and runs a `doctor` self-check.
Installation and permission grants are **user-level** actions. The agent does not run the install script; it guides the user to run:

```bash
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/trycua/cua/main/libs/cua-driver/scripts/install.sh)"
cua-driver permissions grant   # approve the two prompts: Accessibility + Screen Recording
cua-driver doctor              # check the install and permissions
```

- `computer_use(action="version")` / `action="doctor"` / `action="permissions")`: check whether it is installed and has enough permissions.
- If the CLI or permissions are missing, the tool returns `[Error] ...` with install hints. **Relay them to the user as they are.** Do not pretend it succeeded.

---

## Core workflow

1. **Capture first**, usually with the SoM overlay:
   `computer_use(action="capture", mode="som", app="Safari")`
   It returns a screenshot with numbered overlays plus an AX index (like `#7 AXButton 'Back' @ (12,80,28,28) [Safari]`).
2. **Act by element number** (more reliable across models than pixel coordinates):
   `computer_use(action="click", element=7)`
3. **Capture again to verify**, or pass `capture_after=True` in the action to include the check screenshot in the same call.

**Capture modes**: `som` (screenshot + overlay + AX index, default), `vision` (screenshot only),
`ax` (AX tree text only, no image; suits text-only models or no Screen Recording permission).

---

## Actions

| action | Key parameters | Notes |
|--------|----------|------|
| `capture` | `mode`, `app` | Screenshot / AX tree; SoM screenshots are saved to `generated/computer_use/`, deliver with `MEDIA:` |
| `click` / `double_click` / `right_click` / `middle_click` | `element` or `coordinate=[x,y]`, `modifiers` | Prefer the `element` number; coordinates are the fallback |
| `type` | `text` | Type text |
| `key` | `keys` (such as `"cmd+s"`, `"return"`, `"escape"`) | Key / key combination |
| `scroll` | `direction`(up/down/left/right), `amount`, `element`/`coordinate` | Scroll |
| `drag` | `from_element`/`to_element` or `from_coordinate`/`to_coordinate` | Drag |
| `focus_app` | `app`, `raise_window` (default False) | Change the foreground app state; **does not raise the window by default** |
| `list_apps` | — | List drivable apps |
| `wait` | `seconds` | Wait |
| `list_tools` / `describe`(`tool`) / `call`(`tool`,`args`) | — | List / inspect / call the underlying MCP tools directly |

Every action accepts `capture_after=True`. Click and drag actions accept `modifiers=["cmd","shift"]`.

---

## Background rules (important; do not break the "no focus stealing" promise)

- **Keep `raise_window` False unless the user explicitly asks.** Do not bring windows to the front.
- **Scope captures to a specific `app`** where possible. Do not capture the whole screen at random.
- **Do not switch Spaces.** cua-driver can drive elements on any Space without switching to it.
- Canvas apps (Blender / Unity / games) may still need brief foreground activation, which **breaks**
  the "no focus stealing" promise. Tell the user before doing it.

---

## Version differences and troubleshooting

Underlying MCP tool names and parameter schemas change with the `cua-driver` version. If a driver action is rejected:

1. `computer_use(action="list_tools")` to see the available tools.
2. `computer_use(action="describe", tool="<name>")` to see the exact schema.
3. `computer_use(action="call", tool="<name>", args='{"...":"..."}')` to call it directly per the schema
   (`args` is a JSON object passed through as is and overrides fields of the same name).

---

## Common pitfalls

| Symptom | Cause / fix |
|------|-------------|
| `[Error] cua-driver CLI not found` | Not installed → follow Setup and guide the user to run the install script |
| Screenshot / permission errors | Missing Accessibility / Screen Recording → check with `action="permissions"`, have the user run `cua-driver permissions grant` |
| Click does nothing | The element number is stale (the UI changed) → capture again, then click |
| Right-click becomes left-click in web content; canvas apps need the foreground | Known cua-driver limitations; see the background rules above |
| The user did not get the screenshot | Forgot to deliver the tool's absolute path with `MEDIA:<path>` / `[SEND:<path>]` |
