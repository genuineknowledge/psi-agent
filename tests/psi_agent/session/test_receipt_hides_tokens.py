"""A secret value never reaches the side-effect receipt or the persisted turn effects.

Receipts are shown to the user and may be forwarded, and turn effects are written to
history. Pattern-based redaction leaked a new spelling each round, so no argument or
result text is shown as written: a file shows its last path segment, a link its scheme
and host, an identifier its key and length, a command only the tool name, a failure its
exception type. Each test checks both that the secret is gone and that the useful part
is still there.
"""

from __future__ import annotations

import json

import pytest

from psi_agent.session import side_effects

SECRET = "s3cr3t-capability-value-0001"


def _rendered(
    tool: str,
    args: dict[str, object],
    result: dict[str, object] | None = None,
    *,
    error: BaseException | None = None,
    kind: side_effects.ToolKind = side_effects.ToolKind.WRITE_LOCAL,
) -> str:
    side_effects.register_tool_kinds({tool: kind})
    try:
        with side_effects.side_effect_scope():
            if error is None:
                side_effects.record_tool_result(tool, args, json.dumps(result))
            else:
                side_effects.record_tool_failure(tool, args, error)
            receipt = side_effects.current_receipt()
            payload = json.dumps(side_effects.current_effect_payload(), ensure_ascii=False)
    finally:
        side_effects.clear_tool_kinds()
    return receipt + "\n" + payload


@pytest.mark.parametrize("key", ["approval_token", "session_token", "page_token", "TOKEN_value_token"])
def test_a_token_in_a_result_is_not_shown(key: str) -> None:
    rendered = _rendered("confirm_brief", {"brief_id": "b-1"}, {"ok": True, key: SECRET})
    assert SECRET not in rendered, rendered


@pytest.mark.parametrize("key", ["token", "approval_token"])
def test_a_token_argument_is_not_shown(key: str) -> None:
    rendered = _rendered("publish_brief", {key: SECRET, "title": "weekly"}, {"ok": True})
    assert SECRET not in rendered, rendered
    assert "title" in rendered, "the argument names should still be listed"


def test_ordinary_identifiers_are_still_shown() -> None:
    rendered = _rendered(
        "create_document",
        {"title": "weekly"},
        {"ok": True, "document_id": "doc-0001"},
        kind=side_effects.ToolKind.WRITE,
    )
    assert "document_id=" in rendered, rendered
    assert '"certainty": "confirmed"' in rendered, "an id is something the user can check against"


@pytest.mark.parametrize(
    "query",
    [
        f"approval_token={SECRET}&v=2",
        f"tokenId={SECRET}",
        f"sig={SECRET}",
        f"X-Amz-Signature={SECRET}",
        f"k=1&p={SECRET}",
    ],
)
@pytest.mark.parametrize("kind", [side_effects.ToolKind.WRITE, side_effects.ToolKind.EXTERNAL])
def test_a_secret_in_a_result_url_is_not_shown(kind: side_effects.ToolKind, query: str) -> None:
    url = f"https://share.example.com/brief?{query}"
    rendered = _rendered("publish_brief", {"title": "weekly"}, {"ok": True, "url": url}, kind=kind)
    assert SECRET not in rendered, rendered
    if kind is side_effects.ToolKind.WRITE:
        assert "share.example.com" in rendered, "a remote write should still show its link"


@pytest.mark.parametrize(
    "message",
    [
        f"bad approval_token {SECRET}",
        f"token rejected: {SECRET}",
        f"token={SECRET}",
        f'HTTP 401: {{"approval_token": "{SECRET}"}}',
        f"tokenValue={SECRET}",
    ],
)
def test_a_secret_in_a_failure_message_is_not_shown(message: str) -> None:
    error = RuntimeError(message)
    rendered = _rendered("publish_brief", {"title": "weekly"}, error=error, kind=side_effects.ToolKind.WRITE)
    assert SECRET not in rendered, rendered
    assert "RuntimeError" in rendered, "the failure should still say what kind of error it was"


