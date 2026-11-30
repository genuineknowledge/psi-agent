"""Chat-turn provenance via ``kind`` (OpenAI ``role`` stays wire-compatible).

Finalized protocol:

- ``kind: "chat"`` — ordinary Channel / Web Console turns (display)
- ``kind: "schedule.silent"`` — schedule trigger input, or silent schedule result
  (never display; schedule *user* rows are always this)
- ``kind: "schedule.display"`` — schedule *assistant* result that should surface
- ``kind: "trigger.silent"`` / ``kind: "trigger.display"`` — event-trigger turns
  (same display rules as schedule.* )
- ``kind: "compacted"`` — compaction summary (system-side; not a chat bubble)

Legacy aliases still accepted when reading JSONL:

- ``chat_type: "common"`` → ``chat``
- ``chat_type: "schedule"`` → ``schedule.silent``
- roles ``user_schedule`` / ``assistant_schedule`` → schedule.silent

AI requests strip display-only keys and rewrite legacy roles via ``project_history_for_wire``.

``turn_context`` is the same idea applied to volatile text: stored
beside the user message it belongs to, folded into ``content`` only on the way
to the AI, never rendered as part of a chat bubble.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from loguru import logger

from psi_agent._send_markers import iter_recv_paths, iter_send_paths

KIND_CHAT = "chat"
KIND_SCHEDULE_SILENT = "schedule.silent"
KIND_SCHEDULE_DISPLAY = "schedule.display"
KIND_TRIGGER_SILENT = "trigger.silent"
KIND_TRIGGER_DISPLAY = "trigger.display"
KIND_COMPACTED = "compacted"

COMPACTED_COVERS_KEY = "covers"
"""On a ``compacted`` row: how many leading history rows the summary covers.

Compaction reads the history, spends ~40s in an LLM call, then appends its
summary row.  It does that **without holding the session lock**, so rows can
land while it runs.  Without this field the projection deletes everything before
the summary row's own index — including those late rows, which the summary never
saw.  They would vanish from the wire while still sitting in the JSONL: history
loss that no test of compaction-in-isolation can see.

So the row records the boundary it actually summarized, and the projection cuts
there instead of at the row's position.  Absent (older rows written before this
field existed) means "cut at my index", which is what those rows meant.
"""

KIND_KEY = "kind"

# Legacy field kept for rows written by older versions.
CHAT_TYPE_KEY = "chat_type"
CHAT_TYPE_COMMON = "common"
CHAT_TYPE_SCHEDULE = "schedule"

# Volatile per-turn context (wall-clock time, runtime info) carried alongside
# the user message it belongs to.  Folded into ``content`` only when the turn
# is sent to the AI, so history rows stay byte-identical once written — see
# ``project_history_for_wire``.
TURN_CONTEXT_KEY = "turn_context"

# Display-side timing.  Written into JSONL for the SPA wall-clock
# and the "已思考 · Ns" (thought for N seconds) label; stripped on the AI wire so
# they never become prompt tokens.
# Absent on older rows → SPA simply omits the clock / duration (forward-compatible).
CREATED_AT_KEY = "created_at"
"""ISO-8601 UTC instant when the row was appended (``…Z``, millisecond precision)."""

THINKING_MS_KEY = "thinking_ms"
"""Whole-turn wall ms from Session turn start to this assistant row (Cursor-style)."""

TURN_STOPPED_KEY = "turn_stopped"
"""Present on the rows of a turn the **user** stopped from the web app.

The value is :data:`STOPPED_BY_USER`.  It is written on the turn's user row
always (that row is the turn boundary and is always there) and on the partial
assistant row when one exists.  Persisting it is the whole point: "the user
pressed stop" and "the process died mid-turn" both leave a half-finished turn
behind, and only the first one may be resumed by simply saying "继续"
("continue") — the other must stay a crash-retry baseline.

Display-only (see ``_DISPLAY_ONLY_KEYS``): the model never sees the marker
itself.  What it sees on resume is what a person sees — the question plus the
partial answer — and continuing from there is an ordinary next turn.  A marker
on the wire would buy nothing and would add a non-provider key to every request.
"""

STOPPED_BY_USER = "stopped_by_user"
"""Value of :data:`TURN_STOPPED_KEY` — the turn was cancelled at the user's request."""

TURN_EFFECTS_KEY = "turn_effects"
"""Structured record of what a failed/stopped turn already did.

A list of effect records (tool / kind / text / certainty / destination /
receipt_id), written on the turn's user row by ``SessionAgent`` when the turn
ends abnormally.  It is the persistent half of the human receipt: the receipt
rides the failure text once, while this survives a refresh in ``/history``.

Display-only.  The model must not read these records as conversation content on
the next turn — they are evidence for the user's retry decision, not context.
"""

RETRY_DRAFT_KEY = "retry_draft"
"""Editable draft for retrying a failed/stopped turn.

``{"text": ..., "attachments": [{"upload_id", "name", "path"}],
"needs_reselect": bool}``.  Persisting it is what lets Retry survive a refresh:
the old implementation kept browser ``File`` objects in memory, so after a reload
the retry silently lost its attachments.

Display-only for the same reason as :data:`TURN_EFFECTS_KEY`.
"""

RECEIPT_DELIVERED_KEY = "receipt_delivered"
"""Ids of the uncertain effects whose reminder already reached the model.

A list of effect ids written on a user row by ``SessionAgent`` when an interactive
chat turn that carried the reminder ends on the normal ``stop`` branch.  It closes
those effects' reminder window; effects not listed here stay open.  Only the ids
the reminder actually listed are written, so an overflow past
``MAX_RECEIPT_ITEMS`` is not silently closed.

Display-only and persisted only: the reminder text itself rides a single request
and is never stored, and this marker is bookkeeping the model must not see.
"""

_DISPLAY_ONLY_KEYS = frozenset(
    {
        KIND_KEY,
        CHAT_TYPE_KEY,
        TURN_CONTEXT_KEY,
        CREATED_AT_KEY,
        THINKING_MS_KEY,
        TURN_STOPPED_KEY,
        TURN_EFFECTS_KEY,
        RETRY_DRAFT_KEY,
        RECEIPT_DELIVERED_KEY,
    }
)

