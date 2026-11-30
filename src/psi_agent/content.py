"""Public entry point for content roots and tombstone judgement.

Content roots are the declared, named directories a tool may read and write;
tombstones are how a deleted content item is marked without erasing its
history.  The contract groups both under one public module because callers
that resolve a root almost always also need to know whether what they found
is deleted.

Implementations stay in ``psi_agent.session.content_roots`` and
``psi_agent.session.content_tombstone``.

**The layer probe lives here too, renamed.**  ``layer_probe.root_name``
resolves a path to a *layer name* using the same convention as
``ContentRoot.layer_id`` (its own docstring says so), so it is part of the
content-roots mechanism rather than a separate one.  Exported as
``layer_root_name`` / ``report_layer_source``: callers used it module-style
(``layer_probe.root_name(p)``), and bare ``root_name`` / ``report`` would be
hard to read at a call site that no longer names the module.
"""

from __future__ import annotations

from psi_agent.session.content_roots import (
    AGENT_ROOT_NAME,
    CONTENT_ROOTS_ENV,
    ContentRoot,
    content_roots_from_env,
    declared_paths,
    parse_content_roots,
    roots_with_agent_top,
)
from psi_agent.session.content_tombstone import TOMBSTONE_KEY, is_tombstone
from psi_agent.session.layer_probe import report as report_layer_source
from psi_agent.session.layer_probe import root_name as layer_root_name

__all__ = [
    "AGENT_ROOT_NAME",
    "CONTENT_ROOTS_ENV",
    "TOMBSTONE_KEY",
    "ContentRoot",
    "content_roots_from_env",
    "declared_paths",
    "is_tombstone",
    "layer_root_name",
    "parse_content_roots",
    "report_layer_source",
    "roots_with_agent_top",
]
