---
name: himalaya
description: Send, read, search and manage IMAP/SMTP email straight from the terminal via the `himalaya` CLI. LOAD whenever the task needs to read/list emails in a folder, search a folder, compose & send an email, reply/forward, save drafts, manage folders/flags, or download attachments over IMAP/SMTP. Not for iMessage/SMS (see apple-imessage), Telegram/Discord/Slack, or webmail-only APIs (Gmail API).
category: email
---

# Himalaya: IMAP/SMTP email in the terminal (via the `himalaya` CLI)

> Syntax follows **himalaya v1.2.0** (check with `himalaya --version`). Flags drift between versions.
> When unsure, run `himalaya <cmd> --help`.

## What it is

[`himalaya`](https://github.com/pimalaya/himalaya) is a cross-platform command-line mail client written in Rust.
It installs on Linux, macOS and Windows. Call it through the `bash` tool to send, receive and manage mail.
It connects directly to the configured IMAP/SMTP servers, so it can list folders, list/read/search messages,
compose and send, reply and forward, save drafts, manage flags and download attachments.

| You want to | The skill shows how |
|------|------------------|
| Send to a recipient with a subject and body | `himalaya template write -H "To:..." -H "Subject:..." "正文" \| himalaya message send` |
| Read a message | `himalaya envelope list -f INBOX -o json` to find the id → `himalaya message read <id> -o json` |
| Search a folder | `himalaya envelope list -f INBOX "from alice and after 2026-01-01 order by date desc"` |
| Get machine-readable output | Add the global `-o json` (**not** `--json`) and parse with `jq` |

**There is no dedicated tool.** Everything goes through the `bash` tool calling `himalaya`, the same way apple-imessage calls `imsg` through bash.

## Prerequisites

- **Install `himalaya`.** This is a user action. Guide the user; do not run it for them.
  - Prebuilt binary (recommended, no Rust toolchain): download the package for the platform from the latest release at
    <https://github.com/pimalaya/himalaya/releases> (on Windows, `himalaya.x86_64-windows.zip`), extract
    `himalaya`(.exe) and put it on PATH.
  - Cargo: `cargo install himalaya`
  - Homebrew (mac/Linux): `brew install himalaya`
  - Verify with `himalaya --version`. Output containing `+imap +smtp +wizard` means those features are built in.
- **Configure an account.** ⚠️ **Without a config file, every himalaya command opens an interactive wizard**
  (`Cannot find configuration... Would you like to create one with the wizard? (Y/n)`)
  **and hangs waiting for input.** This applies to `folder list` too, not only bare `himalaya`. In an agent environment
  **do not expect** to answer it. Before running any himalaya command, **confirm the config file exists**
  (for example `ls "$APPDATA/himalaya/config.toml"`). If it does not, stop and guide the user to configure it first,
  so the command does not hang. Have the user run the wizard themselves, or give them a config file to save.
  The first existing file in this order is used:
  - `$XDG_CONFIG_HOME/himalaya/config.toml`
  - `$HOME/.config/himalaya/config.toml`
  - `$HOME/.himalayarc`
  - On Windows it is usually `%APPDATA%\himalaya\config.toml`. Use `-c <PATH>` to set it explicitly.
- **Never hard-code passwords or tokens in plain text.** A password field can hold a literal or a shell command that
  prints the secret to stdout. **Prefer the command** (for example `pass show gmail`, an environment variable, or the system keyring).

Minimal IMAP/SMTP account config (Gmail, password via `pass`):

```toml
[accounts.gmail]
default = true

backend.type = "imap"
backend.host = "imap.gmail.com"
backend.port = 993
backend.encryption = "tls"
backend.login = "you@example.com"
backend.auth.type = "password"
backend.auth.command = "pass show gmail"

message.send.backend.type = "smtp"
message.send.backend.host = "smtp.gmail.com"
message.send.backend.port = 465
message.send.backend.encryption = "tls"
message.send.backend.login = "you@example.com"
message.send.backend.auth.type = "password"
message.send.backend.auth.command = "pass show gmail"
```

- The above is a v1.2.0-style skeleton. **The file the wizard generates is authoritative for exact key names.** Having the user run
  `himalaya` (no arguments) or `himalaya account configure <name>` to generate it is more reliable than writing it by hand.
- Gmail and similar providers need an **app-specific password** when two-step verification is on, not the account password. Guide the user to create one.
- `himalaya account list` shows accounts. `himalaya account doctor <name>` diagnoses connection problems.
- When config is missing or the connection fails, `himalaya` reports an error. **Relay it to the user as is.** Do not pretend it succeeded.

## Safety rules (highest priority)

- **Confirm the recipient, subject and body before sending.** Sending email goes out and cannot be undone. Read back
  who it goes to, the subject and the body, and get explicit approval before running `message send`.
- **Do not send to addresses of unknown origin.** If unsure of the recipient, ask the user. Do not guess.
- **Verify attachment paths exist** (`ls -l <path>`) before attaching. Do not send a missing or wrong file.
- **No spamming or mass mailing.** Throttle yourself between consecutive sends. No bulk marketing.
- **IMAP/SMTP email only.** iMessage/SMS belongs to the apple-imessage skill.
  Telegram/Discord/Slack have their own tools. Do not handle them with this skill.
- **Credentials are secrets.** Passwords and tokens in the config, and the content of messages you read, are private. **Do not pass on** what you read.
  Use it only for the user's current request. Do not echo secret values into the conversation; refer to them by field name.

## Core commands

For machine-readable output use the **global** `-o json` (same as `--output json`; v1 has **no** `--json` switch).
Select a folder with `-f/--folder`. Logs and warnings go to stderr, so piped output stays parseable.

### List folders / list envelopes (get ids)

```bash
himalaya folder list -o json | jq          # list all folders (alias: mailbox)
himalaya envelope list -f INBOX -p 1 -o json | jq   # list envelopes; -p page number, -s page size
```

Envelopes have fields such as `id`, `subject`, `from`, `to`, `date` and `flags`. The `id` is **local to each folder**
and changes after copy/move. Use the `id` for the current operation. To locate a message long-term, use the `Message-ID` header (visible in `message read`).

### Search / sort (a list with a QUERY)

v1 has **no separate `envelope search`**. Filters and sort order go as a query string right after `envelope list`:

```bash
himalaya envelope list -f INBOX "from alice and after 2026-01-01 order by date desc" -o json | jq
```

Query syntax: conditions `date/before/after <yyyy-mm-dd>`, `from/to/subject/body <pattern>`, `flag <flag>`,
combined with `and` / `or` / `not`; sort with `order by date|from|to|subject [asc|desc]`.
The authoritative syntax is in `himalaya envelope list --help`.
**Note**: filters and sorting compile to native IMAP SEARCH/SORT and need server support. **Many providers
(such as QQ Mail) and Gmail's IMAP do not support SEARCH/SORT.** Any query string (`order by`, `subject xxx`,
`from xxx`) then **silently returns an empty list**. It is not an error, so it is easy to mistake for "no mail". On these services **do not add a query string**.
Run plain `envelope list -f INBOX` with normal paging (default is date descending, newest first), and filter client-side
with `jq`, or search in the provider's webmail.

