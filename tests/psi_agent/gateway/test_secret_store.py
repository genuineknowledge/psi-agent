"""SecretStore: backend selection, round-trip, and honest protection status.

The status assertions are the point of this file. The failure mode is a store that reports a
protected state while plaintext sits on disk, so every case here pins the *reported*
status against what actually landed.
"""

from __future__ import annotations

import json
from typing import Any

import anyio
import pytest
from loguru import logger

from psi_agent.gateway._secret_store import (
    PROTECTION_FILE_OWNER_ONLY,
    PROTECTION_OS_KEYSTORE,
    PROTECTION_UNPROTECTED,
    SecretStore,
    ai_key_ref,
)

_SYNTHETIC = "REVIEW-SYNTHETIC"


def _tmp_leftovers(directory: Any) -> list[str]:
    """Leftover ``*.tmp`` file names, listed by a synchronous helper.

    Calling blocking ``pathlib`` in a coroutine triggers ASYNC240; the repo moves such calls out of the
    coroutine instead of using noqa (see ``tests/psi_agent/session/test_conversation_append.py``).
    """
    return [path.name for path in directory.rglob("*.tmp") if path.is_file()]


class FakeKeyring:
    """Working keyring stand-in (CI has no real one)."""

    def __init__(self) -> None:
        self.entries: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.entries.get((service, username))

    def set_password(self, service: str, username: str, value: str) -> None:
        self.entries[(service, username)] = value

    def delete_password(self, service: str, username: str) -> None:
        self.entries.pop((service, username), None)


class BrokenKeyring:
    """A keyring that is importable but fails on use -- Linux without a running Secret
    Service behaves like this, and it must degrade to the sidecar rather than lose the
    value."""

    def get_password(self, service: str, username: str) -> str | None:
        raise OSError("synthetic keyring read failure")

    def set_password(self, service: str, username: str, value: str) -> None:
        raise OSError("synthetic keyring write failure")

    def delete_password(self, service: str, username: str) -> None:
        raise OSError("synthetic keyring delete failure")


async def test_keyring_backend_keeps_value_off_disk(tmp_path: Any) -> None:
    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=FakeKeyring())
    assert await store.set_secret(ai_key_ref("fake"), _SYNTHETIC) is True

    assert await store.get_secret(ai_key_ref("fake")) == _SYNTHETIC
    assert store.backend == "keyring"
    assert store.protection == PROTECTION_OS_KEYSTORE
    # The whole point: no sidecar file, so the value is not on disk at all.
    assert not (tmp_path / "secrets.json").exists()


async def test_sidecar_fallback_reports_plaintext_honestly(tmp_path: Any) -> None:
    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=False)
    assert await store.set_secret(ai_key_ref("fake"), _SYNTHETIC) is True

    assert await store.get_secret(ai_key_ref("fake")) == _SYNTHETIC
    assert store.backend == "sidecar"
    # It *is* plaintext on disk, and the status says so rather than claiming otherwise.
    assert store.protection == PROTECTION_FILE_OWNER_ONLY
    data = json.loads((tmp_path / "secrets.json").read_text(encoding="utf-8"))
    assert data[ai_key_ref("fake")] == _SYNTHETIC


async def test_broken_keyring_degrades_to_sidecar(tmp_path: Any) -> None:
    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=BrokenKeyring())
    assert await store.set_secret(ai_key_ref("fake"), _SYNTHETIC) is True

    assert store.protection == PROTECTION_FILE_OWNER_ONLY
    assert await store.get_secret(ai_key_ref("fake")) == _SYNTHETIC


