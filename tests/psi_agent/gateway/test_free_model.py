"""Free model: a sentinel value is swapped for the login token.

The desktop default model goes through a cloud relay; the upstream provider key exists only in the
cloud, and the client trades its login state for compute. The SPA must not hold the token, so it
fills a sentinel that the Gateway replaces when it starts the AI child process.

Three invariants:

1. Replace only for "sentinel + same origin as the auth service", or the token goes to another domain.
2. The swapped-in token never enters ``AiInfo``, which reaches the plaintext snapshot and ``/ais``.
3. After a login-state change the socket must re-fetch the value; the dedup key cannot see the token.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, ClassVar

import anyio
import pytest
from anyio.abc import TaskGroup

from psi_agent.gateway.desktop._free_model import (
    PLACEHOLDER_API_KEY,
    is_cloud_free_model,
    make_key_resolver,
)
from psi_agent.runtime._ai_manager import AIManager

ENDPOINT = "https://cloud.example.test"
FREE_BASE = f"{ENDPOINT}/llm/v1"


async def _close(tg: TaskGroup) -> None:
    tg.cancel_scope.cancel()
    await tg.__aexit__(None, None, None)


# ---- Same-origin check ----


def test_placeholder_on_same_origin_is_free_model() -> None:
    assert is_cloud_free_model(PLACEHOLDER_API_KEY, FREE_BASE, ENDPOINT)


def test_real_key_is_never_substituted() -> None:
    """A user-supplied key uses their own account, even when base_url points at the cloud."""
    assert not is_cloud_free_model("sk-user-own", FREE_BASE, ENDPOINT)


def test_placeholder_on_foreign_origin_is_rejected() -> None:
    """The token may only be sent to the host that issued it.

    Otherwise anyone (or an edited state snapshot) could point base_url at their own domain with the
    sentinel and the Gateway would send the login credential there.
    """
    assert not is_cloud_free_model(PLACEHOLDER_API_KEY, "https://evil.example.com/llm/v1", ENDPOINT)


def test_scheme_must_match_too() -> None:
    """http and https are different origins: a downgrade to plain text exposes the token on the wire."""
    assert not is_cloud_free_model(PLACEHOLDER_API_KEY, "http://cloud.example.test/llm/v1", ENDPOINT)


def test_subdomain_is_not_same_origin() -> None:
    assert not is_cloud_free_model(PLACEHOLDER_API_KEY, "https://x.cloud.example.test/llm/v1", ENDPOINT)


def test_auth_disabled_means_no_substitution() -> None:
    """With auth off the endpoint is an empty string, which must not make every base_url count as same-origin."""
    assert not is_cloud_free_model(PLACEHOLDER_API_KEY, FREE_BASE, "")


# ---- Resolver ----


def test_resolver_swaps_placeholder_for_token() -> None:
    resolve = make_key_resolver(lambda: "tok-abc", ENDPOINT)
    assert resolve(PLACEHOLDER_API_KEY, FREE_BASE) == "tok-abc"


def test_resolver_passes_real_key_through() -> None:
    resolve = make_key_resolver(lambda: "tok-abc", ENDPOINT)
    assert resolve("sk-user-own", FREE_BASE) == "sk-user-own"


def test_resolver_yields_empty_when_logged_out() -> None:
    """Being logged out does not stop the socket from starting, or users see an empty model list, not "please log in".

    Failing to start was rejected: the free model is the default, and a missing list entry is harder to understand.

    The resulting error is ugly: an empty key never reaches the cloud and any-llm raises
    ``No openai API key provided`` locally. The real fallback for logged-out users is the frontend hard gate
    (SPA v2 blocks at startup); this branch runs only when the gate is bypassed or auth is off.
    """
    resolve = make_key_resolver(lambda: "", ENDPOINT)
    assert resolve(PLACEHOLDER_API_KEY, FREE_BASE) == ""


def test_resolver_reads_token_every_call() -> None:
    """Must not be cached: a rebuilt socket takes the current value, not the one from wiring time."""
    tokens = iter(["first", "second"])
    resolve = make_key_resolver(lambda: next(tokens), ENDPOINT)
    assert resolve(PLACEHOLDER_API_KEY, FREE_BASE) == "first"
    assert resolve(PLACEHOLDER_API_KEY, FREE_BASE) == "second"


# ---- Wiring into AIManager ----


async def _noop_wait(path: str, *args: Any, **kwargs: Any) -> None:
    """Replace ``_wait_socket``: the fake Ai below does not listen, and a real wait would hit the 120s timeout."""
    _ = (path, args, kwargs)


class _SpyAi:
    """Record the api_key each construction receives without starting a server."""

    seen: ClassVar[list[str]] = []

    def __init__(self, **kwargs: Any) -> None:
        self.socket = kwargs["session_socket"]
        _SpyAi.seen.append(kwargs["api_key"])

    async def run(self) -> None:
        await anyio.sleep_forever()


@pytest.fixture
def spy_ai(monkeypatch: pytest.MonkeyPatch) -> type[_SpyAi]:
    _SpyAi.seen = []
    monkeypatch.setattr("psi_agent.runtime._ai_manager.Ai", _SpyAi)
    monkeypatch.setattr("psi_agent.runtime._ai_manager._wait_socket", _noop_wait)
    return _SpyAi


@pytest.mark.anyio
async def test_token_reaches_ai_but_not_aiinfo(spy_ai: type[_SpyAi]) -> None:
    """Core invariant of this change.

    ``AiInfo`` goes into ``state/latest.json`` (api_key in plaintext) and is sent to the SPA via ``/ais``,
    so it must stay the sentinel; only the copy handed to ``Ai`` is the real token.
    """
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        mgr = AIManager(_prefix="gw-free", _tg=tg, _resolve_key=make_key_resolver(lambda: "tok-secret", ENDPOINT))
        info = await mgr.create(
            provider="openai",
            model="deepseek-v4-flash",
            api_key=PLACEHOLDER_API_KEY,
            base_url=FREE_BASE,
        )
        assert spy_ai.seen == ["tok-secret"]
        assert info.api_key == PLACEHOLDER_API_KEY
        # The snapshot and /ais read fields from this object; the token must appear nowhere in it.
        assert "tok-secret" not in str(asdict(info))
        assert (await mgr.list_all())[0].api_key == PLACEHOLDER_API_KEY
    finally:
        await _close(tg)


@pytest.mark.anyio
async def test_user_key_is_untouched(spy_ai: type[_SpyAi]) -> None:
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        mgr = AIManager(_prefix="gw-free", _tg=tg, _resolve_key=make_key_resolver(lambda: "tok-secret", ENDPOINT))
        info = await mgr.create(
            provider="openai",
            model="gpt-4o",
            api_key="sk-mine",
            base_url="https://api.openai.com/v1",
        )
        assert spy_ai.seen == ["sk-mine"]
        assert info.api_key == "sk-mine"
    finally:
        await _close(tg)


@pytest.mark.anyio
async def test_refresh_rebuilds_with_new_token(spy_ai: type[_SpyAi]) -> None:
    """After a login-state change the rebuilt socket gets the new token while no ``AiInfo`` field changes."""
    token = "tok-old"
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        mgr = AIManager(_prefix="gw-free", _tg=tg, _resolve_key=make_key_resolver(lambda: token, ENDPOINT))
        before = await mgr.create(
            provider="openai",
            model="deepseek-v4-flash",
            api_key=PLACEHOLDER_API_KEY,
            base_url=FREE_BASE,
        )
        snapshot = asdict(before)
        token = "tok-new"

        refreshed = await mgr.refresh_where(lambda i: is_cloud_free_model(i.api_key, i.base_url, ENDPOINT))

        assert refreshed == [before.id]
        assert spy_ai.seen == ["tok-old", "tok-new"]
        # Rebuilt in place: id and socket stay, so the model does not vanish and reappear.
        assert asdict((await mgr.list_all())[0]) == snapshot
    finally:
        await _close(tg)


@pytest.mark.anyio
async def test_refresh_leaves_user_keyed_ais_alone(spy_ai: type[_SpyAi]) -> None:
    """Logging out must not touch the user's own configured models; they do not depend on login state."""
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        mgr = AIManager(_prefix="gw-free", _tg=tg, _resolve_key=make_key_resolver(lambda: "tok", ENDPOINT))
        await mgr.create(
            provider="openai",
            model="gpt-4o",
            api_key="sk-mine",
            base_url="https://api.openai.com/v1",
        )
        assert await mgr.refresh_where(lambda i: is_cloud_free_model(i.api_key, i.base_url, ENDPOINT)) == []
        assert spy_ai.seen == ["sk-mine"]
    finally:
        await _close(tg)


