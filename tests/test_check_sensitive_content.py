"""scripts/check_sensitive_content.py: what counts as a real identifier.

Each kind has a case that must be reported and a case that must not (the
synthetic or reserved form the repository uses on purpose). The last tests run
the script on the repository itself and check the allowlist does not rot.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import os
import sys
import tomllib
from pathlib import Path
from types import ModuleType

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "check_sensitive_content", REPO / "scripts" / "check_sensitive_content.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_sensitive_content"] = module
    spec.loader.exec_module(module)
    return module


csc = _load()
inventory = importlib.import_module("_inventory")

# This file is scanned like any other (it is not in ``SELF_FILES``), so a value that
# must be *reported* is assembled from parts at run time instead of being written out:
# the source then holds no literal of that shape. Only reserved or synthetic literals
# (example.com, 138 0013 8000, all-zero ids) appear below as written.
REAL_EMAIL = "zhangsan" + "@" + "company.cn"
OTHER_EMAIL = "lisi" + "@" + "company.cn"
REAL_PHONE = "135" + "5398" + "4512"
NA_PHONE = "+1 415 " + "867 " + "5309"
REAL_OPEN_ID = "ou_" + "7d8a6e2f4b1c9a3e5d7f0b2c4e6a8d1f"
PRIVATE_IPS = ["192." + "168.1.10", "10." + "2.3.4", "172." + "20.0.5"]
INTERNAL_HOST = "git.prod." + "corp"


def _values(text: str) -> list[str]:
    return [hit.value for hit in csc.scan_text("doc.md", text)]


@pytest.mark.parametrize(
    "text",
    [
        "mail user@example.com or a@test.invalid",  # RFC 2606 / 6761
        "git clone git@github.com:org/repo.git",  # SSH remote, not a person
        "pin esbuild@0.25.12",  # package@version
    ],
)
def test_non_address_shapes_are_not_reported(text: str) -> None:
    assert _values(text) == []


@pytest.mark.parametrize("address", ["a@example.com", "b@x.test", "c@y.invalid", "d@mail.example.org", "e@h.localhost"])
def test_reserved_domains_are_not_reported(address: str) -> None:
    """RFC 2606 / 6761 names are the only exempt domains; the local part does not matter."""
    assert _values(f"mail {address}") == []


@pytest.mark.parametrize(
    "address",
    [
        "someone@" + "ab.co",  # shaped like the old two-letter placeholder, but a real registrable domain
        "you@" + "gmail.com",  # the old placeholder local part is no longer a pass
        "a@" + "b.com",
        "u.s+tag@" + "ex.co",
    ],
)
def test_placeholder_shaped_real_domain_is_reported(address: str) -> None:
    assert _values(f"mail {address}") == [address]


def test_real_looking_email_is_reported() -> None:
    assert _values(f"contact {REAL_EMAIL}") == [REAL_EMAIL]


@pytest.mark.parametrize("number", ["13800138000", "+8613800138000", "13800000000", "13900001234", "19912345678"])
def test_test_phone_numbers_are_not_reported(number: str) -> None:
    assert _values(f"phone {number}") == []


def test_real_looking_mobile_is_reported() -> None:
    assert _values(f"call {REAL_PHONE} now") == [REAL_PHONE]


def test_north_american_fiction_numbers_are_not_reported() -> None:
    assert _values("+1 415 555 0123 and +14155551212") == []


def test_north_american_number_is_reported() -> None:
    assert _values(NA_PHONE) == [NA_PHONE]


def test_digits_inside_a_longer_number_are_not_a_phone() -> None:
    assert _values(f"sha 9{REAL_PHONE}000") == []


def test_synthetic_open_id_is_not_reported() -> None:
    assert _values("session im-ou_0000000000000000000000000000000a") == []


def test_real_looking_open_id_is_reported() -> None:
    assert _values(f"user {REAL_OPEN_ID}") == [REAL_OPEN_ID]


@pytest.mark.parametrize("value", PRIVATE_IPS)
def test_private_ip_is_reported(value: str) -> None:
    assert _values(f"host {value}") == [value]


def test_public_ip_and_version_strings_are_not_private() -> None:
    assert _values("dns 8.8.8.8, version 1.10.0.1, 172.32.0.1") == []


def test_internal_host_is_reported() -> None:
    assert _values(f"base_url: https://{INTERNAL_HOST}/v1") == [INTERNAL_HOST]


def test_attribute_named_internal_is_not_a_host() -> None:
    assert _values("x = tokens.internal + totals.internal") == []


def test_allowlist_entry_needs_a_reason(tmp_path: Path) -> None:
    path = tmp_path / "allow.toml"
    path.write_text('schema = 1\n[[allow]]\npath = "*"\nvalue = "x@example.com"\nreason = ""\n', encoding="utf-8")
    with pytest.raises(ValueError, match="reason"):
        csc.load_allowlist(path)


def test_repository_has_no_unregistered_identifiers() -> None:
    allow = csc.load_allowlist(csc.DEFAULT_ALLOWLIST)
    hits, stale = csc.scan_repo(REPO, allow)
    assert not hits, "\n".join(str(h) for h in hits)
    # Entry numbers and paths only: a stale entry's value is the identifier itself.
    assert not stale, "allowlist entries that match nothing: " + "; ".join(csc.describe_stale(allow, stale))


def test_only_the_named_self_files_are_skipped() -> None:
    files = set(csc.tracked_files(REPO))
    assert not csc.SELF_FILES & files
    # Reverse control: a sibling of a skipped file is still scanned.
    assert "packaging/expected-contents.toml" in files


def test_the_allowlist_is_the_only_self_file() -> None:
    """The allowlist names the values it registers, so it cannot be scanned. Nothing else is exempt."""
    assert {"packaging/sensitive-allowlist.toml"} == csc.SELF_FILES


def test_test_file_is_scanned_except_reserved_fixtures() -> None:
    """This file is scanned like any other: the detection cases are built at run time.

    It still holds reserved-domain, test-number and all-zero-id literals, which are
    exactly what the scanner lets through, so scanning it yields no hit. Reverse
    control: a real-shaped literal planted in a copy of it is reported.
    """
    rel = "tests/test_check_sensitive_content.py"
    assert rel in set(csc.tracked_files(REPO))
    text = (REPO / rel).read_text(encoding="utf-8")
    assert csc.scan_text(rel, text) == []
    planted = text + "\n# contact " + REAL_EMAIL + "\n"
    assert [hit.value for hit in csc.scan_text(rel, planted)] == [REAL_EMAIL]


def test_author_email_is_allowed_only_in_pkg_info_and_pyproject(tmp_path: Path) -> None:
    """The author address is registered for the sdist's PKG-INFO, not for the checkout.

    ``PKG-INFO`` exists only in an unpacked sdist (the build writes it from
    ``pyproject.toml``). An entry whose path ends in ``PKG-INFO`` is therefore not
    stale in a tree without that file, and is stale in a tree that has the file but no
    such hit. A hit in any other file is still reported.
    """
    entry = {"path": "PKG-INFO", "value": REAL_EMAIL, "reason": "r"}
    # An ordinary checkout: no PKG-INFO, the entry matches nothing and that is fine.
    _write_with_inventory(tmp_path / "checkout", {"doc.md": "clean\n"})
    hits, stale = csc.scan_repo(tmp_path / "checkout", [entry])
    assert hits == [] and stale == []
    # An unpacked sdist with the address in PKG-INFO: allowed, not stale.
    _write_with_inventory(tmp_path / "sdist", {"PKG-INFO": f"Author-email: {REAL_EMAIL}\n", "doc.md": "clean\n"})
    assert csc.scan_repo(tmp_path / "sdist", [entry]) == ([], [])
    # The same address in another file is a hit, and the entry does not cover it.
    _write_with_inventory(tmp_path / "other", {"PKG-INFO": "x\n", "README.md": f"mail {REAL_EMAIL}\n"})
    hits, stale = csc.scan_repo(tmp_path / "other", [entry])
    assert [(h.path, h.value) for h in hits] == [("README.md", REAL_EMAIL)]
    assert stale == [entry]
    # Reverse control: the exemption is for PKG-INFO only, not for any path.
    other_path = {"path": "docs/gone.md", "value": REAL_EMAIL, "reason": "r"}
    _, stale = csc.scan_repo(tmp_path / "checkout", [other_path])
    assert stale == [other_path]


def test_the_registered_author_entry_matches_pyproject_and_pkg_info() -> None:
    """The shipped allowlist carries the author address for PKG-INFO, read from pyproject.toml."""
    author = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]["authors"][0]["email"]
    allow = csc.load_allowlist(csc.DEFAULT_ALLOWLIST)
    paths = {a["path"] for a in allow if a.get("value") == author}
    assert paths == {"PKG-INFO", "pyproject.toml"}


def test_stale_allowlist_entry_fails(tmp_path: Path) -> None:
    # Reverse control for the stale check: an entry for a value nobody uses.
    allow = [*csc.load_allowlist(csc.DEFAULT_ALLOWLIST), {"path": "*", "value": "gone@example.com", "reason": "r"}]
    _, stale = csc.scan_repo(REPO, allow)
    assert [entry["value"] for entry in stale] == ["gone@example.com"]


def test_pending_publisher_decisions_stay_visible(capsys: pytest.CaptureFixture[str]) -> None:
    # The publisher has decided on every current entry, so there may be none pending.
    # Whichever ones are pending must still be printed on every run, and a pending
    # entry makes the run exit 3, never 0.
    code = csc.main([])
    out = capsys.readouterr().out
    allowlist = csc.load_allowlist(csc.DEFAULT_ALLOWLIST)
    pending = [a for a in allowlist if a["reason"].startswith(csc.PENDING_PREFIX)]
    assert out.count("PENDING  allowlist#") == len(pending)
    assert code == (3 if pending else 0)


def test_an_empty_file_list_exits_non_zero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A gate that saw no files must not report success.

    An empty check and a clean check are the same shape in an exit code, which is
    how a broken gate passes for months. ``tmp_path`` has no git and no inventory,
    so there is no file list at all and the run has to fail and say why.
    """
    assert csc.main(["--repo", str(tmp_path), "--allowlist", str(csc.DEFAULT_ALLOWLIST)]) == 1
    assert "refusing to guess the file list" in capsys.readouterr().out