MAX_TOOL_RESULT_CHARS = 20_000
"""Cap on a single tool result, applied both at the write site and on the wire.

Failure shape: one tool call that paginates a large data set into a single row
of millions of characters, which then makes up nearly the entire request, and
the provider rejects it outright (``maximum context length is ... tokens``).
Compaction cannot save it: the signal that triggers compaction only arrives
*after* a stream completes, and such a request never gets that far, so every
retry rebuilds the same oversized payload.  The session stays stuck across
restarts because the history is already on disk.

20,000 is calibrated against what legitimate tools actually return: the largest
non-pathological results (content search, file read) are in the low tens of
thousands of characters.  The cap therefore leaves normal use
untouched while keeping a runaway result from spending the whole budget.  A tool
that genuinely needs more should paginate — the truncation notice tells the model
so, which is why it carries the original length rather than silently cutting.
"""


_TRUNCATION_MARKER = "\n[... tool result truncated: original "
# The cap runs at the write site and again on the wire, so the marker makes it idempotent.
# Rows on disk may still carry the legacy marker.
_TRUNCATION_MARKERS = (_TRUNCATION_MARKER, "\n[... 工具结果截断: 原 ")


def truncate_tool_result(text: str, limit: int = MAX_TOOL_RESULT_CHARS) -> str:
    """Cap a tool result, keeping the head and stating what was dropped.

    The notice is part of the returned string rather than a separate field: the
    model reads only ``content``, and a silent cut would leave it believing it
    had the whole result — it would then answer from truncated data instead of
    narrowing the query.  Head-only (rather than head+tail) because tool output
    is overwhelmingly front-loaded: JSON opens with the fields that identify the
    payload, and a page of results is ordered.

    Idempotent: a string this function already produced is returned unchanged,
    so the write-site cap and the wire cap cannot compound.
    """
    if len(text) <= limit or any(marker in text for marker in _TRUNCATION_MARKERS):
        return text
    return text[:limit] + f"{_TRUNCATION_MARKER}{len(text)} chars, first {limit} kept. Paginate or narrow the query]"


MISSING_TOOL_RESULT_CONTENT = (
    "[tool result missing: the call did not return a recordable result; treat it as failed and re-run if needed]"
)
"""Wire-only stand-in for a ``tool_calls`` entry whose result row is not on disk.

Failure shape: one tool result row is absent from the JSONL while the assistant
rows around it are intact, and every later request dies upstream with
``An assistant message with tool_calls must be followed by tool messages ...``.
A session that cannot be put back on the wire is permanently
dead, so the repair happens here -- on the outgoing copy only, never on disk.

Says failed-and-re-run on purpose: the model must not read the missing payload
as an empty-but-successful result (same reasoning as ``_TRUNCATION_MARKER`` -- a
silent hole gets answered from, a stated one gets re-queried instead).
"""

_WIRE_ROLES = frozenset({"system", "user", "assistant", "tool"})

_LEGACY_ROLE_TO_WIRE: dict[str, str] = {
    "user_schedule": "user",
    "assistant_schedule": "assistant",
}

_KNOWN_KINDS = frozenset(
    {
        KIND_CHAT,
        KIND_SCHEDULE_SILENT,
        KIND_SCHEDULE_DISPLAY,
        KIND_TRIGGER_SILENT,
        KIND_TRIGGER_DISPLAY,
        KIND_COMPACTED,
    }
)

# Presentation-only strip of wire transfer markers (Gateway history projection).
# Tolerates the space-padded variant ``[ SEND:path ]`` emitted by some models.
_TRANSFER_MARKER_RE = re.compile(r"\[\s*(?:SEND|RECV)\s*:\s*[^\]]*?\]", re.IGNORECASE)


ELISION_HANDLE_PREFIX = "[cut"
# Replies on disk may quote handles in the legacy format; display stripping still removes them.
_LEGACY_ELISION_HANDLE_PREFIX = "[已省略"
"""Opening literal of an elision handle.  Also the idempotence sentinel.

Lives here rather than in ``request_assembly`` (which produces the handles)
because this module both defines the format and, below, strips it back out for
display — and ``request_assembly`` already imports from here, so this direction
keeps one authority instead of two literals facing each other across a layer
boundary.  Same arrangement as ``_TRUNCATION_MARKER``.

Elision is re-applied on every turn (that is what makes it stick), so a row's
content is fed back through the code path that produced it.  Without a sentinel
check the second pass would elide the handle itself, reporting an
ever-shrinking "original length" and losing the real one.
"""

ELISION_HANDLE_TEMPLATE = ELISION_HANDLE_PREFIX + " {chars} chars{label}{sent}, id {handle}]"
"""Placeholder left where a row's content was — see ``request_assembly``.

Rationale for the format (why it is this terse, why the row is not simply
dropped) stays with the code that applies it; this is only where the literal
is defined so both sides agree on it.

``{sent}`` is empty for almost every row and carries
``ELISION_SENT_FILES_NOTE`` for the few that delivered files; it sits inside the
same ``[…]`` so the display strip and the idempotence sentinel keep working
unchanged.
"""

ELISION_HANDLE_SHORT_TEMPLATE = ELISION_HANDLE_PREFIX + "{sent}, id {handle}]"
"""Compressed form of :data:`ELISION_HANDLE_TEMPLATE` used when the handle floor
grows past its cap (see ``request_assembly._compact_handles``).

It keeps the two load-bearing pieces and drops the rest:

* the ``[已省略`` prefix is still the idempotence sentinel and the display-strip
  anchor, so a shortened handle is never elided again and never reaches a user;
* ``{handle}`` is still preceded by the same ``", 句柄 "`` separator, which is
  what ``history_recall.parse_handle`` derives its split point from.  A shortened
  handle therefore stays recallable without touching the tool.

``{sent}`` is empty for ordinary rows and carries the already-rendered
``ELISION_SENT_FILES_NOTE`` fragment for rows that delivered files.  It is kept
because dropping it would make the model re-send a document it already sent —
the exact bug the long form's sent-file note exists to prevent.
"""

