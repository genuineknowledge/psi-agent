"""saving_login: platform authorization layer for savings scenarios (login state, one-time consent, revocable).

First link of the "agent reads the user's account" flow: check login state, open the login page if
needed, let the user log in, then resume. This tool only tracks login state. It does not drive the
browser (`browser_*`) or read pages.

Two data surfaces:

- Platform definitions: `<agent>/platforms/<key>.yaml`, shipped with the package. Add a platform by
  adding a file.
- Authorization records: `{appdata}/saving/platforms.json`, runtime state per machine and user.

`report` judges a URL against the platform definition, and the result carries `basis`:

- Landing on `login_hosts` -> `logged_out`. Reliable.
- Reaching the `gate` page -> `logged_in`. Correct only if `gate` really requires login; the
  config carries `verified_at` for that reason.
- Anything else -> `unknown`. Never guess.

Records never expire automatically (one consent covers later visits). Every lookup returns
`checked_at` / `age_days` / `stale`; staleness is advisory only. `forget` revokes.
"""

from __future__ import annotations

import json
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any

import anyio
import yaml
from loguru import logger

from psi_agent.appdata import resolve_appdata_root

_PLATFORMS_DIRNAME = "platforms"
_RECORD_PARTS = ("saving", "platforms.json")
_RECORD_VERSION = 1

# Past this many days the record is only flagged stale; its status is unchanged.
_STALE_AFTER_DAYS = 7

_ACTIONS = ("list", "status", "report", "confirm", "blocked", "forget")

# Canonical user-facing message when a platform demands human verification or rate-limits.
RATE_LIMIT_MESSAGE = (
    "这个平台要求人工验证了(可能是访问过于频繁, 也可能是它识别到了自动访问)。"
    "为了不让你的账号有风险, 我没有继续尝试, 也不会自动重试。你可以: "
    "① 在弹出的浏览器里手动完成验证, 然后回复「继续」, 我再接着读; "
    "② 或者直接发我一张券页/结算页的截图, 我用截图继续, 不再走浏览器。"
)

# Registry cache keyed by (path, mtime_ns, size) of every platform file.
_registry_cache: tuple[tuple[tuple[str, int, int], ...], dict[str, dict[str, Any]]] | None = None


def _platforms_dir() -> Path:
    """``<agent>/platforms``, next to ``_fact_cards``: the package that contains this file."""
    return Path(__file__).resolve().parents[1] / _PLATFORMS_DIRNAME


