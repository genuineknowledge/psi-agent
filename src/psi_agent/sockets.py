"""Public entry point for socket transport resolution.

``resolve_connector_and_endpoint`` turns a prefix-based socket string (Unix
socket path / named pipe / TCP) into the connector and endpoint aiohttp wants.
Hosts embedding the kernel need it to talk to its components; the
implementation stays in the leaf module ``psi_agent._sockets``.

``create_site`` (the server-side counterpart) is re-exported as well: a host
that dials a socket is usually also the thing that serves one, and splitting
the pair across a public and a private module would send callers straight back
into ``_sockets``.
"""

from __future__ import annotations

from psi_agent._sockets import create_site, resolve_connector_and_endpoint

__all__ = ["create_site", "resolve_connector_and_endpoint"]
