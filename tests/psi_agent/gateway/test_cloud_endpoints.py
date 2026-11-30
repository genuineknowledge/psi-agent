"""Cloud endpoint resolution: env > build defaults > disabled.

No test may assume a company domain: the repository ships an empty
``_official_defaults.json`` and deployments inject the origin.
"""

from __future__ import annotations

import pytest

from psi_agent import _cloud_endpoints
from psi_agent.gateway.desktop._auth_manager import resolve_endpoint


@pytest.fixture(autouse=True)
def _empty_build_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_cloud_endpoints, "_BUILD_DEFAULTS", {})
    monkeypatch.delenv("PSI_AUTH_ENDPOINT", raising=False)
    monkeypatch.delenv("PSI_CLOUD_FORWARDER_BASE_URL", raising=False)
    monkeypatch.delenv("PSI_OFFICIAL_CLOUD_ORIGIN", raising=False)


def test_origin_of_normalizes_and_rejects_non_urls() -> None:
    assert _cloud_endpoints.origin_of("HTTPS://Cloud.Example.Test/path") == "https://cloud.example.test"
    assert _cloud_endpoints.origin_of("not a url") == ""
    assert _cloud_endpoints.origin_of("") == ""


def test_auth_endpoint_is_empty_when_nothing_is_configured() -> None:
    assert _cloud_endpoints.auth_endpoint() == ""
    assert _cloud_endpoints.cloud_forwarder_base_url() == ""
    assert resolve_endpoint() == ""


def test_official_origin_drives_both_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PSI_OFFICIAL_CLOUD_ORIGIN", "https://cloud.example.test/")

    assert _cloud_endpoints.auth_endpoint() == "https://cloud.example.test"
    assert _cloud_endpoints.cloud_forwarder_base_url() == "https://cloud.example.test/llm/v1"
    assert resolve_endpoint() == "https://cloud.example.test"


def test_build_defaults_are_used_when_env_is_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_cloud_endpoints, "_BUILD_DEFAULTS", {"cloud_origin": "https://build.example.test"})

    assert _cloud_endpoints.auth_endpoint() == "https://build.example.test"
    assert _cloud_endpoints.cloud_forwarder_base_url() == "https://build.example.test/llm/v1"


def test_explicit_env_beats_official_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PSI_OFFICIAL_CLOUD_ORIGIN", "https://official.example.test")
    monkeypatch.setenv("PSI_AUTH_ENDPOINT", "https://auth.example.test/")
    monkeypatch.setenv("PSI_CLOUD_FORWARDER_BASE_URL", "https://llm.example.test/v1/")

    assert _cloud_endpoints.auth_endpoint() == "https://auth.example.test"
    assert _cloud_endpoints.cloud_forwarder_base_url() == "https://llm.example.test/v1"


def test_explicit_empty_auth_endpoint_disables_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PSI_OFFICIAL_CLOUD_ORIGIN", "https://official.example.test")
    monkeypatch.setenv("PSI_AUTH_ENDPOINT", "")

    assert _cloud_endpoints.auth_endpoint() == ""
    assert resolve_endpoint() == ""


def test_cli_value_beats_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PSI_AUTH_ENDPOINT", "https://env.example.test")
    assert resolve_endpoint("https://cli.example.test/") == "https://cli.example.test"
