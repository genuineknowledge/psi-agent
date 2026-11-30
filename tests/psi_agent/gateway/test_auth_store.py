"""AuthStore on-disk shape and honest degradation reporting.

The focus is whether the token appears in plaintext on disk and whether ``credentialEncrypted``
is reported truthfully; if the two diverge, the UI says the credential is encrypted while the disk
holds plaintext.

Token values live in ``SecretStore``, not this file, so assertions check the property itself (no
token plaintext anywhere in the appdata directory) rather than the legacy container's ``enc`` field.

``_keyring`` injection: ``None`` = the real keyring library (never used in tests), ``False`` =
keyring unavailable, an object = a fake keyring.
"""

from __future__ import annotations

import base64
import contextlib
import json
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import anyio
import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from loguru import logger

from psi_agent.gateway._secret_store import (
    AUTH_TOKEN_REF,
    PROTECTION_FILE_OWNER_ONLY,
    PROTECTION_OS_KEYSTORE,
    PROTECTION_UNPROTECTED,
)
from psi_agent.gateway.desktop import _auth_store
from psi_agent.gateway.desktop._auth_manager import AuthManager
from psi_agent.gateway.desktop._auth_store import (
    _KEYRING_SERVICE,
    _KEYRING_USERNAME,
    AuthStore,
    _checksum,
    _xor,
)
from psi_agent.gateway.desktop._routes import _auth_status

_TOKEN = "tok-abcdef-0123456789"


class FakeKeyring:
    """In-memory keyring.

    Migration needs ``delete_password`` to remove the old XOR key. Without it ``_forget_legacy_key``
    is swallowed by ``suppress`` and tests cannot see that the key was not deleted.
    """

    def __init__(self) -> None:
        self._data: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self._data.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self._data[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self._data.pop((service, username), None)


def _store(tmp_path: Path, keyring: Any) -> AuthStore:
    return AuthStore(_path=anyio.Path(tmp_path) / "auth.enc.json", _keyring=keyring)


async def _raw(store: AuthStore) -> dict[str, Any]:
    return json.loads(await store._path.read_text(encoding="utf-8"))


async def _tmp_leftovers(directory: Path) -> list[str]:
    """Leftover ``*.tmp`` file names (uses ``anyio.Path``, not blocking ``pathlib`` in a coroutine)."""
    return sorted([path.name async for path in anyio.Path(directory).rglob("*.tmp") if await path.is_file()])


async def _on_disk(tmp_path: Path) -> str:
    """All file contents under the appdata directory, concatenated.

    Checking only the credential file would miss a token that lands in a sidecar.
    """
    files = sorted([path async for path in anyio.Path(tmp_path).rglob("*") if await path.is_file()])
    parts = [(await path.read_bytes()).decode("utf-8", errors="replace") for path in files]
    return "\n".join(parts)


async def _write_legacy_xor(tmp_path: Path, keyring: FakeKeyring, token: str = _TOKEN) -> None:
    """Build a legacy record: an XOR key in the keyring plus a ciphertext container in the file.

    Written by hand because the legacy write path is gone and reading old records is what is under test.
    """
    key = base64.urlsafe_b64encode(b"legacy-xor-key-32-bytes-padding!").decode()
    keyring.set_password(_KEYRING_SERVICE, _KEYRING_USERNAME, key)
    path = Path(tmp_path) / "auth.enc.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "token": base64.b64encode(_xor(token.encode("utf-8"), key.encode())).decode(),
                "enc": True,
                "sum": _checksum(token),
                "device_key": "dev-legacy",
                "v": 1,
            }
        ),
        encoding="utf-8",
    )


@pytest.mark.anyio
async def test_no_keyring_falls_back_to_owner_only_file_and_admits_it(tmp_path: Path) -> None:
    """Keyring unavailable: fall back to a 0600 plaintext sidecar and report the degradation truthfully.

    Plaintext on disk is a known degradation with no protected root; what must hold is not claiming encryption.
    """
    store = _store(tmp_path, False)
    assert await store.save_token(_TOKEN) is True

    assert store.encrypted is False, "降级必须自曝, 不能上报已加密"
    assert store.protection == PROTECTION_FILE_OWNER_ONLY, "回退链只有一级, 要说清落在哪一级"
    assert _TOKEN in await _on_disk(tmp_path), "没有钥匙串时明文在盘上, 这是已知降级"
    assert _TOKEN not in json.dumps(await _raw(store)), "即便降级, 凭证文件里也只放引用"
    assert await store.load_token() == _TOKEN


