---
name: apple-notes
description: Manage Apple Notes from the terminal via the external `memo` CLI — list, search, view, create, and edit notes that sync across Apple devices through iCloud. LOAD whenever a task on macOS needs to read, find, capture, or update Apple Notes (jot a note, look something up, append to an existing note). macOS only; needs `memo` installed via Homebrew.
category: apple
---

# Apple Notes (managing Apple Notes with the memo CLI)

## What it is

**apple-notes = the external `memo` CLI** ([antoniorodr/memo](https://github.com/antoniorodr/memo)),
a command-line tool written in Python that drives macOS **Notes.app** through **AppleScript / osascript**.
There is no dedicated tool. Call `memo notes` directly with `bash`. Notes sync across all Apple devices through iCloud.

**macOS only.** On other systems `memo` does not exist and cannot work (Notes.app and osascript are Mac-only).

---

## When to use

- The user wants to **jot a note** (shopping list, idea, to-do) in Apple Notes.
- The user wants to **find / view** an existing note.
- The user wants to **edit / append to** a note.

**Do not use this skill:**
- For plain text files outside the Apple ecosystem → use `read` / `write` / `edit`.
- For reminders with a time or alarm (Reminders) → that is `memo rem`; this skill covers only `memo notes`.
- Outside macOS → memo is unavailable; tell the user directly.

---

## Setup (first run, or on command not found)

`memo` is a **user-level** external CLI. The agent does not run the install; it guides the user to run:

```bash
brew tap antoniorodr/memo
brew install antoniorodr/memo/memo
```

On first run macOS shows an **Automation** permission prompt. The user must allow the terminal / psi-agent to control **Notes.app**, or osascript calls fail.

Self-check:

```bash
command -v memo && memo notes --help
```

If the CLI is missing, **relay** the install instructions above to the user as they are. Do not pretend it succeeded.

---

## Core commands (`memo notes`)

| Purpose | Command | Interactive? |
|------|------|--------|
| List all notes | `memo notes` | No |
| Filter by folder | `memo notes -f "Folder Name"` | No |
| View note N's body | `memo notes -v N` | No |
| List folders | `memo notes -fl` | No |
| Bypass the cache for fresh data | `memo notes -nc` | No |
| Create a note | `memo notes -a` (`-f` sets the folder) | **Yes** (opens `$EDITOR`) |
| Edit a note | `memo notes -e` | **Yes** (choose a number + opens `$EDITOR`) |
| Search | `memo notes -s` | **Yes** (interactive fzf) |
| Delete | `memo notes -d` | **Yes** |
| Move to a folder | `memo notes -m` | **Yes** |
| Export HTML/Markdown | `memo notes -ex` | **Yes** |

Notes in the list carry a **global number**, like `1. 购物清单`. `-v`/`-e` use this number.

---

## Driving it non-interactively (key)

memo's create/edit/search are interactive flows meant for humans. In `bash`, the agent works around them like this:

### List / view (non-interactive already, use directly)

```bash
memo notes                         # all notes, with numbers and titles
memo notes -f "Work"               # only the Work folder
memo notes -v 1                    # the Markdown body of note 1
```

### Search (filter yourself; do not use -s)

`memo notes -s` is interactive fzf and cannot take a query from a script. Instead, **list and grep the titles**:

```bash
memo notes | grep -i "购物"        # notes whose title contains 「购物」, with their numbers
```

### Create (inject the body with an EDITOR shim)

`memo notes -a` opens `$EDITOR` on a temporary md file. Replace `EDITOR` with a small script
that writes our body into that file, and creation becomes non-interactive:

```bash
# write the body
cat > /tmp/note.md <<'EOF'
# 购物清单

- 牛奶
- 鸡蛋
- 咖啡豆
EOF

# EDITOR shim: memo runs `$EDITOR <temp file>`, and the shim overwrites it with our body
printf '#!/bin/sh\ncat /tmp/note.md > "$1"\n' > /tmp/memo_editor.sh
chmod +x /tmp/memo_editor.sh

EDITOR=/tmp/memo_editor.sh memo notes -a -f "Notes"
```

The first line `# 标题` (title) becomes the note's title. Without `-f` the note goes into the `Notes` folder by default. The folder must exist,
or memo reports an error; check the available folders with `memo notes -fl` first.

### Edit (feed the number on stdin + swap the body with the EDITOR shim)

`memo notes -e` first reads the **number** of the note to edit from stdin, then opens `$EDITOR`. Note: editing uses the
global number **without `-f`** (check numbers with `memo notes` first). The whole body is replaced:

```bash
memo notes                         # check the numbers first; say we edit note 2
cat > /tmp/note.md <<'EOF'
# 购物清单

今天已全部买齐。
EOF
printf '#!/bin/sh\ncat /tmp/note.md > "$1"\n' > /tmp/memo_editor.sh
chmod +x /tmp/memo_editor.sh

echo "2" | EDITOR=/tmp/memo_editor.sh memo notes -e
```

Clean up the temporary files afterwards: `rm -f /tmp/note.md /tmp/memo_editor.sh`.

---

## Typical workflows

**Jot a note**: decide the title and body → write `/tmp/note.md` → EDITOR shim + `memo notes -a`.
**Look one up**: `memo notes | grep -i "关键词"` (keyword) to get the number → `memo notes -v <number>` to view the body.
**Edit one**: `memo notes` to see the number → write the new body → `echo <number> | EDITOR=shim memo notes -e`.

---

## Common pitfalls

| Symptom | Cause / fix |
|------|-------------|
| `memo: command not found` | Not installed → follow Setup and guide the user to `brew install`; do not install it yourself |
| osascript / Automation errors | The terminal is not allowed to control Notes.app → have the user enable it under 「系统设置 → 隐私与安全性 → 自动化」 (System Settings → Privacy & Security → Automation) |
| `-a`/`-e` hangs | No EDITOR shim, so memo waits for an interactive editor → use the shim approach above |
| Create reports the folder does not exist | The `-f` folder must already exist → check with `memo notes -fl`, or create it in Notes.app first |
| Need to search bodies, not titles | `memo notes -s` cannot be scripted; as a fallback, run `memo notes -v N` on each note and grep the body |
| Editing notes with images misbehaves | memo's image/attachment support is limited (an AppleScript restriction); for complex notes, read but do not edit |
| Called outside macOS | memo only makes sense on a Mac; do not try it on Windows/Linux |
