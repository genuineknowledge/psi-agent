---
name: huggingface-hub
description: "Search, download, and upload models and datasets (and Spaces) on the Hugging Face Hub with the official `hf` CLI. LOAD whenever the user mentions 'hf' / 'huggingface' / 'Hugging Face' / 'huggingface-cli', or wants to: search or list models and datasets (hf models list, hf datasets list --search); view model or dataset cards and info; download weights or datasets locally (hf download, with --include/--exclude/--local-dir/--revision); upload files or large folders to the Hub (hf upload / hf upload-large-folder); create or delete repos (hf repos); log in (hf auth login); view or clear the local cache (hf cache). Everything runs the external `hf` CLI through the bash tool and adds no Python dependency. NOT for local inference or training itself, and NOT a replacement for general git (large files go through hf, not git add)."
category: coding
---

# Hugging Face Hub: search, download, and upload models and datasets (via `hf` CLI)

Use the official Hugging Face command-line tool **`hf`** (shipped with the `huggingface_hub` Python package) through the **bash** tool
to work with the Hugging Face Hub: search, download, and upload **models / datasets / Spaces**, and manage repos, auth, and the local cache.

- **This is an external CLI**, not a Python dependency of this repo. The agent only calls `hf` through `bash`. **This skill wraps no
  Python tool, adds no dependency, and does not touch pyproject / nuitka / pyinstaller**, like the `comfyui`, `himalaya`,
  and `codex` CLI-wrapper skills.
- Reply in **Chinese** by default, unless the user is clearly using another language.

> Syntax follows **huggingface_hub v1.x** (check with `hf version`). Key point: the CLI was renamed from the old
> **`huggingface-cli` to `hf`**, and all auth subcommands moved under `hf auth` (e.g. `hf auth whoami`).
> Flags drift between versions. When unsure, run `hf --help` / `hf <command> --help` instead of relying on memory.

## When to use

- **Search / discover**: find models or datasets (filter by keyword, author, task/tag), view a repo's info or README card.
- **Download**: pull model weights, tokenizer, config, or a whole dataset into a local directory, with include/exclude patterns and a
  specific branch or commit.
- **Upload**: push local files or folders to a model / dataset / Space repo on the Hub (single commit, or a resumable large folder).
- **Repo management**: create repos, create branches/tags, delete repos or files, view discussions/PRs.
- **Auth and cache**: log in, check the current account, list or clear the local download cache.

**Do not use this skill when:**
- The task is only **local inference / training** (your own Python + transformers/torch). That is a coding task, not a Hub operation.
- The task is only an ordinary **git commit of code**. Note: pushing **large files** to an HF repo needs `hf upload` / `hf upload-large-folder`
  (through Xet/LFS). Do not `git add` several GB of weights into plain git.

## Security model (highest priority)

- **Leave no trace of the token**: the HF token (the `HF_TOKEN` env var, or stored locally by `hf auth login`) is a sensitive credential.
  **Never print it, echo it in a command, commit it, or put it in the conversation or logs.** When auth is needed, prefer the
  `HF_TOKEN` env var, or have the user run `hf auth login` themselves. `hf auth token` prints the plaintext token to stdout: **do not run it on your own**,
  only when the user explicitly asks, and do not paste the result back into the conversation.
- **Uploading risks publishing**: `hf upload` writes content to the repo. Before creating a repo or uploading, confirm **`--private`** or public.
  Once pushed, content may already be crawled or cached even if deleted. Before uploading, confirm with the user which files go to which repo and the visibility.
- **Confirm destructive operations**: `hf repos delete` (**irreversible**), `hf repos delete-files`, `hf cache rm` /
  `hf cache prune` (delete local cache). Tell the user the impact and get confirmation first. Never delete unattended.
- **Disk and bandwidth**: large models and datasets often run to tens or hundreds of GB. Warn the user about space before downloading or caching, and use `--include`
  to pull only the files needed when appropriate. Do not pull everything by default.
- **Trust the source**: code files downloaded from the Hub (custom `modeling_*.py`, anything related to `trust_remote_code`) are third-party
  code. Never run them without telling the user.

## Install and detect

`hf` ships with `huggingface_hub`. **Probe first. If it is missing, say so plainly and do not pretend it worked**:

```bash
hf version 2>&1 || echo "hf CLI not installed"
```

Install (pick one):

```bash
# option 1: standalone install script (officially recommended; ships the hf executable)
curl -LsSf https://hf.co/cli/install.sh | bash

# option 2: install the Python package with pip / uv; includes the hf command
pip install -U "huggingface_hub[cli]"
# or: uv pip install -U "huggingface_hub[cli]"

hf --help          # exact commands and flags for the installed version (trust the real binary)
hf env             # print environment info (version, cache path, platform)
```