@pytest.mark.anyio
async def test_keyring_available_keeps_the_token_off_disk(tmp_path: Path) -> None:
    """Keyring available: the token goes to the OS key store and no file on disk contains it."""
    kr = FakeKeyring()
    store = _store(tmp_path, kr)
    assert await store.save_token(_TOKEN) is True

    assert _TOKEN not in await _on_disk(tmp_path), "盘上不该有令牌明文"
    assert kr.get_password("psi-agent", AUTH_TOKEN_REF) == _TOKEN, "值应在钥匙串里"
    assert store.encrypted is True
    assert store.protection == PROTECTION_OS_KEYSTORE
    assert await store.load_token() == _TOKEN


@pytest.mark.anyio
async def test_legacy_xor_record_migrates_and_login_survives(tmp_path: Path) -> None:
    """Migration, case 1: a legacy record (XOR + ``enc:true``) decrypts and moves to the keyring.

    Staying logged in is a hard requirement; an upgrade that logs users out fails it.
    """
    kr = FakeKeyring()
    await _write_legacy_xor(tmp_path, kr)

    store = _store(tmp_path, kr)
    assert await store.load_token() == _TOKEN, "迁移不能丢登录态"

    data = await _raw(store)
    assert data["token_ref"] == AUTH_TOKEN_REF, "记录里应只剩引用"
    assert "token" not in data and "enc" not in data and "sum" not in data, "旧容器字段应已清除"
    assert data["device_key"] == "dev-legacy", "迁移不能动 device_key, 否则云端当成新设备"
    assert _TOKEN not in await _on_disk(tmp_path)
    assert kr.get_password(_KEYRING_SERVICE, _KEYRING_USERNAME) is None, "旧 XOR 密钥已无用, 应删除"
    assert store.encrypted is True
    # Reading again takes the reference branch and must still return the token.
    assert await store.load_token() == _TOKEN


@pytest.mark.anyio
async def test_legacy_plaintext_record_migrates(tmp_path: Path) -> None:
    """Another legacy shape: plaintext written when no keyring existed. It must be collected once keyring is installed.

    Defect: ``load_token`` returned on plaintext without migrating or fixing ``_encrypted`` (default True),
    so after installing keyring the warning vanished while plaintext stayed on disk.
    """
    path = Path(tmp_path) / "auth.enc.json"
    path.write_text(json.dumps({"token": _TOKEN, "enc": False, "v": 1}), encoding="utf-8")

    upgraded = _store(tmp_path, FakeKeyring())
    assert await upgraded.load_token() == _TOKEN, "迁移不能丢登录态"
    assert _TOKEN not in await _on_disk(tmp_path), "盘上不该再有明文"
    assert upgraded.encrypted is True