### Read a message

```bash
himalaya message read 42 -o json | jq       # parsed structure (headers/body)
himalaya message read 42                     # human-readable rendering
himalaya message read 42 --no-headers        # body only
himalaya message export 42                   # export the raw RFC 5322 bytes
```

`message thread 42` reads the whole conversation. For several ids, run `message read 1 2 3`.

### Compose / send (confirm before sending!)

> **Key pitfall**: `himalaya message write` / `message reply` / `message forward` open
> `$EDITOR` for interactive editing and **hang in an agent environment**. For the non-interactive path, always use the `template`
> subcommands to generate a plain-text template and pipe it to `message send`:

```bash
# Compose from scratch and send (confirm recipient/subject/body first!)
# Use only a number, email address or contact name the user gave explicitly this turn. Do not use the values in this example, and do not pick one for the user from chat history, memory or contacts. If the user gave none, ask first.
himalaya template write -H "To: <recipient given by the user>" -H "Subject: Hello" "正文内容" \
  | himalaya message send

# Reply to a message (-A replies to all): generate a reply template, then send
himalaya template reply 42 "我这周五前处理" | himalaya message send
himalaya template reply -A 42 "收到" | himalaya message send

# Forward
himalaya template forward 42 "帮忙看下这封" | himalaya message send
```

