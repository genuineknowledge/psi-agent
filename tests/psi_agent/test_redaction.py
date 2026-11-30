"""Config redaction before logging.

The acceptance criterion is that the synthetic marker appears in no log line, so the
tests use a marker-shaped value and assert its absence rather than asserting the exact
redacted spelling.
"""

from __future__ import annotations

from typing import Any

import anyio
import pytest

from psi_agent._redaction import (
    REDACTED,
    is_sensitive_key,
    redact_config,
    redact_text,
)
from tests._key_leak import leaked_fragments

_MARKER = "REVIEW-SYNTHETIC"


def test_api_key_value_is_replaced_but_the_field_name_survives() -> None:
    """Which field was wrong is the useful half of an error message; the value is not."""
    out = redact_config({"type": "ai", "provider": "openai", "api_key": _MARKER})
    assert out["api_key"] == REDACTED
    assert "api_key" in out, "the key name must stay, so the user can see what to fix"
    assert out["provider"] == "openai", "non-sensitive fields must survive intact"
    assert _MARKER not in str(out)


def test_nested_and_listed_configs_are_reached() -> None:
    """YAML gives lists of mappings, so a top-level-only pass would miss most of it."""
    raw: list[Any] = [
        {"type": "ai", "api_key": _MARKER},
        {"type": "session", "channels": [{"name": "cli", "credential": _MARKER}]},
    ]
    assert _MARKER not in str(redact_config(raw))


def test_credential_shaped_values_are_caught_under_innocent_keys() -> None:
    """A secret does not become safe by sitting under a key with a harmless name."""
    out = redact_config({"base_url": "https://x.test/v1?token=abc123def", "note": "use sk-abcd1234efgh"})
    assert "abc123def" not in str(out)
    assert "sk-abcd1234efgh" not in str(out)


def test_case_and_separator_variants_of_api_key() -> None:
    for key in ("API_KEY", "apiKey", "provider_api_key", "ApiKey"):
        out = redact_config({key: _MARKER})
        assert out[key] == REDACTED, f"{key} was not treated as sensitive"


def test_redact_text_keeps_the_label_so_the_line_stays_readable() -> None:
    """Removing the whole fragment would leave a log line that says nothing happened."""
    assert redact_text("Authorization: Bearer abcdef123456").endswith(REDACTED)
    assert "Bearer" in redact_text("Authorization: Bearer abcdef123456")


def test_max_context_tokens_is_not_redacted() -> None:
    """Found by this suite: substring-matching a bare ``token`` hint redacted
    ``max_context_tokens: -1``, a plain integer. A config error about token limits would
    have had its number removed -- the one thing the reader needs."""
    assert redact_config({"max_context_tokens": -1}) == {"max_context_tokens": -1}
    assert not is_sensitive_key("max_context_tokens")


def test_non_string_scalars_pass_through_unchanged() -> None:
    """A redactor that mangles ints would make numeric config errors unreadable."""
    out = redact_config({"max_context_tokens": -1, "enabled": True, "ratio": 0.5, "missing": None})
    assert out == {"max_context_tokens": -1, "enabled": True, "ratio": 0.5, "missing": None}


def test_non_string_keys_do_not_raise() -> None:
    """YAML permits non-string keys; a crash here would replace the real config error."""
    assert redact_config({1: "a", None: "b"}) == {1: "a", None: "b"}


def test_tuple_shape_is_preserved() -> None:
    assert redact_config(("a", "b")) == ("a", "b")


def test_bare_token_key_is_sensitive_for_configs() -> None:
    """Config-only hint: a plain ``token`` field in a config is a credential.

    Deliberately *not* added to the shared hint list -- ``side_effects`` relies on
    ``*_token`` keys that miss the hints being object identifiers worth displaying.
    """
    assert is_sensitive_key("token")
    assert redact_config({"token": _MARKER})["token"] == REDACTED


# -- end to end: what ``psi-agent run`` really writes to stderr ------------------


async def _run_cli(config: anyio.Path) -> tuple[int, str]:
    result = await anyio.run_process(["uv", "run", "psi-agent", "run", str(config)], check=False)
    # errors="replace": the child may print in the console code page on Windows.
    return result.returncode, (result.stdout + result.stderr).decode("utf-8", errors="replace")


@pytest.mark.anyio
async def test_invalid_yaml_error_does_not_print_the_key(tmp_path: Any) -> None:
    """The leaking config shape: an ``ai`` item with an unknown field and ``api_key: <marker>``.

    The unknown field makes ``Ai(**item)`` raise, and ``_build`` logs the item. The key
    must not reach stderr, in whole or in any fragment longer than the 4-character tail.
    """
    config = anyio.Path(tmp_path) / "bad.yml"
    await config.write_text(
        "- type: ai\n"
        "  session_socket: /tmp/fgw-never-bound.sock\n"
        "  provider: openai\n"
        "  model: review\n"
        f"  api_key: {_MARKER}\n"
        "  base_url: http://127.0.0.1:1/v1\n"
        "  not_a_field: 1\n",
        encoding="utf-8",
    )

    code, output = await _run_cli(config)

    # Positive control: the error path ran, and it names the field that was wrong.
    assert code != 0
    assert "Failed to construct Ai from config item" in output
    assert "not_a_field" in output
    assert "api_key" in output, "the field name stays so the user can see what to fix"
    assert REDACTED in output
    assert _MARKER not in output
    assert leaked_fragments(output, _MARKER) == []


@pytest.mark.anyio
async def test_yaml_syntax_error_does_not_print_the_key(tmp_path: Any) -> None:
    """Same promise as above for a config that does not even parse."""
    config = anyio.Path(tmp_path) / "syntax.yml"
    await config.write_text(
        f'- type: ai\n  provider: openai\n  api_key: "{_MARKER}\n  model: review\n',
        encoding="utf-8",
    )

    code, output = await _run_cli(config)

    assert code != 0
    assert "Failed to parse config YAML" in output
    assert leaked_fragments(output, _MARKER) == []
