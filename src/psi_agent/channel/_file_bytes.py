"""Fetch an outbound file's bytes from the Session that produced it.

A ``[SEND:/path]`` marker carries only a path. When the Session runs in another
container (``FileChunk.source`` non-empty) that path means nothing on this
filesystem, so the bytes have to come over HTTP from the Session's ``GET /files``.

Lives in the channel-neutral layer on purpose: ``FileChunk`` is shared by every
channel client (telegram, cli and any future channel), and nothing here knows about any
one platform's upload API. Putting it under one platform's package would
guarantee a verbatim copy the day another channel is deployed the same way.
"""

from __future__ import annotations

import logging

import aiohttp

from psi_agent._sockets import resolve_connector_and_endpoint
from psi_agent.channel._errors import ChannelError
from psi_agent.i18n import language_from_env, t

logger = logging.getLogger(__name__)


class OutboundFileError(ChannelError):
    """Fetching the bytes across containers failed — this file cannot be sent, so tell the user honestly.

    **Deliberately does not fall back to "hand the path to the platform SDK"**: that path is
    guaranteed to fail across containers (the path does not exist inside the channel
    container, which is the very cause of this bug), and taking it only swaps our error for
    the SDK's, while the failure on the SDK side is **silent** — the user still sees a
    one-sentence reply with no attachment, exactly as before the fix.

    The same trade-off as the inbound ``AttachmentDownloadError``: better to report "this
    file was not sent" explicitly than to leave a path that looks successful while nothing
    actually happened.
    """

    def __init__(self, path: str) -> None:
        self.path = path
        name = path.rsplit("/", 1)[-1].rsplit("\\", 1)[-1] or path
        super().__init__(t("channel.file_fetch_failed", language_from_env(), name=name))


# Wider than short request timeouts: this may transfer up to 30MB over a container network,
# and the peer
# may be busy with another turn of the same Session.
FETCH_TIMEOUT = aiohttp.ClientTimeout(total=120)

MAX_FILE_BYTES = 30 * 1024 * 1024
"""Ceiling on a fetched outbound file.

Mirrors ``session.file_serving.MAX_FILE_BYTES`` rather than importing it: the two
are independent defences (server-side refusal, client-side refusal) and a channel
must not depend on the session package. Both sit near typical chat platforms' media ceilings.
"""


async def fetch_file_bytes(source: str, path: str) -> bytes | None:
    """Read *path* from the Session at *source*; return ``None`` on any failure.

    Never raises — every failure mode is logged here (with the reason) and reported
    as ``None``, so the caller has one branch to handle instead of a taxonomy of
    transport exceptions. Deciding *what to do* with a failure is the caller's:
    the platform client's send-file path turns it into :class:`OutboundFileError`, which the stream
    turns into a message telling the user which file did not go out. Notably it does
    **not** fall back to handing the path to the platform SDK — see that class.
    """
    url = f"{source.rstrip('/')}/files"
    try:
        connector, _ = resolve_connector_and_endpoint(source)
        async with (
            aiohttp.ClientSession(connector=connector, timeout=FETCH_TIMEOUT) as http,
            http.get(url, params={"path": path}) as resp,
        ):
            if resp.status != 200:
                body = (await resp.text())[:300]
                logger.error(f"fetch bytes failed HTTP {resp.status} from {url} path={path!r}: {body}")
                return None
            data = await resp.read()
    except Exception as e:
        logger.error(f"fetch bytes failed from {url} path={path!r} — {e!r}")
        return None
    if not data:
        # An empty-file upload is certain to be rejected by the platform, and a "0-byte
        # attachment" is of no use to the user — treating it as a failure is more honest.
        logger.error(f"fetch bytes got empty body from {url} path={path!r}")
        return None
    if len(data) > MAX_FILE_BYTES:
        logger.error(f"fetched file too large ({len(data)} bytes) from {url} path={path!r}")
        return None
    logger.debug(f"fetched {len(data)} bytes from {url} path={path!r}")
    return data
