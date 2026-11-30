"""User interface channels, and the kernel's public channel surface.

A channel implementation (CLI, REPL, Telegram, or a product line's own) needs
``ChannelCore`` to talk to a Session, the chunk types to emit, and the event
helpers to describe what it received.  Those live in private modules
(``_core`` / ``_types`` / ``_event_defs`` / ``_event_shapes``) and were being
imported across the boundary directly; this package root is the supported
name.

Re-exported here rather than in a new ``psi_agent.channel.public`` so the
public path is the one the contract names (``psi_agent.channel``).  Safe
because none of those private modules import this package root, so no cycle
arises.
"""

from __future__ import annotations

from psi_agent.channel._core import ChannelCore
from psi_agent.channel._event_defs import (
    ChannelEventDef,
    channel_events_fingerprint,
    load_channel_event_defs,
)
from psi_agent.channel._event_shapes import describe_shape, non_null_paths, plainify
from psi_agent.channel._types import (
    FileChunk,
    InputChunk,
    OutputChunk,
    ReasoningChunk,
    TextChunk,
)

__all__ = [
    "ChannelCore",
    "ChannelEventDef",
    "FileChunk",
    "InputChunk",
    "OutputChunk",
    "ReasoningChunk",
    "TextChunk",
    "channel_events_fingerprint",
    "describe_shape",
    "load_channel_event_defs",
    "non_null_paths",
    "plainify",
]