async def test_failed_write_reports_unprotected(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A write that does not land must never be reported as protected."""
    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=False)

    async def _boom(*args: Any, **kwargs: Any) -> None:
        raise OSError("synthetic test write failure")

    monkeypatch.setattr(anyio.Path, "write_text", _boom)
    assert await store.set_secret(ai_key_ref("fake"), _SYNTHETIC) is False
    assert store.protection == PROTECTION_UNPROTECTED


async def test_status_before_touching_disk_predicts_from_keyring(tmp_path: Any) -> None:
    """Before anything is written there is no stored secret to describe, so the status
    is a prediction -- but it must not be optimistic when no keyring exists."""
    assert (await SecretStore.from_appdata(str(tmp_path), keyring_mod=FakeKeyring())).protection == (
        PROTECTION_OS_KEYSTORE
    )
    assert (await SecretStore.from_appdata(str(tmp_path), keyring_mod=False)).protection == (PROTECTION_FILE_OWNER_ONLY)


async def test_get_secret_finds_sidecar_value_after_keyring_appears(tmp_path: Any) -> None:
    """An interrupted migration can leave the value in the sidecar on a machine that
    later gains a keyring. Reading must still find it, or a usable credential is
    stranded."""
    without = await SecretStore.from_appdata(str(tmp_path), keyring_mod=False)
    await without.set_secret(ai_key_ref("fake"), _SYNTHETIC)

    with_keyring = await SecretStore.from_appdata(str(tmp_path), keyring_mod=FakeKeyring())
    assert await with_keyring.get_secret(ai_key_ref("fake")) == _SYNTHETIC


async def test_delete_clears_both_backends(tmp_path: Any) -> None:
    kr = FakeKeyring()
    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=kr)
    await store.set_secret(ai_key_ref("fake"), _SYNTHETIC)
    # Plant a stale sidecar copy too, as an interrupted migration would leave behind.
    sidecar = await SecretStore.from_appdata(str(tmp_path), keyring_mod=False)
    await sidecar.set_secret(ai_key_ref("fake"), _SYNTHETIC)

    await store.delete_secret(ai_key_ref("fake"))
    assert await store.get_secret(ai_key_ref("fake")) == ""
    assert not kr.entries
    data = json.loads((tmp_path / "secrets.json").read_text(encoding="utf-8"))
    assert ai_key_ref("fake") not in data


async def test_missing_and_empty_refs(tmp_path: Any) -> None:
    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=FakeKeyring())
    assert await store.get_secret(ai_key_ref("absent")) == ""
    assert await store.set_secret("", _SYNTHETIC) is False
    assert await store.get_secret("") == ""


async def test_corrupt_sidecar_treated_as_empty(tmp_path: Any) -> None:
    (tmp_path / "secrets.json").write_text("{not json", encoding="utf-8")
    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=False)

    assert await store.get_secret(ai_key_ref("fake")) == ""
    # A corrupt file must not block storing a new value.
    assert await store.set_secret(ai_key_ref("fake"), _SYNTHETIC) is True
    assert await store.get_secret(ai_key_ref("fake")) == _SYNTHETIC


async def test_sidecar_value_is_promoted_once_a_keyring_appears(tmp_path: Any) -> None:
    """After keyring is installed, one read must move the sidecar plaintext into the keyring and delete it.

    Defect: ``get_secret`` fell back to the sidecar without recording it, so ``protection`` kept returning
    the prediction "keyring present, so os-keystore" while the value sat in plaintext on disk: the false
    "protected" failure, reached from the read path instead of the write path.
    """
    ref = ai_key_ref("fake")
    legacy = await SecretStore.from_appdata(str(tmp_path), keyring_mod=False)
    await legacy.set_secret(ref, _SYNTHETIC)
    assert _SYNTHETIC in (tmp_path / "secrets.json").read_text(encoding="utf-8")

    kr = FakeKeyring()
    upgraded = await SecretStore.from_appdata(str(tmp_path), keyring_mod=kr)
    assert await upgraded.get_secret(ref) == _SYNTHETIC, "提升不能丢值"
    assert upgraded.protection == PROTECTION_OS_KEYSTORE
    assert kr.entries, "值应已进钥匙串"
    assert _SYNTHETIC not in (tmp_path / "secrets.json").read_text(encoding="utf-8"), "明文副本应已删除"


async def test_sidecar_read_without_keyring_reports_plaintext(tmp_path: Any) -> None:
    """Without a keyring, a value read from the sidecar must be reported as plaintext, not left at the prediction."""
    ref = ai_key_ref("fake")
    written = await SecretStore.from_appdata(str(tmp_path), keyring_mod=False)
    await written.set_secret(ref, _SYNTHETIC)

    fresh = await SecretStore.from_appdata(str(tmp_path), keyring_mod=False)
    assert await fresh.get_secret(ref) == _SYNTHETIC
    assert fresh.protection == PROTECTION_FILE_OWNER_ONLY


async def test_failed_promotion_admits_the_plaintext_is_still_there(tmp_path: Any) -> None:
    """Promotion failure (keyring write fails): the value is still readable, but the status must admit plaintext is
    on disk.
    """
    ref = ai_key_ref("fake")
    legacy = await SecretStore.from_appdata(str(tmp_path), keyring_mod=False)
    await legacy.set_secret(ref, _SYNTHETIC)

    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=BrokenKeyring())
    assert await store.get_secret(ref) == _SYNTHETIC, "提升失败不等于丢值"
    assert store.protection == PROTECTION_FILE_OWNER_ONLY
    assert _SYNTHETIC in (tmp_path / "secrets.json").read_text(encoding="utf-8")


async def test_promotion_keeps_the_plaintext_when_the_sidecar_rewrite_fails(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keyring written but sidecar not deletable: two copies coexist and the status takes the weaker one.

    The order is write keyring, then delete plaintext, so an interruption leaves two readable
    copies rather than none.
    """
    ref = ai_key_ref("fake")
    legacy = await SecretStore.from_appdata(str(tmp_path), keyring_mod=False)
    await legacy.set_secret(ref, _SYNTHETIC)

    kr = FakeKeyring()
    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=kr)

    async def fail_write(data: dict[str, Any]) -> bool:
        del data
        return False

    monkeypatch.setattr(store, "_write_sidecar", fail_write)
    assert await store.get_secret(ref) == _SYNTHETIC
    assert kr.entries, "钥匙串这一步是成功的"
    assert store.protection == PROTECTION_FILE_OWNER_ONLY, "明文还在, 不能报已保护"
    assert _SYNTHETIC in (tmp_path / "secrets.json").read_text(encoding="utf-8")