When missing, bash reports `hf: command not found`. Relay that to the user with the install command. Do not invent output.

## Auth (hf auth)

Downloading **public** models/datasets usually needs **no login**. Downloading **gated/private** repos, and **any upload**, needs auth.

```bash
hf auth whoami                     # which account is logged in (prompts if none)
hf auth login                      # interactive: paste a token from https://huggingface.co/settings/tokens
hf auth login --add-to-git-credential   # also store it in the git credential helper (handy for pushing git repos)
hf auth list                       # list stored tokens (no plaintext shown)
hf auth switch --token-name NAME   # switch between tokens
hf auth logout                     # log out
```

**For non-interactive / CI use**, use the env var. Never pass the token in plaintext on the command line:

```bash
export HF_TOKEN="hf_xxx"           # provided by the user or the environment; never echo this value in chat
hf auth whoami                     # picks up HF_TOKEN automatically
```

> `hf auth token` prints the plaintext token to stdout. See the security model: **do not run it by default**.

## Search / discover (models / datasets)

Models and datasets are **parallel subcommands**, `hf models ...` and `hf datasets ...`, used almost identically.
Use `--format json` for structured output and parse it with `jq` (check `command -v jq` when needed).

```bash
# search models: keywords + author + tag/task filters, sorted by downloads/likes/updated, limited
hf models list --search "llama" --author meta-llama --limit 20
hf models list --filter text-generation --sort downloads --limit 10 --format json
hf models list --filter "library:transformers" --filter "language:zh" --limit 20

# search datasets: the same --search / --author / --filter / --sort / --limit
hf datasets list --search "squad" --limit 20
hf datasets list --author HuggingFaceH4 --sort likes --limit 10 --format json

# a repo's metadata / README card (confirm name, size, files, gated status)
hf models info meta-llama/Llama-3.1-8B --format json
hf models card  meta-llama/Llama-3.1-8B --text        # print the README body
hf datasets info rajpurkar/squad
hf datasets card rajpurkar/squad --metadata           # only the card's structured metadata

# list a repo's files without downloading, to choose --include
hf models list --tree --recursive meta-llama/Llama-3.1-8B   # the repo's file tree
```

Common sort values (`--sort`): `downloads`, `likes`, `created`, `modified` (check `--help`).
`--filter` can be given several times to stack filters (task, library, language, license, etc.).

> **Never report a repo id, file name, or download count from memory.** These must come from the **real output of the `hf ... list/info` you just ran**,
> copied verbatim. If nothing is found, say so. Do not invent an `org/model-name` that sends the user to a 404.

## Download (hf download)

`hf download REPO_ID [FILES...]`. Downloads go to the local cache (`~/.cache/huggingface/hub`) by default. To land in a specific directory, use
`--local-dir`. **`--type` selects `model` (default) / `dataset` / `space`.**

```bash
# download a whole model repo into the cache and print the local path
hf download meta-llama/Llama-3.1-8B

# download only the files needed (strongly recommended, saves disk and bandwidth): include/exclude by pattern
hf download meta-llama/Llama-3.1-8B \
  --include "*.safetensors" "config.json" "tokenizer*" \
  --exclude "*.pth" "original/*"

# download a single file
hf download meta-llama/Llama-3.1-8B config.json

# into a given directory instead of the cache, ready for a training/inference script
hf download meta-llama/Llama-3.1-8B --local-dir ./models/llama3-8b

# datasets: --type dataset
hf download rajpurkar/squad --type dataset --local-dir ./data/squad

# a specific branch / tag / commit
hf download meta-llama/Llama-3.1-8B --revision refs/pr/1
hf download some-org/model --revision a1b2c3d4

# dry run: show what would be downloaded without downloading
hf download big-org/big-model --include "*.safetensors" --dry-run
```

Key flags: `--include` / `--exclude` (glob, multiple values), `--local-dir`, `--revision`, `--cache-dir`,
`--force-download` (ignore the cache and re-download), `--max-workers` (concurrency), `--dry-run`, `--format`. For gated/private repos,
authenticate first (see above).

## Upload (hf upload / hf upload-large-folder)

- **Single commit, moderate size** → `hf upload` (a single file or a folder).
- **Large folder, needs resume or multiple workers** → `hf upload-large-folder` (built for bulk, resumable uploads).