async def _load_platforms() -> dict[str, dict[str, Any]]:
    """Load all platform definitions; the cache is invalidated on (path, mtime, size) changes."""
    global _registry_cache
    directory = _platforms_dir()
    entries: list[tuple[Path, Any]] = []
    try:
        async for path in anyio.Path(str(directory)).glob("*.yaml"):
            real = Path(str(path))
            try:
                stat = await anyio.Path(str(real)).stat()
            except OSError:
                continue
            entries.append((real, stat))
    except OSError:
        entries = []

    signature = tuple(sorted((str(p), s.st_mtime_ns, s.st_size) for p, s in entries))
    if _registry_cache is not None and _registry_cache[0] == signature:
        return _registry_cache[1]

    registry: dict[str, dict[str, Any]] = {}
    for path, _stat in entries:
        try:
            data = yaml.safe_load(await anyio.Path(str(path)).read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            logger.warning(f"Skipping platform definition {path}: {exc!r}")
            continue
        if not isinstance(data, dict):
            logger.warning(f"Skipping platform definition {path}: 顶层不是 mapping")
            continue
        key = str(data.get("key") or path.stem).strip()
        if not key:
            logger.warning(f"Skipping platform definition {path}: 缺 key")
            continue
        registry[key] = data
        logger.debug(f"Platform definition loaded: {key} <- {path.name}")
    _registry_cache = (signature, registry)
    return registry


def _resolve_platform(registry: dict[str, dict[str, Any]], token: str) -> str | None:
    """Normalize a caller-supplied name (``jd`` / ``京东`` / ``JD``) to the registry key."""
    text = (token or "").strip()
    if not text:
        return None
    lowered = text.lower()
    if lowered in registry:
        return lowered
    if text in registry:
        return text
    for key, definition in registry.items():
        if str(definition.get("name") or "").strip() == text:
            return key
    return None


async def _record_path() -> anyio.Path:
    root = await resolve_appdata_root()
    path = anyio.Path(root)
    for part in _RECORD_PARTS[:-1]:
        path = path / part
    return path / _RECORD_PARTS[-1]


async def _read_record(path: anyio.Path) -> dict[str, Any]:
    """Read the authorization records. A missing or corrupt file counts as empty (the user is asked again)."""
    try:
        data = json.loads(await path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": _RECORD_VERSION, "platforms": {}}
    if not isinstance(data, dict) or not isinstance(data.get("platforms"), dict):
        return {"version": _RECORD_VERSION, "platforms": {}}
    return data


async def _write_record(path: anyio.Path, record: dict[str, Any]) -> None:
    """Atomic write via tmp file and rename, so a crash cannot leave partial JSON."""
    await path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f"{path.name}.tmp"
    await tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if await path.exists():
        await path.unlink()
    await tmp.rename(path)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _age_days(checked_at: Any) -> float | None:
    if not isinstance(checked_at, str) or not checked_at.strip():
        return None
    try:
        moment = datetime.fromisoformat(checked_at)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.astimezone()
    return round((datetime.now().astimezone() - moment).total_seconds() / 86400, 2)


def _judge(url: str, definition: dict[str, Any]) -> tuple[str, str]:
    """Judge ``(status, basis)`` from the platform definition. Unknown when unsure; never guess.

    Subdomains match ``login_hosts`` (``x.passport.jd.com`` is treated like ``passport.jd.com``).
    """
    text = (url or "").strip()
    if not text:
        return "unknown", "no_url"
    if "://" not in text:
        text = "https://" + text
    try:
        parsed = urllib.parse.urlparse(text)
    except ValueError:
        return "unknown", "unparsable_url"
    host = (parsed.hostname or "").lower()
    if not host:
        return "unknown", "no_host"

    login_hosts = [str(h).strip().lower() for h in definition.get("login_hosts") or [] if str(h).strip()]
    if any(host == h or host.endswith("." + h) for h in login_hosts):
        return "logged_out", "landed_on_login_host"

    gate = str(definition.get("gate") or "").strip()
    if gate:
        gate_parsed = urllib.parse.urlparse(gate)
        if (gate_parsed.hostname or "").lower() == host:
            # Compare paths too: a dead gate that returns 404 has a different path and must not count as success.
            if parsed.path.rstrip("/") == (gate_parsed.path or "").rstrip("/"):
                return "logged_in", "reached_gate"
            return "unknown", "gate_host_but_other_path"
    return "unknown", "unrecognized_url"


def _fail(reason: str, **extra: Any) -> str:
    payload: dict[str, Any] = {"ok": False, "reason": reason}
    payload.update(extra)
    return json.dumps(payload, ensure_ascii=False)


async def saving_login(
    platform: str = "",
    action: str = "status",
    url: str = "",
    return_json: bool = True,
) -> str:
    """Platform authorization for savings scenarios: check, report, confirm, block, list, revoke.

    platform: Platform key (jd) or name (京东). Empty with action=list lists all platforms.
    action: list / status / report / confirm / blocked / forget.
    url: Only for action=report. The browser's current address-bar URL, not the one you want to open.

    Actions:
    - list    -> every platform with its authorization status
    - status  -> status of one platform, read from records only (no probing). Returns the gate URL to open for login.
    - report  -> report the browser's current URL; it is judged against the platform definition and recorded
    - confirm -> the user explicitly confirms being logged in when no URL is available
    - blocked -> call when the browser shows a captcha, human check, or rate limit. Returns a canonical message
                 with a screenshot fallback and tells you to stop. Do not retry or try another entry point.
    - forget  -> revoke authorization (delete the record)

    Judgment is conservative: login host -> logged_out; gate page -> logged_in; anything else -> unknown.
    Records do not expire, but results include checked_at / stale.

    Risk-control detection is up to you, since you see the page; the tool does not guess page features.

    中文关键词: 登录, 授权, 平台登录, 京东登录, 淘宝登录
    """
    action_key = (action or "status").strip().lower()
    if action_key not in _ACTIONS:
        return _fail(f"未知 action: {action!r}", supported=list(_ACTIONS))

    registry = await _load_platforms()
    if not registry:
        return _fail(f"没有平台定义; 往 {_platforms_dir()} 放 <key>.yaml 即可加平台")

    path = await _record_path()
    record = await _read_record(path)
    stored: dict[str, Any] = record["platforms"]

    if action_key == "list":
        rows = []
        for key, definition in sorted(registry.items()):
            raw_entry = stored.get(key)
            entry: dict[str, Any] = raw_entry if isinstance(raw_entry, dict) else {}
            age = _age_days(entry.get("checked_at"))
            rows.append(
                {
                    "key": key,
                    "name": definition.get("name") or key,
                    "status": entry.get("status") or "unknown",
                    "checked_at": entry.get("checked_at"),
                    "age_days": age,
                    "stale": bool(age is not None and age > _STALE_AFTER_DAYS),
                }
            )
        payload = {"ok": True, "action": "list", "platforms": rows, "record_path": str(path)}
        return json.dumps(payload, ensure_ascii=False) if return_json else str(payload)

    key = _resolve_platform(registry, platform)
    if key is None:
        known = sorted(f"{k}({v.get('name') or k})" for k, v in registry.items())
        return _fail(f"未知平台: {platform!r}", known=known)
    definition = registry[key]
    raw_entry = stored.get(key)
    entry: dict[str, Any] = raw_entry if isinstance(raw_entry, dict) else {}

    if action_key == "forget":
        stored.pop(key, None)
        record["version"] = _RECORD_VERSION
        await _write_record(path, record)
        logger.info(f"Saving platform authorization revoked: {key}")
        payload = {
            "ok": True,
            "action": "forget",
            "platform": {"key": key, "name": definition.get("name") or key},
            "status": "unknown",
            "note": "已撤销。下次要读这个平台的账户页时会重新询问。",
        }
        return json.dumps(payload, ensure_ascii=False) if return_json else str(payload)

    if action_key == "report":
        status, basis = _judge(url, definition)
        if status == "unknown":
            # Do not write a record when the result is unknown, so one unrecognized URL cannot fix a status.
            payload = {
                "ok": True,
                "action": "report",
                "platform": {"key": key, "name": definition.get("name") or key},
                "status": "unknown",
                "basis": basis,
                "url": url,
                "note": (
                    "这个地址认不出登录态(既没落到登录域, 也不是 gate 页)。"
                    "请打开 gate 地址后, 把**地址栏**的地址再报一次; 或让用户确认后走 confirm。"
                ),
                "gate": definition.get("gate") or definition.get("home") or "",
            }
            return json.dumps(payload, ensure_ascii=False) if return_json else str(payload)
        entry = {"status": status, "source": f"report:{basis}", "checked_at": _now_iso()}
        stored[key] = entry
        record["version"] = _RECORD_VERSION
        await _write_record(path, record)
        logger.info(f"Saving platform login state recorded: {key}={status} (basis={basis})")
        payload = {
            "ok": True,
            "action": "report",
            "platform": {"key": key, "name": definition.get("name") or key},
            "status": status,
            "basis": basis,
            "checked_at": entry["checked_at"],
            "stale": False,
        }
        return json.dumps(payload, ensure_ascii=False) if return_json else str(payload)

    if action_key == "confirm":
        entry = {"status": "logged_in", "source": "user-confirmed", "checked_at": _now_iso()}
        stored[key] = entry
        record["version"] = _RECORD_VERSION
        await _write_record(path, record)
        logger.info(f"Saving platform login state confirmed by user: {key}")
        payload = {
            "ok": True,
            "action": "confirm",
            "platform": {"key": key, "name": definition.get("name") or key},
            "status": "logged_in",
            "basis": "user-confirmed",
            "checked_at": entry["checked_at"],
            "stale": False,
        }
        return json.dumps(payload, ensure_ascii=False) if return_json else str(payload)

    if action_key == "blocked":
        # Detection is left to the model, which sees the page. Guessing page features per platform
        # produces false positives that stop the agent needlessly.
        entry = {"status": "blocked", "source": "model-observed", "checked_at": _now_iso()}
        stored[key] = entry
        record["version"] = _RECORD_VERSION
        await _write_record(path, record)
        logger.info(f"Saving platform reported blocked: {key}")
        payload = {
            "ok": True,
            "action": "blocked",
            "platform": {"key": key, "name": definition.get("name") or key},
            "status": "blocked",
            "checked_at": entry["checked_at"],
            "message": RATE_LIMIT_MESSAGE,
            "note": (
                "**停下, 不要自动重试, 不要换个入口再试。** 把 message 原样告诉用户, 然后等他的选择。"
                "用户手动过了验证或改用截图之后, 正常流程会覆盖这条记录 —— 它不是锁。"
            ),
        }
        return json.dumps(payload, ensure_ascii=False) if return_json else str(payload)

    checked_at = entry.get("checked_at")
    age = _age_days(checked_at)
    stale = bool(age is not None and age > _STALE_AFTER_DAYS)
    status = entry.get("status") or "unknown"
    if status == "blocked":
        # The last record was a platform block: repeat the no-retry instruction across calls.
        note = (
            "上次访问这个平台时它要求人工验证。**不要自动重试, 也不要换个入口再试。** "
            "请把 rate_limit_message 告诉用户并等他的选择; 用户处理完后正常流程会覆盖这条记录。"
        )
    elif stale:
        note = "记录较旧, 建议重新核实(打开 gate 地址后把地址栏的地址用 report 报回来)。"
    else:
        note = (
            "状态来自记录, 未重新探测。要读账户页就打开 gate 地址; 若发现要登录, "
            "说明记录已过时, 请让用户登录后用 report/confirm 更新。"
        )
    payload = {
        "ok": True,
        "action": "status",
        "platform": {"key": key, "name": definition.get("name") or key},
        "status": status,
        "source": entry.get("source"),
        "checked_at": checked_at,
        "age_days": age,
        "stale": stale,
        "rate_limit_message": RATE_LIMIT_MESSAGE if status == "blocked" else "",
        "gate": definition.get("gate") or definition.get("home") or "",
        "login_hosts": list(definition.get("login_hosts") or []),
        "platform_verified_at": definition.get("verified_at"),
        "note": note,
    }
    return json.dumps(payload, ensure_ascii=False) if return_json else str(payload)
