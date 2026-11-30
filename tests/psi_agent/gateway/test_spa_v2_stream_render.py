"""Guard that spa-v2 renders the final answer as a stream and that the survey stays out of it.

Reasoning is plain text and every reasoning delta can be drawn; the final answer goes through Markdown
(marked + highlight.js + KaTeX) and ``FocusChatThread`` re-renders the whole tree on every SSE delta.
Two rules keep the body streaming instead of appearing all at once:

1. The bubble must not be gated on ``!isLiveAgent``, or ``message.text`` grows during streaming
   but nothing shows until the turn ends.
2. A synchronous ``renderMd`` of the accumulated text per delta is O(n^2) and
   saturates the main thread on long replies.

Item 1 is the display gate; item 2 is handled by a memoized ``MarkdownBubble`` (memo + useMemo +
useDeferredValue) and ``AUTO_LANGS``. The survey check is unrelated but lives here so it is not reverted.

Out of scope: the backend ``GET/POST /ui/prefs/survey`` routes themselves.
"""

from __future__ import annotations

import re
from pathlib import Path

SPA_V2_SRC = Path(__file__).resolve().parents[3] / "src" / "psi_agent" / "gateway" / "desktop" / "spa-v2" / "src"
MARKDOWN_TSX = SPA_V2_SRC / "haitun-agent" / "markdown-bubble.tsx"
FOCUS_CHAT_TSX = SPA_V2_SRC / "haitun-agent" / "focus-chat-thread.tsx"
WORKSPACE_TSX = SPA_V2_SRC / "haitun-agent" / "HaiTunAgentWorkspace.tsx"
RENDER_MD_TS = SPA_V2_SRC / "services" / "renderMd.ts"


def test_judged_files_exist() -> None:
    for path in (MARKDOWN_TSX, FOCUS_CHAT_TSX, WORKSPACE_TSX, RENDER_MD_TS):
        assert path.is_file(), f"找不到 {path} -- 本文件的判据已失效, 请同步路径"


def test_markdown_bubble_is_memoized() -> None:
    text = MARKDOWN_TSX.read_text(encoding="utf-8")
    assert re.search(r"export\s+const\s+MarkdownBubble\s*=\s*memo\(", text), (
        "``MarkdownBubble`` 不再是 ``memo(...)``. 流式期间 FocusChatThread 整棵树"
        "重渲染会把历史每一条助手消息的 Markdown 重新解析一遍."
    )
    assert "useMemo(" in text, "``markdown-bubble.tsx`` 里找不到 ``useMemo``."
    assert "useDeferredValue(" in text, (
        "``markdown-bubble.tsx`` 里找不到 ``useDeferredValue``. 正在生长的气泡"
        "memo 挡不住(text 每个 delta 都变), 必须靠它跳过中间值."
    )


def test_live_agent_prose_is_not_gated_off() -> None:
    """The final answer must draw its bubble while ``isLiveAgent``, not dump at the end of the turn."""
    text = FOCUS_CHAT_TSX.read_text(encoding="utf-8")
    assert "<MarkdownBubble" in text, "``focus-chat-thread.tsx`` 没有用 ``MarkdownBubble`` 画助手正文."
    assert 'message.role === "user" || !isLiveAgent' not in text, (
        "又加上了 ``!isLiveAgent`` 显示闸: 流式期间 ``message.text`` 在长但界面"
        "看不见, 思考结束后正文一次跳出. 正式回答必须在 live 时渲染."
    )


def test_highlight_auto_uses_language_subset() -> None:
    text = RENDER_MD_TS.read_text(encoding="utf-8")
    call = re.search(r"hljs\.highlightAuto\(([^)]*)\)", text)
    assert call is not None, "``renderMd.ts`` 里找不到 ``hljs.highlightAuto(...)``"
    args = [a.strip() for a in call.group(1).split(",") if a.strip()]
    assert len(args) >= 2, "``hljs.highlightAuto`` 是裸调用. 请传 ``AUTO_LANGS`` 子集."


def test_scroll_is_coalesced_into_a_frame() -> None:
    text = FOCUS_CHAT_TSX.read_text(encoding="utf-8")
    assert "requestAnimationFrame(" in text, "``focus-chat-thread.tsx`` 的贴底滚动不再经 ``requestAnimationFrame``."
    assert "cancelAnimationFrame(" in text, "``requestAnimationFrame`` 没有配对的 ``cancelAnimationFrame``."


def test_spa_never_calls_the_survey_route() -> None:
    """The survey is gone from the SPA; ``/ui/prefs/survey`` stays only for older clients.

    Checked on the route rather than a component name, so a renamed popup is still caught.
    """
    callers = [
        path.relative_to(SPA_V2_SRC).as_posix()
        for path in SPA_V2_SRC.rglob("*")
        if path.suffix in {".ts", ".tsx"}
        and ".test." not in path.name
        and "prefs/survey" in path.read_text(encoding="utf-8")
    ]
    assert not callers, f"spa-v2 calls /ui/prefs/survey again: {callers}"
