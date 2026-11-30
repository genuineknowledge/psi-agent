# Release manifest format (`release-manifest.json`)

For the pipeline that builds official installers outside this repository.

Each tagged release publishes `release-manifest.json`, which records the sha256 of every file the release depends on. After assembling an installer, the pipeline runs `scripts/check_bundle_contents.py --manifest release-manifest.json` to confirm that the pack and frontend files inside it match.

## Format

```json
{
  "schema": 1,
  "tag": "v1.2.3",
  "commit": "<40-character commit SHA>",
  "artifacts": {
    "psi_agent-1.2.3-py3-none-any.whl": "<sha256>",
    "psi_agent-1.2.3.tar.gz": "<sha256>"
  },
  "lockfiles": {
    "src/psi_agent/gateway/desktop/spa-v2/package-lock.json": "<sha256>",
    "agents/desktop/uv.lock": "<sha256>",
    "uv.lock": "<sha256>"
  },
  "frontend_dist": {
    "root": "src/psi_agent/gateway/desktop/spa-v2/dist",
    "digest": "<64 lowercase hex characters>",
    "files": {
      "index.html": "<sha256>",
      "assets/app.js": "<sha256>"
    }
  },
  "pack": {
    "root": "agents/desktop",
    "files": {
      "systems/system.py": "<sha256>",
      "tools/bash.py": "<sha256>"
    }
  },
  "tests": { "windows": { "...": "..." }, "macos": { "...": "..." } }
}
```

- `schema`: format version, currently `1`.
- `tag`, `commit`: the tag and commit the release was built from.
- `artifacts`: sha256 of each file published to PyPI.
- `lockfiles`: sha256 of the three lockfiles at that commit. They do not stand in for the frontend build.
- `frontend_dist`: the `spa-v2/dist` that `npm run build` writes. `files` maps each relative path (`/`-separated) to its sha256. `digest` is the sha256 of that table: one line per file, `<path> <sha256>`, sorted by path, joined with `\n`, with a trailing `\n`, hashed as UTF-8. `scripts/build_release_manifest.py` exits 1 if the directory is missing or empty.
- `pack.files`: each tracked file under `agents/desktop` at that commit, mapped to the sha256 of its committed bytes. Never empty.
- `pack.omit`: optional list of paths, read only by the checker. The generator never writes it, so attested releases support no omissions. Adding it by hand makes the manifest disagree with its attestation. When present, every entry must also be in `pack.files`, and anything other than a list of strings (including `null`) exits 1.
- `tests`: optional per-OS test records from `scripts/coverage_report.py --json`.

## Recomputing `frontend_dist`

In `src/psi_agent/gateway/desktop/spa-v2`, run `npm ci` and then `npm run build`, and compute `digest` over `dist/` as described above. Two builds of the same source must produce the same digest.

## Comparison rules

- A file listed in the manifest and present in the installer must have the same sha256, or the check exits 1 and names the file.
- Watched pack files are `tools/**/*.py`, `skills/**/SKILL.md`, `systems/*.py`, `AGENTS.md` and `TOOLS.md`. These are read or executed by the model. A watched file that is missing, extra or different exits 1.
- Other files listed in the manifest but missing from the installer (tests, docs) only warn. Required files are checked separately by `packaging/expected-contents.toml`.
- Pack or frontend files in the installer but not in the manifest only warn.
- Frontend files are compared under `psi_agent/gateway/desktop/spa-v2/dist` in the kernel directory. A manifest without `frontend_dist.files` skips this half.

## Provenance

The release job in `ci.yml` runs only when CI is started by hand on a `v*` tag with `publish` ticked; pushing a tag alone runs the checks but does not publish:

```bash
gh workflow run ci.yml --ref v0.2.0 -f publish=true
```

It generates the manifest with `scripts/build_release_manifest.py`, uploads it as the `release-manifest` artifact, and attests it with [`actions/attest-build-provenance`](https://github.com/actions/attest-build-provenance). To confirm a manifest came from this repository:

```bash
gh attestation verify release-manifest.json --repo genuineknowledge/psi-agent
```

`pack.files` hashes committed bytes. On a Windows checkout with `core.autocrlf=true`, working-tree files have CRLF line endings and will not match. Compare against an installer unpacked as is, or a checkout with `core.autocrlf=false`.
