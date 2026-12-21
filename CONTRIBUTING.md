# Contributing

Issues and pull requests are welcome, including bug reports, reproduction steps, design questions and documentation fixes. For a large or architectural change, open an issue first so we can agree on the direction before you write the code.

## Setup

Install [uv](https://docs.astral.sh/uv/) 0.13.10 or newer, then:

```bash
git clone https://github.com/genuineknowledge/psi-agent.git
cd psi-agent
uv sync
```

[ARCHITECTURE.md](ARCHITECTURE.md) explains how the code is organized. [AGENTS.md](AGENTS.md) and the `AGENTS.md` in each layer hold the design rules; coding agents read them, and so should you before changing kernel code.

## Checks

```bash
uv run ruff check .
uv run ruff format --check .
uv run ty check
uv run pytest
```

If you changed documentation, also run `uv run python scripts/check_doc_references.py`. It checks that every path and command a document names exists.

Run `uv run pytest` as is on every platform. Tests that fail for platform reasons, such as renaming an open file or creating a symlink on Windows, are listed by id with a reason (`open-file-rename`, `symlink-privilege` or `unix-socket`) in [`tests/platform_exclusions.toml`](tests/platform_exclusions.toml) and deselected automatically. New socket tests should use the `sock_dir` fixture from `tests/conftest.py` instead of `tmp_path`.

## Pull requests

1. Fork the repository and branch from `main`.
2. Keep one change per pull request.
3. Add tests for new or changed behavior.
4. Make sure the checks above pass. CI runs lint and the Linux test suite on every ready pull request, and skips drafts. Windows runs nightly and macOS weekly; a maintainer can add the `ci:full` label to run them on a pull request. `ci-ok` is the single check that must pass.
5. Say in the description why the change is needed. The diff shows how.

Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/). Maintainers may ask for changes or a rebase before merging, and your authorship is kept.

## You only need this repository

Everything a pull request is judged on runs from this repository. Official installer builds, code signing and the official cloud endpoints are handled by the maintainers outside it, and you are not expected to run them. Without the cloud endpoints, login and the free model stay off, which is the expected state for a source build. Maintainer notes on packaging are in [docs/release-manifest.md](docs/release-manifest.md) and [docs/redistribution.md](docs/redistribution.md).

## No SLA

Maintaining this project is not anyone's full-time job. We read every issue and pull request, but we do not promise a response time, a fix, or a merge. Silence does not mean rejection. If a problem blocks you, say so in the issue; that affects priority but is still not a promise.

## License

[MIT + NO CLAUDE (MITNC-1.0)](LICENSE.md) governs forks, modifications and redistribution. Review the exclusions in Section 2 and the [redistribution guide](docs/redistribution.md) before sharing your changes.