@pytest.mark.anyio
async def test_interrupted_migration_keeps_login_and_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Migration, case 4: interrupted migration.

    The interruption point is "key stored, snapshot/record not yet changed", the most dangerous because
    both hold a value. The restored login must keep working and status must not report protected (the
    legacy container is still on disk). A restart retries idempotently.
    """
    kr = FakeKeyring()
    await _write_legacy_xor(tmp_path, kr)

    interrupted = _store(tmp_path, kr)

    async def fail_write(data: dict[str, Any]) -> bool:
        del data
        return False

    monkeypatch.setattr(interrupted, "_write_raw", fail_write)
    assert await interrupted.load_token() == _TOKEN, "迁移没写成, 登录也必须继续可用"
    assert interrupted.encrypted is False, "旧容器还在盘上, 不能报已保护"
    assert interrupted.protection == PROTECTION_UNPROTECTED
    assert "token" in await _raw(interrupted), "写盘失败时旧容器必须原样留着, 否则丢唯一副本"

    # Restart: same file and same keyring, writes now succeed, so the retry completes idempotently.
    retried = _store(tmp_path, kr)
    assert await retried.load_token() == _TOKEN
    assert (await _raw(retried))["token_ref"] == AUTH_TOKEN_REF
    assert _TOKEN not in await _on_disk(tmp_path)
    assert retried.encrypted is True


@pytest.mark.anyio
async def test_migration_is_idempotent(tmp_path: Path) -> None:
    """The criterion is data shape, not a flag, so repeated runs give the same result."""
    kr = FakeKeyring()
    await _write_legacy_xor(tmp_path, kr)

    for _ in range(3):
        store = _store(tmp_path, kr)
        assert await store.load_token() == _TOKEN
        data = await _raw(store)
        assert data["token_ref"] == AUTH_TOKEN_REF
        assert "token" not in data


@pytest.mark.anyio
async def test_ref_without_a_stored_value_reads_as_logged_out(tmp_path: Path) -> None:
    """The record points to a missing key (keyring cleared or sidecar deleted): treat as logged out, send no garbage
    token.
    """
    kr = FakeKeyring()
    store = _store(tmp_path, kr)
    await store.save_token(_TOKEN)

    kr._data.clear()
    assert await _store(tmp_path, kr).load_token() == "", "取不到值就该报未登录"


@pytest.mark.anyio
async def test_token_stays_in_the_file_free_fallback_without_keyring(tmp_path: Path) -> None:
    """Keyring still unavailable: the token is in the sidecar, the credential file holds only a reference, and
    encryption is not claimed.
    """
    store = _store(tmp_path, False)
    await store.save_token(_TOKEN)

    fresh = _store(tmp_path, False)
    assert await fresh.load_token() == _TOKEN
    assert (await _raw(fresh))["token_ref"] == AUTH_TOKEN_REF
    assert fresh.encrypted is False
    assert fresh.protection == PROTECTION_FILE_OWNER_ONLY


@pytest.mark.anyio
async def test_encrypted_predicts_keyring_before_any_token(tmp_path: Path) -> None:
    """With no credential yet, ``encrypted`` answers whether logging in now would write plaintext.

    With nothing on disk there is no shape to report; an optimistic True would hide the degradation
    on machines without a keyring.
    """
    assert _store(tmp_path, False).encrypted is False
    assert _store(tmp_path, FakeKeyring()).encrypted is True


@pytest.mark.anyio
async def test_tampered_legacy_blob_reads_as_logged_out(tmp_path: Path) -> None:
    """Migration, case 2: tampered input fails the checksum and is treated as logged out.

    No garbage token must be sent: the client would send an invalid credential until a 401 while the UI shows
    "signed in".
    """
    kr = FakeKeyring()
    await _write_legacy_xor(tmp_path, kr)

    path = Path(tmp_path) / "auth.enc.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    # Alter the ciphertext: it still decodes to bytes but the checksum no longer matches.
    data["token"] = base64.b64encode(base64.b64decode(data["token"])[:-1] + b"\x00").decode()
    path.write_text(json.dumps(data), encoding="utf-8")

    store = _store(tmp_path, kr)
    assert await store.load_token() == "", "校验和不匹配应视为未登录"
    assert store.encrypted is False, "盘上还留着那条不可信记录, 不能报已保护"


@pytest.mark.anyio
async def test_legacy_blob_without_a_checksum_is_refused(tmp_path: Path) -> None:
    """``enc:true`` without ``sum`` is a shape old code could not write, so the record was edited.

    A successful XOR decrypt proves nothing without a checksum; reject it.
    """
    kr = FakeKeyring()
    await _write_legacy_xor(tmp_path, kr)

    path = Path(tmp_path) / "auth.enc.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["sum"]
    path.write_text(json.dumps(data), encoding="utf-8")

    assert await _store(tmp_path, kr).load_token() == ""


@pytest.mark.anyio
async def test_legacy_key_gone_reads_as_logged_out(tmp_path: Path) -> None:
    """Keyring key missing (reset or new machine): decrypted garbage must not count as a valid token."""
    kr = FakeKeyring()
    await _write_legacy_xor(tmp_path, kr)
    kr.delete_password(_KEYRING_SERVICE, _KEYRING_USERNAME)

    assert await _store(tmp_path, kr).load_token() == "", "没有密钥解不出原文, 应视为未登录"


@pytest.mark.anyio
async def test_clear_token_keeps_device_key(tmp_path: Path) -> None:
    """Logout clears only the token; device_key stays, or the cloud treats the next login as a new device."""
    kr = FakeKeyring()
    store = _store(tmp_path, kr)
    key = await store.device_key()
    await store.save_token(_TOKEN)
    await store.clear_token()

    assert await store.load_token() == ""
    assert await store.device_key() == key
    assert kr.get_password(_KEYRING_SERVICE, AUTH_TOKEN_REF) is None, "登出要把值从密钥库里删掉"
    assert _TOKEN not in await _on_disk(tmp_path)


@pytest.mark.anyio
async def test_logout_before_migration_leaves_no_legacy_credential(tmp_path: Path) -> None:
    """Logging out before migration also clears the legacy container, or a decryptable credential stays on disk."""
    kr = FakeKeyring()
    await _write_legacy_xor(tmp_path, kr)

    store = _store(tmp_path, kr)
    await store.clear_token()

    data = await _raw(store)
    assert "token" not in data and "enc" not in data and "sum" not in data
    assert data["device_key"] == "dev-legacy", "登出仍要留 device_key"
    assert await store.load_token() == ""


@pytest.mark.anyio
async def test_fresh_login_over_a_legacy_record_completes_the_migration(tmp_path: Path) -> None:
    """A direct re-login (without reading the old record first) must also clear the legacy container.

    Otherwise ``load_token`` would later find a migratable token and overwrite the one just saved.
    """
    kr = FakeKeyring()
    await _write_legacy_xor(tmp_path, kr, token="old-token")

    store = _store(tmp_path, kr)
    assert await store.save_token(_TOKEN) is True

    data = await _raw(store)
    assert "token" not in data
    assert data["token_ref"] == AUTH_TOKEN_REF
    assert await _store(tmp_path, kr).load_token() == _TOKEN, "应读到新令牌, 不是旧的"


@pytest.mark.anyio
async def test_failed_secret_write_does_not_claim_protection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """This holds after the token moves to the keyring: a write that did not land must not be reported protected."""
    store = _store(tmp_path, False)

    async def fail_write(data: dict[str, Any]) -> bool:
        del data
        return False

    monkeypatch.setattr(store._store(), "_write_sidecar", fail_write)
    assert await store.save_token(_TOKEN) is False, "值没存下来就不该报成功"
    assert store.encrypted is False
    assert store.protection == PROTECTION_UNPROTECTED


@pytest.mark.anyio
async def test_chmod_failure_is_a_write_failure_not_a_silent_downgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chmod error means the write failed.

    Defect: ``suppress(OSError)`` swallowed it, so ``_write_raw`` still returned True and the caller was
    told the credential was encrypted while the file kept world-readable permissions.

    Distinguish "chmod raises" from "chmod has no effect": on Windows chmod does not raise but does not
    reach 0o600 either, so only whether it raises is a valid criterion, and the final mode must not be
    asserted (see test_windows_chmod_noop_still_succeeds).
    """
    kr = FakeKeyring()
    store = _store(tmp_path, kr)

    async def deny_chmod(self: anyio.Path, mode: int) -> None:
        del self, mode
        raise OSError("synthetic chmod denied")

    monkeypatch.setattr(anyio.Path, "chmod", deny_chmod)
    assert await store.save_token(_TOKEN) is False, "权限没设上就不许报写入成功"
    assert store.encrypted is False, "权限未生效却报已加密, 正是本回归要守的误报"
    assert store.protection == PROTECTION_UNPROTECTED

    # No credential file with wrong permissions may remain on disk. The write goes tmp, chmod, replace,
    # so the real path never held such a file when chmod fails.
    assert not (tmp_path / "auth.enc.json").exists(), "不能留下权限不正确的凭证文件"
    leftovers = await _tmp_leftovers(tmp_path)
    assert not leftovers, f"失败路径必须清掉临时文件, 残留: {leftovers}"