def test_an_inventory_that_lists_nothing_exits_non_zero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Reverse control: a valid but empty inventory is an empty check, not a clean one.

    Without this, an inventory that listed no files would look exactly like a clean
    repository.
    """
    (tmp_path / ".venv" / "lib").mkdir(parents=True)
    (tmp_path / ".venv" / "lib" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "SDIST-INVENTORY.txt").write_bytes(b"")
    assert csc.main(["--repo", str(tmp_path), "--allowlist", str(csc.DEFAULT_ALLOWLIST)]) == 1
    assert "no files to check" in capsys.readouterr().out


def _write_with_inventory(root: Path, files: dict[str, str]) -> None:
    """Write ``files`` and the inventory a sdist build would have written for them."""
    entries = []
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8", newline="\n")
        entries.append((rel, hashlib.sha256(text.encode()).hexdigest()))
    (root / "SDIST-INVENTORY.txt").write_bytes(inventory.render_inventory(entries))


def test_a_tree_without_git_is_still_scanned(tmp_path: Path) -> None:
    """The sdist case: no .git, so the scan reads the inventory the build wrote.

    An unpacked sdist is the artifact the release gate has to clear, and it never
    carries a .git. A synthetic phone number planted in a listed file must be found.
    """
    _write_with_inventory(tmp_path, {"doc.md": f"call {REAL_PHONE} now\n", "ok.md": "nothing here\n"})
    hits, _ = csc.scan_repo(tmp_path, [])
    assert [(hit.path, hit.value) for hit in hits] == [("doc.md", REAL_PHONE)]


def test_a_file_the_inventory_does_not_list_is_not_scanned(tmp_path: Path) -> None:
    """Generated leftovers (a test snapshot, a venv) are outside the release and its verdict."""
    _write_with_inventory(tmp_path, {"doc.md": "clean\n"})
    (tmp_path / ".skills_prompt_snapshot.json").write_text(f"call {REAL_PHONE}\n", encoding="utf-8")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "mod.py").write_text(f"call {REAL_PHONE}\n", encoding="utf-8")
    hits, _ = csc.scan_repo(tmp_path, [])
    assert hits == []


def test_without_git_or_inventory_the_scan_refuses(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """No walking fallback: files on disk without a listing are not a file list.

    An untracked directory can hold a whole copy of the repository; a walk that was
    allowed to guess would descend into it. Refusing is the answer.
    """
    (tmp_path / "doc.md").write_text(f"contact {REAL_EMAIL}\n", encoding="utf-8")
    copy = tmp_path / "untracked-local" / "docs"
    copy.mkdir(parents=True)
    (copy / "doc.md").write_text(f"contact {OTHER_EMAIL}\n", encoding="utf-8")
    with pytest.raises(csc.NoFilesFoundError, match="refusing to guess the file list"):
        csc.scan_repo(tmp_path, [])
    assert csc.main(["--repo", str(tmp_path), "--allowlist", str(csc.DEFAULT_ALLOWLIST)]) == 1
    assert "refusing to guess" in capsys.readouterr().out


def _lint_steps() -> list[dict[str, object]]:
    ci = yaml.safe_load((REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    return ci["jobs"]["lint"]["steps"]


def assert_sensitive_step_blocks(steps: list[dict[str, object]]) -> None:
    """lint runs the scanner and a failure fails the job."""
    hits = [s for s in steps if "scripts/check_sensitive_content.py" in str(s.get("run", ""))]
    assert hits, "lint does not run check_sensitive_content.py"
    assert not hits[0].get("continue-on-error"), "the sensitive-content step must block"


def test_lint_runs_the_scanner() -> None:
    assert_sensitive_step_blocks(_lint_steps())


@pytest.mark.parametrize("mutation", ["observe-only", "removed"])
def test_scanner_reverse_control(mutation: str) -> None:
    steps = _lint_steps()
    for step in steps:
        if "check_sensitive_content.py" in str(step.get("run", "")):
            if mutation == "observe-only":
                step["continue-on-error"] = True
            else:
                step["run"] = "echo skipped"
    with pytest.raises(AssertionError):
        assert_sensitive_step_blocks(steps)


# --- exit codes and redacted output ------------------------------------------------

PHONE = REAL_PHONE  # the hit the redaction tests plant
PENDING_REASON = "pending-publisher-decision: synthetic entry"


def _scan_repo(root: Path, files: dict[str, str], allow_toml: str = "schema = 1\n") -> list[str]:
    """Build a tiny sdist-shaped tree and the allowlist, return the CLI argv for it."""
    _write_with_inventory(root, files)
    allowlist = root.parent / f"{root.name}-allow.toml"
    allowlist.write_text(allow_toml, encoding="utf-8")
    return ["--repo", str(root), "--allowlist", str(allowlist)]


def _pending_entry(value: str) -> str:
    return f'[[allow]]\npath = "*"\nvalue = "{value}"\nreason = "{PENDING_REASON}"\n'


def test_a_clean_tree_exits_zero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    argv = _scan_repo(tmp_path / "r", {"doc.md": "nothing here\n"})
    assert csc.main(argv) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "summary: 0 unregistered, 0 stale, 0 pending"


def test_a_pending_decision_alone_exits_three(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Technically clean but undecided is not a pass: exit 3, and the entry is named."""
    argv = _scan_repo(
        tmp_path / "r",
        {"doc.md": f"write to {REAL_EMAIL}\n"},
        _pending_entry(REAL_EMAIL),
    )
    assert csc.main(argv) == 3
    lines = capsys.readouterr().out.splitlines()
    assert "PENDING  allowlist#1: *" in lines
    assert lines[-1] == "summary: 0 unregistered, 0 stale, 1 pending"


