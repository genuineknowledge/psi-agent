"""The evidence annotations are an internal format; only the user-visible copy loses them.

One supervision policy orders ``[Confirmed]`` / ``[Inferred]`` / ``[Pending Verification]``
onto factual statements, and **the product kept that rule**: it forces the model to
separate "I verified this" from "I guessed", which is worth having. What a user must not read is
the annotation itself, so these tests pin the strip, the non-interference with a user's own
brackets, and the cross-chunk carry. The exits that call into this (card / plain text /
comment-approval / web ``/history``) are pinned separately.
"""

from __future__ import annotations

from psi_agent.session.history_display import EvidenceMarkerFilter, strip_evidence_markers


def test_strips_complete_markers_with_and_without_a_note() -> None:
    text = "结论: 上周报销单已批 [Confirmed], 金额 3200 元 [Confirmed: 本轮我完整读过该文件]."
    assert strip_evidence_markers(text) == "结论: 上周报销单已批, 金额 3200 元."

    assert strip_evidence_markers("[Inferred: 从对话推断] 下周一会到账") == " 下周一会到账"
    assert strip_evidence_markers("这个方案 [Pending Verification] 还要核。") == "这个方案 还要核。"
    # Fullwidth colons and case variants are both accepted: the prompt fixes the case, but nothing enforces it at
    # runtime.
    assert strip_evidence_markers(f"[Confirmed{chr(0xFF1A)} 本轮读过] 结论成立") == " 结论成立"
    assert strip_evidence_markers("[confirmed] 结论成立") == " 结论成立"


def test_strips_the_chinese_equivalents() -> None:
    text = "已批 [已确认], 金额 [推断: 从上下文] 3200, [需验证] 下周到账。"
    assert strip_evidence_markers(text) == "已批, 金额 3200, 下周到账。"


def test_leaves_a_users_own_brackets_alone() -> None:
    original = "[备注] [1] 见 [重点], 另 [已确认的结论] 不是标记。"
    assert strip_evidence_markers(original) == original
    # ``[Pending Verification Task]`` is a phrase, not a marker: a marker may only be followed by ``]`` or ``:``.
    assert strip_evidence_markers("[Pending Verification Task] 排期") == "[Pending Verification Task] 排期"


def test_filter_strips_a_marker_split_across_two_deltas() -> None:
    """A half marker split across chunks must not leak to the screen: one leaked ``[Confir`` shows the user a partial
    marker."""
    flow = EvidenceMarkerFilter()

    assert flow.feed("报销单已批。 [Confir") == "报销单已批。"
    assert flow.feed("med: 本轮我完整读过该文件] 金额 3200 元。") == " 金额 3200 元。"
    assert flow.pending == ""

    # A half marker may also be split in lower case (the model changed casing on retry).
    lower = EvidenceMarkerFilter()
    assert lower.feed("结论 [pending verif") == "结论"
    assert lower.feed("ication: 待核] 成立") == " 成立"


def test_filter_releases_non_marker_brackets_and_drops_a_dangling_prefix() -> None:
    brackets = EvidenceMarkerFilter()
    assert brackets.feed("见 [") == "见"
    assert brackets.feed("备注] 说明") == " [备注] 说明"
    assert brackets.pending == ""

    dangling = EvidenceMarkerFilter()
    assert dangling.feed("正常文本[Confir") == "正常文本"
    assert dangling.pending == "[Confir"
    assert dangling.flush() == "[Confir"
    assert dangling.pending == ""


def test_filter_is_idempotent_on_clean_text() -> None:
    flow = EvidenceMarkerFilter()
    clean = "没有标记的一段话, 带 [备注] 与 [1]。"
    assert flow.feed(clean) == clean
    assert flow.feed("") == ""
    assert flow.pending == ""
