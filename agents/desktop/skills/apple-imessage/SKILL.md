---
name: apple-imessage
description: Send and receive iMessages / SMS through Apple's Messages.app via the `imsg` CLI on macOS. LOAD whenever the task needs to text someone, read or search message history, list conversations, send a file/photo over iMessage/SMS, or watch for incoming messages. macOS only; not for Telegram / Discord / Slack / WhatsApp / email.
category: apple
---

# Apple iMessage / SMS (via `imsg` CLI)

## Definition

Use the macOS command-line tool `imsg` ([steipete/imsg](https://github.com/steipete/imsg))
through the `bash` tool to send and receive iMessage / SMS. `imsg` reads the local Messages.app chat database directly
and drives Messages automation to send, so it can list conversations, read history, search, send text or files, and watch for new messages.

| You do | The skill shows how |
|------|------------------|
| State the recipient + content | Build `imsg send --to ... --text ...` and run it through `bash` |
| Read messages | `imsg chats` to find the chat_id → `imsg history --chat-id N --json` |
| Need machine-readable output | Always add `--json` (JSON-lines, one object per line) and parse with `jq` |

**There is no dedicated tool.** Everything calls `imsg` through the `bash` tool.

## Prerequisites (macOS only)

- macOS 14+, with Messages.app signed in to iMessage.
- Install `imsg`: `brew install steipete/tap/imsg` (verify with `imsg --version`).
- **Permissions** (System Settings → Privacy & Security):
  - **Full Disk Access** for your terminal → read chat history.
  - **Automation** allowed to control Messages.app → send.
- When something is missing, `imsg` reports an error. **Pass it on to the user truthfully** so they install or grant access; do not pretend it worked. Installation and permissions are
  user-level operations. The agent only guides; it does not execute `brew` or click permission prompts on the user's behalf.

## Safety rules (highest priority)

- **Confirm the recipient and content before sending.** Sending a message is outbound and cannot be undone. First restate
  who it goes to and what it says, and run `imsg send` only after the user clearly agrees.
- **Never message unknown numbers.** If the recipient's origin is unclear, ask the user first. Do not guess.
- **Verify an attachment path exists first** (`ls -l <path>`) before `--file`. Never send a missing or wrong file.
- **No flooding.** No mass sends or spamming; throttle yourself between consecutive messages.
- **iMessage/SMS only.** Telegram, Discord, Slack, WhatsApp and email are not this skill's job;
  neither is group membership management or bulk marketing.
- Chat history contains private content. **Never pass on** what you read; use it only for the user's current request.

## Core commands (need only Full Disk Access + Automation)

`--json` output is JSON-lines (one object per line). Progress and warnings go to stderr, so the pipe stays parseable.
Collect into an array with `imsg <cmd> --json | jq -s`.

### List conversations (get chat_id)

```bash
imsg chats --limit 20 --json | jq -s
```

Returns each conversation's `chat_id`, display name and participant handles. Later reads, watches and sends all use this `chat_id`.

### Read conversation history

```bash
imsg history --chat-id 1 --limit 20 --json | jq -s
imsg history --chat-id 1 --limit 20 --attachments --json | jq -s   # include attachment metadata
```

Other optional filters: `--participants <handles>`, `--start <iso>` / `--end <iso>` for a time range.

### Search local history

```bash
imsg search --query "午饭" --match contains --limit 50 --json | jq -s
# --match exact for an exact match
```

### Send (confirm first!)

Pick one recipient option: `--to` (number / Apple ID / contact name), `--chat-id`, `--chat-identifier`, `--chat-guid`.

Use only a number, email or contact name the user gave explicitly in this turn. Do not use the values in the examples below, and do not pick one for the user from chat history, memory or contacts. If the user gave none, ask first.

```bash
imsg send --to <recipient given by the user> --text "我在路上了,大概十分钟到"
imsg send --to <recipient given by the user> --file ~/Desktop/photo.jpg --text "看这个"
imsg send --to <recipient given by the user> --text "hi" --service imessage   # force iMessage
imsg send --to <recipient given by the user> --text "hi" --service sms        # force SMS
```

`<recipient given by the user>` is a placeholder for "the recipient the user provided".

`--service` defaults to `auto` (Messages.app decides between iMessage and SMS); pass `imessage`/`sms` only to force one.
After success, check with `imsg history --chat-id <that chat> --limit 1 --json` that it really went out.

### Watch for new messages (streams forever; interrupt it yourself)

```bash
imsg watch --chat-id 1 --attachments --json
```

`imsg watch` **does not exit on its own** (it streams continuously). When running it through `bash`, add a timeout (such as
`timeout 15 imsg watch --chat-id 1 --json`) for a one-off poll that returns once it has the latest messages;
otherwise it hangs. Without `--chat-id` it watches all conversations.

## Typical workflow: message a contact

The user says "给我妈发个消息说我到家了" ("text my mom that I'm home"):

1. **Find the contact**: list conversations and filter by name or number to get the `chat_id`:
   ```bash
   imsg chats --limit 50 --json | jq -s '.[] | select(.display_name // "" | test("妈|Mom"; "i"))'
   ```
   If you are unsure which conversation it is, list the candidates for the user to pick. Do not guess.
2. **Confirm**: restate "send to X (number Y): content Z" to the user and wait for clear agreement.
3. **Send**:
   ```bash
   imsg send --chat-id <id> --text "我到家了"
   ```
4. **Verify**: read back the last message to confirm it went out.

## Versions / advanced features

- Output field names (`chat_id` / `display_name` / `is_from_me` / `text` / `date` and so on) may change slightly between
  `imsg` versions. If unsure, look at one real record with `imsg <cmd> --json | jq -s '.[0]'` before parsing.
- Check exact arguments for the current version with `imsg --help` / `imsg <subcommand> --help`.
- Advanced IMCore commands (`react`/tapback, `edit`, `unsend`, `send-rich`, group management and so on) require disabling
  SIP and injecting a dylib (`imsg launch`). **Do not use** them by default, and never offer to help the user disable SIP (it lowers system security).
  The default read/send/watch/search flow needs only Full Disk Access + Automation, which is enough for everyday messaging.

## Common pitfalls

| Symptom | Cause / fix |
|------|-------------|
| `imsg: command not found` | Not installed → guide the user to `brew install steipete/tap/imsg` |
| Reading history reports a permission error or empty database | Missing Full Disk Access → have the user grant the terminal access in privacy settings |
| Send fails or nothing happens | Missing Automation permission, or Messages.app not signed in to iMessage |
| `imsg watch` hangs and never returns | It is a long stream; wrap it in `timeout` for a one-off poll |
| Sent to the wrong person | Recipient was not confirmed → always restate and confirm before sending; if the `chat_id` is uncertain, let the user pick |
| Not on macOS | This skill works only on macOS; `imsg` cannot send or receive on Linux/Windows |