def test_a_violation_beside_a_pending_decision_exits_one_and_reports_both(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = _scan_repo(
        tmp_path / "r",
        {"doc.md": f"write to {REAL_EMAIL} or call {PHONE}\n"},
        _pending_entry(REAL_EMAIL),
    )
    assert csc.main(argv) == 1
    out = capsys.readouterr().out
    assert f"FAIL  {csc.redact_path('doc.md')}:1: phone: <redacted:" in out
    assert "PENDING  allowlist#1: *" in out
    assert out.splitlines()[-1] == "summary: 1 unregistered, 0 stale, 1 pending"
    # The hit's value is never printed, only a digest that identifies it.
    digest = hashlib.sha256(PHONE.encode()).hexdigest()[:8]
    assert f"FAIL  {csc.redact_path('doc.md')}:1: phone: <redacted:{digest}>" in out
    assert PHONE not in out
    assert REAL_EMAIL not in out


def test_a_stale_entry_exits_one_without_printing_its_value(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    argv = _scan_repo(tmp_path / "r", {"doc.md": "clean\n"}, _pending_entry("gone@example.com"))
    assert csc.main(argv) == 1
    out = capsys.readouterr().out
    assert "gone@example.com" not in out
    assert out.splitlines()[-1] == "summary: 0 unregistered, 1 stale, 1 pending"


def test_a_malformed_inventory_exits_one(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "SDIST-INVENTORY.txt").write_bytes(b"this is not an inventory\n")
    assert csc.main(["--repo", str(tmp_path), "--allowlist", str(csc.DEFAULT_ALLOWLIST)]) == 1
    assert "ERROR" in capsys.readouterr().out


def test_a_bad_allowlist_entry_error_does_not_print_its_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    allowlist = tmp_path / "allow.toml"
    allowlist.write_text('schema = 1\n[[allow]]\npath = "*"\nvalue = "secret@example.com"\nreason = ""\n')
    assert csc.main(["--repo", str(tmp_path), "--allowlist", str(allowlist)]) == 1
    assert "secret@example.com" not in capsys.readouterr().out


# --- nothing identifying reaches the output, malformed records never approve ---

CANARY = "leak-canary-7f3a"


def _incomplete(out: str) -> str:
    return out.splitlines()[-1]


def test_a_malformed_inventory_does_not_echo_the_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The inventory error carries a line number and a category, never the rejected line."""
    root = tmp_path / "r"
    root.mkdir()
    (root / "SDIST-INVENTORY.txt").write_bytes(f"{CANARY} {REAL_EMAIL}\n".encode())
    allow = root.parent / "allow.toml"
    allow.write_text("schema = 1\n", encoding="utf-8")
    assert csc.main(["--repo", str(root), "--allowlist", str(allow)]) == 1
    out = capsys.readouterr().out
    assert "line 1" in out
    assert CANARY not in out and REAL_EMAIL not in out


def test_an_input_error_still_lists_pending_entries_and_says_it_did_not_finish(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "r"
    root.mkdir()
    (root / "SDIST-INVENTORY.txt").write_bytes(b"garbage\n")
    allow = root.parent / "allow.toml"
    allow.write_text("schema = 1\n" + _pending_entry(REAL_EMAIL), encoding="utf-8")
    assert csc.main(["--repo", str(root), "--allowlist", str(allow)]) == 1
    out = capsys.readouterr().out
    assert "PENDING  allowlist#1: *" in out
    assert _incomplete(out) == "summary: did not complete (input error), 1 pending"
    assert REAL_EMAIL not in out


def test_a_tree_with_no_file_list_also_says_it_did_not_finish(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    allow = tmp_path / "allow.toml"
    allow.write_text("schema = 1\n", encoding="utf-8")
    assert csc.main(["--repo", str(tmp_path), "--allowlist", str(allow)]) == 1
    assert _incomplete(capsys.readouterr().out) == "summary: did not complete (input error), 0 pending"


def _entry_toml(**fields: str) -> str:
    return "schema = 1\n[[allow]]\n" + "".join(f"{key} = {value}\n" for key, value in fields.items())


@pytest.mark.parametrize(
    "allowlist",
    [
        # The pending marker inside an array: stringified, it would not start with the marker
        # and the entry would read as decided.
        _entry_toml(path='"*"', value=f'"{CANARY}"', reason=f'["{PENDING_REASON}"]'),
        _entry_toml(path='"*"', value=f'"{CANARY}"', reason="7"),
        _entry_toml(path='"*"', value=f'"{CANARY}"', reason='"   "'),
        _entry_toml(path='"*"', value=f'["{CANARY}"]', reason='"r"'),
        _entry_toml(path='""', value=f'"{CANARY}"', reason='"r"'),
        _entry_toml(path="1", value=f'"{CANARY}"', reason='"r"'),
        _entry_toml(path='"*"', reason='"r"'),
        f'schema = 1\n[allow]\npath = "*"\nvalue = "{CANARY}"\nreason = "r"\n',  # a table, not an array
        f'schema = 1\nallow = "{CANARY}"\n',
        "schema = 1\nallow = [1]\n",
    ],
    ids=[
        "reason-array",
        "reason-int",
        "reason-blank",
        "value-array",
        "path-empty",
        "path-int",
        "value-missing",
        "allow-table",
        "allow-string",
        "entry-not-a-table",
    ],
)
def test_a_malformed_allowlist_exits_one_and_names_no_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], allowlist: str
) -> None:
    argv = _scan_repo(tmp_path / "r", {"doc.md": "clean\n"}, allowlist)
    assert csc.main(argv) == 1
    out = capsys.readouterr().out
    assert CANARY not in out
    assert "ERROR allowlist" in out
    assert _incomplete(out) == "summary: did not complete (invalid allowlist), pending unknown"


def test_leading_whitespace_does_not_hide_a_pending_entry(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    allowlist = _entry_toml(path='"*"', value=f'"{REAL_EMAIL}"', reason=f'"  {PENDING_REASON}"')
    argv = _scan_repo(tmp_path / "r", {"doc.md": f"write to {REAL_EMAIL}\n"}, allowlist)
    assert csc.main(argv) == 3
    assert "PENDING  allowlist#1: *" in capsys.readouterr().out


def test_stale_entries_are_described_by_number_and_path_only() -> None:
    allow = [
        {"path": "*", "value": "kept@example.com", "reason": "r"},
        {"path": "docs/gone.md", "value": CANARY, "reason": "r"},
    ]
    assert csc.describe_stale(allow, [allow[1]]) == [f"allowlist#2: {csc.redact_path('docs/gone.md')}"]


def test_a_path_cannot_forge_an_output_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A control character in an allowlist path is shown escaped, not as a line break."""
    allowlist = _entry_toml(
        path='"a\\nsummary: 0 unregistered, 0 stale, 0 pending"', value='"x@example.com"', reason='"r"'
    )
    argv = _scan_repo(tmp_path / "r", {"doc.md": "clean\n"}, allowlist)
    assert csc.main(argv) == 1
    out = capsys.readouterr().out
    # Escaped, so the word may appear inside a line; only one line may *start* with it.
    assert [line for line in out.splitlines() if line.startswith("summary:")] == [out.splitlines()[-1]]
    assert out.splitlines()[-1] == "summary: 0 unregistered, 1 stale, 0 pending"


@pytest.mark.parametrize(
    "text",
    [
        "git clone git@github.com:org/repo.git",
        "remote add up git@gitlab.com:team/sub/repo.git",
        "url = ssh://git@code.host.example/team/repo",
    ],
)
def test_ssh_remote_syntax_is_not_an_address(text: str) -> None:
    assert _values(text) == []


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("contact " + "git@" + "company.cn for access", "git@" + "company.cn"),
        ("write to " + "git@" + "company.cn: thanks", "git@" + "company.cn"),
        ("run ssh -T " + "git@" + "github.com", "git@" + "github.com"),  # a command, not a remote path
        ("mail " + "git@" + "company.cn, thanks", "git@" + "company.cn"),
    ],
)
def test_the_ssh_user_name_alone_does_not_exempt_an_address(text: str, value: str) -> None:
    assert _values(text) == [value]