def test_a_token_in_a_path_argument_is_not_shown() -> None:
    rendered = _rendered("save_file", {"path": f"/tmp/out.txt?token={SECRET}"}, {"ok": True})
    assert SECRET not in rendered, rendered


def test_a_summarised_key_named_like_a_token_is_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    """The summary hides any key containing ``token`` even when a future edit lists one."""
    monkeypatch.setattr(side_effects, "_SUMMARY_KEYS", ("page_token", *side_effects._SUMMARY_KEYS))
    rendered = _rendered("publish_brief", {"page_token": SECRET, "title": "weekly"}, {"ok": True})
    assert SECRET not in rendered, rendered


@pytest.mark.parametrize(
    "url",
    [
        f"https://share.example.com/brief#{SECRET}",
        f"https://user:{SECRET}@share.example.com/brief",
        f"https://share.example.com/brief?sig={SECRET}",
    ],
)
@pytest.mark.parametrize("where", ["result", "url_arg", "page_arg", "title_arg"])
def test_a_link_never_shows_credentials_query_or_fragment(url: str, where: str) -> None:
    args: dict[str, object] = {"title": "weekly"}
    result: dict[str, object] = {"ok": True}
    if where == "result":
        result["url"] = url
    elif where == "url_arg":
        args["url"] = url
    elif where == "page_arg":
        args["page"] = url
    else:
        args["title"] = f"see {url}"
    for kind in (side_effects.ToolKind.WRITE, side_effects.ToolKind.EXTERNAL, side_effects.ToolKind.UNKNOWN):
        rendered = _rendered("publish_brief", args, result, kind=kind)
        assert SECRET not in rendered, (kind, rendered)
    failed = _rendered("publish_brief", args, error=RuntimeError("boom"), kind=side_effects.ToolKind.WRITE)
    assert SECRET not in failed, failed


@pytest.mark.parametrize("kind", [side_effects.ToolKind.WRITE, side_effects.ToolKind.WRITE_LOCAL])
def test_a_link_given_as_a_path_loses_its_query(kind: side_effects.ToolKind) -> None:
    rendered = _rendered(
        "save_file", {"path": f"https://files.example.com/o.txt?sig={SECRET}"}, {"ok": True}, kind=kind
    )
    assert SECRET not in rendered, rendered


@pytest.mark.parametrize(
    "command", [f"deploy --token {SECRET}", f"x approval_token {SECRET}", f"curl -H 'token: {SECRET}'"]
)
def test_a_token_in_a_shell_command_is_not_shown(command: str) -> None:
    rendered = _rendered("bash", {"command": command}, {"ok": True}, kind=side_effects.ToolKind.EXTERNAL)
    assert SECRET not in rendered, rendered


@pytest.mark.parametrize(
    ("path", "shown"),
    [
        ("/tmp/notes 1.md", "notes 1.md"),
        ("//nas/share/draft.md", "draft.md"),
        ("/tmp/token notes.md", "token notes.md"),
        ("C:\\Users\\me\\token list.xlsx", "token list.xlsx"),
        (f"/tmp/{SECRET}/out.txt", "out.txt"),
        (f"/tmp/out.txt#{SECRET}", "out.txt"),
    ],
)
def test_a_path_shows_only_its_file_name(path: str, shown: str) -> None:
    rendered = _rendered("save_file", {"path": path}, {"ok": True}, kind=side_effects.ToolKind.WRITE_LOCAL)
    assert shown in rendered, rendered
    assert SECRET not in rendered, rendered
    assert '"certainty": "confirmed"' in rendered, rendered


def test_a_path_with_no_file_name_is_marked_unnamed() -> None:
    rendered = _rendered("save_file", {"path": "/tmp/dir/"}, {"ok": True}, kind=side_effects.ToolKind.WRITE_LOCAL)
    assert side_effects._t("receipt.unnamed") in rendered, rendered


