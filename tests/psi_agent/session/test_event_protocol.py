from __future__ import annotations

import pytest

from psi_agent.session.event_protocol import EventProtocolError, parse_event_envelope


@pytest.mark.parametrize("source", ["im", "haitun", "telegram", "gateway", "test", "my-pack.sync", " Slack "])
def test_any_namespaced_source_is_accepted(source: str) -> None:
    envelope = parse_event_envelope({"source": source, "event": "x", "payload": {}})
    assert envelope.source == source.strip().casefold()


@pytest.mark.parametrize("source", ["", "1abc", "a..b", "a b", "a/b", ".a"])
def test_malformed_source_is_rejected(source: str) -> None:
    with pytest.raises(EventProtocolError):
        parse_event_envelope({"source": source, "event": "x", "payload": {}})
