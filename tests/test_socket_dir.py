"""The ``sock_dir`` fixture gives short, unique, cleaned-up locations."""

from __future__ import annotations

import os
import re
import sys

import pytest

from tests._socket_dir import AF_UNIX_MAX, PIPE_ROOT, pipe_prefix, short_socket_dir, socket_in

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX directory semantics")


@posix_only
def test_posix_socket_path_fits_af_unix_limit(sock_dir: str) -> None:
    # the longest name the suite uses must still fit sun_path on macOS.
    path = socket_in(sock_dir, "channel.sock")
    assert len(path.encode()) <= AF_UNIX_MAX, path
    assert sock_dir.startswith("/tmp/psi-")
    assert os.path.isdir(sock_dir)


def test_two_locations_differ() -> None:
    # two tests never share a location (also what makes -n safe).
    with short_socket_dir() as a, short_socket_dir() as b:
        assert a != b


@posix_only
def test_directory_removed_when_test_body_raises() -> None:
    # cleanup sits in ``finally``, so an exception does not leak the dir.
    seen: list[str] = []
    with pytest.raises(RuntimeError), short_socket_dir() as path:
        seen.append(path)
        with open(socket_in(path, "x.sock"), "w", encoding="utf-8") as fh:
            fh.write("leftover")
        raise RuntimeError("boom")
    assert seen
    assert not os.path.exists(seen[0])


def test_pipe_prefix_has_random_suffix() -> None:
    # pure function, so it is checked on every OS; the fixture returns it
    # on Windows (see the next test).
    a, b = pipe_prefix(), pipe_prefix()
    for p in (a, b):
        assert p.startswith(PIPE_ROOT)
        assert re.fullmatch(r"\\\\\.\\pipe\\psi-[0-9a-f]{12}", p), p
    assert a != b
    assert socket_in(a, "ai.sock") == f"{a}\\ai.sock"


@pytest.mark.skipif(sys.platform != "win32", reason="the fixture only yields pipe prefixes on Windows")
def test_fixture_yields_pipe_prefix_on_windows(sock_dir: str) -> None:
    # The same check on the real platform.
    assert sock_dir.startswith(PIPE_ROOT)
    assert re.fullmatch(r"\\\\\.\\pipe\\psi-[0-9a-f]{12}", sock_dir), sock_dir
