"""Tests for ``psi_agent._tls``.

They watch the invariant of each of two failure shapes, not coverage:
  1. Narrowing the key-exchange curve (the handshake packet was too large and got fragmented)
  2. Adding a CA **without replacing** (CERTIFICATE_VERIFY_FAILED in the frozen build)

The second is the key one: "certificates were loaded" passes with either spelling; only "the original ones are
still there" rejects the replacing ``cafile=`` form.
"""

from __future__ import annotations

import ssl
from pathlib import Path

import certifi
import pytest

from psi_agent._tls import _CURVE, _load_ca_bundle, client_ssl_context


def test_context_keeps_verification_on() -> None:
    """Verification and hostname checking must be kept as is; neither failure was "verification too strict"."""
    ctx = client_ssl_context()
    assert ctx.verify_mode is ssl.CERT_REQUIRED
    assert ctx.check_hostname is True


def test_context_has_certificates() -> None:
    """The context must really hold root certificates, or no HTTPS can be verified."""
    assert len(client_ssl_context().get_ca_certs()) > 0


def test_ca_bundle_is_union_not_replacement() -> None:
    """Adding certifi must not drop the system's existing roots.

    The replacing form (``create_default_context(cafile=...)``) makes the system set disappear, along with roots
    pushed by enterprise MDM and TLS inspection appliances; such machines go from "online" to "cannot connect to
    anything". The test pins it with "the system set is a subset of the result".

    The dicts returned by ``get_ca_certs()`` are unhashable, so (serial number, issuer) is used as identity.
    """
    system_only = ssl.create_default_context()

    def ids(ctx: ssl.SSLContext) -> set[tuple[object, object]]:
        return {(c.get("serialNumber"), str(c.get("issuer"))) for c in ctx.get_ca_certs()}

    merged = ids(client_ssl_context())
    missing = ids(system_only) - merged
    assert not missing, f"并集里丢了 {len(missing)} 张系统根证书, 说明用了替换式加载"


def test_ca_bundle_actually_adds_certifi_roots() -> None:
    """The union must really be added, or verification still fails on macOS.

    Start from an empty context to measure it: from the system default most certifi roots are already there, the
    increment may be 0, and the assertion would do nothing.
    """
    bare = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    assert len(bare.get_ca_certs()) == 0
    _load_ca_bundle(bare)
    assert len(bare.get_ca_certs()) > 0


def test_curve_is_a_single_classic_curve() -> None:
    """``set_ecdh_curve`` accepts only one known curve name; a list or x25519 would be rejected."""
    ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).set_ecdh_curve(_CURVE)


def test_missing_bundle_file_is_not_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    """A frozen build missing certifi's data file falls back to the system trust store instead of crashing.

    Windows still connects through its system store, so crashing would stop a platform that works.
    """
    monkeypatch.setattr(certifi, "where", lambda: str(Path("no", "such", "cacert.pem")))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    _load_ca_bundle(ctx)  # passes if nothing is raised


def test_raising_where_is_not_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    """``certifi.where()`` raising, the real symptom of a frozen build missing the data, must not crash either.

    It goes through ``importlib.resources``, which raises instead of returning a bad path, so the
    "path does not exist" guard cannot catch it.
    """

    def boom() -> str:
        raise FileNotFoundError("cacert.pem")

    monkeypatch.setattr(certifi, "where", boom)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    _load_ca_bundle(ctx)  # passes if nothing is raised
    assert len(ctx.get_ca_certs()) == 0, "取不到证书时不该凭空多出根证书"