ELISION_SENT_FILES_NOTE = ", sent: {names}"
"""Appended to a handle only when the elided row actually delivered files.

Why it exists: a row that carried ``[SEND:/…/方案.pdf]`` really did deliver the
file, but once elided the model reads a turn in which it sent nothing — so it
re-sends, or tells the user it never sent anything.  The visible symptom is the
user asking "where is the document?" repeatedly.  Widening the elision exemption
instead cannot work: the exempt span would have to cover a whole task, which has
no bound, and elision is the only mechanism that actually enforces the budget (level 1).

Why it is conditional: the handle is paid once per elided row, so anything
unconditional here multiplies by row count on exactly the histories that were
already too big — see the ~220-character first draft described in
``request_assembly``.  Rows that sent nothing must stay byte-identical, which
``test_handles_for_rows_without_send_markers_stay_byte_identical`` pins.

**File names only, never the marker.**  ``render_sent_files_note`` reduces each
path to its base name, which drops the directory (bytes nobody needs) and, more
importantly, cannot be re-scanned as a transfer request — see that function.
"""

_SENT_FILES_NOTE_MAX_NAMES = 3
_SENT_FILES_NAME_MAX_CHARS = 24
"""Caps on the note, because the un-elidible floor must not grow with content.

A row delivering twenty files, or one file with a pathological name, would
otherwise set the per-row handle cost and turn the floor back into something that
scales with the history — the exact failure mode that made the first draft's long
explanation unshippable.  Three names is enough to answer "did my files arrive"
for any ordinary turn; beyond that the count stands in for the rest.
"""

# Display-only strip of elision handles (Gateway history projection + Channel
# outbound).  Every user-visible surface funnels through ``strip_elision_handles``
# below so there is exactly one pattern to keep in step with the template.
#
# Derived from ``ELISION_HANDLE_TEMPLATE`` rather than retyped: a hand-written
# second copy is how ``[SEND:]`` ended up with two regexes that disagreed (see
# ``psi_agent/_send_markers``) — there the Channel copy used ``(.+?)`` and the
# Gateway copy ``([^\]]*?)``, and only one of them filtered empty paths.  Here a
# drifted copy would fail *open*, i.e. leak the handle to the user again.
#
# The body is ``[^\]\n]*`` for the same reason ``SEND_RE`` excludes both: a
# handle never spans lines, and allowing newlines would let one unclosed
# ``[已省略`` swallow through to a ``]`` several lines down, deleting real text
# the user was supposed to read.
#
# The leading ``[ \t]*`` is what keeps spacing right without a global whitespace
# collapse: a handle removed from mid-sentence would otherwise leave two spaces
# where one belongs.  Collapsing all runs of horizontal whitespace afterwards
# would fix that spacing and silently flatten the indentation of every fenced
# code block in the message — damage to text the user *is* supposed to read, in
# the name of tidying text they are not.
_ELISION_HANDLE_RE = re.compile(
    r"[ \t]*(?:" + re.escape(ELISION_HANDLE_PREFIX) + "|" + re.escape(_LEGACY_ELISION_HANDLE_PREFIX) + r")[^\]\n]*\]",
)


def strip_elision_handles(text: str) -> str:
    """Remove elision handles from text a human will read.

    **The one implementation.**  ``strip_transfer_markers`` (Gateway ``/history``
    projection) and the Channel's streaming filter (chat reply body, live
    thinking timeline) all call this; none of them carries its own pattern.
    That matters more here than elsewhere: a drifted copy would fail *open*, and
    the handle would be back in front of the user — the exact bug this exists to
    stop (an assistant row whose whole content is a handle, or the live thinking
    card quoting one mid-reply).

    Display side only.  The request keeps its handles — they tell the model that
    content was dropped and name the row ``history_recall`` can fetch.  Calling
    this on messages bound for the model would turn a recoverable elision into a
    silent deletion.

    Only spans that start with ``[已省略`` and look like the template are touched:
    a user's own brackets (e.g. ``[重点]`` meaning "key point", or ``[1]``) pass
    through untouched.
    """
    return _ELISION_HANDLE_RE.sub("", text)


#: The ``", 句柄 "`` separator, derived from the full template rather than
#: retyped.  :func:`parse_elision_handle` is the public reader of the same
#: split point, and the two agreeing is what keeps a shortened handle
#: recallable.
_SHORT_HANDLE_MARKER = ELISION_HANDLE_TEMPLATE.split("{handle}")[0].rsplit("}", 1)[-1]
_SENT_NOTE_MARKER = ELISION_SENT_FILES_NOTE.split("{names}", 1)[0]
_HANDLE_SUFFIX = ELISION_HANDLE_TEMPLATE.split("{handle}")[1]


def parse_elision_handle(raw: str) -> str:
    """Extract the handle token from a bare id or a whole rendered handle.

    The model sees ``[已省略 1234 字符 (read), 句柄 call_abc]`` in its
    transcript, so pasting that verbatim is the likely input to a recall tool;
    accepting only the bare token would fail for the most natural call.
    Returns *raw* stripped when it is not a rendered handle.

    **Why this is kernel surface rather than each caller's own split.**  The
    layer that renders :data:`ELISION_HANDLE_TEMPLATE` is the only one that
    knows where the handle sits in it.  A product line deriving the split point
    itself has to re-derive it correctly -- and a hand-copied ``", 句柄 "``
    fails *closed and silently* at the moment the format changes, which is the
    same trap ``[SEND:]`` fell into with two disagreeing regexes.  Parsing
    lives next to the format so the pair cannot drift.
    """

    text = raw.strip()
    if ELISION_HANDLE_PREFIX in text and _SHORT_HANDLE_MARKER in text:
        text = text.split(_SHORT_HANDLE_MARKER)[-1]
        if _HANDLE_SUFFIX and text.endswith(_HANDLE_SUFFIX):
            text = text[: -len(_HANDLE_SUFFIX)]
    return text.strip()


def render_elision_handle(handle: str, *, chars: int = 0, label: str = "", sent: str = "", kind: str = "") -> str:
    """Render an elision placeholder the way ``request_assembly`` renders it.

    The inverse of :func:`parse_elision_handle`, and public for the same
    reason: this module owns :data:`ELISION_HANDLE_TEMPLATE`, so it is the
    only layer that knows how a handle is laid out.  Callers that need a
    rendered handle -- a product line checking that its recall tool accepts
    what the model actually sees -- would otherwise import the template and
    call ``.format`` with the kernel's own field names, which makes the template's
    field list part of the public contract.  Going through here keeps the
    template private and the round trip exact: whatever this renders,
    :func:`parse_elision_handle` reads back.

    Not what ``request_assembly`` calls -- it owns deciding *which* handle a
    row gets (tool-call id versus ``role#ordinal``) and what its sent-files
    note says, and those are elision policy, not format.  This renders a
    handle it is handed.
    """

    return ELISION_HANDLE_TEMPLATE.format(kind=kind, chars=chars, label=label, sent=sent, handle=handle)


