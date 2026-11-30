---
name: notion
description: "Read, create and edit Notion pages and databases, sending and receiving Markdown, through the official `ntn` CLI (Notion's command-line tool) calling the Notion API directly via bash, so Notion works as an office knowledge base. LOAD whenever the user mentions 'Notion' / 'ntn' / 'Notion 页面' (Notion page) / 'Notion 数据库' (Notion database, database/data source) / 'Notion 知识库' (Notion knowledge base), or wants to: read a Notion page as Markdown, create a page under a parent page or database, edit an existing page's content, query records in a database or data source, upload a file to Notion, or send a raw Notion API request. NOT for a local Obsidian vault (see the obsidian skill) or other wiki/knowledge-base tools, and do not run `ntn login`, which needs browser authorization (use NOTION_API_TOKEN in the agent environment)."
category: knowledge-base
---

# Notion: the Notion knowledge base in the terminal (via the official `ntn` CLI)

> Syntax follows **Notion's official CLI `ntn`** (makenotion, beta). Commands drift between versions.
> The CLI ships its own docs. When unsure, run `ntn <command> --help`, `ntn api ls` or `ntn --docs`. Do not guess flags.

## What it is

Use Notion's official [`ntn`](https://developers.notion.com/cli/get-started/overview) CLI through the `bash`
tool to read and write Notion. It calls the Notion API directly, so it can read pages (as Markdown), create and edit pages, query databases (data sources),
upload files and send raw API requests. Use Notion as an **office knowledge base**. Page bodies go in and out as Markdown, which fits naturally.

| You want to | The skill shows how |
|------|------------------|
| Read a page | `ntn pages get <page-id>` → returns the Markdown body |
| Create a page somewhere | `ntn pages create --parent page:<id> --content '<markdown>'` |
| Edit a page body | `ntn pages edit <page-id> --content '<markdown>'` (`pages update` in some versions) |
| Query records in a database | First `ntn datasources resolve <database-id>` to get the data-source-id → `ntn datasources query <ds-id>` |
| An operation the CLI does not wrap | `ntn api <path> ...` (method inferred; `ntn api ls` lists endpoints) |

**There is no dedicated tool.** Everything goes through the `bash` tool calling `ntn`, the same way himalaya calls the mail CLI through bash.
**Pure CLI wrapper: no new Python dependencies, no changes to pyproject / nuitka / pyinstaller.**

> Reply in **Chinese** by default, unless the user is clearly writing in another language.

## Prerequisites

- **Install `ntn`.** This is a user action. Guide the user; do not run it for them.
  - Script (recommended on mac/Linux): `curl -fsSL https://ntn.dev | bash`
  - npm (mac/Linux/Windows, needs **Node.js 22+ / npm 10+**): `npm install --global ntn`
  - Winget (Windows): `winget install Notion.ntn`. **Windows supports x64 only (x86-64/AMD64).**
  - Verify with `ntn --version`.
- **Authentication: in the agent environment always authenticate with `NOTION_API_TOKEN`. Do not run `ntn login`.**
  - `ntn login` **opens a browser for authorization**. In a headless or agent environment it **hangs or fails**. Do not use it.
  - Instead, have the user create an integration in Notion to get a **Personal Access Token** (like `ntn_xxx`),
    then `export NOTION_API_TOKEN=ntn_xxx`. All `ntn` commands then use it directly.
    This variable **takes priority over** the login stored in the keychain.
  - Verify the token and see which workspace it connects to with one command: `ntn api v1/users/me`.
  - **Environments without a keychain** (Docker / CI / plain SSH): `ntn login` reports a keychain error.
    If you really must store the token on disk, set `NOTION_KEYRING=0` so it saves a plaintext `auth.json` (**treat it as a secret; do not commit it**),
    or write `"keyring": false` in `config.json`. `NOTION_HOME` overrides the config directory.
  - **Before running commands, confirm `NOTION_API_TOKEN` is set** (`printenv NOTION_API_TOKEN` only to check that it exists;
    **do not echo the value**). If it is not set, stop and guide the user to configure the token, rather than finding out from a missing-credential error.

## Safety rules (highest priority)

- **Write operations (create/edit/delete page, upload) change the user's real workspace. Confirm before acting.** Before creating a page, read back
  which parent page or database it goes under, the title and the gist of the body. `pages edit`/`update` **overwrites the body**:
  first read the current content with `pages get` and have the user confirm. Do not edit blindly.
- **`pages trash` moves a page to the trash.** It can be restored in Notion, but it is still destructive. Confirm the target id and intent first.
- **If unsure of a parent or target id, look it up; do not guess.** If unsure which page or database is meant, list the candidates for the user to choose.
- **The token and page content are secrets.** `NOTION_API_TOKEN`, `auth.json` and the page or database content you read are private.
  **Do not pass on** what you read; use it only for the user's current request. **Do not echo the token value into the conversation**; refer to it by variable name.
- **Notion only.** A local Obsidian vault belongs to the obsidian skill. Do not handle it with this skill.

## Core commands

The CLI ships its own docs. **Check them** instead of guessing: `ntn api ls` (list available API endpoints), `ntn <command> --help`,
`ntn --docs` (print the full official docs), `ntn --spec` (a compact OpenAPI excerpt).

