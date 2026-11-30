"""Regression criteria for `saving_login`, the platform authorisation layer.

In order of importance:

1. Uncertain results write no record. `report` accepts only two trusted signals (landed on the login domain, or
   reached the gate page itself); everything else is `unknown` and never writes a record. A URL that cannot be
   recognised must not harden into a conclusion, the same discipline as "`MISSING` must never be silently filled
   as `false`" in the facts contract.
2. One authorisation covers later calls: after a record is written, `status` returns directly without asking
   again; records never expire automatically, an old one only gets a `stale` hint without changing the status;
   only `forget` revokes.
3. Data facets: platform definitions are shipped content (`platforms/*.yaml`); authorisation records are runtime
   state (`{appdata}/saving/platforms.json`). Tests point AppData at a tmp directory so the real memory area is
   untouched.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

# At runtime a sibling conftest puts the tools directory on sys.path (bare-name imports); ty does not see
# that insertion and resolves by package path. Same pattern as test_fusion_memory_tools.py.
if TYPE_CHECKING:
    from agents.desktop.tools import saving_login as _saving_login
else:
    import saving_login as _saving_login

WORKSPACE_ROOT = Path(__file__).resolve().parents[3] / "agents" / "desktop"


@pytest.fixture(autouse=True)
def isolated_appdata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the memory area at tmp; authorisation records must never land in a developer's real AppData."""
    monkeypatch.setenv("PSI_APPDATA", str(tmp_path / "appdata"))
    return tmp_path / "appdata"


def _record_file(appdata: Path) -> Path:
    return appdata / "saving" / "platforms.json"


async def _call(**kwargs: Any) -> dict[str, Any]:
    return json.loads(await _saving_login.saving_login(**kwargs))


# --------------------------------------------------------------------------- #
# Platform definitions (shipped content)
# --------------------------------------------------------------------------- #


def test_platform_definitions_ship_as_data() -> None:
    """Adding a platform means adding a yaml, not changing code."""
    files = sorted(p.name for p in (WORKSPACE_ROOT / "platforms").glob("*.yaml"))
    assert files == ["jd.yaml", "taobao.yaml"]


@pytest.mark.parametrize("key", ["jd", "taobao"])
def test_every_platform_declares_what_the_tools_need(key: str) -> None:
    data = yaml.safe_load((WORKSPACE_ROOT / "platforms" / f"{key}.yaml").read_text(encoding="utf-8"))
    assert data["key"] == key
    assert data["name"]
    assert data["gate"], "缺 gate 就没法打开登录页, 也没法判「到达了 gate 页」"
    assert data["login_hosts"], "缺 login_hosts 就没有可信的「未登录」判据"
    assert data["verified_at"], "平台会改域名/改登录流程, 配置必须带核验日期"


# --------------------------------------------------------------------------- #
# Judgment: the core is "say so when unsure"
# --------------------------------------------------------------------------- #


async def test_landing_on_a_login_host_means_logged_out() -> None:
    payload = await _call(platform="jd", action="report", url="https://passport.jd.com/new/login.aspx")
    assert payload["status"] == "logged_out"
    assert payload["basis"] == "landed_on_login_host"


async def test_login_host_matches_subdomains() -> None:
    payload = await _call(platform="taobao", action="report", url="https://x.login.taobao.com/foo")
    assert payload["status"] == "logged_out"


async def test_reaching_the_gate_page_means_logged_in() -> None:
    payload = await _call(platform="jd", action="report", url="https://order.jd.com/center/list.action")
    assert payload["status"] == "logged_in"
    assert payload["basis"] == "reached_gate"


async def test_gate_host_with_a_different_path_is_not_logged_in() -> None:
    """An expired gate returns 404 with the same host but a different path; that is not a successful login."""
    payload = await _call(platform="jd", action="report", url="https://order.jd.com/some/error")
    assert payload["status"] == "unknown"
    assert payload["basis"] == "gate_host_but_other_path"