def compact_elision_handle(text: str) -> str:
    """Shorten a rendered elision handle, preserving its handle and sent files.

    Used when a long session's handle floor grows past its cap (see
    ``request_assembly``).  Returns *text* unchanged when it is not a full
    handle, and is idempotent on an already-short one.

    Why the sent-file note survives: a row that delivered a file really did
    deliver it, and a shortened handle that forgot the name makes the model
    re-send the document or deny sending it — see ``ELISION_SENT_FILES_NOTE``.
    The note is copied from the existing handle rather than recomputed from the
    original row, because by this point the original text is gone.
    """
    if not text.startswith(ELISION_HANDLE_PREFIX) or _SHORT_HANDLE_MARKER not in text:
        return text
    before, _, handle_part = text.partition(_SHORT_HANDLE_MARKER)
    handle = handle_part.rsplit("]", 1)[0].strip()
    if not handle:
        return text
    sent = ""
    if _SENT_NOTE_MARKER in before:
        names = before.split(_SENT_NOTE_MARKER, 1)[1].strip()
        if names:
            sent = ELISION_SENT_FILES_NOTE.format(names=names)
    return ELISION_HANDLE_SHORT_TEMPLATE.format(sent=sent, handle=handle)


# Evidence annotations. One supervision policy tells the model to mark factual
# statements ``[Confirmed]`` / ``[Inferred]`` / ``[Pending Verification]``. The rule is useful
# internally -- it forces the model to separate "I verified this" from "I guessed" -- but the
# reader of an answer cannot act on the tags: a reply can carry
# ``[Confirmed: <free-text justification>]`` verbatim. So this
# is the display-side strip, the exact counterpart of ``strip_elision_handles``: the request and
# the stored JSONL keep the markers, every user-visible copy loses them.
#
# Only the bracketed marker shape with these words is touched, so a user's own ``[备注]``
# ("note") / ``[1]`` survives. A bare ``[Confirmed]`` typed by a user *is* stripped: the word only ever
# means the internal annotation here, and there is no way to tell the two apart.
#
# The body is ``[^\]\n]*`` for the same reason the elision pattern uses it: a marker never
# spans a line, and letting one absorb a newline would delete real text below it.
EVIDENCE_MARKER_WORDS: tuple[str, ...] = (
    "Confirmed",
    "Inferred",
    "Pending Verification",
    "已确认",
    "推断",
    "需验证",
)

EVIDENCE_MARKER_PREFIXES: tuple[str, ...] = tuple(f"[{word}" for word in EVIDENCE_MARKER_WORDS)

_EVIDENCE_MARKER_RE = re.compile(
    r"[ \t]*\[(?:" + "|".join(re.escape(word) for word in EVIDENCE_MARKER_WORDS) + r")(?:[ \t]*[:\uFF1A][^\]\n]*)?\]",
    re.IGNORECASE,
)


def strip_evidence_markers(text: str) -> str:
    """Remove evidence annotations from text a human will read.

    **Display side only.** The model is instructed to use
    ``[Confirmed]`` / ``[Inferred]`` / ``[Pending Verification]`` on factual statements, and
    that instruction stays: the reasoning it forces is the point. It is the *reader* who
    cannot act on the tags. The request and the JSONL keep them -- stripping there would turn
    an audit annotation into a silent deletion, exactly the trade ``strip_elision_handles``
    refuses.

    Only the bracketed marker shape (with an optional ``: <note>`` tail) is touched; a user's
    own brackets (e.g. ``[备注]`` meaning "note", or ``[1]``) pass through untouched.
    """
    return _EVIDENCE_MARKER_RE.sub("", text)


def normalize_kind(raw: object) -> str:
    """Return a known ``kind``; unknown / empty → ``chat``."""
    if not isinstance(raw, str):
        return KIND_CHAT
    value = raw.strip().casefold()
    if value in _KNOWN_KINDS:
        return value
    if value == CHAT_TYPE_COMMON:
        return KIND_CHAT
    if value == CHAT_TYPE_SCHEDULE:
        return KIND_SCHEDULE_SILENT
    return KIND_CHAT


def wire_role(role: object) -> str | None:
    """Map a stored role to an OpenAI wire role, or ``None`` if unusable."""
    if not isinstance(role, str):
        return None
    if role in _WIRE_ROLES:
        return role
    mapped = _LEGACY_ROLE_TO_WIRE.get(role)
    if mapped is not None:
        return mapped
    if role.startswith("user_"):
        return "user"
    if role.startswith("assistant_"):
        return "assistant"
    return None


def message_kind(msg: dict[str, Any]) -> str:
    """Resolve provenance kind for a stored message."""
    role = msg.get("role")
    if isinstance(role, str) and (role in _LEGACY_ROLE_TO_WIRE or role.endswith("_schedule")):
        return KIND_SCHEDULE_SILENT
    if KIND_KEY in msg:
        return normalize_kind(msg.get(KIND_KEY))
    if CHAT_TYPE_KEY in msg:
        return normalize_kind(msg.get(CHAT_TYPE_KEY))
    return KIND_CHAT


def is_schedule_chat(msg: dict[str, Any]) -> bool:
    kind = message_kind(msg)
    return kind in {KIND_SCHEDULE_SILENT, KIND_SCHEDULE_DISPLAY}


def with_kind(msg: dict[str, Any], kind: str) -> dict[str, Any]:
    """Shallow copy with ``kind`` set (and legacy ``chat_type`` dropped)."""
    out = {k: v for k, v in msg.items() if k != CHAT_TYPE_KEY}
    out[KIND_KEY] = normalize_kind(kind)
    return out


def with_chat_type(msg: dict[str, Any], chat_type: str) -> dict[str, Any]:
    """Backward-compatible helper: map old ``chat_type`` names onto ``kind``."""
    return with_kind(msg, chat_type)