@pytest.mark.anyio
async def test_chmod_failure_keeps_the_previous_file_intact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One chmod failure must not destroy an existing credential file.

    Deleting the file just written is right, but only if it is the temp file. Unlinking the real path
    would delete a still-usable record (the token is already in the keyring), trading a false report for data loss.
    """
    kr = FakeKeyring()
    assert await _store(tmp_path, kr).save_token(_TOKEN) is True
    path = Path(tmp_path) / "auth.enc.json"
    before = path.read_text(encoding="utf-8")

    async def deny_chmod(self: anyio.Path, mode: int) -> None:
        del self, mode
        raise OSError("synthetic chmod denied")

    monkeypatch.setattr(anyio.Path, "chmod", deny_chmod)
    assert await _store(tmp_path, kr).save_token("tok-second-value") is False
    assert path.read_text(encoding="utf-8") == before, "失败的写入不许动已有记录"


@pytest.mark.anyio
async def test_read_path_downgrades_when_the_record_cannot_be_restricted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A migrated record on the read-only branch must also confirm its file permissions hold.

    Defect: with ``token_ref`` already in the file, ``load_token`` returned the keyring value early and
    ``_encrypted`` only copied ``SecretStore.protection``, which describes the keyring, not this record
    file's permissions. A world-readable ``auth.enc.json`` with a working keyring was still reported
    encrypted=True. The file still holds ``device_key``, so if permissions do not hold, the answer cannot be True.
    """
    kr = FakeKeyring()
    assert await _store(tmp_path, kr).save_token(_TOKEN) is True

    reader = _store(tmp_path, kr)

    async def deny_chmod(self: anyio.Path, mode: int) -> None:
        del self, mode
        raise OSError("synthetic chmod denied")

    monkeypatch.setattr(anyio.Path, "chmod", deny_chmod)
    assert await reader.load_token() == _TOKEN, "读不受影响: 值在钥匙串里, 登录必须可用"
    assert reader.encrypted is False, "权限守不住就不许报已加密"
    assert reader.protection == PROTECTION_UNPROTECTED


@pytest.mark.anyio
async def test_read_path_keeps_reporting_protected_when_permissions_hold(tmp_path: Path) -> None:
    """Control: with correct permissions the read-only branch still reports encrypted, so the previous test cannot
    pass by always returning False.
    """
    kr = FakeKeyring()
    assert await _store(tmp_path, kr).save_token(_TOKEN) is True

    reader = _store(tmp_path, kr)
    assert await reader.load_token() == _TOKEN
    assert reader.encrypted is True
    assert reader.protection == PROTECTION_OS_KEYSTORE