### Pages: read / create / edit (body as Markdown)

```bash
ntn pages get <page-id>                 # read a page; returns the Markdown body
ntn pages get <page-id> --json          # add --json for structured output (if the version supports it)

# Create a page: --parent takes page:<id> / database:<id> / data-source:<id>
ntn pages create --parent page:<parent-id> --content '## 标题

正文,支持 **粗体**、*斜体*、`code`、[链接](https://…)。'

# The body can also come from stdin (more reliable for long or multi-line text):
cat body.md | ntn pages create --parent database:<db-id>

# Edit a page body (overwrites; in some versions the subcommand is pages update, check --help)
ntn pages edit <page-id> --content '<new markdown body>'

ntn pages trash <page-id>               # move to trash (destructive; confirm first)
```

> **Parent ref pitfall**: `pages create` uses the **prefixed** form `page:<id>` / `database:<id>` /
> `data-source:<id>`, while raw `ntn api` uses `parent[page_id]=<id>` or the JSON
> `{"parent":{"page_id":"<id>"}}`. The two shapes differ. Do not mix them.
> **Markdown pitfall**: Markdown in `--content` supports inline formatting (bold/italic/code/links).
> Mentions, custom emoji and colors need `rich_text`. Markdown is enough for ordinary body text.

### Databases / data sources: query records

Notion now calls the queryable table a **data source**. You do not query a database directly; resolve it first:

```bash
ntn datasources resolve <database-id>          # database-id → its data-source-id (may be several)
ntn datasources query <data-source-id>         # query the pages (records) in this data source
ntn datasources query <ds-id> --limit 50 --sort '<…>' --filter '<json>'
ntn datasources query <ds-id> --filter-file filter.json --start-cursor <cursor>
```

The `--filter` / `--sort` JSON follows the Notion API query semantics. Put complex filters in a file with `--filter-file`
to avoid escaping. Page through results with the returned `next_cursor` and `--start-cursor`.

### File upload

```bash
ntn files create < image.png                    # upload a local file (stdin)
ntn files create --external-url https://example.com/a.png   # use an external URL
ntn files list                                  # list uploads
ntn files get <upload-id>                        # details of one upload
```

### Raw API requests (anything the CLI does not wrap)

```bash
ntn api v1/users/me                              # GET (default method)
ntn api v1/users page_size==100                  # GET with query parameters (==)
ntn api v1/pages parent[page_id]=<id>            # a body makes it POST automatically
ntn api v1/pages -d '{"parent":{"page_id":"<id>"},"properties":{…}}'  # POST a JSON body
ntn api v1/blocks/<id>/children -X PATCH -d '{…}'  # set the method explicitly with -X
```

The method is inferred (a body means POST); `-X METHOD` overrides it. Block operations have no dedicated subcommand; use `ntn api`.

## Typical workflow: save some content as a Notion page

The user says 「把这次调研结论建成一个 Notion 页面,放在『研究』页面下」 ("turn this research conclusion into a Notion page under the 『研究』 (Research) page"):

1. **Check the token**: `printenv NOTION_API_TOKEN` (only check that it exists; do not echo the value). If missing, stop and guide setup.
2. **Find the parent page id**: if the user gives a link, take the id from the end of the URL. If unsure,
   search with `ntn api v1/search -d '{"query":"研究"}'`, list the candidates for the user to choose, and do not guess.
3. **Read back and confirm**: tell the user "under 『研究』 (id=…), the title, the gist of the body", and get approval.
4. **Create the page** (stdin is more reliable for long bodies):
   ```bash
   cat conclusion.md | ntn pages create --parent page:<research-page-id>
   ```
5. **Check**: read it back with `ntn pages get <new-page-id>` to confirm the content and position, and give the user the new page id or link.

## Common pitfalls

| Symptom | Cause / fix |
|------|-------------|
| `ntn: command not found` | Not installed → guide the user to `curl -fsSL https://ntn.dev \| bash`, `npm i -g ntn` or winget |
| Command hangs / a browser opens | Ran `ntn login`, which uses browser authorization → authenticate with `NOTION_API_TOKEN` in the agent environment; do not log in |
| `unauthorized` / 401 | Token not set or expired, or the integration is not shared with the target page/database → have the user add the integration under "Connections" at the top right of the Notion page |
| Keychain errors | No keychain (Docker/CI/SSH) → set `NOTION_KEYRING=0` or `"keyring": false` in config.json |
| Querying a database fails or finds nothing | Notion now uses data sources → `datasources resolve <db-id>` for the ds-id, then `datasources query` |
| `--json` has no effect / flags do not match | CLI version drift → check `ntn <command> --help` and `ntn api ls`; do not hard-code |
| Parent page error | The parent in `pages create` needs a **prefix** `page:`/`database:`/`data-source:`; its shape differs from raw api |
| Mentions or colors in Markdown have no effect | Markdown keeps only inline formatting; mentions, custom emoji and colors need `rich_text`, sent directly with `ntn api` |
| Token leak | Do not echo the `NOTION_API_TOKEN` value or `auth.json` contents into the conversation; refer to them by name |