def utc_now_iso() -> str:
    """UTC timestamp for ``created_at`` (millisecond ``Z`` suffix)."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def with_created_at(msg: dict[str, Any], *, when: str | None = None) -> dict[str, Any]:
    """Copy ``msg`` ensuring ``created_at`` is set (idempotent if already present)."""
    existing = msg.get(CREATED_AT_KEY)
    if isinstance(existing, str) and existing.strip():
        return msg
    out = dict(msg)
    out[CREATED_AT_KEY] = when if (isinstance(when, str) and when.strip()) else utc_now_iso()
    return out


def message_created_at(msg: dict[str, Any]) -> str | None:
    value = msg.get(CREATED_AT_KEY)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def message_thinking_ms(msg: dict[str, Any]) -> int | None:
    value = msg.get(THINKING_MS_KEY)
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, float) and value >= 0:
        return int(value)
    return None


def max_thinking_ms(*values: object) -> int | None:
    """Prefer the largest non-negative thinking_ms (later assistant rows win)."""
    best: int | None = None
    for value in values:
        if isinstance(value, bool):
            continue
        ms: int | None = None
        if isinstance(value, int) and value >= 0:
            ms = value
        elif isinstance(value, float) and value >= 0:
            ms = int(value)
        if ms is None:
            continue
        best = ms if best is None else max(best, ms)
    return best


def _tool_call_entries(message: dict[str, Any]) -> list[dict[str, Any]]:
    """The usable ``tool_calls`` entries of a projected assistant row."""
    raw = message.get("tool_calls")
    if not isinstance(raw, list):
        return []
    return [entry for entry in raw if isinstance(entry, dict)]


def _wire_call_id(value: object) -> str:
    """A ``tool_call_id`` as the wire carries it (missing / non-string -> "")."""
    return value if isinstance(value, str) else ""


def _wire_call_name(entry: dict[str, Any]) -> str:
    """The function name of one ``tool_calls`` entry, when it has one."""
    function = entry.get("function")
    if not isinstance(function, dict):
        return ""
    name = function.get("name")
    return name if isinstance(name, str) else ""


def _repair_dangling_tool_calls(
    wire: list[tuple[dict[str, Any], dict[str, Any] | None]],
    *,
    session_id: str = "",
) -> list[tuple[dict[str, Any], dict[str, Any] | None]]:
    """Answer every assistant ``tool_calls`` entry that has no ``role=tool`` row.

    The stored sequence must stay intact -- deleting the unanswered assistant row
    would shift every later ``tool_call_id`` pairing, and dropping the call from
    ``tool_calls`` would desync it from the row that follows -- so the only legal
    repair is to answer the call.  A synthetic failure result is inserted right
    after the assistant row (in ``tool_calls`` order) with source ``None``, which
    also keeps the budget layer from eliding it.

    Why not rely on the writer: the gap has already happened (see
    ``MISSING_TOOL_RESULT_CONTENT``), and the projection is the one place every
    request passes through.  Repairing here also puts a session that was poisoned
    *before* this code shipped back on the wire on its next turn, without touching
    the JSONL.

    It logs one WARNING per repaired assistant row (session, tools, count): a
    rate that keeps climbing is the evidence that some write path is dropping
    tool rows again.
    """
    answered_at: dict[str, int] = {}
    has_tool_calls = False
    for index, (projected, _source) in enumerate(wire):
        if projected.get("role") == "tool":
            call_id = _wire_call_id(projected.get("tool_call_id"))
            if call_id and call_id not in answered_at:
                answered_at[call_id] = index
        elif projected.get("role") == "assistant" and projected.get("tool_calls"):
            has_tool_calls = True
    if not has_tool_calls:
        return wire

    repaired: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
    for index, (projected, source) in enumerate(wire):
        repaired.append((projected, source))
        if projected.get("role") != "assistant":
            continue
        missing: list[tuple[str, str]] = []
        for entry in _tool_call_entries(projected):
            call_id = _wire_call_id(entry.get("id"))
            if not call_id:
                # No id to pair on; a blank synthetic row would only add a
                # second malformed message.
                continue
            answered = answered_at.get(call_id)
            if answered is not None and answered > index:
                continue
            missing.append((call_id, _wire_call_name(entry)))
        if not missing:
            continue
        for call_id, tool_name in missing:
            repaired.append(
                (
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": tool_name,
                        "content": MISSING_TOOL_RESULT_CONTENT,
                    },
                    None,
                )
            )
        labels: list[str] = []
        for call_id, tool_name in missing[:5]:
            labels.append((tool_name or "?") + "(" + call_id + ")")
        shown = ", ".join(labels)
        if len(missing) > 5:
            shown += f", +{len(missing) - 5} more"
        session = session_id or "-"
        logger.warning(
            f"Dangling tool_calls repaired on the wire: session={session} "
            f"missing={len(missing)} [{shown}] -- the stored JSONL has no "
            "role=tool row for these calls (a write/load gap, not a model "
            "decision); synthetic failure results were inserted for this request "
            "only. The stored history is untouched."
        )
    return repaired


def project_history_for_wire(
    messages: list[dict[str, Any]],
    *,
    omit_turn_context_source: dict[str, Any] | None = None,
    session_id: str = "",
) -> list[dict[str, Any]]:
    """Project history for the AI backend.

    Named for what it does rather than who calls it: the old name
    (``messages_for_ai``) claimed to be a projection while also enforcing
    ``truncate_tool_result`` and discarding every row between ``system`` and the
    last ``compacted``.  Those are still here — they are wire-shape obligations,
    not cost policy — but the *budget* now lives one layer out, in
    ``session/request_assembly.py``, which is the only caller that can see the
    tool schemas as well as the messages.

    - Strips display-only keys (``kind``, ``chat_type``, ``turn_context``,
      ``created_at``, ``thinking_ms``) and fixes legacy roles.
    - Skips legacy assistant rows that have neither ``content`` nor
      ``tool_calls``; they are invalid OpenAI wire messages.
    - Folds ``turn_context`` into the message's ``content`` (see
      ``_fold_turn_context``) — the volatile block is stored out-of-band so
      that it lands at the request tail without ever rewriting a stored row.
      It rides on the turn's user row rather than going out as its own tail
      message: a separate message would have to be written to history first,
      adding a one-off row every turn that compaction then has to skip.
    - If a ``compacted`` message exists: deletes the messages the summary
      covers (see ``COMPACTED_COVERS_KEY`` — its recorded boundary, which is its
      own index unless rows arrived while compaction ran), merges the compaction
      summary into the system message, and drops the ``compacted`` message
      itself.
    - Answers assistant ``tool_calls`` entries that have no matching ``tool``
      row with a synthetic failure result (``MISSING_TOOL_RESULT_CONTENT``).
      ``session_id`` only names the session in that repair WARNING; it never
      reaches the wire.
    """
    return [
        projected
        for projected, source in project_history_with_sources(
            messages,
            omit_turn_context_source=omit_turn_context_source,
            session_id=session_id,
        )
    ]


def project_history_with_sources(
    messages: list[dict[str, Any]],
    *,
    omit_turn_context_source: dict[str, Any] | None = None,
    session_id: str = "",
) -> list[tuple[dict[str, Any], dict[str, Any] | None]]:
    """``project_history_for_wire``, but each row paired with the row it came from.

    Exists because the budget layer has to decide *which stored row* to elide
    and have that decision stick across turns.  It cannot pair projected rows
    with stored ones by position: the projection drops rows (invalid legacy
    assistants) and deletes whole spans (everything before the last
    ``compacted``), so the two lists routinely differ in length.  Inferring the
    pairing from a parallel walk would be a guess that silently mis-attributes
    the moment any row is dropped — the kind of near-miss that shows up as
    "elision hit the wrong message" long after the fact.

    So the pairing is emitted by the function that performs the projection,
    where it is known exactly, rather than reconstructed by the caller.  The
    source is ``None`` for the merged ``system`` row, which is synthesized from
    two stored rows (the prompt and the summary) and is never elidible anyway;
    the synthetic tool rows inserted by ``_repair_dangling_tool_calls`` carry it
    too, for the same reason.
    """
    if not messages:
        return []

    compacted_idx: int | None = None
    compacted_content: str = ""
    compacted_covers: int | None = None
    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        if isinstance(msg, dict) and msg.get("role") == "compacted":
            compacted_idx = i
            compacted_content = msg.get("content", "")
            raw_covers = msg.get(COMPACTED_COVERS_KEY)
            if isinstance(raw_covers, int) and not isinstance(raw_covers, bool):
                compacted_covers = raw_covers
            break

    if compacted_idx is not None:
        system_idx: int | None = None
        for i, msg in enumerate(messages):
            if isinstance(msg, dict) and msg.get("role") == "system":
                system_idx = i
                break

        if system_idx is not None and system_idx < compacted_idx:
            # Cut where the summary's coverage ends, not at the summary row.  The
            # two are the same index unless rows landed while compaction ran (see
            # ``COMPACTED_COVERS_KEY``); when they do, those rows are kept because
            # the summary does not describe them.  Clamped to stay after the
            # system row and inside the list: a stale ``covers`` from a later
            # ``trim_after`` must not resurrect the prompt or index off the end.
            if compacted_covers is None:
                cut = compacted_idx + 1
            else:
                cut = max(system_idx + 1, min(compacted_covers, len(messages)))
            # The summary row itself is skipped by the loop below — ``compacted``
            # is not a wire role — so slicing from ``cut`` cannot re-emit it.
            after = messages[cut:]
            result: list[tuple[dict[str, Any], dict[str, Any] | None]] = []

            system_msg = messages[system_idx]
            if isinstance(system_msg, dict):
                projected = {k: v for k, v in system_msg.items() if k not in _DISPLAY_ONLY_KEYS}
                projected["role"] = "system"
                projected["content"] = projected.get("content", "") + "\n\n[Compacted History]\n" + compacted_content
                # Source is ``None``: this row is the stored prompt *plus* the
                # summary, so no single stored row owns it.
                result.append((projected, None))

            for msg in after:
                if not isinstance(msg, dict):
                    continue
                role = wire_role(msg.get("role"))
                if role is None:
                    continue
                _append_for_ai(result, msg, role, omit_turn_context_source=omit_turn_context_source)
            return _repair_dangling_tool_calls(result, session_id=session_id)

    out: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = wire_role(msg.get("role"))
        if role is None:
            continue
        _append_for_ai(out, msg, role, omit_turn_context_source=omit_turn_context_source)
    return _repair_dangling_tool_calls(out, session_id=session_id)


def _append_for_ai(
    out: list[tuple[dict[str, Any], dict[str, Any] | None]],
    msg: dict[str, Any],
    role: str,
    *,
    omit_turn_context_source: dict[str, Any] | None = None,
) -> None:
    """Append one valid wire message, skipping unusable legacy assistant rows."""
    projected = _project_for_ai(msg, role, omit_turn_context_source=omit_turn_context_source)
    if role == "assistant" and not projected.get("content") and not projected.get("tool_calls"):
        return
    out.append((projected, msg))


def _project_for_ai(
    msg: dict[str, Any],
    role: str,
    *,
    omit_turn_context_source: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Strip display-only keys, pin ``role``, and fold in ``turn_context``."""
    projected = {k: v for k, v in msg.items() if k not in _DISPLAY_ONLY_KEYS}
    projected["role"] = role
    if role == "assistant":
        _rename_reasoning_for_wire(projected)
    if role == "tool":
        # Second line of defence behind the write-site cap in ``agent.py``: rows
        # written before that cap existed are already on disk, and any future
        # write path that skips the cap still cannot put an oversized row on the wire.
        content = projected.get("content")
        if isinstance(content, str):
            projected["content"] = truncate_tool_result(content)
    turn_context = None if msg is omit_turn_context_source else msg.get(TURN_CONTEXT_KEY)
    if isinstance(turn_context, str) and turn_context.strip():
        projected["content"] = _fold_turn_context(projected.get("content"), turn_context)
    return projected