@pytest.mark.parametrize(
    ("url", "basis"),
    [
        ("https://www.jd.com/", "unrecognized_url"),
        ("", "no_url"),
        ("https:///nohost", "no_host"),
    ],
)
async def test_unrecognized_urls_stay_unknown(url: str, basis: str) -> None:
    payload = await _call(platform="jd", action="report", url=url)
    assert payload["status"] == "unknown"
    assert payload["basis"] == basis


async def test_unknown_verdict_does_not_get_written(isolated_appdata: Path) -> None:
    """Most important: unrecognised means no record; do not harden "unknown" into a conclusion."""
    await _call(platform="jd", action="report", url="https://www.jd.com/")
    assert not _record_file(isolated_appdata).exists()

    # and later status is still "never checked", not "not logged in"
    assert (await _call(platform="jd", action="status"))["status"] == "unknown"


async def test_unknown_verdict_tells_the_caller_what_to_do() -> None:
    payload = await _call(platform="jd", action="report", url="https://www.jd.com/")
    assert payload["ok"] is True
    assert payload["gate"]  # returns the address that should be opened
    assert "地址栏" in payload["note"]


# --------------------------------------------------------------------------- #
# One authorisation covers later calls
# --------------------------------------------------------------------------- #


async def test_record_persists_and_status_reads_it_back(isolated_appdata: Path) -> None:
    await _call(platform="京东", action="report", url="https://order.jd.com/center/list.action")

    payload = await _call(platform="jd", action="status")
    assert payload["status"] == "logged_in"
    assert payload["stale"] is False
    assert payload["checked_at"]
    assert _record_file(isolated_appdata).is_file()


async def test_platform_can_be_named_by_key_or_chinese_name() -> None:
    for token in ("jd", "京东", "JD"):
        payload = await _call(platform=token, action="status")
        assert payload["platform"]["key"] == "jd", token


async def test_user_confirmation_records_without_a_url() -> None:
    payload = await _call(platform="taobao", action="confirm")
    assert payload["status"] == "logged_in"
    assert payload["basis"] == "user-confirmed"
    assert (await _call(platform="taobao", action="status"))["status"] == "logged_in"


async def test_status_does_not_re_probe(isolated_appdata: Path) -> None:
    """`status` only reads the record, honouring "one authorisation covers later calls": no asking or probing each
    time."""
    await _call(platform="jd", action="report", url="https://order.jd.com/center/list.action")
    before = _record_file(isolated_appdata).read_text(encoding="utf-8")

    await _call(platform="jd", action="status")
    await _call(platform="jd", action="status")
    assert _record_file(isolated_appdata).read_text(encoding="utf-8") == before