async def test_keyring_hit_keeps_a_sidecar_value_that_differs_from_the_keyring(tmp_path: Any) -> None:
    """The sidecar may hold the newer value (saved during an outage): a keyring hit must not delete it."""
    ref = ai_key_ref("fake")
    legacy = await SecretStore.from_appdata(str(tmp_path), keyring_mod=False)
    await legacy.set_secret(ref, "newer-value-0000")
    kr = FakeKeyring()
    kr.set_password("psi-agent", ref, _SYNTHETIC)  # keyring value differs from the sidecar's

    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=kr)
    assert await store.get_secret(ref) == _SYNTHETIC
    assert "newer-value-0000" in (tmp_path / "secrets.json").read_text(encoding="utf-8"), "not deleted"
    assert store.protection == PROTECTION_FILE_OWNER_ONLY, "a plaintext copy is still on disk"


async def test_keyring_hit_deletes_a_sidecar_value_equal_to_the_keyring(tmp_path: Any) -> None:
    ref = ai_key_ref("fake")
    legacy = await SecretStore.from_appdata(str(tmp_path), keyring_mod=False)
    await legacy.set_secret(ref, _SYNTHETIC)
    kr = FakeKeyring()
    kr.set_password("psi-agent", ref, _SYNTHETIC)  # both backends hold the same value
    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=kr)

    assert await store.get_secret(ref) == _SYNTHETIC
    assert _SYNTHETIC not in (tmp_path / "secrets.json").read_text(encoding="utf-8")
    assert store.protection == PROTECTION_OS_KEYSTORE