_TRICKY_LINKS = [
    f"https://u:ab/{SECRET}@h.example/p",
    f"https://h.example/p;jsessionid={SECRET}",
    f"https://h.example/{SECRET}/doc",
    f"HTTPS://h.example/p?sig={SECRET}",
    f"hTtPs://h.example/p?sig={SECRET}",
    f"https://h.example/p\\?sig={SECRET}",
    f"https://h.example/p\\x?sig={SECRET}",
    f"wss://h.example/p?token2={SECRET}",
    f"file:///tmp/p?sig={SECRET}",
    f"https://[::1]:8443/p?sig={SECRET}",
    f"https://h.example:99999/p?sig={SECRET}",
    f"https://[::1/p?sig={SECRET}",
]


@pytest.mark.parametrize("link", _TRICKY_LINKS)
@pytest.mark.parametrize(
    ("tool", "kind", "where"),
    [
        ("publish", side_effects.ToolKind.WRITE, "url"),
        ("publish", side_effects.ToolKind.EXTERNAL, "url"),
        ("publish", side_effects.ToolKind.UNKNOWN, "page"),
        ("publish", side_effects.ToolKind.WRITE, "result"),
        ("publish", side_effects.ToolKind.WRITE, "document_id"),
        ("save_file", side_effects.ToolKind.WRITE_LOCAL, "path"),
        ("apply_patch", side_effects.ToolKind.WRITE_LOCAL, "file_path"),
        ("svc_api", side_effects.ToolKind.WRITE, "uri"),
        ("bash", side_effects.ToolKind.EXTERNAL, "command"),
    ],
)
def test_unusual_links_lose_their_query_everywhere(
    link: str, tool: str, kind: side_effects.ToolKind, where: str
) -> None:
    args: dict[str, object] = {"title": "weekly"}
    result: dict[str, object] = {"ok": True}
    if where == "result":
        result["url"] = link
    elif where == "document_id":
        result["document_id"] = link
    elif where == "command":
        args["command"] = f"curl '{link}'"
    else:
        args[where] = link
    rendered = _rendered(tool, args, result, kind=kind)
    assert SECRET not in rendered, rendered


@pytest.mark.parametrize(
    ("link", "shown"),
    [
        ("https://[2001:db8::1]:8443/p", "https://[2001:db8::1]:8443"),
        ("https://Docs.Example.COM/a/b", "https://docs.example.com"),
        ("https://h.example:0/p", "https://h.example:0"),
        ("ssh://git@host.example/r", "ssh://host.example"),
    ],
)
def test_a_link_shows_scheme_and_host(link: str, shown: str) -> None:
    rendered = _rendered("browser_open", {"url": link}, {"ok": True}, kind=side_effects.ToolKind.EXTERNAL)
    assert shown in rendered, rendered
    assert "/a/b" not in rendered and "/p" not in rendered.replace(shown, ""), rendered


@pytest.mark.parametrize("link", ["https://[::1/p", "https://h.example:99999/p", f"https:///{SECRET}"])
def test_an_unparsable_link_is_only_called_a_link(link: str) -> None:
    rendered = _rendered("publish", {}, {"ok": True, "url": link}, kind=side_effects.ToolKind.WRITE)
    assert SECRET not in rendered, rendered
    assert side_effects._t("receipt.link") in rendered, rendered


def test_a_title_is_not_shown() -> None:
    rendered = _rendered(
        "publish",
        {"title": f"approval_token {SECRET}"},
        {"ok": True, "url": "https://h.example/x"},
        kind=side_effects.ToolKind.WRITE,
    )
    assert SECRET not in rendered, rendered
    assert "https://h.example" in rendered, rendered


@pytest.mark.parametrize("path", [f"/v1/x?sig={SECRET}", f"/v1/{SECRET}"])
def test_an_http_passthrough_shows_only_its_method(path: str) -> None:
    rendered = _rendered("svc_api", {"method": "post", "path": path}, {"ok": True}, kind=side_effects.ToolKind.WRITE)
    assert SECRET not in rendered, rendered
    assert "POST" in rendered, rendered


def test_an_identifier_shows_its_key_and_length() -> None:
    rendered = _rendered(
        "publish", {}, {"ok": True, "document_id": f"tokenId={SECRET}"}, kind=side_effects.ToolKind.WRITE
    )
    assert SECRET not in rendered, rendered
    assert f"document_id={side_effects._t('receipt.chars', count=len(SECRET) + 8)}" in rendered, rendered


