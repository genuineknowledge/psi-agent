"""OpenAPI spec assembly -- a shared skeleton that each product surface adds to as needed.

One monolithic dict with the endpoints of every product surface mixed into a
single copy would mean nobody could publish just their own batch of endpoints.
So the spec is split by path key and each part evolves independently:

- ``_openapi_core.py``      endpoints every surface registers (``/ais``
                            ``/sessions`` ``/titles`` …)
- ``desktop/_openapi.py``   desktop-specific (``/ui/*`` ``/workspace/*``)

Each surface's fragment moved into its own subpackage, so a surface's spec
fragment lives together with its managers and route registration, and adding an
endpoint touches only one directory. Assembly stays in the skeleton layer: it
has to know about every fragment in order to stitch them together, and putting
it inside any one product package would make that package a reverse dependency
of the others.

``build_openapi_spec()`` assembles according to the flags passed in;
``OPENAPI_SPEC`` is the "everything" variant, with a set of path keys and a
schema under each key identical to what existed before the split -- so the
behavior of the existing ``GET /openapi.json`` is unchanged. Now that route
registration is separated by consumer, each surface just passes its
corresponding flag.
"""

from __future__ import annotations

import json
from typing import Any

from psi_agent.gateway._openapi_core import CORE_PATHS, CORE_RESPONSES, CORE_SCHEMAS
from psi_agent.gateway.desktop._openapi import DESKTOP_PATHS


def build_openapi_spec(*, desktop: bool = True) -> dict[str, Any]:
    """Assemble the spec. ``desktop`` decides whether the desktop surface's fragment is added."""
    paths: dict[str, Any] = dict(CORE_PATHS)
    schemas: dict[str, Any] = dict(CORE_SCHEMAS)
    if desktop:
        paths.update(DESKTOP_PATHS)
    return {
        "openapi": "3.0.3",
        "info": {"title": "psi-agent Gateway", "version": "1.0.0"},
        "servers": [{"url": "/"}],
        "paths": paths,
        "components": {"schemas": schemas, "responses": dict(CORE_RESPONSES)},
    }


OPENAPI_SPEC = build_openapi_spec()


def render_openapi(*, desktop: bool = True) -> str:
    """Render the spec. When the flag is true, use the prebuilt ``OPENAPI_SPEC`` directly and save one assembly pass.

    ``GET /openapi.json`` passes in the surfaces this process actually
    registered (see ``server._handle_openapi``).
    """
    if desktop:
        return json.dumps(OPENAPI_SPEC)
    return json.dumps(build_openapi_spec(desktop=desktop))
