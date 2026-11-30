"""One-time reminder about effects whose outcome is unknown.

A turn that ends abnormally persists ``turn_effects`` on its user row, and some of
those entries are ``uncertain``: the tool may or may not have taken effect.  The
next interactive turn should not blindly redo them, so its model request carries a
short reminder.  This module is the pure half: given the raw history rows it works
out which uncertain effects have not been reminded about yet and renders the text.

The window is decided by server-written records, never by the shape of the rows:
it opens when a user row carries an uncertain ``turn_effects`` entry and closes when
a later row lists that entry's id in ``receipt_delivered``.  Everything is
recomputed from the raw rows on every call, so a restart or a compaction changes
nothing, and the reminder text is never stored.

``pending_reminder`` is a single linear pass over user rows with no I/O: it runs on
the turn's hot path against histories that can be tens of thousands of rows long.
Malformed legacy data (not a list, entries that are not dicts, ids that are not
strings) is skipped with a WARNING that names the history row; the valid part of a
mixed field is kept, and it must never fail the turn.

The reminder also carries a bounded, separately labelled section of **confirmed**
effects from the turns that still have an open uncertain effect, so the model can tell
"known to have happened" from "outcome unknown".  Only the tool name and the category
are forwarded there; closure ids stay uncertain-only.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

from loguru import logger

from psi_agent.session.history_display import RECEIPT_DELIVERED_KEY, TURN_EFFECTS_KEY
from psi_agent.session.side_effects import MAX_RECEIPT_ITEMS

_UNCERTAIN = "uncertain"
_CONFIRMED = "confirmed"


@dataclass(frozen=True, slots=True)
class PendingEffect:
    """One uncertain effect that is still waiting to be mentioned to the model."""

    effect_id: str
    tool: str
    category: str
    text: str


@dataclass(frozen=True, slots=True)
class ConfirmedEffect:
    """A confirmed effect from a turn that also left an uncertain one (summary fields only)."""

    tool: str
    category: str


@dataclass(frozen=True, slots=True)
class Reminder:
    """The effects a reminder lists (at most ``MAX_RECEIPT_ITEMS``) plus an overflow count.

    ``confirmed`` / ``confirmed_remaining`` are the separately labelled confirmed section
    (same cap).  They are context for the model only: ``listed_ids`` stays uncertain-only,
    so nothing confirmed is ever written to ``receipt_delivered``.
    """

    listed: tuple[PendingEffect, ...]
    remaining: int
    confirmed: tuple[ConfirmedEffect, ...] = ()
    confirmed_remaining: int = 0

    @property
    def listed_ids(self) -> tuple[str, ...]:
        return tuple(effect.effect_id for effect in self.listed)

    def render(self) -> str:
        """The model-facing text."""
        lines = [
            "[Unconfirmed actions from earlier turns]",
            "These actions already ran in earlier turns, but their outcome is unknown and they may have taken effect:",
        ]
        for index, effect in enumerate(self.listed, 1):
            lines.append(f"{index}. {effect.text} ({effect.tool})")
        if self.remaining > 0:
            lines.append(f"({self.remaining} more not listed)")
        lines.append(
            "Do not redo these actions directly. First tell the user which outcomes are unknown, "
            "and redo one only after the user confirms."
        )
        if self.confirmed:
            lines.append("[Confirmed actions from the same turns]")
            lines.append("These actions are confirmed complete:")
            for index, effect in enumerate(self.confirmed, 1):
                lines.append(f"{index}. {effect.tool} ({effect.category}, confirmed)")
            if self.confirmed_remaining > 0:
                lines.append(f"({self.confirmed_remaining} more not listed)")
        return "\n".join(lines)


def effect_id_of(row_index: int, position: int, item: Mapping[str, Any]) -> str:
    """The id of one ``turn_effects`` entry.

    Entries written by the current ledger carry their own ``id``.  Older rows have
    none, so the id is derived from where the entry sits; that is stable because
    history rows are only ever appended or replaced in place, never reordered.
    """
    raw = item.get("id")
    if isinstance(raw, str) and raw:
        return raw
    return f"r{row_index}e{position}"


def pending_reminder(history: Sequence[Mapping[str, Any]]) -> Reminder | None:
    """The reminder for the next interactive turn, or ``None`` when nothing is open.

    Collects every uncertain entry from every user row, drops the ids that any row
    lists in ``receipt_delivered``, and lists the first ``MAX_RECEIPT_ITEMS`` in the
    order they occurred; the rest are only counted and stay open for a later turn.
    Confirmed entries are gathered per row and reported (capped) only for rows that
    still have an open uncertain effect.
    """
    candidates: list[PendingEffect] = []
    row_confirmed: list[tuple[tuple[str, ...], tuple[ConfirmedEffect, ...]]] = []
    delivered: set[str] = set()
    for row_index, row in enumerate(history):
        if not isinstance(row, Mapping):
            logger.warning(f"Reminder scan skipped history row {row_index}: not a mapping")
            continue
        if row.get("role") != "user":
            continue

        if RECEIPT_DELIVERED_KEY in row:
            closed = row[RECEIPT_DELIVERED_KEY]
            if isinstance(closed, list):
                valid = [item for item in closed if isinstance(item, str)]
                if len(valid) != len(closed):
                    logger.warning(
                        f"Ignoring {len(closed) - len(valid)} invalid id(s) in {RECEIPT_DELIVERED_KEY} "
                        f"on history row {row_index}: expected str"
                    )
                delivered.update(valid)
            else:
                logger.warning(
                    f"Ignoring malformed {RECEIPT_DELIVERED_KEY} on history row {row_index}: "
                    f"expected list, got {type(closed).__name__}"
                )

        if TURN_EFFECTS_KEY not in row:
            continue
        effects = row[TURN_EFFECTS_KEY]
        if not isinstance(effects, list):
            logger.warning(
                f"Ignoring malformed {TURN_EFFECTS_KEY} on history row {row_index}: "
                f"expected list, got {type(effects).__name__}"
            )
            continue
        row_ids: list[str] = []
        row_confirmed_effects: list[ConfirmedEffect] = []
        for position, item in enumerate(effects):
            if not isinstance(item, Mapping):
                logger.warning(
                    f"Ignoring malformed {TURN_EFFECTS_KEY} entry {position} on history row {row_index}: "
                    f"expected mapping, got {type(item).__name__}"
                )
                continue
            if "id" in item:
                raw_id = item.get("id")
                if not (isinstance(raw_id, str) and raw_id):
                    logger.warning(
                        f"{TURN_EFFECTS_KEY} entry {position} on history row {row_index} has an unusable id "
                        f"({type(raw_id).__name__}); using the positional id"
                    )
            certainty = item.get("certainty")
            tool = item.get("tool")
            category = item.get("category")
            if certainty == _CONFIRMED:
                if isinstance(tool, str) and tool.strip():
                    row_confirmed_effects.append(
                        ConfirmedEffect(tool=tool.strip(), category=category if isinstance(category, str) else "")
                    )
                continue
            if certainty != _UNCERTAIN:
                continue
            text = item.get("text")
            if not isinstance(text, str) or not text.strip():
                logger.warning(f"Ignoring {TURN_EFFECTS_KEY} entry {position} on history row {row_index}: no text")
                continue
            effect_id = effect_id_of(row_index, position, cast("Mapping[str, Any]", item))
            row_ids.append(effect_id)
            candidates.append(
                PendingEffect(
                    effect_id=effect_id,
                    tool=tool if isinstance(tool, str) else "",
                    category=category if isinstance(category, str) else "",
                    text=text.strip(),
                )
            )
        if row_ids:
            row_confirmed.append((tuple(row_ids), tuple(row_confirmed_effects)))

    seen: set[str] = set()
    open_effects: list[PendingEffect] = []
    for effect in candidates:
        if effect.effect_id in delivered or effect.effect_id in seen:
            continue
        seen.add(effect.effect_id)
        open_effects.append(effect)
    if not open_effects:
        return None
    listed = tuple(open_effects[:MAX_RECEIPT_ITEMS])

    # Confirmed effects ride along only from turns that still have an open uncertain
    # effect: a turn whose uncertain effects were all closed is no longer news.
    confirmed: list[ConfirmedEffect] = []
    for ids, effects_confirmed in row_confirmed:
        if any(effect_id not in delivered for effect_id in ids):
            confirmed.extend(effects_confirmed)
    return Reminder(
        listed=listed,
        remaining=len(open_effects) - len(listed),
        confirmed=tuple(confirmed[:MAX_RECEIPT_ITEMS]),
        confirmed_remaining=max(len(confirmed) - MAX_RECEIPT_ITEMS, 0),
    )