def test_the_registered_ssh_test_command_is_not_stale_or_a_hit() -> None:
    """The two guides that show ``ssh -T`` against the code host are registered by path."""
    allow = csc.load_allowlist(csc.DEFAULT_ALLOWLIST)
    paths = {a["path"] for a in allow if a.get("value") == "git@" + "github.com"}
    assert paths == {
        "agents/desktop/skills/github-auth/SKILL.md",
        "agents/desktop/skills/github-repo-management/SKILL.md",
    }


# --- paths are redacted too, the SCP form needs a path, any ValueError is an input error ---


def _path_entry_toml(path: str) -> str:
    return _entry_toml(path=f'"{path}"', value='"x@example.com"', reason=f'"{PENDING_REASON}"')


def test_a_stale_entry_with_an_identifier_shaped_path_prints_no_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = f"docs/{REAL_EMAIL}.md"
    argv = _scan_repo(tmp_path / "r", {"doc.md": "clean\n"}, _path_entry_toml(path))
    assert csc.main(argv) == 1
    out = capsys.readouterr().out
    assert REAL_EMAIL not in out
    assert f"FAIL  stale allowlist entry (matches nothing): allowlist#1: {csc.redact_path(path)}" in out
    assert f"PENDING  allowlist#1: {csc.redact_path(path)}" in out


