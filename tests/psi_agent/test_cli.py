from __future__ import annotations

import io
import sys

import pytest
import tyro

from psi_agent import cli
from psi_agent.cli import Command
from psi_agent.router import Router


def test_router_subcommand_parses_timeouts_and_context_budget() -> None:
    command = tyro.cli(
        Command,
        args=[
            "router",
            "--session-socket",
            "router.sock",
            "--router-socket",
            "aggregate.sock",
            "--mode",
            "aggregation",
            "--upstream",
            "one.sock",
            "coding",
            "two.sock",
            "research",
            "--router-timeout",
            "30",
            "--target-timeout",
            "8",
            "--max-context-chars",
            "9000",
        ],
    )

    assert isinstance(command, Router)
    assert command.mode == "aggregation"
    assert command.upstream == [("one.sock", "coding"), ("two.sock", "research")]
    assert (command.router_timeout, command.target_timeout, command.max_context_chars) == (30, 8, 9000)
    assert not hasattr(command, "default_socket")
    assert not hasattr(command, "max_context_length")


def test_fallback_router_subcommand_parses_typed_upstreams() -> None:
    command = tyro.cli(
        Command,
        args=[
            "router",
            "--session-socket",
            "fallback.sock",
            "--router-socket",
            "None",
            "--mode",
            "fallback",
            "--upstream",
            "one.sock",
            "primary",
            "nested.sock",
            "nested",
            "--upstream-types",
            "ai",
            "router",
            "--target-timeout",
            "8",
        ],
    )

    assert isinstance(command, Router)
    assert command.router_socket is None
    assert command.upstream == [("one.sock", "primary"), ("nested.sock", "nested")]
    assert command.upstream_types == ["ai", "router"]


def _gbk_stream(errors: str) -> io.TextIOWrapper:
    return io.TextIOWrapper(io.BytesIO(), encoding="gbk", errors=errors)


def _written(stream: io.TextIOWrapper, encoding: str) -> str:
    """What reached the underlying bytes. ``buffer`` is typed as ``BinaryIO``."""
    stream.flush()
    raw = stream.buffer
    assert isinstance(raw, io.BytesIO)
    return raw.getvalue().decode(encoding)


def test_help_does_not_crash_on_a_gbk_console(monkeypatch: pytest.MonkeyPatch) -> None:
    # tyro's help uses U+2022 bullets, which GBK (Chinese Windows) cannot encode.
    out = _gbk_stream("strict")
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", _gbk_stream("surrogateescape"))
    monkeypatch.setattr(sys, "argv", ["psi-agent", "--help"])
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == 0
    text = _written(out, "gbk")
    assert "gateway-desktop" in text


def test_unencodable_character_is_escaped_after_the_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _gbk_stream("surrogateescape")
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", _gbk_stream("strict"))
    cli._tolerate_console_encoding()
    sys.stdout.write("• 中文")
    sys.stdout.flush()
    # Chinese still encodes as GBK; only the bullet becomes an escape.
    assert _written(out, "gbk") == "\\u2022 中文"


def test_gbk_console_without_the_fix_raises() -> None:
    # Reverse control: the same write on an unmodified GBK stream is what crashed.
    with pytest.raises(UnicodeEncodeError):
        _gbk_stream("surrogateescape").write("•")


def test_utf8_streams_are_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="strict")
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "stderr", stream)
    cli._tolerate_console_encoding()
    # errors changes but nothing is lost: UTF-8 encodes every character anyway.
    stream.write("• 中文")
    stream.flush()
    assert _written(stream, "utf-8") == "• 中文"