`message send` takes a raw message (headers plus body). To save a draft without sending: `... | himalaya message save -f Drafts`.

> **Save-copy pitfall on some servers, such as QQ Mail**: with `message.send.save-copy = true`, himalaya stores a copy in the
> Sent folder after sending. If the server's Sent folder returns no UID (QQ Mail's `Sent Messages`, for example),
> it reports `Error: cannot find UID of appended IMAP message` **after SMTP has already sent the message**.
> **The message has gone out.** Do not resend because of this error, or the recipient gets two copies. To avoid it, set
> `message.send.save-copy = false` in the config. Sending then reports no error; no local copy is kept, and the recipient still receives the message.

### Flags / move / attachments

```bash
himalaya flag add 42 seen                 # mark as read (<ID>... <FLAG>...); flag remove / set work the same way
himalaya message copy -f INBOX Archives 42 # copy to Archives
himalaya message move -f INBOX Archives 42 # move
himalaya attachment download -f INBOX 42   # download attachments
```

Reading a message does not set `\Seen` by default. To mark it read, use `flag add 42 seen` as above.

## Typical workflow: reply to someone's email

The user says 「帮我回一下 Alice 那封关于发票的邮件，说这周五前处理」 ("reply to Alice's email about the invoice, say I'll handle it before Friday"):

1. **Find the message.** List envelopes to get the `id`. If the server supports SEARCH, add a `"from alice"` filter. QQ, Gmail and similar
   do not, so list normally and filter with `jq`:
   ```bash
   himalaya envelope list -f INBOX -o json | jq '.[] | select(.from.addr | test("alice";"i"))'
   ```
   If unsure which message it is, show the candidates and let the user choose. Do not guess.
2. **Read the original** so the reply stays on topic: `himalaya message read <id> -o json | jq .`
3. **Confirm.** Read back "reply to Alice, subject, body" and wait for explicit approval.
4. **Reply** (non-interactive, via template):
   ```bash
   himalaya template reply <id> "收到，这周五前处理完。" | himalaya message send
   ```
5. **Check.** Run `himalaya envelope list -f Sent -p 1 -o json | jq '.[0]'` to confirm it was sent.
   The sent folder name may be `Sent`, `[Gmail]/Sent Mail` or similar; run `folder list` first to see the real name.

## Common pitfalls

| Symptom | Cause / fix |
|------|-------------|
| `himalaya: command not found` | Not installed → guide the user to a prebuilt release or `cargo install himalaya` |
| Command hangs with no output | `message write/reply/forward` opened `$EDITOR` → use `template <write\|reply\|forward> ... \| message send` instead |
| Any command hangs asking `wizard? (Y/n)` | With no config file, **every** command opens the wizard and waits → confirm the config exists before running commands; if not, stop and guide the user to configure it |
| `--json` has no effect | v1 uses the global `-o json` (`--output json`), not `--json` |
| `-m/--mailbox` errors | The v1 folder flag is `-f/--folder` (`mailbox` is only an alias of the `folder` command) |
| A list with a query string is empty | QQ, Gmail and similar IMAP servers do not support SEARCH/SORT, so `order by`/`from x` **silently returns nothing** → drop the query string, list normally and filter with `jq` |
| `cannot find UID of appended IMAP message` after sending | With `save-copy=true` the server gives no UID for the Sent copy (QQ Mail, for example) → **the message was sent; do not resend**. Set `message.send.save-copy = false` to avoid it |
| `-s/--page-size N` returns nothing | Some servers (such as QQ Mail) are sensitive to page-size → drop `-s` and use default paging, or change the `-p` page number |
| Authentication fails | Wrong password, no app-specific password, or `auth.command` printed no secret → diagnose with `account doctor <name>` |
| A referenced id stops working | `id` is a per-folder key and changes after copy/move → use the `Message-ID` header for long-term reference |
| Sent to the wrong person | The recipient was not confirmed → always read back before sending; if unsure of candidates, let the user choose |
| Field names or flags do not match | They change slightly between versions → run `himalaya <cmd> --help`, or `-o json \| jq '.[0]'` to see the real structure |