@pytest.mark.anyio
async def test_windows_chmod_noop_still_succeeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A chmod that neither raises nor changes the mode (real Windows behavior) still counts as success.

    On Windows ``chmod(0o600)`` is silently ineffective and the mode stays 0o666; real protection
    comes from the user directory ACL. Treating "mode is not 0o600" as failure would fail every normal write there.
    """
    kr = FakeKeyring()
    store = _store(tmp_path, kr)
    calls: list[int] = []

    async def noop_chmod(self: anyio.Path, mode: int) -> None:
        del self
        calls.append(mode)

    monkeypatch.setattr(anyio.Path, "chmod", noop_chmod)
    assert await store.save_token(_TOKEN) is True, "chmod 无效果是平台常态, 不是失败"
    assert store.encrypted is True
    assert calls == [0o600], "仍要尝试设成 owner-only"
    assert (tmp_path / "auth.enc.json").exists()


# -- credentialEncrypted shown in the UI matches plaintext on disk ----------------
#
# The UI plaintext warning reads only ``credentialEncrypted`` from ``GET /auth/status``. The token is
# not in ``auth.enc.json`` (only a reference), so "is there plaintext on disk" must query the whole
# appdata directory (``_on_disk``); ``_raw()`` alone would always say "no plaintext".


class SwitchKeyring(FakeKeyring):
    """A switchable keyring: with ``up=False`` read, write and delete raise (like Linux without a Secret Service)."""

    def __init__(self, *, up: bool) -> None:
        super().__init__()
        self.up = up

    def get_password(self, service: str, username: str) -> str | None:
        if not self.up:
            raise OSError("synthetic keyring down")
        return super().get_password(service, username)

    def set_password(self, service: str, username: str, password: str) -> None:
        if not self.up:
            raise OSError("synthetic keyring down")
        super().set_password(service, username, password)

    def delete_password(self, service: str, username: str) -> None:
        if not self.up:
            raise OSError("synthetic keyring down")
        super().delete_password(service, username)


async def _reported(store: AuthStore) -> bool:
    """The value the UI actually reads: through the real ``GET /auth/status`` handler, not ``store.encrypted``."""
    app = web.Application()
    app["authm"] = AuthManager(endpoint="https://auth.invalid", _store=store)
    response = await _auth_status(make_mocked_request("GET", "/auth/status", app=app))
    body = json.loads(response.text or "")
    assert "token" not in body, "状态响应里不许带令牌"
    return body["credentialEncrypted"]


async def _state(store: AuthStore, tmp_path: Path, token: str = _TOKEN) -> tuple[bool, bool]:
    """(credentialEncrypted reported to the UI, whether token plaintext is anywhere on disk)."""
    reported = await _reported(store)
    plaintext = token in await _on_disk(tmp_path)
    # This must hold in every state: reporting protected with plaintext on disk is a false claim.
    assert not (reported and plaintext), "上报已加密, 盘上却有令牌明文"
    return reported, plaintext


@pytest.mark.anyio
async def test_status_matches_disk_after_a_successful_keyring_write(tmp_path: Path) -> None:
    store = _store(tmp_path, SwitchKeyring(up=True))
    assert await store.save_token(_TOKEN) is True

    assert await _state(store, tmp_path) == (True, False)


@pytest.mark.anyio
async def test_status_matches_disk_after_a_failed_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Write did not land: report unencrypted. No new value is on disk, so no new plaintext (conservative)."""
    store = _store(tmp_path, False)

    async def fail_write(data: dict[str, Any]) -> bool:
        del data
        return False

    monkeypatch.setattr(store._store(), "_write_sidecar", fail_write)
    assert await store.save_token(_TOKEN) is False

    assert await _state(store, tmp_path) == (False, False)


