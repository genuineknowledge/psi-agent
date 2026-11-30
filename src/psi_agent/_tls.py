"""TLS context for outbound HTTPS. **Its only reason to exist is to work around a
real connection failure.**

Symptom: every request to the cloud (authentication ``/auth/*`` and the free model
``/llm/v1``) timed out, while ``curl`` against the same domain succeeded at once.

Ruled out layer by layer: aiohttp connector configuration, address family, request
order, the event loop (Proactor and Selector behaved the same), asyncio itself (the
synchronous ``http.client`` failed the same way), Python as a whole (other domains
worked), and the TLS version (1.2 and 1.3 both failed). Only a back-to-back
comparison pinned it down::

    ecdh=prime256v1  every attempt passes   default group list  every attempt times out

**Cause**: OpenSSL 3.5's default group list started including a post-quantum hybrid
key exchange (X25519MLKEM768), so the ClientHello grew past ~1400 bytes and was
fragmented, and some device on the path dropped the fragmented handshake packets.
``curl`` goes through Schannel and does not send this key share, which is why it
worked — that is the origin of "curl works, Python does not", and it has nothing to
do with this product's code.

**Why this lives at the top level instead of each caller having its own**: outbound
HTTPS takes two independent paths belonging to two different processes — the
Gateway's ``AuthManager`` (aiohttp) and the AI layer's forwarding (httpx inside
any-llm). Both were hit, and fixing one still left the other timing out on the
first conversation after a successful login. One cause should not have two copies of
this comment.

When reproducing this, every attempt must use a new connection: keepalive masks the
handshake failure rate (after one success the connection is reused and later
failures are invisible), which makes a default group list that always fails look
like it mostly works.

---

A second connection failure, unrelated to the one above, merely shares this
context. In a frozen macOS build, every authentication request returned
``CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate``, and the
frontend showed only "cannot connect to the authentication service".

**Cause**: ``create_default_context()`` does not read the keychain on macOS, only
the handful of paths hardcoded into OpenSSL at compile time; a frozen build does not
contain those paths, so the trust store is empty. Windows has the system certificate
store as a fallback (certificates still load even when the cafile path does not
exist), macOS does not — that is the origin of the same code being able to
"log in on Windows but not on macOS".

For the fix see ``_load_ca_bundle``: it must be a **union**.
"""

from __future__ import annotations

import ssl
from pathlib import Path

# Only a single classic curve can go here: ``SSLContext.set_groups`` does not exist
# on Python 3.14.7, and both ``"X25519:prime256v1"`` and ``"x25519"`` are rejected
# by ``set_ecdh_curve`` as unknown curves. P-256 was chosen: it is widely supported
# everywhere, and it squeezes the ClientHello back into one packet.
_CURVE = "prime256v1"


def _load_ca_bundle(ctx: ssl.SSLContext) -> None:
    """**Add** certifi's root certificates into ``ctx``, keeping the system's set
    as-is.

    Only ``load_verify_locations`` (union) can be used, not
    ``create_default_context(cafile=certifi.where())`` (replacement). The union keeps
    every system root plus certifi's, while ``cafile=`` drops the system roots that
    certifi lacks: the roots pushed by enterprise MDM and the roots of TLS inspection
    appliances. Replacing them would turn "cannot
    log in on macOS" into "a machine with MDM installed cannot connect to
    anything", and the latter is much harder to diagnose.

    A missing system certificate store is not an error: a macOS frozen build never
    had one, which is exactly the case this is filling in.

    **If certifi cannot be obtained, fall back to the system trust store
    silently**, do not raise. That only happens when ``cacert.pem`` was missed
    during freezing, and in that case Windows can still connect via the system
    certificate store — raising here would escalate "one platform cannot connect"
    into "no platform starts up". There are three failure paths and all must be
    covered: the ``import`` failing, ``where()`` raising on its own (it goes through
    ``importlib.resources``, which raises when the resource is missing rather than
    returning a bad path), and the path existing but not being a file.
    """
    try:
        import certifi  # noqa: PLC0415  # only used when building the context; not worth slowing down import psi_agent

        where = certifi.where()
    # The broad catch is deliberate: the exception types of all three failure paths
    # are not up to us, and the handling for them is exactly the same.
    except Exception:
        return
    if not Path(where).is_file():
        return
    ctx.load_verify_locations(cafile=where)


def client_ssl_context() -> ssl.SSLContext:
    """TLS context for outbound HTTPS: all default verification is kept, only the
    key exchange curve is narrowed.

    Starts from ``create_default_context()`` and **changes neither certificate
    verification nor hostname checking** — the problem being solved here is an
    oversized handshake packet getting dropped, not verification being too strict.
    """
    ctx = ssl.create_default_context()
    ctx.set_ecdh_curve(_CURVE)
    _load_ca_bundle(ctx)
    return ctx