def test_a_top_level_identifier_shaped_directory_is_not_shown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = _scan_repo(tmp_path / "r", {"doc.md": "clean\n"}, _path_entry_toml(f"{REAL_PHONE}/x.md"))
    assert csc.main(argv) == 1
    assert REAL_PHONE not in capsys.readouterr().out


def test_a_hit_in_a_file_with_an_identifier_shaped_path_prints_no_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rel = f"notes/{REAL_EMAIL}.md"
    argv = _scan_repo(tmp_path / "r", {rel: f"call {REAL_PHONE}\n"})
    assert csc.main(argv) == 1
    out = capsys.readouterr().out
    assert REAL_EMAIL not in out and REAL_PHONE not in out
    assert f"FAIL  {csc.redact_path(rel)}:1: phone: <redacted:" in out


def test_a_damaged_inventory_file_in_the_scan_prints_no_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rel = f"notes/{REAL_EMAIL}.md"
    argv = _scan_repo(tmp_path / "r", {rel: "clean\n", "ok.md": "clean\n"})
    (tmp_path / "r" / rel).write_text("edited\n", encoding="utf-8")
    assert csc.main(argv) == 1
    out = capsys.readouterr().out
    assert REAL_EMAIL not in out
    assert "line 1" in out or "line 2" in out
    assert _incomplete(out) == "summary: did not complete (input error), 0 pending"