async def test_old_record_is_flagged_stale_but_keeps_its_status(isolated_appdata: Path) -> None:
    """An old record only gets a hint and does not expire automatically; time must not quietly overturn an
    authorisation."""
    path = _record_file(isolated_appdata)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "platforms": {"jd": {"status": "logged_in", "source": "x", "checked_at": "2020-01-01T00:00:00+08:00"}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    payload = await _call(platform="jd", action="status")
    assert payload["status"] == "logged_in"  # status unchanged
    assert payload["stale"] is True
    assert payload["age_days"] > 7
    assert "重新核实" in payload["note"]


async def test_forget_revokes_and_returns_to_unknown(isolated_appdata: Path) -> None:
    await _call(platform="jd", action="confirm")
    assert (await _call(platform="jd", action="status"))["status"] == "logged_in"

    payload = await _call(platform="jd", action="forget")
    assert payload["status"] == "unknown"
    assert (await _call(platform="jd", action="status"))["status"] == "unknown"
    # Revoking affects only that platform
    assert _record_file(isolated_appdata).is_file()
    assert json.loads(_record_file(isolated_appdata).read_text(encoding="utf-8"))["platforms"] == {}


async def test_list_shows_every_platform_so_the_user_can_see_and_revoke() -> None:
    await _call(platform="jd", action="confirm")

    payload = await _call(action="list")
    rows = {row["key"]: row for row in payload["platforms"]}
    assert set(rows) == {"jd", "taobao"}
    assert rows["jd"]["status"] == "logged_in"
    assert rows["jd"]["name"] == "京东"
    assert rows["taobao"]["status"] == "unknown"


# --------------------------------------------------------------------------- #
# Risk control: detection is the model's job, the canonical response is the tool's
# --------------------------------------------------------------------------- #


async def test_blocked_records_the_state_and_returns_the_canonical_message() -> None:
    """When the model sees a captcha page it calls blocked, gets a fixed message, and is told to stop."""
    payload = await _call(platform="jd", action="blocked")
    assert payload["status"] == "blocked"
    assert payload["message"]
    assert "不要自动重试" in payload["note"]


async def test_blocked_message_offers_both_ways_out() -> None:
    """The message must give both exits: pass the check manually, and **fall back to screenshots**."""
    message = (await _call(platform="jd", action="blocked"))["message"]
    assert "继续" in message  # 1) reply `继续` after passing the check manually
    assert "截图" in message  # 2) fall back to screenshots
    assert "不会自动重试" in message


async def test_blocked_survives_into_status_so_the_next_call_does_not_retry() -> None:
    """The half that persists across calls: the next status sees blocked and knows not to retry."""
    await _call(platform="jd", action="blocked")

    payload = await _call(platform="jd", action="status")
    assert payload["status"] == "blocked"
    assert payload["rate_limit_message"]  # the message is given again
    assert "不要自动重试" in payload["note"]
    assert "换个入口" in payload["note"]


async def test_blocked_is_not_a_lock() -> None:
    """Deliberately not a lock: after the user passes the check manually, the normal flow overrides it without asking
    again."""
    await _call(platform="jd", action="blocked")

    await _call(platform="jd", action="report", url="https://order.jd.com/center/list.action")
    assert (await _call(platform="jd", action="status"))["status"] == "logged_in"

    await _call(platform="jd", action="blocked")
    await _call(platform="jd", action="confirm")
    assert (await _call(platform="jd", action="status"))["status"] == "logged_in"


async def test_blocked_shows_up_in_the_list() -> None:
    await _call(platform="jd", action="blocked")
    rows = {row["key"]: row for row in (await _call(action="list"))["platforms"]}
    assert rows["jd"]["status"] == "blocked"
    assert rows["taobao"]["status"] == "unknown"


async def test_only_a_blocked_record_repeats_the_message() -> None:
    """`rate_limit_message` appears only when blocked; otherwise an unrelated message would be added every turn."""
    await _call(platform="jd", action="confirm")
    payload = await _call(platform="jd", action="status")
    assert payload["status"] == "logged_in"
    assert payload["rate_limit_message"] == ""


# --------------------------------------------------------------------------- #
# Fault tolerance and error codes
# --------------------------------------------------------------------------- #


async def test_corrupt_record_reads_as_empty_instead_of_crashing(isolated_appdata: Path) -> None:
    """A lost record only makes the user get asked again, which is recoverable; raising would block the whole chain."""
    path = _record_file(isolated_appdata)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")

    payload = await _call(platform="jd", action="status")
    assert payload["ok"] is True
    assert payload["status"] == "unknown"


@pytest.mark.parametrize(
    ("kwargs", "needle"),
    [
        ({"action": "explode"}, "未知 action"),
        ({"platform": "拼多多", "action": "status"}, "未知平台"),
    ],
)
async def test_bad_input_returns_a_stable_error(kwargs: dict[str, Any], needle: str) -> None:
    payload = await _call(**kwargs)
    assert payload["ok"] is False
    assert needle in payload["reason"]


async def test_unknown_platform_lists_what_is_available() -> None:
    payload = await _call(platform="拼多多", action="status")
    assert "jd" in " ".join(payload["known"])
    assert "taobao" in " ".join(payload["known"])
