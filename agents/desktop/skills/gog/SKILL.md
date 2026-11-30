---
name: gog
description: "Terminal integration for the Google Workspace suite via the `gog` CLI: work with Gmail / Calendar (\"日历\") / Drive (\"云盘\") / Docs (\"文档\") / Sheets (\"表格\"), plus Slides/Forms/Contacts/Tasks. LOAD when the task needs to: search/read/send Gmail, list/create/update calendar events, search/upload/download Drive files, export or read Docs, read/write Sheets cell ranges, manage Contacts/Tasks. Requires a one-time OAuth authorization. Not for generic IMAP/SMTP mail (use himalaya), iMessage/SMS (apple-imessage), or local file reads/writes."
category: google
---

# gog: Google Workspace in the terminal (via the `gog` CLI)

> Syntax follows [gogcli](https://github.com/openclaw/gogcli) (`steipete/gogcli`, a single Go binary).
> Flags drift across versions. When unsure, run `gog <service> <action> --help`, or `gog schema --json` for the runtime contract.

## Definition

Use [`gog`](https://gogcli.sh/) (a cross-platform CLI binary written in Go; installs on Linux/macOS/Windows)
through the `bash` tool to access Google Workspace. It calls Google APIs directly, so it can work with Gmail, Calendar, Drive,
Docs, Sheets, plus Slides/Forms/Contacts/Tasks/Admin. Every command has the form `gog <service> <action>`.

| You want to | The skill shows you how |
|--------|------------------|
| Search/read/send mail | `gog gmail search '...'` → `gog gmail get <id> --json` / `gog gmail send ...` |
| See today's schedule | `gog calendar events --today` |
| Create a calendar event | `gog calendar create <calId> --summary "..." --from <iso> --to <iso>` |
| Find/upload Drive files | `gog drive search "..."` / `gog drive tree --parent <id>` |
| Read/export a doc | `gog docs cat <docId>` / `gog docs export <docId> --format txt --out <path>` |
| Read/write a sheet range | `gog sheets get <id> "Tab!A1:D10" --json` / `gog sheets append ...` |
| Get machine-readable output | Add the global `--json` (stable JSON to stdout) or `--plain` (TSV) |

**There is no dedicated tool.** Call `gog` through the `bash` tool for everything (just as himalaya calls `himalaya` via bash and
apple-imessage calls `imsg` via bash). Related skill: for generic IMAP/SMTP mail see the `himalaya` skill.

## Safety rules (highest priority)

- **Confirm before sending mail, creating/updating calendar events, or deleting files.** These actions go outward or cannot be undone.
  First restate to the user what you will send/create/delete, to whom, and the content. Run it only after explicit consent. When in doubt, ask.
- **Prefer read-only and safety switches.** Use `--readonly` throughout research/browsing (it blocks data-changing calls before any network request).
  Destructive actions only take effect with `--force`. **Do not** add `--force` casually; add it only when the user explicitly asks. To see what a write would do,
  run `--dry-run` first. To rehearse a Gmail flow, add `--gmail-no-send` to run the flow without actually sending.
- **Credentials and tokens are secrets. Never share them and never persist them.** The OAuth client secret JSON, the keyring password
  (`GOG_KEYRING_PASSWORD`), access tokens, and any mail/doc/contact content you read are private.
  **Do not** `cat` client_secret / token files, do not echo secret values into the conversation (refer to them by field name),
  and do not write them into git or logs.
- **Authorization is the user's action.** You may guide them to run `gog auth ...`, but the user must grant the Google account to this machine
  themselves (browser consent page / providing the client secret). Do not fill it in for them, and do not fake accounts or tokens.
- **Google Workspace only.** Generic IMAP/SMTP mail goes to [[psi-agent-himalaya-skill]],
  iMessage/SMS goes to apple-imessage. Do not handle them with this skill.

## Prerequisites

- **Install `gog`** (a user-level action; the agent guides but does not run it):
  - Homebrew (recommended, mac/Linux): `brew install openclaw/tap/gogcli`. The binary is named `gog`.
  - Other platforms: see the install page at <https://gogcli.sh/> (prebuilt binaries, Docker image
    `ghcr.io/openclaw/gogcli`).
  - Verify the install with `gog version` or `gog --help`.
- **One-time OAuth authorization** (see the next section). Without it, every API command fails or asks for login.
- If unsure whether the environment is ready, run the read-only diagnostic first: `gog auth doctor --check --no-input` (see "Agent/headless auth pitfalls").

## OAuth authorization (one time)

`gog` uses standard OAuth: first store the OAuth client (a `client_secret_*.json` downloaded from Google Cloud Console),
then authorize each account. **The client secret and tokens are secrets: do not `cat` them, do not echo them, do not put them in git.**

```bash
# 1) store the OAuth client credentials (the JSON the user downloaded from Google Cloud Console)
gog auth credentials ~/Downloads/client_secret_xxx.json

# 2) authorize an account and declare which services to use (goes through the browser consent page)
gog auth add you@example.com --services gmail,calendar,drive,docs,sheets,contacts

# 3) check the authorization and that the API is reachable
gog auth doctor --check
gog auth list --check
```

If gog should enable the APIs / open the console for you, use the setup helper (optional):

```bash
gog auth setup you@example.com --gcloud-project my-gog-project --enable-apis --open-console
```

Multiple accounts / multiple clients (different accounts on different Cloud projects):

```bash
gog --client work auth credentials ~/Downloads/work-client.json
gog --client work auth add you@example.org
gog auth credentials list
gog auth alias set work you@example.org     # alias it, then --account work is enough
```

## Choosing an account

With several accounts on one machine, pick the account for an operation in either of these ways:

```bash
export GOG_ACCOUNT=you@example.com     # set once; later commands need no --account
gog --account you@example.org gmail search 'is:unread'   # one-off override: email, alias or auto
```

## Agent / headless auth pitfalls (important)

Agent environments have no browser and often no system keyring. `gog` supports a **file-based encrypted keyring** whose password comes from an environment variable:

```bash
# file keyring backend, password from GOG_KEYRING_PASSWORD (a secret: never echo it or commit it)
GOG_KEYRING_BACKEND=file GOG_KEYRING_PASSWORD=****** gog auth list --check
```

- **Pitfall: a passing check in your interactive shell does not mean the agent's child process inherited `GOG_KEYRING_PASSWORD`.**
  Before any real operation, confirm in the **same execution context**: `gog auth doctor --check --no-input`.
  A non-zero exit code means the child process lacks the password/authorization. Stop and pass the environment variable in. Do not push on and hang or fail halfway.
- Guide the user to do the authorization itself (browser consent) on a machine with a browser, or run `auth add` inside the official Docker image
  (`ghcr.io/openclaw/gogcli`, with a persistent `GOG_HOME` volume + `GOG_KEYRING_*`).
- When authorization is missing or the connection fails, `gog` reports an error. **Relay it to the user as is.** Do not pretend it succeeded.

## Output and global switches

For machine reading prefer `--json` (a stable JSON envelope on stdout) or `--plain` (TSV). **Human-facing progress, prompts and warnings all go to
stderr**, so pipes stay parseable. For scripting, use `--json --no-input` together (no interaction; fail on missing arguments instead of hanging).

| Switch | Effect |
|------|------|
| `--json` / `--plain` | JSON / TSV on stdout, easy to parse with `jq` or by column |
| `--no-input` | **Fail immediately** instead of hanging when input is needed (required in agent environments) |
| `--readonly` | Block data-changing calls before the request is sent (for read-only research) |
| `--dry-run` | Rehearse a write: show what it would do without doing it |
| `--force` | Allow destructive operations (delete etc.). **Do not add it casually** |
| `--gmail-no-send` | Run the full Gmail flow without actually sending |
| `gog schema --json` | Print the runtime command contract; check it when unsure of flags |

## Core commands

### Gmail

Use only recipients (numbers, emails or contact names) that the user gave explicitly in this turn. Do not use the values in the examples below, and do not pick one for the user from chat history, memory or the address book. If the user gave none, ask first.

```bash
gog gmail search 'newer_than:7d' --max 10           # by thread, one line per thread
gog gmail messages search "in:inbox from:foo.com" --max 20   # by message, one line per message
gog gmail get <messageId> --sanitize-content --json # read one message (sanitize strips dangerous content)
gog gmail send --to <recipient given by the user> --subject "Hi" --body "Hello"
gog gmail send --to <recipient given by the user> --subject "Hi" --body-file ./message.txt   # multi-paragraph body
gog gmail send --to <recipient given by the user> --subject "Hi" --body-html "<p>Hello</p>"  # rich text
gog gmail drafts create --to <recipient given by the user> --subject "Hi" --body-file ./msg.txt
gog gmail drafts send <draftId>
gog gmail send --to <recipient given by the user> --subject "Re: Hi" --body "回复" --reply-to-message-id <msgId>
```

For multi-paragraph bodies or bodies with line breaks, use `--body-file` (or `--body-file -` to read a heredoc from stdin). **Do not** expect `\n` inside `--body` to work:

```bash
gog gmail send --to <recipient given by the user> --subject "会议跟进" --body-file - <<'EOF'
你好，
今天会议辛苦了。后续事项：
- 事项一
- 事项二
此致
EOF
```

> Before sending, restate "recipient + subject + body" to the user for confirmation. Add `--gmail-no-send` to rehearse.

### Calendar

```bash
gog calendar events --today                          # today's events
gog calendar events <calendarId> --from <iso> --to <iso>
gog calendar create <calendarId> --summary "标题" --from <iso> --to <iso>
gog calendar create <calendarId> --summary "标题" --from <iso> --to <iso> --event-color 7
gog calendar update <calendarId> <eventId> --summary "新标题" --event-color 4
gog calendar colors                                  # list color IDs (1-11)
```

> `--from/--to` take ISO times. Before creating/updating an event, confirm the time, title and attendees with the user.

### Drive

```bash
gog drive search "query" --max 10
gog drive tree --parent <folderId> --depth 2         # folder tree (read-only preview)
gog drive du   --parent <folderId> --max 20 --json   # folder usage stats
```

> Deleting/moving files is destructive: check with `--dry-run` first, then add `--force` after confirmation.

### Docs

```bash
gog docs cat <docId>                                 # read the body directly
gog docs export <docId> --format txt --out /tmp/doc.txt   # export (txt or other formats)
```

> Docs **cannot be edited in place** (gog has no Docs editing API client). You can only export / cat / copy.
> To change content, export → edit locally → or upload a new version via Drive.

### Sheets

```bash
gog sheets get <sheetId> "Tab!A1:D10" --json
gog sheets update <sheetId> "Tab!A1:B2" --values-json '[["A","B"],["1","2"]]' --input USER_ENTERED
gog sheets append <sheetId> "Tab!A:C" --values-json '[["x","y","z"]]' --insert INSERT_ROWS
gog sheets clear  <sheetId> "Tab!A2:Z"
gog sheets metadata <sheetId> --json                 # list the tabs and dimensions
```

> Prefer `--values-json` (a 2D array) for values. `clear` is destructive; confirm the range before running it.

### Contacts / Tasks (extras)

```bash
gog contacts list --max 20
gog tasks list --json
```

## Common pitfalls

| Symptom | Cause / fix |
|------|-------------|
| `gog: command not found` | Not installed → guide `brew install openclaw/tap/gogcli` or a prebuilt binary download |
| Command hangs waiting for input | Missing authorization/keyring password triggers interaction → always pass `--no-input`, and run `gog auth doctor --check --no-input` first |
| Auth works in the shell but the agent reports unauthorized | The child process did not inherit `GOG_KEYRING_PASSWORD` → inject it in the same execution context and verify with `auth doctor --no-input` |
| `\n` in `--body` does not break lines | `--body` does not unescape → for multiple paragraphs use a `--body-file`/`--body-file -` heredoc, or `$'a\n\nb'` |
| `gmail search` misses some messages | search returns one row per thread → use `gmail messages search` for individual messages |
| Docs cannot be edited | gog has no Docs editing API → only export/cat/copy; change content by exporting or uploading a new version via Drive |
| Data deleted/changed by mistake | Destructive action was not rehearsed → research with `--readonly`, run writes with `--dry-run` first, and use `--force` only after confirmation |
| Fields/flags do not match | They drift by version → `gog <service> <action> --help` or `gog schema --json`, or inspect the real structure with `--json | jq '.[0]'` |
| Mail sent from the wrong account | No account specified → `export GOG_ACCOUNT=` or pass `--account <email|alias>` every time |
| Credential leak risk | Do not `cat` client_secret/token, do not echo `GOG_KEYRING_PASSWORD`, do not commit them to git |
