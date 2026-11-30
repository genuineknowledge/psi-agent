"""One-time migration of plaintext secrets out of existing state snapshots.

Two properties the migration must have:

**Idempotent.** Whether an entry still needs migrating is decided by *the shape of the
entry itself* -- an ``api_key_ref`` means done, a bare ``api_key`` means pending. No
``migrated: true`` marker is introduced: a marker can disagree with the data it
describes, whereas the shape cannot, so re-running any number of times converges.

**Interruptible.** The secret value is written to the store *before* the plaintext is
dropped from the snapshot. Interrupting anywhere leaves either "not yet migrated" (retry
is a no-op re-run) or "migrated" -- never "plaintext gone and value lost". The cost is
that the value briefly exists in both places; both are readable only by the same OS
user, so this does not widen exposure.

The dated snapshots are migrated too. They are per-startup history copies that
``load()`` never reads, but a plaintext scan of the state directory covers every
``state/*.json``, so leaving them behind would still leave plaintext on disk.
"""

from __future__ import annotations

import json
from typing import Any

import anyio
from loguru import logger

from psi_agent.gateway._secret_store import SENTINEL_REF, SecretStore, ai_key_ref


def _needs_migration(entry: dict[str, Any]) -> bool:
    """Whether this ``ais`` row still holds a plaintext key.

    An entry carrying ``api_key_ref`` is already migrated even if a stale ``api_key``
    sits alongside it (an earlier interrupted run); the ref wins and the plaintext is
    dropped as residue.
    """
    return not entry.get("api_key_ref") and bool(entry.get("api_key"))


async def migrate_snapshot_secrets(
    *,
    state_dir: anyio.Path,
    store: SecretStore,
    sentinel: str = "",
) -> int:
    """Move plaintext ``api_key`` values out of every snapshot under *state_dir*.

    Returns the number of files rewritten. Never raises on a single bad file: one
    unreadable history copy must not stop the Gateway from starting, the same judgement
    ``_restore_managers`` applies per AI.

    *sentinel* is the free-model placeholder. It is a **contract value shared with the
    SPA, not a credential**, so it is recorded as a sentinel reference instead of being
    pushed into a secret backend -- putting it there would add a failure mode (keyring
    down -> sentinel unreadable -> the same-origin token substitution silently stops
    working -> the cloud answers 401) to a value with no secrecy to protect.
    """
    if not await state_dir.is_dir():
        return 0
    rewritten = 0
    async for path in state_dir.glob("*.json"):
        try:
            if await _migrate_one(path=path, store=store, sentinel=sentinel):
                rewritten += 1
        except Exception as e:
            # Deliberately per-file: a corrupt dated copy is not a reason to refuse to
            # start, and the plaintext it still holds is reported rather than hidden.
            logger.warning(f"Secret migration skipped {path}: {e!r}")
    if rewritten:
        logger.info(f"Migrated plaintext provider keys out of {rewritten} state snapshot(s)")
    return rewritten


async def _migrate_one(*, path: anyio.Path, store: SecretStore, sentinel: str) -> bool:
    """Migrate a single snapshot file. Returns whether it was rewritten."""
    raw = await path.read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        return False
    ais = data.get("ais")
    if not isinstance(ais, list):
        return False

    changed = False
    for entry in ais:
        if not isinstance(entry, dict):
            continue
        # Residue from an interrupted earlier run: the ref already exists, so the
        # plaintext beside it is stale and simply goes away.
        if entry.get("api_key_ref") and "api_key" in entry:
            entry.pop("api_key", None)
            changed = True
            continue
        if not _needs_migration(entry):
            continue

        plain = str(entry.get("api_key", ""))
        ai_id = str(entry.get("id", ""))
        if sentinel and plain.strip() == sentinel:
            entry["api_key_ref"] = SENTINEL_REF
            entry.pop("api_key", None)
            changed = True
            continue
        if not ai_id:
            # No id means no derivable reference. Leave the entry untouched and say so:
            # silently dropping the key would turn a configured model into a broken one.
            logger.warning(f"Snapshot {path} has an AI entry without an id; its key was left as-is")
            continue

        ref = ai_key_ref(ai_id)
        # Order matters: the value must be in the store before the plaintext goes.
        if not await store.set_secret(ref, plain):
            logger.warning(f"Could not store the key for AI {ai_id!r}; leaving {path} as-is for a later retry")
            continue
        entry["api_key_ref"] = ref
        entry.pop("api_key", None)
        changed = True

    if not changed:
        return False
    await path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return True