@pytest.mark.parametrize(
    "text",
    [
        "git clone git@github.com:org/repo.git",
        "remote add o git@host.example.test:~/repo",
        "remote add o git@gitlab.com:./repo.git",
        "remote add o git@gitlab.com:_team/repo",
        "remote add o git@gitlab.com:-dash/repo",
        "url = ssh://git@code.host.example/team/repo",
    ],
)
def test_scp_paths_that_start_like_a_path_are_exempt(text: str) -> None:
    assert _values(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "**" + "git@" + "company.com" + ":**",  # a Markdown label, not a remote
        "**" + "git@" + "company.com" + ":** reach us",
        "`" + "git@" + "company.com" + ":`",
        "(" + "git@" + "company.com" + ":)",
        "git@" + "company.com" + ": call us",
        "git@" + "company.com" + ":",
        "git@" + "company.com" + ":,",
        "git@" + "company.com" + ":;",
        "git@" + "company.com" + ":/",  # a bare slash is not a path
        "git@" + "company.com" + ":-",  # path characters only, no name character
        "git@" + "company.com" + ":../",
        "git@" + "company.com" + ":*",
    ],
)
def test_a_colon_without_a_real_path_does_not_make_an_ssh_remote(text: str) -> None:
    assert _values(text) == ["git@" + "company.com"]


@pytest.mark.parametrize(
    "toml",
    [
        'schema = 1\n[[allow]]\npath = "*"\nvalue = "x@example.com"\nreason = "r"\nn = ' + "9" * 5000 + "\n",
    ],
)
def test_a_toml_value_error_is_an_invalid_input_not_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], toml: str
) -> None:
    """tomllib raises a plain ValueError for an integer past Python's digit limit."""
    argv = _scan_repo(tmp_path / "r", {"doc.md": "clean\n"}, toml)
    assert csc.main(argv) == 1
    out = capsys.readouterr().out
    assert "ERROR allowlist: ValueError" in out
    assert "9" * 20 not in out
    assert _incomplete(out) == "summary: did not complete (invalid allowlist), pending unknown"


# --- the allowlist name, the repo root and I/O errors never reach the output ---


