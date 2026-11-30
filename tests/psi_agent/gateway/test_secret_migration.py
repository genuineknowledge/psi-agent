"""Snapshot secret migration: idempotency, interruption, and both state files.

The acceptance check searches the latest snapshot *and* the dated copy for the synthetic
marker, so the two-file case is asserted directly rather than inferred.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import anyio
import pytest

from psi_agent.gateway._secret_migration import migrate_snapshot_secrets
from psi_agent.gateway._secret_store import SENTINEL_REF, SecretStore, ai_key_ref
from tests._key_leak import leaked_fragments
from tests.psi_agent.gateway._gateway_harness import (
    GatewayClient,
    ScriptedUpstream,
    boot_gateway,
    install_fake_keyring,
    isolate,
    make_pack,
)
from tests.psi_agent.gateway.test_secret_store import FakeKeyring

_SYNTHETIC = "REVIEW-SYNTHETIC"
_SENTINEL = "haitun-default"


def _snapshot(*ais: dict[str, Any]) -> str:
    return json.dumps(
        {"ais": list(ais), "routers": [], "sessions": [], "titles": [], "summaries": [], "routes": {}},
        ensure_ascii=False,
        indent=2,
    )


def _plaintext_entry(ai_id: str = "fake", key: str = _SYNTHETIC) -> dict[str, Any]:
    return {
        "id": ai_id,
        "provider": "openai",
        "model": "review",
        "api_key": key,
        "base_url": "http://127.0.0.1:1/v1",
        "max_context_tokens": -1,
    }


async def test_migrates_latest_and_dated_snapshots(tmp_path: Any) -> None:
    """Both state files must come out clean -- they are written from one json_str, so
    the plaintext key appears in each."""
    state = tmp_path / "state"
    state.mkdir()
    (state / "latest.json").write_text(_snapshot(_plaintext_entry()), encoding="utf-8")
    (state / "20261111-090000.json").write_text(_snapshot(_plaintext_entry()), encoding="utf-8")
    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=FakeKeyring())

    assert await migrate_snapshot_secrets(state_dir=anyio.Path(state), store=store) == 2

    for name in ("latest.json", "20261111-090000.json"):
        text = (state / name).read_text(encoding="utf-8")
        assert _SYNTHETIC not in text, f"{name} still holds the plaintext key"
        entry = json.loads(text)["ais"][0]
        assert entry["api_key_ref"] == ai_key_ref("fake")
        assert "api_key" not in entry
    assert await store.get_secret(ai_key_ref("fake")) == _SYNTHETIC


async def test_migration_is_idempotent(tmp_path: Any) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "latest.json").write_text(_snapshot(_plaintext_entry()), encoding="utf-8")
    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=FakeKeyring())

    assert await migrate_snapshot_secrets(state_dir=anyio.Path(state), store=store) == 1
    first = (state / "latest.json").read_text(encoding="utf-8")
    # Second and third runs must change nothing at all.
    assert await migrate_snapshot_secrets(state_dir=anyio.Path(state), store=store) == 0
    assert await migrate_snapshot_secrets(state_dir=anyio.Path(state), store=store) == 0
    assert (state / "latest.json").read_text(encoding="utf-8") == first


async def test_resumes_after_interruption_between_store_and_snapshot(tmp_path: Any) -> None:
    """Interrupted after the secret landed but before the snapshot was rewritten: the
    retry must re-store the same value and finish, not strand the entry."""
    state = tmp_path / "state"
    state.mkdir()
    (state / "latest.json").write_text(_snapshot(_plaintext_entry()), encoding="utf-8")
    kr = FakeKeyring()
    # Simulate the earlier, interrupted attempt having already written the value.
    await (await SecretStore.from_appdata(str(tmp_path), keyring_mod=kr)).set_secret(ai_key_ref("fake"), _SYNTHETIC)
    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=kr)

    assert await migrate_snapshot_secrets(state_dir=anyio.Path(state), store=store) == 1
    assert _SYNTHETIC not in (state / "latest.json").read_text(encoding="utf-8")
    assert await store.get_secret(ai_key_ref("fake")) == _SYNTHETIC


async def test_stale_plaintext_beside_existing_ref_is_dropped(tmp_path: Any) -> None:
    """Residue from an interrupted run: the ref wins, the plaintext goes."""
    state = tmp_path / "state"
    state.mkdir()
    entry = _plaintext_entry()
    entry["api_key_ref"] = ai_key_ref("fake")
    (state / "latest.json").write_text(_snapshot(entry), encoding="utf-8")
    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=FakeKeyring())

    assert await migrate_snapshot_secrets(state_dir=anyio.Path(state), store=store) == 1
    written = json.loads((state / "latest.json").read_text(encoding="utf-8"))["ais"][0]
    assert written["api_key_ref"] == ai_key_ref("fake")
    assert "api_key" not in written


async def test_failed_secret_write_leaves_snapshot_for_retry(tmp_path: Any) -> None:
    """If the value cannot be stored, the plaintext must stay put: dropping it would
    destroy the only copy of a working credential."""
    state = tmp_path / "state"
    state.mkdir()
    (state / "latest.json").write_text(_snapshot(_plaintext_entry()), encoding="utf-8")
    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=False)

    async def _boom(*args: Any, **kwargs: Any) -> int:
        raise OSError("synthetic test write failure")

    original = anyio.Path.write_text
    anyio.Path.write_text = _boom  # type: ignore[method-assign]
    try:
        assert await migrate_snapshot_secrets(state_dir=anyio.Path(state), store=store) == 0
    finally:
        anyio.Path.write_text = original  # type: ignore[method-assign]

    # The credential survived, which is the point.
    assert _SYNTHETIC in (state / "latest.json").read_text(encoding="utf-8")


async def test_sentinel_recorded_as_reference_not_stored(tmp_path: Any) -> None:
    """The free-model sentinel is a contract value shared with the SPA, not a secret, so
    it must not be pushed into a secret backend."""
    state = tmp_path / "state"
    state.mkdir()
    (state / "latest.json").write_text(_snapshot(_plaintext_entry(key=_SENTINEL)), encoding="utf-8")
    kr = FakeKeyring()
    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=kr)

    assert await migrate_snapshot_secrets(state_dir=anyio.Path(state), store=store, sentinel=_SENTINEL) == 1

    entry = json.loads((state / "latest.json").read_text(encoding="utf-8"))["ais"][0]
    assert entry["api_key_ref"] == SENTINEL_REF
    assert "api_key" not in entry
    assert not kr.entries, "the sentinel must not enter the keyring"


async def test_entry_without_id_is_left_alone(tmp_path: Any) -> None:
    """No id means no derivable reference. Silently dropping the key would turn a
    configured model into a broken one."""
    state = tmp_path / "state"
    state.mkdir()
    entry = _plaintext_entry(ai_id="")
    (state / "latest.json").write_text(_snapshot(entry), encoding="utf-8")
    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=FakeKeyring())

    assert await migrate_snapshot_secrets(state_dir=anyio.Path(state), store=store) == 0
    assert _SYNTHETIC in (state / "latest.json").read_text(encoding="utf-8")


async def test_corrupt_snapshot_does_not_block_siblings(tmp_path: Any) -> None:
    """One unreadable history copy must not stop the rest from migrating."""
    state = tmp_path / "state"
    state.mkdir()
    (state / "20261111-080000.json").write_text("{not json", encoding="utf-8")
    (state / "latest.json").write_text(_snapshot(_plaintext_entry()), encoding="utf-8")
    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=FakeKeyring())

    assert await migrate_snapshot_secrets(state_dir=anyio.Path(state), store=store) == 1
    assert _SYNTHETIC not in (state / "latest.json").read_text(encoding="utf-8")


async def test_missing_state_dir_is_a_noop(tmp_path: Any) -> None:
    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=FakeKeyring())
    assert await migrate_snapshot_secrets(state_dir=anyio.Path(tmp_path / "absent"), store=store) == 0


#: AppData subtrees that are not state: the SPA's static asset copy (``web/``) is third-party
#: bundled JavaScript, which legitimately contains words such as ``REVIEW`` and says nothing about
#: where a credential went. Everything else under AppData is searched.
_NOT_STATE = ("web/",)


async def _files_leaking(root: anyio.Path, secret: str) -> list[str]:
    """Every file under *root* that holds the secret or a fragment longer than the 4-char tail.

    Paths come back POSIX-style (``.as_posix()``) so the expected values read the same on Windows.
    """
    leaking: list[str] = []
    async for path in root.rglob("*"):
        if not await path.is_file():
            continue
        if Path(str(path)).relative_to(str(root)).as_posix().startswith(_NOT_STATE):
            continue
        text = (await path.read_bytes()).decode("utf-8", errors="replace")
        if leaked_fragments(text, secret):
            leaking.append(Path(str(path)).relative_to(str(root)).as_posix())
    return sorted(leaking)


async def test_migrated_snapshots_hold_no_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sock_prefix: str
) -> None:
    """With the real gateway: boot twice on a plaintext snapshot; state files and ``GET /ais`` stay clean.

    Boot 1 migrates the two plaintext state files, restores the AI (the AI process still
    receives the real key from the secret store), and persists. Boot 2 is a restart on the same
    appdata and the same in-memory keyring. After **each** boot the whole appdata tree (latest,
    dated copies, ``.prev``, ``secrets.json``) and the ``GET /ais`` body contain neither the key
    nor any fragment of it longer than the 4-character tail.
    """
    isolate(monkeypatch, tmp_path)
    keyring = install_fake_keyring(monkeypatch)
    appdata = tmp_path / "appdata"
    state_dir = anyio.Path(appdata) / "state"
    await state_dir.mkdir(parents=True)
    await (state_dir / "latest.json").write_text(_snapshot(_plaintext_entry()), encoding="utf-8")
    await (state_dir / "20261111-090000.json").write_text(_snapshot(_plaintext_entry()), encoding="utf-8")
    # Positive control: before the first boot both files do hold the key.
    assert await _files_leaking(anyio.Path(appdata), _SYNTHETIC) == [
        "state/20261111-090000.json",
        "state/latest.json",
    ]
    upstream = ScriptedUpstream()
    await upstream.start()
    pack = await make_pack(tmp_path / "pack")
    seen: list[tuple[list[str], dict[str, Any], str, list[str]]] = []

    async def scenario(gw: GatewayClient) -> None:
        # What the SPA reads, and what the AI process was actually started with.
        status, raw = await gw.get("/ais")
        assert status == 200
        records = json.loads(raw)
        body = raw.decode()
        ais = await gw.ctx.aim.list_all()
        # Real traffic proves the AI process holds the real key: the scripted upstream sees it as the bearer.
        if "s1" not in [row["id"] for row in await gw.get_json("/sessions")]:  # boot 2 restores it
            await gw.create_session(session_id="s1", workspace=tmp_path / "ws", ai_id="fake")
        await gw.chat("s1", "hello")
        seen.append(([r["id"] for r in records], records[0], body, [a.api_key for a in ais]))

    async def boot() -> None:
        # The migrated entry points at the secret store, so point its upstream at the scripted server.
        await boot_gateway(
            appdata,
            prefix=sock_prefix,
            default_agent=pack,
            default_workspace=str(tmp_path / "ws"),
            scenario=scenario,
        )

    try:
        # The snapshot's base_url is a dead address; swap in the scripted upstream's before booting.
        for name in ("latest.json", "20261111-090000.json"):
            text = await (state_dir / name).read_text(encoding="utf-8")
            await (state_dir / name).write_text(
                text.replace("http://127.0.0.1:1/v1", upstream.base_url), encoding="utf-8"
            )
        for generation in (1, 2):
            await boot()
            ids, record, body, restored_keys = seen[-1]
            assert ids == ["fake"], generation
            assert "api_key" not in record, generation
            assert record["api_key_kind"] == "own" and record["api_key_tail"] == _SYNTHETIC[-4:], generation
            assert leaked_fragments(body, _SYNTHETIC) == [], generation
            assert _SYNTHETIC not in body, generation
            assert restored_keys == [_SYNTHETIC], (
                "the AI itself still holds the real key (it is in the store, not lost)"
            )
            assert await _files_leaking(anyio.Path(appdata), _SYNTHETIC) == [], f"boot {generation}"
            assert keyring.entries, "the value lives in the (fake) keyring"
        assert upstream.authorizations
        assert set(upstream.authorizations) == {f"Bearer {_SYNTHETIC}"}, "the model call carried the real key"
    finally:
        await upstream.stop()