@pytest.mark.anyio
async def test_status_stays_unprotected_when_a_later_write_fails_over_old_plaintext(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plaintext already on disk (written earlier without a keyring) and a later write fails: still report
    unencrypted, the plaintext remains.
    """
    store = _store(tmp_path, False)
    assert await store.save_token(_TOKEN) is True
    assert await _state(store, tmp_path) == (False, True)

    async def fail_write(data: dict[str, Any]) -> bool:
        del data
        return False

    monkeypatch.setattr(store._store(), "_write_sidecar", fail_write)
    assert await store.save_token("tok-second-value-0123") is False

    assert await _state(store, tmp_path) == (False, True)


@pytest.mark.anyio
async def test_status_matches_disk_when_the_keyring_is_unavailable(tmp_path: Path) -> None:
    """Keyring unavailable: the token is plaintext in the 0600 sidecar, so the report must be unencrypted."""
    store = _store(tmp_path, False)
    assert await store.save_token(_TOKEN) is True

    assert await _state(store, tmp_path) == (False, True)


@pytest.mark.anyio
async def test_status_matches_disk_when_a_keyring_that_fails_on_use_is_injected(tmp_path: Path) -> None:
    """Keyring imports but raises on use (a different degradation entry from ``False``)."""
    store = _store(tmp_path, SwitchKeyring(up=False))
    assert await store.save_token(_TOKEN) is True

    assert await _state(store, tmp_path) == (False, True)


@pytest.mark.anyio
async def test_status_matches_disk_when_a_retry_succeeds_after_a_keyring_outage(tmp_path: Path) -> None:
    kr = SwitchKeyring(up=False)
    store = _store(tmp_path, kr)
    assert await store.save_token(_TOKEN) is True
    assert await _state(store, tmp_path) == (False, True)

    kr.up = True
    assert await store.save_token(_TOKEN) is True, "重试写入"
    assert await _reported(store) is True
    assert _TOKEN not in await _on_disk(tmp_path), "重试成功后盘上不该再有明文"

    restarted = _store(tmp_path, kr)
    assert await restarted.load_token() == _TOKEN
    assert await _state(restarted, tmp_path) == (True, False)


@pytest.mark.anyio
async def test_status_matches_disk_after_restart_with_a_healthy_keyring(tmp_path: Path) -> None:
    kr = SwitchKeyring(up=True)
    assert await _store(tmp_path, kr).save_token(_TOKEN) is True

    restarted = _store(tmp_path, kr)
    assert await restarted.load_token() == _TOKEN

    assert await _state(restarted, tmp_path) == (True, False)


@pytest.mark.anyio
async def test_status_matches_disk_after_restart_without_a_keyring(tmp_path: Path) -> None:
    assert await _store(tmp_path, False).save_token(_TOKEN) is True

    restarted = _store(tmp_path, False)
    assert await restarted.load_token() == _TOKEN

    assert await _state(restarted, tmp_path) == (False, True)


@pytest.mark.anyio
async def test_restart_with_a_recovered_keyring_moves_the_plaintext_off_disk(tmp_path: Path) -> None:
    """Upgrade control: a sidecar-only token is promoted into the keyring and the plaintext deleted after restart.

    Unlike the retry-after-failure case, the keyring has no value yet, so ``get_secret`` takes the sidecar branch
    and promotes.
    """
    kr = SwitchKeyring(up=False)
    assert await _store(tmp_path, kr).save_token(_TOKEN) is True
    assert _TOKEN in await _on_disk(tmp_path)

    kr.up = True
    restarted = _store(tmp_path, kr)
    assert await restarted.load_token() == _TOKEN

    assert await _state(restarted, tmp_path) == (True, False)
    assert kr.get_password(_KEYRING_SERVICE, AUTH_TOKEN_REF) == _TOKEN


@pytest.mark.anyio
async def test_keyring_hit_drops_a_stale_sidecar_copy(tmp_path: Path) -> None:
    """Both backends hold the token (an earlier retry landed in the keyring only): reading cleans the sidecar."""
    kr = SwitchKeyring(up=False)
    assert await _store(tmp_path, kr).save_token(_TOKEN) is True
    kr.up = True
    kr.set_password(_KEYRING_SERVICE, AUTH_TOKEN_REF, _TOKEN)
    assert _TOKEN in await _on_disk(tmp_path)

    restarted = _store(tmp_path, kr)
    assert await restarted.load_token() == _TOKEN

    assert await _state(restarted, tmp_path) == (True, False)


# -- Credential store under tampering, a missing keyring, interrupted migration ----
#
# The legacy XOR migration case is already covered by
# ``test_legacy_xor_record_migrates_and_login_survives`` (login survives, record holds only the
# reference, the old keyring key is deleted) plus the idempotence, plaintext-legacy and
# tampered-legacy tests above. What follows adds the other three cases.


@pytest.fixture
def warnings_logged() -> Iterator[Callable[[], list[str]]]:
    records: list[str] = []
    handler_id = logger.add(lambda message: records.append(message.record["message"]), level="WARNING")
    try:
        yield lambda: list(records)
    finally:
        logger.remove(handler_id)


def _manager_for(store: AuthStore, token: str) -> AuthManager:
    """The manager the SPA's ``GET /auth/status`` reads, built over *store* with no real keyring."""
    return AuthManager(endpoint="https://auth.invalid", _store=store, _token=token)


async def _edit_record(tmp_path: Path, edit: Callable[[dict[str, Any]], None]) -> None:
    path = anyio.Path(tmp_path) / "auth.enc.json"
    data = json.loads(await path.read_text(encoding="utf-8"))
    edit(data)
    await path.write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("label", "edit"),
    [
        ("ref points at a slot that holds nothing", lambda d: d.update(token_ref="ai/not-there/api_key")),
        ("ref removed", lambda d: d.pop("token_ref")),
        ("ref emptied", lambda d: d.update(token_ref="")),
        ("ref is not a string", lambda d: d.update(token_ref=["a", "b"])),
        ("ref is a number", lambda d: d.update(token_ref=7)),
    ],
)
async def test_tampered_token_ref_reads_as_signed_out_without_crashing(
    tmp_path: Path, label: str, edit: Callable[[dict[str, Any]], None]
) -> None:
    kr = FakeKeyring()
    assert await _store(tmp_path, kr).save_token(_TOKEN) is True
    key = await _store(tmp_path, kr).device_key()
    await _edit_record(tmp_path, edit)

    restarted = _store(tmp_path, kr)
    token = await restarted.load_token()

    assert token == "", label
    assert _manager_for(restarted, token).status()["loggedIn"] is False, label
    assert await restarted.device_key() == key, "tampering with the token must not change the device identity"


