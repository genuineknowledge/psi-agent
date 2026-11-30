"""Batch runner: start AI, Session, and Channel components from a single config.

Usage: ``psi-agent run config.yml``

Reads a YAML file containing a list of component definitions and runs
them concurrently via ``anyio.create_task_group()``.

Config format (``run-config.yml``):

    - type: ai
      provider: openai
      session_socket: ./ai.sock
      model: gpt-4o-mini
      api_key: sk-xxxx               # literal value; ${VAR} expansion is NOT performed.
                                     # Omit to fall back to the PSI_AI_API_KEY env var.
      base_url: https://api.openai.com/v1

    - type: session
      workspace: ./examples/a-simple-bash-only  # optional, defaults to .
      channel_socket: ./channel.sock
      ai_socket: ./ai.sock
      active_schedules: "*"        # optional, default "" (fire nothing). Names of the
                                   # tasks under {workspace}/schedules this session
                                   # fires; "*" = all. Activation belongs to
                                   # (session x schedule) — sessions on one workspace
                                   # fire different subsets; a task activated by two
                                   # sessions is delivered twice.
      deactive_schedules: "daily"  # optional. Names excluded from the above
                                   # (blacklist, wins). "*" + blacklist = all but
                                   # these, and TASK.md files created after startup
                                   # fire too (an enumerated whitelist misses them).

    - type: router
      mode: fallback
      session_socket: ./fallback.sock
      router_socket: null
      upstream:
        - [./primary.sock, primary model]
        - [./backup.sock, backup model]
      router_timeout: null
      target_timeout: 60
      max_context_chars: 12000
      target_request_overrides:
        max_tokens: 4096
      candidate_request_overrides:
        candidate-2:
          max_tokens: 8192
      candidate_timeouts:
        candidate-2: 120

    - type: router
      mode: aggregation
      session_socket: ./router.sock
      router_socket: ./aggregate-ai.sock
      upstream:
        - [./fallback.sock, resilient answer, router]
        - [./research.sock, independent research]
      router_timeout: 30
      control_request_overrides:
        max_tokens: 2048

    - type: channel
      name: repl                    # "cli", "repl", or "telegram"
      session_socket: ./channel.sock
      message: "hello world"       # only for cli

Servers (ai, session) run forever; channel components may return
(CLI exits after response, REPL runs until Ctrl+D).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Protocol

import anyio
import yaml
from loguru import logger
from tyro import conf

from psi_agent._logging import setup_logging
from psi_agent._redaction import redact_config
from psi_agent.ai import Ai
from psi_agent.channel.cli import ChannelCli
from psi_agent.channel.repl import ChannelRepl
from psi_agent.channel.telegram import ChannelTelegram
from psi_agent.router import Router
from psi_agent.session import Session


class Component(Protocol):
    """A runnable psi-agent component (Ai, Session, or a Channel)."""

    async def run(self) -> None: ...


def _build(cls: type[Any], item: dict[str, Any]) -> Component:
    """Instantiate a component class from a config dict, logging on failure."""
    try:
        return cls(**item)
    except Exception as e:
        # **Redact before logging**: an ``ai`` item carries ``api_key``, and the
        # most common way to land here is an unknown attribute -- so the key is written
        # to stderr precisely when the config is wrong, which is when someone is most
        # likely to paste the output into a bug report.
        logger.error(f"Failed to construct {cls.__name__} from config item: {redact_config(item)}, error: {e}")
        raise


@dataclass
class Run:
    """Launch components defined in a YAML config file."""

    config: Annotated[Path, conf.Positional]
    """Path to a YAML config file listing components to run."""

    async def run(self) -> None:
        setup_logging(verbose=False)
        await _run_config(self.config)


async def _run_config(config_path: Path) -> None:
    """Launch all components defined in a YAML config file."""
    logger.info(f"Loading config from {config_path}")
    try:
        content = await anyio.Path(str(config_path)).read_text(encoding="utf-8")
    except OSError as e:
        logger.error(f"Failed to read config file {config_path}: {e}")
        raise
    try:
        raw = yaml.safe_load(content)
    except yaml.YAMLError as e:
        # Deliberate: log the error type and position only. ``str(e)`` carries PyYAML's quoted
        # source line, and a syntax error on the ``api_key`` line would print the key.
        mark = e.problem_mark if isinstance(e, yaml.MarkedYAMLError) else None
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark is not None else ""
        msg = f"Failed to parse config YAML: {type(e).__name__}{where}"
        logger.error(msg)
        # ``from None`` as well: re-raising ``e`` would let the interpreter print the
        # traceback with the same quoted source line the log just avoided.
        raise ValueError(msg) from None
    # Debug level, but still redacted: ``--verbose`` is exactly what a user turns on
    # before copying their log into an issue.
    logger.debug(f"Raw config: {redact_config(raw)}")

    if not isinstance(raw, list):
        msg = f"Config must be a list of component definitions, got {type(raw).__name__}"
        logger.error(msg)
        raise ValueError(msg)

    if not raw:
        logger.warning("Config contains no component definitions, nothing to run")
        return

    logger.info(f"Config contains {len(raw)} component definitions")

    channel_classes: dict[str, type[Any]] = {
        "cli": ChannelCli,
        "repl": ChannelRepl,
        "telegram": ChannelTelegram,
    }

    components: list[Component] = []
    for item in raw:
        try:
            kind = item.pop("type")
        except KeyError:
            logger.error(f"Config item missing 'type' key: {redact_config(item)}")
            raise
        match kind:
            case "ai":
                c = _build(Ai, item)
                logger.info(
                    f"Configured ai: provider={item.get('provider')!r}, "
                    f"model={item.get('model')!r}, socket={item.get('session_socket')!r}"
                )
            case "session":
                if isinstance(item.get("mcp_servers"), dict):
                    item["mcp_servers"] = json.dumps(item["mcp_servers"])
                c = _build(Session, item)
                logger.info(
                    f"Configured session: workspace={item.get('workspace')!r}, ai_socket={item.get('ai_socket')!r}"
                )
            case "router":
                upstream = item.get("upstream")
                if isinstance(upstream, list):
                    item["upstream"] = [
                        tuple(entry) if isinstance(entry, list) and len(entry) in {2, 3} else entry
                        for entry in upstream
                    ]
                c = _build(Router, item)
                logger.info(
                    f"Configured router: session_socket={item.get('session_socket')!r}, "
                    f"router_socket={item.get('router_socket')!r}"
                )
            case "channel":
                try:
                    name = item.pop("name")
                except KeyError:
                    logger.error(f"Channel config item missing 'name' key: {redact_config(item)}")
                    raise
                try:
                    channel_cls = channel_classes[name]
                except KeyError:
                    msg = f"Unknown channel name: {name}"
                    logger.error(msg)
                    raise ValueError(msg) from None
                c = _build(channel_cls, item)
                logger.info(f"Configured channel: name={name}, socket={item.get('session_socket')!r}")
            case _:
                msg = f"Unknown component type: {kind}"
                logger.error(msg)
                raise ValueError(msg)
        components.append(c)

    logger.info(f"Starting {len(components)} component(s)")
    try:
        async with anyio.create_task_group() as tg:
            for i, c in enumerate(components):
                logger.debug(f"Starting component {i + 1}: {type(c).__name__}")
                tg.start_soon(c.run)
    except Exception as e:
        logger.error(f"Component crashed, shutting down all components: {e}")
        raise
    else:
        logger.info("All components completed")