@pytest.mark.anyio
async def test_logout_then_refresh_drops_the_token(spy_ai: type[_SpyAi]) -> None:
    """After logout the rebuilt socket must get an empty key, or the model stays usable."""
    token = "tok-live"
    tg = anyio.create_task_group()
    await tg.__aenter__()
    try:
        mgr = AIManager(_prefix="gw-free", _tg=tg, _resolve_key=make_key_resolver(lambda: token, ENDPOINT))
        await mgr.create(
            provider="openai",
            model="deepseek-v4-flash",
            api_key=PLACEHOLDER_API_KEY,
            base_url=FREE_BASE,
        )
        token = ""
        await mgr.refresh_where(lambda i: is_cloud_free_model(i.api_key, i.base_url, ENDPOINT))
        assert spy_ai.seen == ["tok-live", ""]
    finally:
        await _close(tg)


def test_default_resolver_is_identity() -> None:
    """With nothing wired (auth off) everything passes through unchanged: no regression for local single-user flows."""
    mgr = AIManager(_prefix="gw-free", _tg=None)
    assert mgr._resolve_key(PLACEHOLDER_API_KEY, FREE_BASE) == PLACEHOLDER_API_KEY
    assert mgr._resolve_key("sk-x", "https://api.openai.com/v1") == "sk-x"