def _make_sidecar_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    real = anyio.Path.read_text

    async def read_text(self: anyio.Path, *args: Any, **kwargs: Any) -> str:
        if self.name == "secrets.json":
            raise PermissionError("synthetic: sidecar is locked")
        return await real(self, *args, **kwargs)

    monkeypatch.setattr(anyio.Path, "read_text", read_text)


async def test_unreadable_sidecar_is_not_empty_and_is_reported_not_fully_protected(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreadable sidecar may hold plaintext: WARNING, status file-owner-only, nothing overwritten."""
    ref = ai_key_ref("fake")
    legacy = await SecretStore.from_appdata(str(tmp_path), keyring_mod=False)
    await legacy.set_secret(ref, _SYNTHETIC)
    original = (tmp_path / "secrets.json").read_text(encoding="utf-8")
    warnings: list[str] = []
    handler_id = logger.add(lambda m: warnings.append(m.record["message"]), level="WARNING")
    try:
        _make_sidecar_unreadable(monkeypatch)
        kr = FakeKeyring()
        kr.set_password("psi-agent", ref, _SYNTHETIC)
        store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=kr)

        assert await store.get_secret(ref) == _SYNTHETIC, "the keyring value is still returned"
        assert store.protection == PROTECTION_FILE_OWNER_ONLY, "cannot claim encrypted over an unknown file"
        assert await store.set_secret(ai_key_ref("other"), "other-value-123") is True
        assert store.protection == PROTECTION_FILE_OWNER_ONLY
    finally:
        logger.remove(handler_id)
    assert (tmp_path / "secrets.json").read_text(encoding="utf-8") == original, "never rewritten from {}"
    assert any("cannot be read" in line or "contents are unknown" in line for line in warnings)


async def test_unreadable_sidecar_blocks_a_sidecar_write_instead_of_replacing_it(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref = ai_key_ref("fake")
    legacy = await SecretStore.from_appdata(str(tmp_path), keyring_mod=False)
    await legacy.set_secret(ref, _SYNTHETIC)
    original = (tmp_path / "secrets.json").read_text(encoding="utf-8")
    _make_sidecar_unreadable(monkeypatch)
    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=False)

    assert await store.set_secret(ai_key_ref("other"), "other-value-123") is False
    assert store.protection == PROTECTION_UNPROTECTED
    assert (tmp_path / "secrets.json").read_text(encoding="utf-8") == original


async def test_chmod_failure_is_a_write_failure_not_a_silent_downgrade(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chmod error means the sidecar write failed, and the status must report unprotected.

    This file matters more than ``auth.enc.json``: with no keyring, the plaintext token lands here.
    Reporting ``file-owner-only`` without the permission would vouch with a protection that does not exist.
    """
    ref = ai_key_ref("fake")
    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=False)

    async def deny_chmod(self: anyio.Path, mode: int) -> None:
        del self, mode
        raise OSError("synthetic chmod denied")

    monkeypatch.setattr(anyio.Path, "chmod", deny_chmod)
    assert await store.set_secret(ref, _SYNTHETIC) is False, "权限没设上就不许报写入成功"
    assert store.protection == PROTECTION_UNPROTECTED, "owner-only 没拿到就不能这么报"

    sidecar = tmp_path / "secrets.json"
    assert not sidecar.exists(), "不能留下一个权限不正确的明文 sidecar"
    leftovers = _tmp_leftovers(tmp_path)
    assert not leftovers, f"失败路径必须清掉临时文件, 残留: {leftovers}"


async def test_windows_chmod_noop_still_succeeds(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A silently ineffective chmod (Windows behavior) still counts as success, or every write on that platform would
    fail.
    """
    ref = ai_key_ref("fake")
    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=False)
    calls: list[int] = []

    async def noop_chmod(self: anyio.Path, mode: int) -> None:
        del self
        calls.append(mode)

    monkeypatch.setattr(anyio.Path, "chmod", noop_chmod)
    assert await store.set_secret(ref, _SYNTHETIC) is True
    assert store.protection == PROTECTION_FILE_OWNER_ONLY
    assert calls == [0o600], "仍要尝试设成 owner-only"
