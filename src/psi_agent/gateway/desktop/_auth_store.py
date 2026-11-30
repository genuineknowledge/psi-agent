"""AuthStore -- local persistence of login credentials and the device identifier.

Same area as ``_state.py`` (AppData) but **deliberately in its own file**: the keyring
is the only platform-specific code in this repository (Windows -> Credential Manager /
macOS -> Keychain / Linux -> Secret Service), and isolating it makes it easy to swap in
an injected fake under CI (which has no keyring).

**The token value lives in ``SecretStore``, not in this file.** What is left
here is the login *record* -- a reference plus the device identifier -- and the one-time
migration that moves older tokens out of the old XOR container. The old container is still *read*,
because an existing login has to keep working across the upgrade; it is never written
again.

Why the XOR container went away rather than getting a stronger cipher. Its key lived in
the keyring, so with the keyring available the real protection was always the keyring,
and the XOR added only obfuscation on top. With the keyring unavailable the key was
empty and ``_xor`` was the identity function -- the file said ``enc: false`` and held
plaintext. So the container never protected anything the keyring was not already
protecting, while making the protection status harder to state truthfully. Putting the
value in the keyring directly keeps the protection and drops the ambiguity; the honest
fallback is an owner-only file that says it is plaintext.

Three design trade-offs:

1. **The token does not go into ``state/latest.json``.** Credentials go through the
   secret store; the snapshot holds only business config. (The same rule applies to
   the AI ``api_key``.)

2. **Fall back to an owner-only plaintext file when the keyring is unavailable, but
   always warn.** Desktop environments vary enormously (Linux without Secret Service,
   CI containers without D-Bus), so a hard failure would stop the whole client from
   starting; but degrading silently amounts to lying. The fallback chain is one level
   deep -- keyring -> sidecar(0600, plaintext) -- and if the sidecar will not write
   either, that is ``unprotected``, reported as such.

3. **``device_key`` is stored separately from the token.** It is not a secret, but it
   must be **stable across reinstalls** so the service can recognise a reinstall as
   the same device. Keeping it in this file (rather than the secret store) means it
   is not regenerated even when the token is cleared (logout), and it is one less
   non-secret occupying a keyring slot.

The protection boundary is the "operating system user", not the "process": malicious
software on the same machine can read the secret as the current user. That is an
inherent limitation of desktop clients, not an oversight in this module.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

import anyio
from loguru import logger

from psi_agent._appdata import resolve_appdata_root
from psi_agent.gateway._secret_store import (
    AUTH_TOKEN_REF,
    PROTECTION_OS_KEYSTORE,
    PROTECTION_UNPROTECTED,
    SecretStore,
    _chmod_owner_only,
    _discard,
)

# Entry names in the keyring. The service is fixed; the username distinguishes keys
# used for different purposes.
_KEYRING_SERVICE = "psi-agent"
#: Keyring entry holding the **legacy** XOR key. Read during migration, then deleted;
#: nothing writes it any more.
_KEYRING_USERNAME = "auth-store-key"

_FILENAME = "auth.enc.json"

#: Marker written in place of the token once the value lives in the secret store. The
#: value is the ref, so the record stays self-describing without a separate version
#: flag -- the same shape-over-flag rule the snapshot migration uses.
_TOKEN_REF_FIELD = "token_ref"


def _new_device_key() -> str:
    """A high-entropy random string. Contains no machine fingerprint — a fingerprint
    changes when hardware changes, which would break "stable across reinstalls"."""
    return secrets.token_urlsafe(24)


def _checksum(plain: str) -> str:
    """A short digest of the plaintext, used to judge whether a legacy decryption result
    is trustworthy.

    Only the first 16 hex digits of the digest are stored: enough to detect "decrypted
    to garbage", but not enough to brute-force the token itself offline (the token is a
    32-byte high-entropy random string).

    **Legacy read path only**: kept because records written before the migration
    carry a ``sum`` field that still has to be verified. Nothing writes one any more.
    """
    return hashlib.sha256(plain.encode("utf-8")).hexdigest()[:16]


def _xor(data: bytes, key: bytes) -> bytes:
    """Stream XOR with the legacy keyring key. **Legacy read path only**.

    Retained to decrypt legacy records during migration: dropping it would log every
    existing user out on upgrade. See the module docstring for why the container was
    not merely upgraded to a real cipher.
    """
    if not key:
        return data
    return bytes(b ^ key[i % len(key)] for i, b in enumerate(data))


@dataclass
class AuthStore:
    """Persists credentials to ``{appdata}/auth.enc.json`` plus the ``device_key``.

    ``_keyring`` is injectable: pass None in production to use the ``keyring`` library;
    CI passes a fake to avoid the keyring entirely.
    """

    _path: anyio.Path = field(default_factory=lambda: anyio.Path(_FILENAME))
    _keyring: Any = None
    _key_cache: bytes = b""
    #: Where the token value actually lives. Built lazily by ``_store()`` so an
    #: ``AuthStore`` constructed directly in a test gets one rooted next to ``_path``.
    _secrets: SecretStore | None = None
    # Whether the on-disk credential is protected. ``None`` = the file has not been
    # read or written yet, in which case the only available prediction is "is the
    # keyring usable" (see ``encrypted``). **Do not** give this an optimistic default:
    # that would report "encrypted" before disk has been touched at all, while what is
    # on disk may be plaintext.
    _encrypted: bool | None = None

    @classmethod
    async def from_appdata(cls, appdata_root: str = "", keyring_mod: Any = None) -> AuthStore:
        """Build a credential store rooted under *appdata_root* (empty -> auto-resolve)."""
        root = appdata_root.strip() or await resolve_appdata_root()
        return cls(
            _path=anyio.Path(root) / _FILENAME,
            _keyring=keyring_mod,
            _secrets=await SecretStore.from_appdata(root, keyring_mod=keyring_mod),
        )

    def _store(self) -> SecretStore:
        """The secret backend, rooted beside the credential file.

        Lazy rather than a ``default_factory`` because the root is only known once
        ``_path`` is set, and ``AuthStore(_path=...)`` is the shape tests construct.
        """
        if self._secrets is None:
            self._secrets = SecretStore(
                _sidecar_path=self._path.parent / "secrets.json",
                _keyring=self._keyring,
            )
        return self._secrets

    # ---- keyring ----
    def _load_keyring(self) -> Any:
        if self._keyring is not None:
            return self._keyring
        try:
            # Deliberately deferred import: keyring is an optional third-party dependency
            # and it may fail to install in environments without a
            # keyring (CI containers, Linux lacking Secret Service). Putting it at the
            # top level would turn "keyring is not installed" into "the whole Gateway
            # will not start", instead of degrade plus warn.
            import keyring  # noqa: PLC0415
        except Exception as e:
            logger.warning(
                f"keyring is unavailable ({e!r}); login credentials will be stored in PLAINTEXT."
                " On a desktop, install keyring and restart."
            )
            self._keyring = False
            return False
        self._keyring = keyring
        return keyring

    def _legacy_key(self) -> bytes:
        """The legacy XOR key from the keyring, or empty when unavailable.

        **Read-only**: unlike the legacy ``_secret_key``, this never *creates* a
        key. A missing entry now means "there is no legacy record to decrypt", and
        generating one would write a keyring entry that nothing will ever use again.

        This **does not touch** ``_encrypted``: that field records the actual state of
        the on-disk credential and is maintained by the read/write paths.
        """
        if self._key_cache:
            return self._key_cache
        kr = self._load_keyring()
        if not kr:
            return b""
        try:
            raw = kr.get_password(_KEYRING_SERVICE, _KEYRING_USERNAME)
        except Exception as e:
            logger.warning(
                f"Reading the legacy credential key failed ({e!r}); the old login cannot be decrypted, so log in again."
            )
            return b""
        if not raw:
            return b""
        self._key_cache = raw.encode()
        return self._key_cache

    # ---- read/write ----
    async def _read_raw(self) -> dict[str, Any]:
        if not await self._path.is_file():
            return {}
        try:
            raw = await self._path.read_text(encoding="utf-8")
        except OSError as e:
            logger.warning(f"Failed to read the credential file {self._path}: {e!r}")
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning(f"The credential file {self._path} is corrupt; treating as signed out")
            return {}
        return data if isinstance(data, dict) else {}

    async def _write_raw(self, data: dict[str, Any]) -> bool:
        """Write the credential file. Return whether the bytes landed.

        Callers that report protection status must wait for True. A failed write
        that is logged and then ignored lets the in-memory flag say encrypted
        while the previous plaintext file is still on disk.

        **Permissions are part of the write**. Set them on a temp file
        and rename only once they are in place, so the live path never holds a record
        whose permissions were refused. A ``chmod`` that *raises* is a failed write; a
        ``chmod`` that silently does nothing is not -- see ``_chmod_owner_only``.
        """
        text = json.dumps(data, ensure_ascii=False, indent=2)
        # The pid keeps two processes writing the same appdata from fighting over one
        # temp name, matching ``_state.py``'s atomic-save convention.
        tmp_path = self._path.parent / f"{self._path.name}.{os.getpid()}.tmp"
        try:
            await self._path.parent.mkdir(parents=True, exist_ok=True)
            await tmp_path.write_text(text, encoding="utf-8")
            if not await _chmod_owner_only(tmp_path):
                # Refusing here rather than renaming anyway: a credential file nobody
                # could restrict is exactly the state the caller must not be told is
                # protected. The existing record stays as it was.
                await _discard(tmp_path)
                return False
            # ``replace`` rather than ``rename``: renaming onto an existing path raises
            # on Windows, which would make every overwrite fail.
            os.replace(tmp_path, self._path)
        except Exception as e:
            logger.warning(f"Failed to write the credential file {self._path}: {e!r}")
            await _discard(tmp_path)
            return False
        return True

    def _legacy_plaintext(self, data: dict[str, Any]) -> str:
        """Recover the token from a legacy record, or "" when it cannot be trusted.

        Two legacy shapes, distinguished by the ``enc`` marker the old writer left:
        XOR+checksum, and bare plaintext from a machine that had no keyring.
        """
        blob = data.get("token", "")
        if not blob:
            return ""
        if not data.get("enc", False):
            # Plaintext on disk. Trustworthy as a *value* (nothing transformed it), and
            # the migration below is what finally gets it off disk.
            return str(blob)
        try:
            plain = _xor(base64.b64decode(blob), self._legacy_key()).decode("utf-8")
        except Exception as e:
            logger.warning(f"Decrypting the legacy credential failed ({e!r}); treating it as logged out.")
            return ""
        # The checksum is required: XOR offers no integrity guarantee, and a changed key
        # (keyring reset, or the entry is simply gone) decrypts to garbage rather than
        # raising. Without this the client would send a junk token and only find out at
        # the 401, with the UI showing "logged in" the whole time.
        want = data.get("sum", "")
        if want and _checksum(plain) != want:
            logger.warning(
                "Legacy credential checksum mismatch (the keychain key may have changed); treating it as logged out."
            )
            return ""
        if not want:
            # ``enc: true`` with no checksum is not a shape this code ever wrote, so the
            # record has been edited. Refusing is the "tampered input" case: a
            # decrypt that "worked" proves nothing without the checksum.
            logger.warning("Legacy credential has no checksum field; treating it as logged out.")
            return ""
        return plain

    async def load_token(self) -> str:
        """Return the token; empty string when not logged in or when the stored record
        cannot be trusted.

        Three on-disk shapes, dispatched on the record's own shape rather than a version
        flag (same rule as the snapshot migration):

        * ``token_ref`` present -> already migrated; fetch from the secret store.
        * legacy ``token`` -> recover, then migrate once.
        * neither -> not logged in.
        """
        data = await self._read_raw()
        ref = data.get(_TOKEN_REF_FIELD, "")
        if isinstance(ref, str) and ref:
            if ref != AUTH_TOKEN_REF:
                # Deliberate: only this store's own slot is a login token. The record is an
                # editable file, and any other ref (a provider key, say) would be read out of
                # the secret store and sent to the auth endpoint as a bearer. Not falling
                # through to the legacy fields either: a record with an edited ref is untrusted.
                logger.warning(
                    f"The login record's token_ref does not reference a login token ({ref!r}); "
                    "treating it as logged out."
                )
                return ""
            token = await self._store().get_secret(ref)
            if token:
                # Re-assert the record's permissions rather than inheriting the secret
                # store's answer wholesale. ``SecretStore.protection`` describes where
                # the *token value* lives; this file is a separate object that also
                # holds the ``device_key``, and nothing on this path has written it, so
                # its permissions have never been checked in this process. A record
                # left world-readable (restored from a backup, copied by an installer,
                # an earlier write that failed before chmod) would otherwise be
                # reported as protected purely because the keyring is healthy.
                restricted = await _chmod_owner_only(self._path) if await self._path.is_file() else True
                self._encrypted = restricted and self._store().protection == PROTECTION_OS_KEYSTORE
                return token
            # The record points at a secret that is not there: the store was cleared
            # independently of this file (keyring entry removed, sidecar deleted). There
            # is nothing to recover, and the legacy fields below are the only other
            # place a value could be -- so fall through rather than returning early,
            # which also covers an interrupted migration that wrote the ref first.
            logger.warning(
                f"The login record references {ref!r}, but the secret store has no value; trying the legacy fields."
            )

        plain = self._legacy_plaintext(data)
        if not plain:
            if data.get("token"):
                # A legacy record existed but did not verify. Say so rather than
                # reporting the keyring prediction: disk still holds that record.
                self._encrypted = False
            return ""

        # Migrate once. **Write the secret before dropping the old container** so an
        # interruption never destroys the only copy. The cost is that
        # both copies coexist mid-migration, but both are readable by the same OS user,
        # so the exposure does not widen.
        if await self._migrate_legacy_token(plain):
            logger.info("Migrated the login token to the secret store and cleared the legacy container")
        else:
            # Migration did not land. The *login still works* -- that is the
            # migration requirement -- and the next start retries, idempotently.
            self._encrypted = False
            logger.warning(
                "Login token migration did not finish; the legacy record is still on disk "
                "and will be retried at next start"
            )
        return plain

    async def _migrate_legacy_token(self, plain: str) -> bool:
        """Move *plain* into the secret store and strip the legacy container.

        Returns whether the migration completed. Idempotent: running it again on an
        already-migrated file is a same-value overwrite plus a no-op strip.
        """
        if not await self._store().set_secret(AUTH_TOKEN_REF, plain):
            return False
        data = await self._read_raw()
        data[_TOKEN_REF_FIELD] = AUTH_TOKEN_REF
        for stale in ("token", "enc", "sum"):
            data.pop(stale, None)
        data["v"] = 2
        if not await self._write_raw(data):
            # The secret is stored but the old container is still on disk. Honest status
            # is "unprotected": a plaintext (or XOR'd) copy remains.
            return False
        self._encrypted = self._store().protection == PROTECTION_OS_KEYSTORE
        # Only now is the legacy key certainly unused. Leaving it behind would keep a
        # keyring entry alive that no code path reads.
        self._forget_legacy_key()
        return True

    def _forget_legacy_key(self) -> None:
        """Delete the legacy XOR key from the keyring. Best-effort by design: failing to
        remove a key that no longer decrypts anything must not fail a migration that has
        already succeeded."""
        self._key_cache = b""
        kr = self._load_keyring()
        if not kr:
            return
        with suppress(Exception):
            kr.delete_password(_KEYRING_SERVICE, _KEYRING_USERNAME)

    async def save_token(self, token: str) -> bool:
        """Write the token, preserving any existing ``device_key``.

        The protection flag changes only after the value is stored *and* the record file
        is on disk — the rule: a failed write must never leave the in-memory flag
        claiming protection over a previous plaintext still sitting on disk.
        """
        if not await self._store().set_secret(AUTH_TOKEN_REF, token):
            self._encrypted = False
            logger.warning("Writing the login token to the secret store failed; the login record was not updated")
            return False
        data = await self._read_raw()
        data[_TOKEN_REF_FIELD] = AUTH_TOKEN_REF
        # A fresh login over a legacy record also completes the migration: the stale
        # container must go, or ``load_token`` would keep finding a token to migrate.
        for stale in ("token", "enc", "sum"):
            data.pop(stale, None)
        data["v"] = 2
        wrote = await self._write_raw(data)
        if wrote:
            self._encrypted = self._store().protection == PROTECTION_OS_KEYSTORE
            self._forget_legacy_key()
        else:
            self._encrypted = False
        return wrote

    async def clear_token(self) -> None:
        """Logout: clear only the token and **keep** the ``device_key`` — otherwise the
        cloud would treat the next login as a new device."""
        await self._store().delete_secret(AUTH_TOKEN_REF)
        data = await self._read_raw()
        data.pop(_TOKEN_REF_FIELD, None)
        # Legacy fields too: a logout before the first successful migration must still
        # leave no credential on disk.
        for stale in ("token", "enc", "sum"):
            data.pop(stale, None)
        # No credential remains, so fall back to "unknown": let ``encrypted`` predict
        # from keyring availability instead of keeping the previous credential's state
        # and misleading the self-check before the next login.
        self._encrypted = None
        await self._write_raw(data)

    async def device_key(self) -> str:
        """Fetch (or generate and persist on first use) the device identifier. Stable
        across reinstalls."""
        data = await self._read_raw()
        existing = data.get("device_key", "")
        if isinstance(existing, str) and existing:
            return existing
        fresh = _new_device_key()
        data["device_key"] = fresh
        # ``v: 2`` = the token lives in the secret store. ``setdefault`` because a
        # legacy record that has not migrated yet is still truthfully ``v: 1``, and this
        # method must not claim otherwise just because it added a device key.
        data.setdefault("v", 2)
        await self._write_raw(data)
        logger.info("Generated a device_key for this machine")
        return fresh

    @property
    def protection(self) -> str:
        """How the stored token is actually protected: ``os-keystore`` /
        ``file-owner-only`` / ``unprotected``.

        Finer-grained than ``encrypted``, which has to collapse to a bool for the
        existing ``GET /auth/status`` contract. ``unprotected`` is reported whenever a
        write did not land, because disk may still hold the previous value.
        """
        if self._encrypted is False and self._store().protection == PROTECTION_OS_KEYSTORE:
            # The store would use the keyring, but this record's own write failed or its
            # legacy container is still on disk. The record is what the caller asked
            # about, so do not inherit the store's optimistic answer.
            return PROTECTION_UNPROTECTED
        return self._store().protection

    @property
    def encrypted(self) -> bool:
        """Whether the token is held in the OS keystore rather than written to disk (so
        ``GET /auth/status`` can disclose the degraded state itself).

        Once disk has been touched, report the actual state; before that (not logged in)
        report "is the keyring usable" — there is no credential whose state could be
        described yet, and that prediction happens to answer what the user cares about:
        "if I log in now, will the token be written to disk in plaintext".

        Note the bool is necessarily lossy: both ``file-owner-only`` and ``unprotected``
        report False, which is the safe direction for a status flag. ``protection`` above
        tells the two apart.
        """
        if self._encrypted is not None:
            return self._encrypted
        return self._store().protection == PROTECTION_OS_KEYSTORE
