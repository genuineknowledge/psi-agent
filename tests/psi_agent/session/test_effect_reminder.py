"""The uncertain-effect reminder window is a pure function of the raw history.

The window opens when a user row carries an ``uncertain`` entry in ``turn_effects``
and closes when some later row lists its id in ``receipt_delivered``.  Nothing here
touches the disk or the model: ``pending_reminder`` only reads the rows it is given.
"""

from __future__ import annotations

import re
import time
from typing import Any

from loguru import logger

from psi_agent.session.effect_reminder import (
    ConfirmedEffect,
    PendingEffect,
    Reminder,
    effect_id_of,
    pending_reminder,
)
from psi_agent.session.history_display import (
    RECEIPT_DELIVERED_KEY,
    TURN_EFFECTS_KEY,
    project_history_for_wire,
)
from psi_agent.session.side_effects import MAX_RECEIPT_ITEMS, SideEffectLedger


def _effect(effect_id: str, text: str = "点击页面", tool: str = "browser_click", certainty: str = "uncertain") -> dict:
    return {
        "id": effect_id,
        "tool": tool,
        "kind": "external",
        "category": "external",
        "text": text,
        "certainty": certainty,
        "destination": "",
        "receipt_id": "",
        "count": 1,
    }


def _user(content: str = "x", effects: Any = None, **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {"role": "user", "content": content, **extra}
    if effects is not None:
        row[TURN_EFFECTS_KEY] = effects
    return row


def _assistant(content: str = "ok") -> dict[str, Any]:
    return {"role": "assistant", "content": content}


def test_no_uncertain_effects_means_no_reminder() -> None:
    history = [_user("a"), _assistant(), _user("b", [_effect("e1", certainty="confirmed")]), _assistant()]
    assert pending_reminder(history) is None
    assert pending_reminder([]) is None


def test_uncertain_effect_opens_a_reminder() -> None:
    history = [
        _user(
            "a",
            [
                _effect("e1", text="已确认的写入", tool="write", certainty="confirmed"),
                _effect("e2", text="点击页面", tool="browser_click"),
            ],
        ),
        _assistant(),
    ]
    reminder = pending_reminder(history)
    assert reminder is not None
    assert reminder.listed == (PendingEffect("e2", "browser_click", "external", "点击页面"),)
    assert reminder.remaining == 0
    assert reminder.listed_ids == ("e2",)


def test_delivered_ids_close_only_listed_effects() -> None:
    effects = [_effect(f"e{i}", text=f"动作{i}") for i in range(12)]
    history: list[dict[str, Any]] = [_user("a", effects), _assistant()]
    first = pending_reminder(history)
    assert first is not None
    assert len(first.listed) == MAX_RECEIPT_ITEMS == 10
    assert first.remaining == 2
    assert first.listed_ids == tuple(f"e{i}" for i in range(10))

    history += [_user("b", **{RECEIPT_DELIVERED_KEY: list(first.listed_ids)}), _assistant()]
    second = pending_reminder(history)
    assert second is not None
    assert second.listed_ids == ("e10", "e11")
    assert second.remaining == 0


def test_consecutive_failures_accumulate() -> None:
    history = [
        _user("a", [_effect("e1", text="第一次")]),
        _user("b", [_effect("e2", text="第二次")]),
    ]
    reminder = pending_reminder(history)
    assert reminder is not None
    assert reminder.listed_ids == ("e1", "e2")


def test_legacy_rows_without_ids_get_stable_ids() -> None:
    legacy = {"tool": "browser_click", "text": "点击页面", "certainty": "uncertain"}
    assert effect_id_of(3, 1, legacy) == effect_id_of(3, 1, legacy) == "r3e1"
    assert effect_id_of(3, 1, {**legacy, "id": ""}) == "r3e1"
    assert effect_id_of(3, 1, {**legacy, "id": "abc"}) == "abc"

    history: list[dict[str, Any]] = [_user("a", [legacy]), _assistant()]
    reminder = pending_reminder(history)
    assert reminder is not None
    assert reminder.listed_ids == ("r0e0",)

    history.append(_user("b", **{RECEIPT_DELIVERED_KEY: ["r0e0"]}))
    assert pending_reminder(history) is None


def _warnings_by_row(messages: list[str]) -> dict[int, list[str]]:
    """Group the WARNING lines by the history row they name (``row N``)."""
    grouped: dict[int, list[str]] = {}
    for message in messages:
        match = re.search(r"row (\d+)", message)
        assert match, f"warning does not name its row: {message!r}"
        grouped.setdefault(int(match.group(1)), []).append(message)
    return grouped


def test_malformed_rows_are_skipped() -> None:
    """Each bad field is skipped and warned about *on its own row*; good data survives."""
    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(str(m).strip()), level="WARNING", format="{message}")
    legacy = {"tool": "t", "text": "没有 id 的旧条目", "certainty": "uncertain"}
    try:
        history: list[Any] = [
            _user("a", "x"),  # row 0: turn_effects is not a list
            _user("b", [3, _effect("good", text="合法条目")]),  # row 1: one entry is not a dict
            _user("c", [legacy]),  # row 2: legacy entry, no warning
            _user("d", **{RECEIPT_DELIVERED_KEY: {}}),  # row 3: receipt_delivered is not a list
            _user("e", **{RECEIPT_DELIVERED_KEY: ["r2e0", 7, None]}),  # row 4: mixed list
            _user("f", **{RECEIPT_DELIVERED_KEY: None}),  # row 5: explicit null
            _user("g", None, **{TURN_EFFECTS_KEY: None}),  # row 6: explicit null
            "not even a row",  # row 7
            _user("h", [{**_effect("e8"), "id": 7}]),  # row 8: id of the wrong type, falls back
        ]
        reminder = pending_reminder(history)
    finally:
        logger.remove(sink)

    assert reminder is not None
    # r2e0 was closed by the valid half of row 4's mixed list; the rest still count.
    assert reminder.listed_ids == ("good", "r8e0")
    grouped = _warnings_by_row(messages)
    assert set(grouped) == {0, 1, 3, 4, 5, 6, 7, 8}, f"unexpected rows warned: {sorted(grouped)}"
    assert all(len(lines) == 1 for lines in grouped.values()), grouped
    assert TURN_EFFECTS_KEY in grouped[0][0] and "str" in grouped[0][0]
    assert "entry 0" in grouped[1][0] and "int" in grouped[1][0]
    assert RECEIPT_DELIVERED_KEY in grouped[3][0] and "dict" in grouped[3][0]
    assert RECEIPT_DELIVERED_KEY in grouped[4][0] and "2 invalid" in grouped[4][0]
    assert RECEIPT_DELIVERED_KEY in grouped[5][0] and "NoneType" in grouped[5][0]
    assert TURN_EFFECTS_KEY in grouped[6][0] and "NoneType" in grouped[6][0]
    assert "not a mapping" in grouped[7][0]
    assert "entry 0" in grouped[8][0] and "id" in grouped[8][0]