def _rename_reasoning_for_wire(projected: dict[str, Any]) -> None:
    """Send thinking back under the key providers actually read.

    We store it as ``reasoning`` (``agent.py``), but that name is ours alone:
    every provider any-llm knows reads ``reasoning_content`` / ``thinking`` /
    ``think`` / ``chain_of_thought`` (``any_llm.constants.REASONING_FIELD_NAMES``)
    and any-llm normalizes those names on the way *down* only — request messages
    are passed through untouched, so a key it does not know reaches the provider
    verbatim.  DeepSeek's thinking mode then rejects the request outright:
    ``The `reasoning_content` in the thinking mode must be passed back to the
    API.``  With the key name as the only variable: ``reasoning`` → HTTP 400,
    ``reasoning_content`` → OK, key absent → HTTP 400.  Sending ``reasoning`` is
    therefore equivalent to sending nothing.

    Renamed here rather than at the storage site so existing history files need
    no migration.  An explicit ``reasoning_content`` already on the row wins —
    it is the provider-shaped value.
    """
    value = projected.pop("reasoning", None)
    if "reasoning_content" in projected or value is None:
        return
    if isinstance(value, dict):
        # any-llm's own ``Reasoning`` shape, should it ever be stored.
        value = value.get("content")
        if value is None:
            return
    if isinstance(value, str) and not value.strip():
        return
    projected["reasoning_content"] = value