@pytest.mark.anyio
async def test_dangling_token_ref_is_reported_in_the_log(
    tmp_path: Path, warnings_logged: Callable[[], list[str]]
) -> None:
    """A record that points at nothing leaves a readable trace, not a silent logout."""
    kr = FakeKeyring()
    assert await _store(tmp_path, kr).save_token(_TOKEN) is True
    kr._data.clear()

    assert await _store(tmp_path, kr).load_token() == ""

    assert any(AUTH_TOKEN_REF in line for line in warnings_logged())


@pytest.mark.anyio
async def test_token_ref_cannot_redirect_to_another_secret_slot(tmp_path: Path) -> None:
    kr = FakeKeyring()
    store = _store(tmp_path, kr)
    assert await store.save_token(_TOKEN) is True
    provider_ref = "ai/some-model/api_key"
    assert await store._store().set_secret(provider_ref, "PROVIDER-KEY-SYNTHETIC") is True
    await _edit_record(tmp_path, lambda d: d.update(token_ref=provider_ref))

    token = await _store(tmp_path, kr).load_token()

    assert token != "PROVIDER-KEY-SYNTHETIC", "a provider key must never be read as the login token"
    assert token == ""


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("label", "payload"),
    [
        ("sidecar is not JSON", "{not json"),
        ("sidecar is a JSON list", "[1, 2, 3]"),
        ("sidecar value is not a string", json.dumps({AUTH_TOKEN_REF: 123})),
        ("sidecar value is empty", json.dumps({AUTH_TOKEN_REF: ""})),
    ],
)
async def test_damaged_plaintext_sidecar_reads_as_signed_out(tmp_path: Path, label: str, payload: str) -> None:
    store = _store(tmp_path, False)
    assert await store.save_token(_TOKEN) is True
    await (anyio.Path(tmp_path) / "secrets.json").write_text(payload, encoding="utf-8")

    restarted = _store(tmp_path, False)
    token = await restarted.load_token()

    assert token == "", label
    assert _manager_for(restarted, token).status()["loggedIn"] is False, label
    assert restarted.encrypted is False, "no keyring: the status still says plaintext, not protected"


@pytest.mark.anyio
async def test_corrupt_credential_record_reads_as_signed_out_with_a_log_line(
    tmp_path: Path, warnings_logged: Callable[[], list[str]]
) -> None:
    kr = FakeKeyring()
    assert await _store(tmp_path, kr).save_token(_TOKEN) is True
    await (anyio.Path(tmp_path) / "auth.enc.json").write_text("{not json", encoding="utf-8")

    restarted = _store(tmp_path, kr)

    assert await restarted.load_token() == ""
    assert any("corrupt" in line for line in warnings_logged())
    assert await restarted.device_key(), "a device identity is still produced"


@pytest.mark.anyio
async def test_an_altered_sidecar_value_cannot_be_detected_locally_but_the_first_401_clears_it(
    tmp_path: Path,
) -> None:
    """Fallback check only, NOT the "tampered sidecar reads as signed out at startup" clause.

    That clause is **OPEN** (no xfail: the design does not promise it). The sidecar is plain
    text with no integrity layer, and "checksum or decryption failure" exists only for the legacy
    XOR container (covered above). So a well-formed but altered sidecar value is indistinguishable
    from a different valid token and starts as logged in. What this test pins is the fallback: the
    cloud rejects the value and the 401 path wipes the credential, including the sidecar entry."""
    store = _store(tmp_path, False)
    assert await store.save_token(_TOKEN) is True
    sidecar = anyio.Path(tmp_path) / "secrets.json"
    await sidecar.write_text(json.dumps({AUTH_TOKEN_REF: "tampered-value"}), encoding="utf-8")

    restarted = _store(tmp_path, False)
    token = await restarted.load_token()
    manager = _manager_for(restarted, token)
    assert token == "tampered-value", "undetectable locally (documented limit of the plaintext fallback)"
    assert manager.status()["loggedIn"] is True

    await manager._on_response(401)

    assert manager.status()["loggedIn"] is False
    assert "tampered-value" not in await _on_disk(tmp_path)
    assert await _store(tmp_path, False).load_token() == ""


