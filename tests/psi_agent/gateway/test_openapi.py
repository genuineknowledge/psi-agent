"""``/ais`` documentation and response must describe the same record."""

from __future__ import annotations

import json
from typing import Any

import pytest

from psi_agent.gateway._openapi import render_openapi
from tests._key_leak import leaked_fragments
from tests.psi_agent.gateway._ais_probe import get_ais, running_ai_manager

_SYNTHETIC = "REVIEW-SYNTHETIC"
_SENTINEL = "haitun-default"


def _documented_ai_fields(spec: dict[str, Any]) -> set[str]:
    items = spec["paths"]["/ais"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]["items"]
    name = items["$ref"].rsplit("/", 1)[1]
    return set(spec["components"]["schemas"][name]["properties"])


_KEY_STATUS_FIELDS = {"api_key_configured", "api_key_kind", "api_key_tail"}


async def _records_for_every_key_kind(monkeypatch: pytest.MonkeyPatch) -> tuple[list[dict[str, Any]], str]:
    """One record per key kind (none / free / own).

    ``_ai_data`` branches on the kind, so a field present for only one kind would slip
    past a single-record check.
    """
    async with running_ai_manager(monkeypatch) as aim:
        await aim.create(provider="openai", model="m-own", api_key=_SYNTHETIC, base_url="http://127.0.0.1:1/v1")
        await aim.create(provider="openai", model="m-free", api_key=_SENTINEL, base_url="http://127.0.0.1:1/v1")
        await aim.create(provider="openai", model="m-none", api_key="", base_url="http://127.0.0.1:1/v1")
        return await get_ais(aim, sentinel=_SENTINEL)


@pytest.mark.anyio
async def test_ais_openapi_matches_the_response(monkeypatch: pytest.MonkeyPatch) -> None:
    """The schema field set equals the key set of an actual ``GET /ais`` record."""
    documented = _documented_ai_fields(json.loads(render_openapi()))
    records, _text = await _records_for_every_key_kind(monkeypatch)

    assert {record["api_key_kind"] for record in records} == {"own", "free", "none"}
    for record in records:
        assert set(record) == documented, record["api_key_kind"]


@pytest.mark.anyio
async def test_ais_key_fields_match_the_schema_and_never_carry_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """The part of the contract that matters here: key status is documented and returned, the key is not."""
    documented = _documented_ai_fields(json.loads(render_openapi()))
    records, text = await _records_for_every_key_kind(monkeypatch)

    assert {record["api_key_kind"] for record in records} == {"own", "free", "none"}
    assert "api_key" not in documented
    assert documented >= _KEY_STATUS_FIELDS
    for record in records:
        assert "api_key" not in record, record["api_key_kind"]
        assert set(record) >= _KEY_STATUS_FIELDS, record["api_key_kind"]
        # The response never carries a field the schema omits.
        assert set(record) <= documented, record["api_key_kind"]
    by_kind = {record["api_key_kind"]: record for record in records}
    # Deliberate: keep the last 4 characters. They cannot call the provider and do not
    # meaningfully narrow a high-entropy key, but they let a user tell keys apart.
    assert by_kind["own"]["api_key_tail"] == _SYNTHETIC[-4:]
    assert by_kind["own"]["api_key_configured"] is True
    assert by_kind["free"]["api_key_tail"] == "" and by_kind["none"]["api_key_tail"] == ""
    assert by_kind["none"]["api_key_configured"] is False
    # Full key and every fragment longer than the tail are absent from the raw body.
    assert _SYNTHETIC not in text
    assert leaked_fragments(text, _SYNTHETIC) == []