def _fold_turn_context(content: Any, turn_context: str) -> Any:
    """Append the volatile block after ``content``.

    Placed *after* the message body rather than before it so that the stored
    text keeps the position it had when it was written — prefixing would shift
    every byte of the turn, which is exactly what storing the block
    out-of-band is meant to avoid.  Non-string content (multimodal
    block lists) is returned untouched: there is no single place to append to,
    and dropping the block is better than corrupting the blocks.
    """
    if not isinstance(content, str):
        return content
    if not content:
        return turn_context
    return content + "\n\n" + turn_context


def _remove_markers(text: str) -> str:
    """Drop internal markers without touching surrounding whitespace.

    ``strip_transfer_markers`` normalises whitespace for display; a streaming
    sender needs the same removal but must keep byte-for-byte spacing (collapsing
    ``\\n{3,}`` or trimming per chunk would corrupt the visible body).

    Both kinds go through the same authorities as the projection: transfer
    markers via ``_TRANSFER_MARKER_RE`` and elision handles via
    ``strip_elision_handles``.
    """
    return strip_elision_handles(_TRANSFER_MARKER_RE.sub("", text))


def strip_transfer_markers(text: str) -> str:
    """Remove internal-only markers from display text (Gateway projection).

    Two kinds, both of which are addressed to a machine and meaningless to a
    reader:

    - ``[SEND:…]`` / ``[RECV:…]`` — transport instructions for the Channel.
    - ``[已省略 N 字符, 句柄 X]`` — elision handles. The model needs these (they
      say content was dropped and name where to fetch it); a user has no such
      affordance, so to them it reads as a bug: an assistant row can carry a
      handle into the visible transcript. **Display side only** — the request keeps its handles, or
      elision would become silent deletion.

    Spacing around a removed handle is handled by the pattern itself rather than
    by collapsing whitespace afterwards — see ``_ELISION_HANDLE_RE``.
    """
    cleaned = _remove_markers(text)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


#: Literal prefixes of every internal marker. The Channel must recognise a
#: *partial* one too: a reply stream can split a handle anywhere, including
#: right before its ``]``, and half a marker survives the finished-marker regex.
MARKER_PREFIXES: tuple[str, ...] = (ELISION_HANDLE_PREFIX, _LEGACY_ELISION_HANDLE_PREFIX, "[SEND:", "[RECV:")


def _pending_marker_len(text: str) -> int:
    """Length of the trailing suffix that is still an unfinished marker.

    Two shapes, both of which must be held back rather than sent:

    - a **started but unterminated** marker (``[已省略 …`` with no ``]`` yet) —
      only from the last ``]`` onward, or an already-closed marker earlier in the
      buffer would pin the whole tail;
    - a **partial start** (``[``, ``[已``, ``[SE`` …) that a later chunk could
      complete into one.

    A marker never spans a newline (see ``_ELISION_HANDLE_RE`` and the
    ``[SEND:…]`` pattern), so a start followed by ``\\n`` is ordinary text and
    is released immediately.
    """
    tail_start = text.rfind("]") + 1
    for prefix in MARKER_PREFIXES:
        index = text.find(prefix, tail_start)
        if index != -1 and "\n" not in text[index:]:
            return len(text) - index
    limit = max(len(prefix) for prefix in MARKER_PREFIXES)
    for index in range(max(0, len(text) - limit), len(text)):
        tail = text[index:]
        if any(prefix.startswith(tail) for prefix in MARKER_PREFIXES):
            return len(text) - index
    return 0


class VisibleMarkerFilter:
    """Feed streamed reply text; emit only what the user may see.

    The model is documented to echo handles it read in the prompt. Stripping per
    chunk is not enough — a handle split across two chunks has no closing ``]``
    until the second half arrives, so the first half would already be on the card.
    This filter holds back a trailing partial prefix and flushes it only when the
    text proves it was not a marker.

    Request side keeps handles untouched: this is the outbound (user-visible)
    half of the same discipline ``strip_transfer_markers`` implements for the
    Gateway history projection.
    """

    def __init__(self) -> None:
        self._carry = ""

    @property
    def pending(self) -> str:
        """The held-back partial prefix (empty unless a marker is mid-flight)."""
        return self._carry

    def feed(self, text: str) -> str:
        buffer = self._carry + (text or "")
        hold = _pending_marker_len(buffer)
        if hold:
            body, self._carry = buffer[: len(buffer) - hold], buffer[len(buffer) - hold :]
        else:
            body, self._carry = buffer, ""
        return _remove_markers(body)

    def flush(self) -> str:
        """End of turn: drop an unterminated marker fragment and return it.

        The carry is by construction a prefix of a marker, never ordinary text,
        so dropping it cannot lose user content; the caller logs it for triage.
        """
        dropped, self._carry = self._carry, ""
        return dropped


#: Lower-cased so a partially streamed ``[confir`` is held too: the prompt fixes the casing,
#: but nothing enforces it on the wire.
_EVIDENCE_PREFIXES_LOWER: tuple[str, ...] = tuple(prefix.lower() for prefix in EVIDENCE_MARKER_PREFIXES)