@pytest.mark.anyio
@pytest.mark.parametrize("keyring_mod", [False, "raises"], ids=["no-keyring-library", "keyring-raises-on-use"])
async def test_unavailable_keyring_falls_back_to_an_owner_only_plaintext_sidecar(
    tmp_path: Path, keyring_mod: object
) -> None:
    """Two ways to have no usable keyring: the library is absent, or every call raises."""
    kr: Any = SwitchKeyring(up=False) if keyring_mod == "raises" else keyring_mod
    store = _store(tmp_path, kr)

    assert await store.save_token(_TOKEN) is True

    assert await _state(store, tmp_path) == (False, True), "reported as unprotected; the token is plaintext on disk"
    assert store.protection == PROTECTION_FILE_OWNER_ONLY
    sidecar = anyio.Path(tmp_path) / "secrets.json"
    assert json.loads(await sidecar.read_text(encoding="utf-8")) == {AUTH_TOKEN_REF: _TOKEN}
    if sys.platform != "win32":
        # Windows ``chmod`` only touches the read-only bit; there the ACL is the protection.
        for name in ("secrets.json", "auth.enc.json"):
            mode = (await (anyio.Path(tmp_path) / name).stat()).st_mode & 0o777
            assert mode & 0o077 == 0, f"{name} is readable by group/other: {oct(mode)}"
    assert await _store(tmp_path, kr).load_token() == _TOKEN, "and the login survives a restart"


@pytest.mark.anyio
async def test_a_crash_while_writing_the_stripped_record_leaves_the_legacy_credential_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Interrupted migration, for real: the rename that installs the migrated record raises.

    The secret is already in the keyring, the legacy container is still on disk. Login keeps
    working, no temp file is left, the status says unprotected (the legacy copy is still there),
    and a new process finishes the migration.
    """
    kr = FakeKeyring()
    await _write_legacy_xor(tmp_path, kr)
    record = anyio.Path(tmp_path) / "auth.enc.json"
    legacy_bytes = await record.read_bytes()
    real_replace = _auth_store.os.replace

    def crash_on_install(src: Any, dst: Any) -> None:
        if str(dst) == str(record):
            raise OSError("synthetic crash while installing the migrated record")
        real_replace(src, dst)

    monkeypatch.setattr(_auth_store.os, "replace", crash_on_install)
    interrupted = _store(tmp_path, kr)
    assert await interrupted.load_token() == _TOKEN, "the old credential must still work"
    monkeypatch.undo()

    assert interrupted.encrypted is False
    assert interrupted.protection == PROTECTION_UNPROTECTED
    assert await record.read_bytes() == legacy_bytes, "the legacy record is byte-identical"
    assert not await _tmp_leftovers(tmp_path)
    assert kr.get_password(_KEYRING_SERVICE, AUTH_TOKEN_REF) == _TOKEN, "the secret did land before the crash"

    recovered = _store(tmp_path, kr)
    assert await recovered.load_token() == _TOKEN
    data = await _raw(recovered)
    assert data["token_ref"] == AUTH_TOKEN_REF and "token" not in data
    assert recovered.encrypted is True
    assert _TOKEN not in await _on_disk(tmp_path)


@pytest.mark.anyio
async def test_an_exception_out_of_the_secret_store_mid_migration_leaves_the_record_recoverable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exception from the secret store is outside its documented contract (``set_secret`` returns a
    bool), so whether the first process survives it is not asserted. What must hold either way is that
    nothing was destroyed and the next process recovers."""
    kr = FakeKeyring()
    await _write_legacy_xor(tmp_path, kr)
    record = anyio.Path(tmp_path) / "auth.enc.json"
    legacy_bytes = await record.read_bytes()
    interrupted = _store(tmp_path, kr)

    async def crash(ref: str, value: str) -> bool:
        raise RuntimeError("synthetic crash inside the secret store")

    monkeypatch.setattr(interrupted._store(), "set_secret", crash)
    with contextlib.suppress(RuntimeError):
        await interrupted.load_token()
    monkeypatch.undo()

    assert await record.read_bytes() == legacy_bytes
    assert kr.get_password(_KEYRING_SERVICE, _KEYRING_USERNAME) is not None, "the legacy key must not be deleted"
    assert await _store(tmp_path, kr).load_token() == _TOKEN