def test_render_mentions_every_listed_effect_and_the_overflow() -> None:
    listed = (
        PendingEffect("a", "browser_click", "external", "点击页面"),
        PendingEffect("b", "send_message", "message", "发送消息"),
    )
    text = Reminder(listed=listed, remaining=3).render()
    assert text.splitlines()[0] == "[Unconfirmed actions from earlier turns]"
    assert (
        "These actions already ran in earlier turns, but their outcome is unknown and they may have taken effect:"
        in text
    )
    assert "1. 点击页面 (browser_click)" in text
    assert "2. 发送消息 (send_message)" in text
    assert "(3 more not listed)" in text
    assert (
        text.splitlines()[-1] == "Do not redo these actions directly. First tell the user which outcomes are unknown, "
        "and redo one only after the user confirms."
    )

    no_overflow = Reminder(listed=listed, remaining=0).render()
    assert "not listed" not in no_overflow


def test_long_history_is_linear() -> None:
    history: list[dict[str, Any]] = []
    for i in range(10_000):
        history.append(_user(f"q{i}", [_effect(f"e{i}")] if i == 7 else None))
        history.append(_assistant(f"a{i}"))
    assert len(history) == 20_000

    started = time.perf_counter()
    reminder = pending_reminder(history)
    elapsed = time.perf_counter() - started

    assert reminder is not None
    assert reminder.listed_ids == ("e7",)
    assert elapsed < 0.05, f"pending_reminder took {elapsed * 1000:.1f}ms on 20k rows"