**Uploading is a write. First confirm the target repo, the visibility (`--private`), and which files to upload** (see the security model). If the repo does not exist,
create it first (see below) or rely on `hf upload`'s auto-create behavior. Check `--help`; when unsure, run `hf repos create` first.

```bash
# upload one file to a model repo: hf upload REPO_ID [LOCAL_PATH] [PATH_IN_REPO]
hf upload my-user/my-model ./model.safetensors model.safetensors

# upload a whole folder with a commit message; add --private for a private repo
hf upload my-user/my-model ./out-dir \
  --commit-message "Add fine-tuned weights" --private

# upload only matching files / exclude
hf upload my-user/my-model ./out-dir --include "*.safetensors" --exclude "checkpoint-*/*"

# upload to a dataset repo: --type dataset
hf upload my-user/my-dataset ./data --type dataset --commit-message "Initial data"

# commit as a PR instead of writing to the main branch
hf upload my-user/my-model ./out-dir --create-pr

# large folders: resumable, several workers (recommended for tens of GB of weights or data)
hf upload-large-folder my-user/my-model ./big-checkpoints --type model --num-workers 8
```

Common `hf upload` flags: `--type`, `--revision`, `--private`, `--include` / `--exclude`, `--delete`
(delete matching files in the repo), `--commit-message` / `--commit-description`, `--create-pr`.
`hf upload-large-folder` focuses on bulk uploads: `--num-workers`, `--no-report`, `--no-bars`.

## Repo management (hf repos)

```bash
hf repos create my-user/my-model                    # create a model repo (public by default)
hf repos create my-user/my-dataset --type dataset --private
hf repos create my-user/my-space --type space --space-sdk gradio
hf repos list --type model --search llama --limit 20
hf repos branch create my-user/my-model dev         # create a branch
hf repos tag create   my-user/my-model v1.0 -m "release"
hf repos delete my-user/my-model                    # irreversible! confirm with the user first (see the safety model)
```

## Local cache (hf cache)

```bash
hf cache list                       # list cached repos/revisions and their size
hf cache list --revisions --sort size --limit 20
hf cache prune --dry-run            # preview which detached revisions would be cleared
hf cache prune                      # clear them (deletes superseded revisions)
hf cache rm REPO_ID --dry-run       # dry-run before deleting one repo's cache
```

Deleting cache is a destructive local operation: run `--dry-run` first, then confirm.

## Delivering output

For downloaded or generated files inside the workspace, deliver them with `[SEND:<absolute-path>]` on its own line
(like `text_to_speech` / `image-generation`). Large models and datasets are usually too big to send directly, so
**by default report only the local path and size**, unless the user explicitly asks for a specific file.

## Troubleshooting

| Symptom | Cause / fix |
|------|-------------|
| `hf: command not found` | CLI not installed → `curl -LsSf https://hf.co/cli/install.sh \| bash` or `pip install -U "huggingface_hub[cli]"`. |
| The user gives `huggingface-cli ...` | The old name is deprecated → switch to `hf ...`; auth lives under `hf auth` (e.g. `hf auth whoami`). |
| `401 Unauthorized` / `Repository Not Found` (actually private) | Not logged in or no permission → `hf auth login` or set `HF_TOKEN`; confirm the account has access to the gated/private repo. |
| `403` gated repo | The model requires accepting terms or requesting access on the website first → have the user accept on the repo page, then download. |
| Slow or interrupted download | Add `--max-workers`; for large folders use `hf upload-large-folder` (upload) / rerun `hf download` (it resumes from the cache). |
| Disk full | Use `--include`/`--exclude` to pull only what is needed; `hf cache prune` to clear old revisions; point `--local-dir` at a larger disk. |
| LFS/Xet errors when uploading large files | Do not `git add` large files → use `hf upload` / `hf upload-large-folder`. |
| `--repo-type` reported as unknown | The new CLI uses **`--type`** (model/dataset/space), not the old `--repo-type`; check `hf <cmd> --help`. |
| Search returns nothing | Loosen `--search`/`--filter`, or try `hf models list --limit ...` without filters first; never invent results. |

## Relation to neighboring skills

- **`comfyui`**: uses the HF token to download models when generating images/video/audio, through comfy-cli's own download path. For **general
  search / download / upload** of any model or dataset on the Hub, use this skill.
- **`codebase-inspection` / general git**: ordinary code commits go through git, but **large files** in HF repos go through `hf upload`.
- **Leaderboards / benchmark scores**: this skill offers only `hf datasets leaderboard` as a convenient entry point.

This skill belongs to **coding**: engineering operations around fetching and publishing ML models and datasets.
