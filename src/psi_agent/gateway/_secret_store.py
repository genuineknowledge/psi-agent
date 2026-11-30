"""SecretStore -- pluggable storage for secret *values*, so snapshots hold only
references.

Two backends, chosen by what the machine actually offers:

* **keyring** -- the value goes to the OS secret store (Windows -> Credential Manager /
  macOS -> Keychain / Linux -> Secret Service). No secret value lands on disk.
* **sidecar** -- when keyring is unavailable, ``{appdata}/secrets.json`` with owner-only
  permissions. The contents are **plaintext**, and this module says so rather than
  implying otherwise.

Why the sidecar does not obfuscate. Without a keyring there is no protection root to
anchor on, so XOR-style scrambling would only make the protection status harder to
describe truthfully -- it defends against someone reading the file and nothing else,
while looking like encryption. Reporting ``file-owner-only`` plainly is more useful to a
user deciding whether to log in than a claim of "encrypted" that does not hold. (This is
the same judgement that replaced ``_auth_store``'s XOR container with this store.)

The protection boundary is the "operating system user", not the "process": malicious
software running as the current user can read either backend. That is inherent to
desktop clients.
"""

from __future__ import annotations

import json
import os
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

import anyio
from loguru import logger

from psi_agent._appdata import appdata_secrets_path, resolve_appdata_root

# Entry names in the keyring. The service is fixed; the username carries the ref.
_KEYRING_SERVICE = "psi-agent"

#: Keyring is usable and the value was written there -- no secret value on disk.
PROTECTION_OS_KEYSTORE = "os-keystore"
#: Keyring unavailable; the value sits in the owner-only sidecar file as plaintext.
PROTECTION_FILE_OWNER_ONLY = "file-owner-only"
#: A write did not land. Disk may still hold a previous plaintext value.
PROTECTION_UNPROTECTED = "unprotected"

#: Reference stored in the snapshot in place of a provider key.
AI_KEY_REF_TEMPLATE = "ai/{ai_id}/api_key"

#: Reference under which the login token lives.
AUTH_TOKEN_REF = "auth/login-token"

#: Stand-in used when the configured value is the free-model sentinel rather than a
#: real secret. The sentinel is a *contract value* shared with the SPA, not a
#: credential, so it never enters a secret backend.
SENTINEL_REF = "sentinel"


#: Sentinel value *classification* helper. The sentinel's literal spelling belongs to
#: the product surface that owns the contract (``desktop/_free_model.py``), not here:
#: the kernel must not name a product, and ``scripts/check_repo_boundaries.py`` enforces
#: that -- comments included. So the kernel takes the value as a parameter, the way
#: ``migrate_snapshot_secrets(sentinel=...)`` already does, and this helper just states
#: the comparison once so the three call sites agree on whitespace handling.
def is_sentinel(api_key: str, sentinel: str) -> bool:
    """Whether *api_key* is the free-model sentinel rather than a real credential.

    An empty *sentinel* means the surface configured none, in which case nothing is a
    sentinel -- notably **not** an empty ``api_key``, which means "no key configured".
    """
    return bool(sentinel) and api_key.strip() == sentinel


def ai_key_ref(ai_id: str) -> str:
    """Snapshot reference for an AI's provider key. Derived from the id only, so it
    carries no secret material and is safe to persist."""
    return AI_KEY_REF_TEMPLATE.format(ai_id=ai_id)


async def _chmod_owner_only(path: anyio.Path) -> bool:
    """Restrict *path* to the owner (0600). Return whether that can be reported as done.

    Shared by this module and ``desktop/_auth_store.py`` so the two files holding
    credential material cannot drift on what "permissions were set" means.

    **A raised error is a failure; no effect is not.** The two have to be told apart,
    and only one of them is observable:

    * POSIX -- ``chmod`` applies the mode, and a refusal (read-only mount, a mode the
      filesystem will not represent, a revoked owner) raises. Suppressing that produces a
      false report: the caller heard "protected" while the file stayed world-readable.
    * Windows -- ``chmod`` only touches the read-only bit, so 0600 silently leaves the
      mode at 0o666 and raises nothing. Real protection comes from the ACL inherited
      from the user profile directory, which is why this still counts as success.

    So this deliberately does **not** verify the resulting mode: on Windows that check
    would fail on every healthy write. ``NotImplementedError`` is treated the same as a
    no-op for platforms whose ``Path`` lacks ``chmod`` entirely.

    Windows has no owner-only ACL applied here. ``chmod`` on that platform does
    not by itself make the file unreadable to other users.
    """
    try:
        await path.chmod(0o600)
    except NotImplementedError:
        return True
    except OSError as e:
        logger.warning(f"Could not restrict {path} to owner-only ({e!r}); treating the write as failed.")
        return False
    return True