def test_effect_ids_are_present_in_payload() -> None:
    ledger = SideEffectLedger()
    assert ledger.record("browser_click", {"url": "https://a.example"}, "clicked")
    assert ledger.record("browser_click", {"url": "https://b.example"}, "clicked")
    payload = ledger.effects_payload()
    assert len(payload) == 2
    ids = [item["id"] for item in payload]
    assert all(isinstance(i, str) and i for i in ids)
    assert ids[0] != ids[1]


def test_receipt_delivered_is_display_only() -> None:
    projected = project_history_for_wire([{"role": "user", "content": "x", RECEIPT_DELIVERED_KEY: ["a"]}])
    assert RECEIPT_DELIVERED_KEY not in projected[0]


def test_confirmed_effects_from_open_turns_are_listed_separately() -> None:
    history = [
        _user(
            "a",
            [
                _effect("c1", text="写入文件 /secret/path.md", tool="write", certainty="confirmed")
                | {"category": "local"},
                _effect("u1", text="点击页面", tool="browser_click"),
            ],
        ),
        _assistant(),
    ]
    reminder = pending_reminder(history)
    assert reminder is not None
    assert reminder.listed_ids == ("u1",)
    assert reminder.confirmed == (ConfirmedEffect("write", "local"),)
    assert reminder.confirmed_remaining == 0

    text = reminder.render()
    unknown_part, confirmed_part = text.split("[Confirmed actions from the same turns]")
    assert "点击页面" in unknown_part and "write" not in unknown_part
    assert "1. write (local, confirmed)" in confirmed_part
    # Summary fields only: the confirmed item's text (a path here) is never forwarded.
    assert "/secret/path.md" not in text


def test_confirmed_section_is_absent_when_nothing_is_confirmed() -> None:
    reminder = pending_reminder([_user("a", [_effect("u1")])])
    assert reminder is not None
    assert reminder.confirmed == ()
    assert "confirmed complete" not in reminder.render()


def test_confirmed_section_is_bounded_and_counts_its_own_overflow() -> None:
    confirmed = [
        _effect(f"c{i}", tool=f"tool{i}", certainty="confirmed") | {"category": "local"}
        for i in range(MAX_RECEIPT_ITEMS + 2)
    ]
    reminder = pending_reminder([_user("a", [*confirmed, _effect("u1")])])
    assert reminder is not None
    assert len(reminder.confirmed) == MAX_RECEIPT_ITEMS
    assert reminder.confirmed_remaining == 2
    assert reminder.remaining == 0, "the uncertain overflow count must not absorb the confirmed one"
    text = reminder.render()
    assert text.count("(2 more not listed)") == 1
    assert "tool9 (local, confirmed)" in text and "tool10" not in text


def test_confirmed_effects_only_come_from_turns_with_an_open_uncertain_effect() -> None:
    closed_turn = _user("a", [_effect("c1", tool="old_write", certainty="confirmed"), _effect("u1")])
    confirmed_only = _user("b", [_effect("c2", tool="lonely_write", certainty="confirmed")])
    open_turn = _user("c", [_effect("c3", tool="new_write", certainty="confirmed"), _effect("u2")])
    closer = _user("d", **{RECEIPT_DELIVERED_KEY: ["u1"]})

    reminder = pending_reminder([closed_turn, confirmed_only, open_turn, closer])

    assert reminder is not None
    assert reminder.listed_ids == ("u2",)
    assert [item.tool for item in reminder.confirmed] == ["new_write"]
    # With nothing open, a confirmed effect alone never opens a reminder.
    assert pending_reminder([closed_turn, confirmed_only, closer]) is None
