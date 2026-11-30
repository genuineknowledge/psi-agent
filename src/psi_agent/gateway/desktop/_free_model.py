"""Sentinel value and token resolution for the free model.

The default free model is proxied through the cloud (``<account service>/llm/v1``);
the upstream provider key is held only in the cloud, and the client trades its
**login state** for compute. But the SPA does not get the token and should not have
it — the token is held end to end by the Gateway and encrypted at rest, and not even a
literal is allowed to appear in the login component's source (XSS defence).

So the SPA fills in a sentinel value and the Gateway swaps it for the real token when
it spawns the AI subprocess. The resolved token **lives only inside the ``Ai``
instance**: it never enters ``state/latest.json`` and is never sent down to the SPA via
``/ais``.

(The snapshot holds an ``api_key_ref`` reference and the value itself lives in the
``SecretStore``; the token still does not go there, because the only place it is
needed is the ``Ai`` instance.)
"""

from __future__ import annotations

from collections.abc import Callable
from urllib.parse import urlsplit

from loguru import logger

from psi_agent.gateway._secret_store import is_sentinel

__all__ = ["PLACEHOLDER_API_KEY", "is_cloud_free_model", "make_key_resolver"]

PLACEHOLDER_API_KEY = "haitun-default"
"""The free-model sentinel. **Three places hold this one contract** and changing any one
alone fails silently (the free model would send the sentinel as-is and the cloud would
answer 401), so change them together:

* here — the only Python definition
* ``spa-v2/src/services/bootstrapAi.ts``
* ``spa-v2/src/services/bootstrapAi.test.ts`` (asserts the value)

It lives on this product surface, not in the kernel: the kernel must not name a product
(``scripts/check_repo_boundaries.py``, ``kernel-literal`` — comments count too). Kernel
code that has to *recognise* the sentinel takes it as a parameter instead —
``migrate_snapshot_secrets(sentinel=...)``, ``app["free_sentinel"]`` — and compares via
``_secret_store.is_sentinel``. That keeps the recognition available before ``load()``
runs, which is what the snapshot migration needs, without the kernel knowing the
spelling."""


def _origin(url: str) -> str:
    """Extract scheme://host:port. Returns an empty string on failure so the caller
    treats it as a non-match."""
    parts = urlsplit(url.strip())
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}".lower()


def is_cloud_free_model(api_key: str, base_url: str, auth_endpoint: str) -> bool:
    """Whether this config should trade login state for compute.

    Both conditions must hold:

    1. ``api_key`` is the sentinel value — if the user supplied a real key, use theirs
       and do not substitute.
    2. ``base_url`` is **same-origin** with the auth service — **the token may only be
       sent to the host that issued it**. Otherwise a user (or a tampered snapshot)
       could point base_url at an arbitrary domain, fill in the sentinel, and the
       Gateway would hand out the login credential. The same-origin check closes that
       path.
    """
    if not is_sentinel(api_key, PLACEHOLDER_API_KEY):
        return False
    endpoint_origin = _origin(auth_endpoint)
    if not endpoint_origin:
        return False
    return _origin(base_url) == endpoint_origin


def make_key_resolver(token_of: Callable[[], str], auth_endpoint: str) -> Callable[[str, str], str]:
    """Build an ``(api_key, base_url) -> key`` function for ``AIManager`` to inject.

    ``token_of`` re-reads the login state on every call and does not cache — when a
    socket is rebuilt (after a login/logout) it has to pick up the value current at
    that moment.
    """

    def resolve(api_key: str, base_url: str) -> str:
        if not is_cloud_free_model(api_key, base_url, auth_endpoint):
            return api_key
        token = token_of()
        if not token:
            # **Do not stop the socket from coming up**: the free model is the default
            # config, so it has to start even when nobody is logged in; otherwise the
            # user sees "the model list is empty" instead of "please log in first".
            #
            # But the error on this path is **ugly**: an empty key never even reaches
            # the cloud — any-llm's openai provider raises locally, before sending the
            # request, with ``No openai API key provided. Please provide it in the
            # config or set the OPENAI_API_KEY environment variable``, a message with
            # nothing to do with this product. (It is not "a 401 from the
            # cloud"; the request never leaves the process.)
            #
            # So the real backstop is in the frontend: SPA v2 hard-gates at startup and
            # you cannot get in without logging in (see the authGate in
            # ``spa-v2/src/haitun-agent/HaiTunAgentWorkspace.tsx``). This branch is only
            # reached if that gate is bypassed or the auth service is switched off.
            logger.info(
                "Free model: not signed in, so the key given to the AI layer is empty (request fails locally there)"
            )
            return ""
        logger.info("Free model: replaced the sentinel value with the signed-in credential")
        return token

    return resolve