def _pending_evidence_len(text: str) -> int:
    """Length of the trailing suffix that is still an unfinished evidence marker.

    Mirrors ``_pending_marker_len`` -- a started-but-unterminated marker, or a partial start
    (``[``, ``[Conf`` ...) -- but case-insensitively and over ``EVIDENCE_MARKER_PREFIXES``
    only, so it never holds back a ``[SEND:]`` / handle prefix (``VisibleMarkerFilter`` owns
    those).
    """
    tail_start = text.rfind("]") + 1
    lowered = text.lower()
    for prefix in _EVIDENCE_PREFIXES_LOWER:
        index = lowered.find(prefix, tail_start)
        if index != -1 and "\n" not in text[index:]:
            # Hold the run of spaces before the marker too: they belong to the marker for
            # spacing purposes, and the strip pattern eats them once the marker completes.
            start = index
            while start > tail_start and text[start - 1] in " \t":
                start -= 1
            return len(text) - start
    limit = max(len(prefix) for prefix in _EVIDENCE_PREFIXES_LOWER)
    for index in range(max(0, len(text) - limit), len(text)):
        tail = lowered[index:]
        if any(prefix.startswith(tail) for prefix in _EVIDENCE_PREFIXES_LOWER):
            # Same spacing rule as the completed-prefix branch above.
            start = index
            while start > tail_start and text[start - 1] in " \t":
                start -= 1
            return len(text) - start
    return 0


class EvidenceMarkerFilter:
    """Feed streamed **answer** text; emit it without evidence annotations.

    ``VisibleMarkerFilter`` already handles the transfer/elision markers, and it also feeds
    the *thinking* timeline -- where the annotations are supposed to show (that is the model
    reasoning about what it verified). So the answer needs its own carry: a marker split
    across two chunks has no closing ``]`` until the second half arrives, and stripping
    per-chunk would put ``[Confir`` on the card.

    Request side is untouched, and so is the stored JSONL; this is the outbound half only,
    the same discipline ``strip_evidence_markers`` applies to the Gateway projection.
    """

    def __init__(self) -> None:
        self._carry = ""

    @property
    def pending(self) -> str:
        """The held-back partial prefix (empty unless a marker is mid-flight)."""
        return self._carry

    def feed(self, text: str) -> str:
        buffer = self._carry + (text or "")
        hold = _pending_evidence_len(buffer)
        if hold:
            body, self._carry = buffer[: len(buffer) - hold], buffer[len(buffer) - hold :]
        else:
            body, self._carry = buffer, ""
        return strip_evidence_markers(body)

    def flush(self) -> str:
        """End of turn: drop an unterminated marker fragment and return it.

        The carry is by construction a prefix of a marker, never ordinary text, so dropping
        it cannot lose user content; the caller logs it for triage.
        """
        dropped, self._carry = self._carry, ""
        return dropped


def extract_send_paths(text: str) -> list[str]:
    """Return ``[SEND:…]`` paths in order (stripped); empty / whitespace skipped.

    Decoding lives in ``psi_agent._send_markers`` so the Channel transport and
    this Gateway projection cannot drift apart on what counts as a path.
    """
    if not isinstance(text, str) or not text:
        return []
    return [path for path, _ in iter_send_paths(text)]


def extract_recv_paths(text: str) -> list[str]:
    """Return ``[RECV:…]`` paths in order (stripped); empty / whitespace skipped.

    Symmetry with ``extract_send_paths``: Channel encodes uploads as ``[RECV:]``
    in the user JSONL row; Gateway ``/history`` projects them as ``recvs`` so
    SPA chips survive refresh / session switch (markers themselves stay stripped
    from visible ``text``).
    """
    if not isinstance(text, str) or not text:
        return []
    return [path for path, _ in iter_recv_paths(text)]


def render_sent_files_note(text: str) -> str:
    """The ``含已送达文件: …`` fragment for an elided row, or ``""``.

    Lives here beside ``extract_send_paths`` because both answer "what did this
    text deliver", and both must answer it through ``iter_send_paths`` — the one
    decoder for ``[SEND:]``, whose two hand-written copies once disagreed (see
    ``psi_agent._send_markers``).

    **Never emits a scannable marker, and that is the load-bearing property.**
    The Channel starts a transfer by scanning the model's output for ``[SEND:]``
    (``channel/_markers.SendMarkerScanner``), and this model is known to copy
    handle formatting back out verbatim, transcribing a handle.  A note that
    quoted the marker would therefore be re-emitted by the
    model, re-scanned by the Channel, and the file delivered to the user a second
    time: a worse bug than the one the note fixes.  Two things prevent it:
    ``os.path.basename`` drops everything up to the last separator (so a path
    crafted as ``/w/[SEND:x].md`` loses its ``[SEND:`` prefix), and any residual
    ``[`` / ``]`` in a name is dropped outright, because those are the only
    characters the scanner's brackets can be built from.

    Bounded on purpose — see ``_SENT_FILES_NOTE_MAX_NAMES``.  Deterministic on
    purpose too: it is recomputed from the same row on every later turn by
    ``_reapply_sticky_elisions``, and a note that varied would rewrite an early
    row's bytes each turn and void the upstream prefix cache, which is what makes eliding worse than not eliding.
    """
    paths = extract_send_paths(text)
    if not paths:
        return ""
    names: list[str] = []
    for path in paths:
        # ``basename`` on both separators: these paths cross OS boundaries
        # (Windows desktop client, Linux container) and ``os.path`` only splits
        # on the host's own.
        name = re.split(r"[\\/]", path)[-1].translate({ord("["): None, ord("]"): None}).strip()
        if name and name not in names:
            names.append(name)
    if not names:
        return ""
    shown = [n[:_SENT_FILES_NAME_MAX_CHARS] for n in names[:_SENT_FILES_NOTE_MAX_NAMES]]
    remainder = len(names) - len(shown)
    listing = ", ".join(shown) + (f" +{remainder} ({len(names)})" if remainder else "")
    return ELISION_SENT_FILES_NOTE.format(names=listing)


def is_displayable_chat_message(msg: dict[str, Any]) -> bool:
    """Whether Gateway ``/history`` should expose this row as a chat bubble.

    Whitelist by provenance ``kind`` (not content blacklist):

    - ``chat`` user/assistant with non-empty content → yes
    - ``schedule.display`` / ``trigger.display`` assistant with non-empty content → yes
    - ``schedule.silent`` / ``trigger.silent`` / ``compacted`` / tools / system → no
    """
    kind = message_kind(msg)
    role = wire_role(msg.get("role"))
    if role not in ("user", "assistant"):
        return False
    text = msg.get("content", "")
    if not isinstance(text, str) or not text.strip():
        return False

    if kind == KIND_CHAT:
        # Legacy untagged heartbeat assistant replies (pre-kind JSONL).
        return text.strip() != "HEARTBEAT_OK"
    if kind in {KIND_SCHEDULE_DISPLAY, KIND_TRIGGER_DISPLAY}:
        return role == "assistant"
    return False