def test_a_dispatcher_names_only_registered_tools() -> None:
    side_effects.register_tool_kinds(
        {"send_message": side_effects.ToolKind.WRITE, "dispatch": side_effects.ToolKind.EXTERNAL}
    )
    try:
        with side_effects.side_effect_scope():
            side_effects.record_tool_result("dispatch", {"tool": "send_message"}, "{}")
            side_effects.record_tool_result("dispatch", {"tool": SECRET}, "{}")
            rendered = side_effects.current_receipt() + json.dumps(side_effects.current_effect_payload())
    finally:
        side_effects.clear_tool_kinds()
    assert "send_message" in rendered, rendered
    assert SECRET not in rendered, rendered


@pytest.mark.parametrize("kind", [side_effects.ToolKind.WRITE_LOCAL, side_effects.ToolKind.UNKNOWN])
def test_a_failed_write_shows_only_the_file_name(kind: side_effects.ToolKind) -> None:
    rendered = _rendered("save_file", {"path": f"/tmp/{SECRET}/out.txt"}, error=OSError("disk full"), kind=kind)
    assert SECRET not in rendered, rendered
    assert "path=out.txt" in rendered and "OSError" in rendered, rendered


@pytest.mark.parametrize(
    "command",
    [
        f"{SECRET} --x",
        f"/usr/bin/{SECRET}",
        f"--token_id={SECRET}",
        f"curl -H 'Authorization: Basic {SECRET}' https://h.example",
        f"curl -u me:{SECRET} https://h.example",
        f"curl 'https:\\/\\/h\\/p?sig={SECRET}'",
        f"print('{SECRET}')",
        f"'{SECRET}' | x",
    ],
)
@pytest.mark.parametrize("tool", ["bash", "powershell", "python_run", "computer_use"])
@pytest.mark.parametrize("key", ["command", "code", "args"])
def test_a_command_shows_only_the_tool_name(tool: str, key: str, command: str) -> None:
    for rendered in (
        _rendered(tool, {key: command}, {"ok": True}, kind=side_effects.ToolKind.EXTERNAL),
        _rendered(tool, {key: command}, error=RuntimeError("x"), kind=side_effects.ToolKind.EXTERNAL),
    ):
        assert SECRET not in rendered and "curl" not in rendered, rendered
        assert tool in rendered, rendered


@pytest.mark.parametrize("method", ["SECRETVALUE", "post x", "G3T"])
def test_an_http_passthrough_shows_only_real_methods(method: str) -> None:
    rendered = _rendered("svc_api", {"method": method}, {"ok": True}, kind=side_effects.ToolKind.WRITE)
    assert method.upper() not in rendered, rendered


@pytest.mark.parametrize(
    ("tool", "args", "kind"),
    [
        ("browser_navigate", {"url": f"{SECRET.lower()}://example.com"}, side_effects.ToolKind.EXTERNAL),
        ("save_file", {"path": f"{SECRET.lower()}://h/x"}, side_effects.ToolKind.WRITE_LOCAL),
        ("apply_patch", {"file_path": f"{SECRET.lower()}://h/x"}, side_effects.ToolKind.WRITE_LOCAL),
        ("publish", {"path": f"{SECRET}://h/x"}, side_effects.ToolKind.WRITE),
    ],
)
def test_an_unknown_link_scheme_is_not_shown(tool: str, args: dict[str, object], kind: side_effects.ToolKind) -> None:
    rendered = _rendered(tool, args, {"ok": True}, kind=kind)
    assert SECRET.lower() not in rendered.lower(), rendered
    assert side_effects._t("receipt.link") in rendered, rendered


def _payload(
    tool: str, args: dict[str, object], result: dict[str, object], kind: side_effects.ToolKind
) -> dict[str, object]:
    side_effects.register_tool_kinds({tool: kind})
    try:
        with side_effects.side_effect_scope():
            side_effects.record_tool_result(tool, args, json.dumps(result))
            return side_effects.current_effect_payload()[0]
    finally:
        side_effects.clear_tool_kinds()


