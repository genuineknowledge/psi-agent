"""Process-isolated agent framework: AI, Session and Channel run as separate processes joined by sockets."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

from loguru import logger

from psi_agent._agent_api import Agent, Hooks, Model, RunResult, Tool, tool
from psi_agent.session.mcp import McpServer
from psi_agent.session.tool_permissions import ToolPermissions

try:
    __version__ = version("psi-agent")
except PackageNotFoundError:
    __version__ = "0.0.0"

# A library stays quiet until the application opts in; the CLI does so in setup_logging.
logger.disable("psi_agent")

__all__ = ["Agent", "Hooks", "McpServer", "Model", "RunResult", "Tool", "ToolPermissions", "__version__", "tool"]