async def _discard(path: anyio.Path) -> None:
    """Remove a temp file whose write failed. Best-effort: the caller is already
    returning failure, and a leftover temp must not turn into a raised exception on top
    of it. The temp file never appeared at the live path, so nothing reads it."""
    with suppress(OSError):
        await path.unlink(missing_ok=True)


@dataclass
class SecretStore:
    """Stores secret values outside the state snapshot.

    ``_keyring`` is injectable the same way ``AuthStore._keyring`` is: pass ``None`` in
    production to use the ``keyring`` library, ``False`` to force the sidecar, or a fake
    under CI (which has no keyring).
    """

    _sidecar_path: anyio.Path = field(default_factory=lambda: anyio.Path("secrets.json"))
    _keyring: Any = None
    #: Observed protection state. ``None`` = disk has not been touched yet, in which
    #: case the only honest answer is a *prediction* from keyring availability (see
    #: ``protection``). **Do not** default this optimistically: that reports a
    #: protected state before anything has been written, while disk may hold plaintext.
    _protection: str | None = None

    @classmethod
    async def from_appdata(cls, appdata_root: str = "", keyring_mod: Any = None) -> SecretStore:
        """Build a secret store rooted under *appdata_root* (empty -> auto-resolve)."""
        root = appdata_root.strip() or await resolve_appdata_root()
        return cls(_sidecar_path=appdata_secrets_path(root), _keyring=keyring_mod)

    # ---- keyring ----
    def _load_keyring(self) -> Any:
        if self._keyring is not None:
            return self._keyring
        try:
            # Deferred import, matching ``_auth_store``: an environment where keyring
            # fails to import must degrade, not turn into "the Gateway will not start".
            import keyring  # noqa: PLC0415
        except Exception as e:
            logger.warning(
                f"keyring is unavailable ({e!r}); secrets will be stored in PLAINTEXT in "
                f"{self._sidecar_path.name} (owner-only). On a desktop, install keyring and restart."
            )
            self._keyring = False
            return False
        self._keyring = keyring
        return keyring

    # ---- sidecar ----
    async def _read_sidecar(self) -> dict[str, Any] | None:
        """Return the sidecar contents; ``{}`` when absent or corrupt, ``None`` when unreadable.

        ``None`` is not "empty": the file is there but cannot be read, so it may hold
        plaintext secrets that this process can neither see nor safely overwrite. Callers
        must not rewrite it from ``{}`` (that would destroy the other entries) and must not
        report the store as fully protected.
        """
        if not await self._sidecar_path.is_file():
            return {}
        try:
            raw = await self._sidecar_path.read_text(encoding="utf-8")
        except OSError as e:
            logger.warning(f"Failed to read the secret sidecar {self._sidecar_path}: {e!r}; its contents are unknown")
            return None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning(f"The secret sidecar {self._sidecar_path} is corrupt; treating as empty")
            return {}
        return data if isinstance(data, dict) else {}

    async def _write_sidecar(self, data: dict[str, Any]) -> bool:
        """Write the sidecar. Return whether the bytes landed.

        Callers that report protection status must wait for True -- the same rule as
        for the credential file: a failed write that is logged and then ignored lets the
        in-memory flag claim protection while the previous plaintext is still on disk.

        **Permissions are part of the write.** This file holds plaintext secret values
        whenever the keyring is unavailable, and ``file-owner-only`` names the file
        permissions as the protection -- so a refused ``chmod`` invalidates the status
        the caller would report. Permissions go on a temp file that is renamed into
        place only once they hold; a ``chmod`` that raises fails the write, while one
        that silently does nothing does not (see ``_chmod_owner_only``).
        """
        text = json.dumps(data, ensure_ascii=False, indent=2)
        tmp_path = self._sidecar_path.parent / f"{self._sidecar_path.name}.{os.getpid()}.tmp"
        try:
            await self._sidecar_path.parent.mkdir(parents=True, exist_ok=True)
            await tmp_path.write_text(text, encoding="utf-8")
            if not await _chmod_owner_only(tmp_path):
                await _discard(tmp_path)
                return False
            # ``replace`` rather than ``rename``: renaming onto an existing path raises
            # on Windows, which would make every overwrite fail.
            os.replace(tmp_path, self._sidecar_path)
        except Exception as e:
            logger.warning(f"Failed to write the secret sidecar {self._sidecar_path}: {e!r}")
            await _discard(tmp_path)
            return False
        return True

    # ---- public API ----
    async def set_secret(self, ref: str, value: str) -> bool:
        """Store *value* under *ref*. Returns whether it actually landed.

        The protection status is updated **only** after a successful write, so a caller
        can never report a protected state over a failed one.
        """
        if not ref:
            return False
        kr = self._load_keyring()
        if kr:
            try:
                kr.set_password(_KEYRING_SERVICE, ref, value)
            except Exception as e:
                logger.warning(
                    f"Writing to the system keychain failed ({e!r}); "
                    f"using {self._sidecar_path.name} (plaintext, owner-only)."
                )
            else:
                # The keyring now holds the value. A copy left in the sidecar by an earlier
                # outage would otherwise stay on disk as plaintext while the status says
                # "encrypted", so the sidecar entry goes now.
                dropped = await self._drop_sidecar_copy(ref)
                self._protection = PROTECTION_OS_KEYSTORE if dropped else PROTECTION_FILE_OWNER_ONLY
                return True
        data = await self._read_sidecar()
        if data is None:
            # Unreadable, not empty: writing would replace whatever is in there.
            logger.warning(f"Not writing {self._sidecar_path.name}: it exists but cannot be read.")
            self._protection = PROTECTION_UNPROTECTED
            return False
        data[ref] = value
        wrote = await self._write_sidecar(data)
        self._protection = PROTECTION_FILE_OWNER_ONLY if wrote else PROTECTION_UNPROTECTED
        return wrote

    async def get_secret(self, ref: str) -> str:
        """Fetch the value for *ref*; empty string when absent.

        Both backends are consulted: a machine that gained a keyring after the sidecar
        was written must still find the older value, otherwise an interrupted migration
        would strand a usable credential.

        A value found in the sidecar is **promoted** to the keyring when one is now
        available, and the plaintext dropped. Without that, installing a keyring would
        never actually get an existing credential off disk, and ``protection`` would go
        on reporting its optimistic prediction over a plaintext file -- the "reports protected over plaintext"
        failure mode, reached by reading rather than writing. Promotion failure is not fatal:
        the value is still returned, and ``_protection`` records where it really lives.
        """
        if not ref:
            return ""
        kr = self._load_keyring()
        if kr:
            try:
                raw = kr.get_password(_KEYRING_SERVICE, ref)
            except Exception as e:
                logger.warning(f"Reading the system keychain failed ({e!r}); trying {self._sidecar_path.name}.")
            else:
                if raw:
                    # A keyring hit with an *identical* sidecar copy still present means an
                    # earlier write landed in both places; that plaintext is redundant, so drop
                    # it. A sidecar value that differs may be the newer one (written during an
                    # outage), so it is kept and reported, never deleted.
                    dropped = await self._drop_sidecar_copy(ref, only_if_equals=str(raw))
                    self._protection = PROTECTION_OS_KEYSTORE if dropped else PROTECTION_FILE_OWNER_ONLY
                    return str(raw)
        data = await self._read_sidecar()
        if data is None:
            # Cannot tell what is on disk; the honest status is the weaker one.
            self._protection = PROTECTION_FILE_OWNER_ONLY
            return ""
        value = data.get(ref, "")
        if not isinstance(value, str) or not value:
            return ""
        if kr:
            await self._promote_to_keyring(ref, value, data)
        else:
            # No keyring: the sidecar is the backend, and the value is plaintext on
            # disk. Observed, not predicted.
            self._protection = PROTECTION_FILE_OWNER_ONLY
        return value

    async def _drop_sidecar_copy(self, ref: str, *, only_if_equals: str | None = None) -> bool:
        """Remove *ref* from the sidecar. Return False when a plaintext copy is left behind.

        Called once the keyring holds the value. Absence is success and costs no write. With
        *only_if_equals* set (the read path) a differing sidecar value is kept: it may be
        newer than the keyring's, and deleting it would lose data. An unreadable sidecar is
        also "left behind", because what it holds is unknown. Callers record the weaker
        protection state on False.
        """
        data = await self._read_sidecar()
        if data is None:
            return False
        if ref not in data:
            return True
        if only_if_equals is not None and data[ref] != only_if_equals:
            logger.warning(
                f"{self._sidecar_path.name} holds a different value for {ref!r} than the keyring; "
                "keeping it (it may be newer). Resolve by saving the secret again."
            )
            return False
        data.pop(ref)
        if await self._write_sidecar(data):
            logger.info(f"Deleted the plaintext copy from {self._sidecar_path.name} after writing it to the keychain.")
            return True
        logger.warning(
            f"The secret is in the keychain, but the plaintext copy in {self._sidecar_path.name} could not be deleted."
        )
        return False

    async def _promote_to_keyring(self, ref: str, value: str, sidecar: dict[str, Any]) -> None:
        """Move a sidecar value into the keyring, then drop the plaintext.

        Ordering is the migration rule: the keyring write lands
        **before** the plaintext is removed, so an interruption leaves two readable
        copies rather than none.
        """
        kr = self._load_keyring()
        try:
            kr.set_password(_KEYRING_SERVICE, ref, value)
        except Exception as e:
            logger.warning(
                f"Moving the secret from {self._sidecar_path.name} to the keychain failed ({e!r}); "
                "plaintext is still on disk."
            )
            self._protection = PROTECTION_FILE_OWNER_ONLY
            return
        sidecar.pop(ref, None)
        if not await self._write_sidecar(sidecar):
            # The keyring now holds it, but the plaintext copy is still on disk, so the
            # honest answer is the weaker of the two states.
            logger.warning(
                "Moved the secret to the keychain, but the plaintext copy in "
                f"{self._sidecar_path.name} could not be deleted."
            )
            self._protection = PROTECTION_FILE_OWNER_ONLY
            return
        logger.info(
            f"Moved the secret from {self._sidecar_path.name} to the system keychain and deleted the plaintext copy."
        )
        self._protection = PROTECTION_OS_KEYSTORE

    async def delete_secret(self, ref: str) -> None:
        """Remove *ref* from both backends. Absent entries are not an error."""
        if not ref:
            return
        kr = self._load_keyring()
        if kr:
            with suppress(Exception):
                kr.delete_password(_KEYRING_SERVICE, ref)
        data = await self._read_sidecar()
        if data is None:
            logger.warning(f"Could not remove {ref!r} from {self._sidecar_path.name}: the file cannot be read.")
            return
        if ref in data:
            data.pop(ref, None)
            await self._write_sidecar(data)

    @property
    def backend(self) -> str:
        """Which backend a write would use right now: ``keyring`` or ``sidecar``."""
        return "keyring" if self._load_keyring() else "sidecar"

    @property
    def protection(self) -> str:
        """How the stored secrets are actually protected.

        Once disk has been touched, report the observed state. Before that, predict from
        keyring availability -- there is no stored secret whose state could be described
        yet, and the prediction answers what the user actually cares about: "if I
        configure a key now, will it be written in plaintext".
        """
        if self._protection is not None:
            return self._protection
        return PROTECTION_OS_KEYSTORE if self._load_keyring() else PROTECTION_FILE_OWNER_ONLY