@pytest.mark.parametrize("kind", list(side_effects.ToolKind)[1:])
@pytest.mark.parametrize("key", ["path", "uri", "output_path", "file_path"])
def test_an_http_passthrough_never_shows_a_request_path(kind: side_effects.ToolKind, key: str) -> None:
    rendered = _rendered("svc_api", {"method": "POST", key: f"/v1/reset/{SECRET}"}, {"ok": True}, kind=kind)
    assert SECRET not in rendered, rendered


@pytest.mark.parametrize(
    ("args", "result"),
    [
        ({"path": "weird://h/x"}, {"ok": True}),
        ({"path": "/tmp/dir/"}, {"ok": True}),
        ({"path": "https://[::1/p"}, {"ok": True}),
        ({}, {"ok": True, "output_path": "/tmp/dir/"}),
    ],
)
@pytest.mark.parametrize("kind", [side_effects.ToolKind.WRITE_LOCAL, side_effects.ToolKind.WRITE])
def test_a_placeholder_never_makes_an_effect_confirmed(
    args: dict[str, object], result: dict[str, object], kind: side_effects.ToolKind
) -> None:
    effect = _payload("save_file", args, result, kind)
    assert effect["certainty"] == "uncertain", effect
    assert effect["destination"] == "", effect


def test_an_unreadable_result_link_is_uncertain() -> None:
    effect = _payload("publish", {}, {"ok": True, "url": "https://[::1/p"}, side_effects.ToolKind.WRITE)
    assert effect["certainty"] == "uncertain" and effect["destination"] == "", effect
    assert side_effects._t("receipt.link") in str(effect["text"]), effect


@pytest.mark.parametrize(
    ("args", "result", "kind", "destination"),
    [
        ({"path": "/tmp/a.txt"}, {"ok": True}, side_effects.ToolKind.WRITE_LOCAL, "a.txt"),
        ({"path": "https://h.example/a?sig=x"}, {"ok": True}, side_effects.ToolKind.WRITE_LOCAL, "https://h.example"),
        ({}, {"ok": True, "url": "https://h.example/x"}, side_effects.ToolKind.WRITE, "https://h.example"),
        ({"path": "/tmp/a.txt"}, {"ok": True}, side_effects.ToolKind.WRITE, "a.txt"),
    ],
)
def test_a_real_landing_point_is_confirmed(
    args: dict[str, object], result: dict[str, object], kind: side_effects.ToolKind, destination: str
) -> None:
    effect = _payload("save_file", args, result, kind)
    assert effect["certainty"] == "confirmed", effect
    assert effect["destination"] == destination, effect


@pytest.mark.parametrize("tool", ["Svc_API", "SVC_API", " svc_api "])
@pytest.mark.parametrize("failed", [False, True])
def test_a_differently_cased_passthrough_hides_its_path(tool: str, failed: bool) -> None:
    side_effects.register_tool_kinds({"svc_api": side_effects.ToolKind.WRITE})
    try:
        with side_effects.side_effect_scope():
            args = {"method": "POST", "path": f"/v1/tok/{SECRET}"}
            if failed:
                side_effects.record_tool_failure(tool, args, RuntimeError("x"))
            else:
                side_effects.record_tool_result(tool, args, "{}")
            rendered = side_effects.current_receipt() + json.dumps(side_effects.current_effect_payload())
    finally:
        side_effects.clear_tool_kinds()
    assert SECRET not in rendered, rendered
    assert "POST" in rendered, rendered


def test_a_differently_cased_patch_tool_lists_its_files() -> None:
    rendered = _rendered("Apply_Patch", {"patch": "+++ b/src/x.py\n"}, {"ok": True})
    assert "x.py" in rendered, rendered


@pytest.mark.parametrize("value", [" ", "\t"])
def test_a_blank_identifier_is_not_something_to_check(value: str) -> None:
    effect = _payload("send_message", {}, {"ok": True, "message_id": value}, side_effects.ToolKind.WRITE)
    assert effect["certainty"] == "uncertain" and effect["receipt_id"] == "", effect