def test_an_unreadable_allowlist_is_reported_by_a_fixed_label_and_exception_type(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / f"{REAL_EMAIL}.toml"
    assert csc.main(["--repo", str(tmp_path), "--allowlist", str(missing)]) == 1
    out = capsys.readouterr().out
    assert REAL_EMAIL not in out and str(tmp_path) not in out
    assert "ERROR allowlist: FileNotFoundError reading the allowlist" in out
    assert _incomplete(out) == "summary: did not complete (invalid allowlist), pending unknown"


def test_a_repo_root_with_an_identifier_shaped_name_is_not_printed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / REAL_EMAIL
    root.mkdir()
    allow = tmp_path / "allow.toml"
    allow.write_text("schema = 1\n", encoding="utf-8")
    assert csc.main(["--repo", str(root), "--allowlist", str(allow)]) == 1
    out = capsys.readouterr().out
    assert REAL_EMAIL not in out and str(tmp_path) not in out
    assert "refusing to guess the file list" in out
    assert "repo root" in out


def test_an_empty_inventory_names_no_root(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / REAL_EMAIL
    root.mkdir()
    (root / "SDIST-INVENTORY.txt").write_bytes(b"")
    allow = tmp_path / "allow.toml"
    allow.write_text("schema = 1\n", encoding="utf-8")
    assert csc.main(["--repo", str(root), "--allowlist", str(allow)]) == 1
    out = capsys.readouterr().out
    assert REAL_EMAIL not in out and str(tmp_path) not in out
    assert "no files to check" in out


def test_an_unreadable_listed_file_is_an_input_error_not_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An OSError while reading a listed file reports its type only, whatever the path says."""
    rel = f"notes/{REAL_EMAIL}.md"
    argv = _scan_repo(tmp_path / "r", {rel: "clean\n"})
    target = tmp_path / "r" / rel
    target.chmod(0)
    try:
        if os.access(target, os.R_OK):
            pytest.skip("file permissions are not enforced here (root, or a platform without chmod)")
        assert csc.main(argv) == 1
    finally:
        target.chmod(0o644)
    out = capsys.readouterr().out
    assert REAL_EMAIL not in out and str(tmp_path) not in out
    assert "PermissionError" in out
    assert _incomplete(out) == "summary: did not complete (input error), 0 pending"


# --- the built SPA: bundles are scanned, two verified false positives are registered by digest ---

SPA = "src/psi_agent/gateway/desktop/spa-v2"
ASSETS = f"{SPA}/dist/assets"
# Synthetic values with the match shape of the two verified false positives: a dotted word
# chain ending in the internal-host suffix, and an address-shaped run inside obfuscated text.
# The real strings are public library code and are verified by scanning a built sdist
# (``scripts/check_sensitive_content.py --repo <unpacked sdist>`` after ``npm run build``);
# the tests below never carry them. Assembled at run time, like the other real-shaped
# values in this file.
BUNDLE_HOST = ".".join(["alpha", "beta", "gamma", "delta", "inter" + "nal"])
BUNDLE_MAIL = "pq" + "@" + "vendorlib.tabledata"
BUNDLE_VALUES = {"internal-host": BUNDLE_HOST, "email": BUNDLE_MAIL}
# A realistic neighbourhood: the hit sits mid-line in a long minified line.
HOST_LINE = f"var r={{keyword:`{BUNDLE_HOST}.is.lock.namespace.new`}};\n"
MAIL_LINE = f"QfobwfgF`lmlnzqfb`kfp`vwwjmddqbujwzojef#{BUNDLE_MAIL}?,wg=\\x0E\\t#qfwvqmpwbgjvntjg\n"


def _shipped_allowlist() -> list[dict[str, str]]:
    return csc.load_allowlist(csc.DEFAULT_ALLOWLIST)


def _synthetic_entries() -> list[dict[str, str]]:
    """The shipped digest entries (glob, kind, reason) with the digest of the synthetic value.

    The shipped digests are of the real strings, which the fixtures do not hold; computing
    the digest here keeps the path glob and kind under test the shipped ones.
    """
    shipped = [a for a in _shipped_allowlist() if "value_sha256" in a]
    return [
        {**entry, "value_sha256": hashlib.sha256(BUNDLE_VALUES[entry["kind"]].encode()).hexdigest()}
        for entry in shipped
    ]


def _synthetic_allowlist_file(path: Path) -> Path:
    """The synthetic digest entries alone as an allowlist file.

    The other shipped entries match files that a small test tree does not have and would
    read as stale there; these two are what the tests are about.
    """
    body = "schema = 1\n" + "".join(
        "[[allow]]\n" + "".join(f"{key} = {json.dumps(value, ensure_ascii=False)}\n" for key, value in entry.items())
        for entry in _synthetic_entries()
    )
    path.write_text(body, encoding="utf-8")
    return path


def test_the_synthetic_fixtures_have_the_match_shape() -> None:
    """Control for everything below: the scanner reports them, so a suppression is what hides them."""
    assert [(h.kind, h.value) for h in csc.scan_text("a.js", HOST_LINE)] == [("internal-host", BUNDLE_HOST)]
    assert [(h.kind, h.value) for h in csc.scan_text("a.mjs", MAIL_LINE)] == [("email", BUNDLE_MAIL)]


def test_the_matching_false_positives_in_a_built_bundle_are_suppressed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "r"
    files = {
        "README.md": "clean\n",
        f"{ASSETS}/index-AbC123.js": HOST_LINE,
        f"{ASSETS}/pdf.worker-Xy9_zQ.mjs": MAIL_LINE,
    }
    _write_with_inventory(root, files)
    # Hash-agnostic: the entries must also cover the next build's file names.
    allowlist = _synthetic_allowlist_file(tmp_path / "allow.toml")
    assert csc.main(["--repo", str(root), "--allowlist", str(allowlist)]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[-1] == "summary: 0 unregistered, 0 stale, 0 pending"
    assert BUNDLE_HOST not in out and BUNDLE_MAIL not in out


def test_an_unrelated_identifier_in_the_same_bundle_still_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The bundle is scanned: a value folded in by the minifier is reported next to the suppressed ones."""
    planted = f"{HOST_LINE}var m=`{REAL_EMAIL}`,h=`{INTERNAL_HOST}`;\n"
    root = tmp_path / "r"
    _write_with_inventory(root, {f"{ASSETS}/index-AbC123.js": planted, f"{ASSETS}/pdf.worker-Xy9_zQ.mjs": MAIL_LINE})
    hits, stale = csc.scan_repo(root, _synthetic_entries())
    assert sorted((h.path, h.kind, h.value) for h in hits) == sorted(
        [
            (f"{ASSETS}/index-AbC123.js", "email", REAL_EMAIL),
            (f"{ASSETS}/index-AbC123.js", "internal-host", INTERNAL_HOST),
        ]
    )
    assert stale == []
    assert csc.main(["--repo", str(root), "--allowlist", str(_synthetic_allowlist_file(tmp_path / "allow.toml"))]) == 1
    assert REAL_EMAIL not in capsys.readouterr().out


def test_a_different_value_of_the_registered_kind_in_the_bundle_still_fails() -> None:
    """The digest is of the value: another address in the file where the registered one lives is a hit."""
    allow = _synthetic_entries()
    hits = csc.scan_text(f"{ASSETS}/pdf.worker-Xy9_zQ.mjs", MAIL_LINE + f"x=`{REAL_EMAIL}`\n")
    assert [h.value for h in hits if not csc._allowed(h, allow)] == [REAL_EMAIL]


@pytest.mark.parametrize(
    "rel",
    [
        f"{SPA}/src/App.js",  # the SPA's own source
        f"{SPA}/public/vendor.js",  # a tracked script, not a built one
        f"{ASSETS}/nested/chunk-1.js",  # the glob is one directory deep
        "other/dist/assets/index-AbC123.js",  # same shape, different directory
        f"{SPA}-copy/dist/assets/index-AbC123.js",  # a sibling that only starts with the same name
        "docs/notes.md",
    ],
)
def test_the_same_false_positive_text_outside_a_bundle_path_still_fails(rel: str) -> None:
    allow = _synthetic_entries()
    for line, kind in ((HOST_LINE, "internal-host"), (MAIL_LINE, "email")):
        hits = [h for h in csc.scan_text(rel, line) if not csc._allowed(h, allow)]
        assert [(h.kind, h.value) for h in hits] == [(kind, BUNDLE_VALUES[kind])]


def test_a_digest_entry_is_bound_to_its_kind_and_value() -> None:
    """Each entry covers its own hit and not the other's: kind and digest both have to agree.

    Reverse control for the digest form: the email entry is pointed at the host hit's file
    and value, the host entry at the email hit's, and neither lets it through.
    """
    by_kind = {a["kind"]: a for a in _synthetic_entries()}
    host = csc.scan_text(f"{ASSETS}/a.js", HOST_LINE)[0]
    mail = csc.scan_text(f"{ASSETS}/a.mjs", MAIL_LINE)[0]
    assert csc._entry_allows(by_kind["internal-host"], host) and csc._entry_allows(by_kind["email"], mail)
    assert not csc._entry_allows(by_kind["email"], host) and not csc._entry_allows(by_kind["internal-host"], mail)
    # Right value and path, wrong kind: still a hit.
    assert not csc._entry_allows(by_kind["email"], csc.Hit(host.path, host.line, "email", host.value))
    # Right kind and path, another value: still a hit.
    assert not csc._entry_allows(by_kind["email"], csc.Hit(mail.path, mail.line, "email", REAL_EMAIL))


def test_digest_entries_are_not_stale_in_a_tree_without_the_bundles(tmp_path: Path) -> None:
    """A checkout and a sdist built without the SPA have no ``dist/``: the entries match nothing and that is fine."""
    _write_with_inventory(tmp_path, {"README.md": "clean\n", f"{SPA}/src/App.js": "var a=1;\n"})
    assert csc.scan_repo(tmp_path, _synthetic_entries()) == ([], [])


def test_a_digest_entry_goes_stale_once_its_bundle_no_longer_has_the_text(tmp_path: Path) -> None:
    """Reverse control: with the bundles present, an entry that matches nothing fails the run (a library upgrade)."""
    _write_with_inventory(
        tmp_path, {f"{ASSETS}/index-AbC123.js": "var a=1;\n", f"{ASSETS}/pdf.worker-Xy9_zQ.mjs": "var b=2;\n"}
    )
    hits, stale = csc.scan_repo(tmp_path, _synthetic_entries())
    assert hits == []
    assert sorted(a["kind"] for a in stale) == ["email", "internal-host"]


def test_a_digest_entry_goes_stale_in_a_release_tree_that_has_no_file_for_its_glob(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The bundle an entry covers was dropped: the entry matches no file, and a release tree must say so.

    Release-shaped: built assets exist (a ``.js`` bundle holding the host-shaped text, a stylesheet,
    ``index.html``) and there is no ``.mjs`` bundle at all. The host entry is used; the email entry
    matches nothing and is stale, so the run fails instead of carrying an exemption nobody uses.
    """
    root = tmp_path / "r"
    _write_with_inventory(
        root,
        {
            "README.md": "clean\n",
            f"{SPA}/dist/index.html": "<!doctype html>\n",
            f"{ASSETS}/index-AbC123.js": HOST_LINE,
            f"{ASSETS}/index-AbC123.css": "a{color:red}\n",
        },
    )
    hits, stale = csc.scan_repo(root, _synthetic_entries())
    assert hits == []
    assert [(a["kind"], a["path"]) for a in stale] == [("email", f"{ASSETS}/*.mjs")]
    allowlist = _synthetic_allowlist_file(tmp_path / "allow.toml")
    assert csc.main(["--repo", str(root), "--allowlist", str(allowlist)]) == 1
    out = capsys.readouterr().out
    assert "FAIL  stale allowlist entry (matches nothing): allowlist#2:" in out
    assert out.splitlines()[-1] == "summary: 0 unregistered, 1 stale, 0 pending"


@pytest.mark.parametrize(
    "toml",
    [
        # both forms at once
        _entry_toml(
            path='"*.js"', value='"x@example.com"', value_sha256='"' + "0" * 64 + '"', kind='"email"', reason='"r"'
        ),
        # digest without a kind
        _entry_toml(path='"*.js"', value_sha256='"' + "0" * 64 + '"', reason='"r"'),
        # not a lowercase hex sha256
        _entry_toml(path='"*.js"', value_sha256='"' + "A" * 64 + '"', kind='"email"', reason='"r"'),
        _entry_toml(path='"*.js"', value_sha256='"abc"', kind='"email"', reason='"r"'),
        # a digest entry with no reason is no approval
        _entry_toml(path='"*.js"', value_sha256='"' + "0" * 64 + '"', kind='"email"', reason='""'),
    ],
    ids=["both-forms", "no-kind", "uppercase-hex", "short-digest", "no-reason"],
)
def test_a_malformed_digest_entry_is_an_invalid_allowlist(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], toml: str
) -> None:
    argv = _scan_repo(tmp_path / "r", {"doc.md": "clean\n"}, toml)
    assert csc.main(argv) == 1
    out = capsys.readouterr().out
    assert "ERROR allowlist" in out
    assert _incomplete(out) == "summary: did not complete (invalid allowlist), pending unknown"


def test_the_shipped_digest_entries_are_two_globs_by_kind_with_the_reason_and_no_value() -> None:
    """Shape only. That the digests are those of the real bundle strings is checked by scanning
    a built sdist with ``scripts/check_sensitive_content.py``, not by a fixture that would have to hold the strings."""
    entries = [a for a in _shipped_allowlist() if "value_sha256" in a]
    assert sorted((a["kind"], a["path"]) for a in entries) == [
        ("email", f"{ASSETS}/*.mjs"),
        ("internal-host", f"{ASSETS}/*.js"),
    ]
    for entry in entries:
        assert "value" not in entry
        assert "minified third-party library code (highlight.js / pdf.js), not an identifier" in entry["reason"]
