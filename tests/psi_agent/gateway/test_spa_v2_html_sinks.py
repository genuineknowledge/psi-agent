"""Scoped guard: the reviewed "insert markup into the page" write sites in spa-v2 do not silently grow or break.

This is a text-level scan, not a proof. It does the following:

- Scans ``spa-v2/src/**/*.{ts,tsx}`` (excluding ``*.test.*``) for assignments to ``innerHTML`` /
  ``outerHTML`` (dot form ``el.innerHTML = x``, bracket form ``el["innerHTML"] = x``, object literal
  ``{ innerHTML: x }``) and for occurrences of ``dangerouslySetInnerHTML`` / ``srcdoc`` /
  ``insertAdjacentHTML`` / ``document.write`` / ``createContextualFragment``.
- Each write must equal one entry in ``REGISTERED_SINKS`` field by field: file, write kind, receiver
  (full member chain such as ``frame`` / ``this.frame``; the tag name in JSX), and the right-hand
  expression (``fullmatch``). When the expression is an identifier, it resolves to the nearest
  declaration above and compares that. An extra argument, an extra concatenated string or a different
  variable no longer matches. A line starting with a binary operator (including ``==`` / ``===`` / ``!=``
  / ``!==`` / ``<`` / ``>=`` and ``instanceof`` / ``in`` / ``as`` / ``satisfies``), or a previous line
  ending with one, continues the same expression.
  The receiver is the full member chain (``this.frame`` / ``a?.frame!`` / ``getFrame?.()`` /
  ``frames?.[0].frame``); ``a.frame`` is not read as ``frame``.
- The number of registered entries must equal the number of writes found; one more or fewer fails.
- Occurrences in comments do not count; reads (``return root.outerHTML``, ``el["innerHTML"]`` not
  followed by an assignment) do not count.

It does **not** do the following, so it is not evidence that every path is safe:

- It does not parse a syntax tree. Aliased forms are invisible: ``const k = "inner" + "HTML"; el[k] = x``,
  ``Reflect.set`` with a built-up name, setters passed through variables.
- It cannot see third-party libraries writing the DOM: ``docx-preview`` / ``pptx-preview`` / ``xlsx`` /
  CodeMirror are pinned separately by vitest cases such as ``renderBlobPreview.office.test.ts``.
- It cannot see ``public/`` or ``index.html``.
- Continuation detection looks only at operator characters at line starts and ends, not at string or
  template literal contents, nor at automatic-semicolon details such as ``return`` / ``yield``. A
  misread boundary reads too long or too short, so a registered entry fails to match; it never lets
  a write through.
- An unrecognized form (keyword present, shape unknown) is reported as an error. This is conservative
  but does not mean the scanner recognizes every form.

The registry has no line numbers, so unrelated edits do not invalidate it. A new entry must also state
which sanitizer its input goes through.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

SPA_V2_SRC = Path(__file__).resolve().parents[3] / "src" / "psi_agent" / "gateway" / "desktop" / "spa-v2" / "src"

# el.innerHTML = x / el!.innerHTML += x / this.frame.innerHTML = x. The receiver is not captured in the
# regex; ``_receiver_chain`` scans left for the full member chain so ``a.frame`` is not read as ``frame``.
_ASSIGN_DOT_RE = re.compile(r"\s*\.\s*(?P<prop>inner|outer)HTML\s*(?P<op>\+?=)(?!=)")
# el["innerHTML"] = x / el['outerHTML'] += x / el[`innerHTML`] = x
_ASSIGN_BRACKET_RE = re.compile(r"\s*\[\s*(?P<q>['\"`])(?P<prop>inner|outer)HTML(?P=q)\s*\]\s*(?P<op>\+?=)(?!=)")
# { innerHTML: x }  (Object.assign, spread props)
_OBJECT_KEY_RE = re.compile(r"(?<![\w$.])(?P<prop>inner|outer)HTML\s*:")
# Any quoted innerHTML / outerHTML literal (Reflect.set, setAttribute, alias constants)
_QUOTED_NAME_RE = re.compile(r"(?P<q>['\"`])(?P<prop>(?:inner|outer)HTML)(?P=q)")
_ALWAYS_SINK_RES = {
    "dangerouslySetInnerHTML": re.compile(r"\bdangerouslySetInnerHTML\b"),
    "srcdoc": re.compile(r"\bsrcdoc\b", re.IGNORECASE),
    "insertAdjacentHTML": re.compile(r"\binsertAdjacentHTML\b"),
    "document.write": re.compile(r"\bdocument\s*\.\s*write(?:ln)?\s*\("),
    "createContextualFragment": re.compile(r"\bcreateContextualFragment\b"),
    "setHTMLUnsafe": re.compile(r"\b(?:setHTMLUnsafe|parseHTMLUnsafe)\b"),
}
_LINE_COMMENT_RE = re.compile(r"(?:(?<=\s)|^)//[^\n]*", re.MULTILINE)
_BLOCK_COMMENT_RE = re.compile(r"(?:(?<=\s)|(?<=\{)|^)/\*.*?\*/", re.DOTALL | re.MULTILINE)
_IDENT_RE = re.compile(r"^[A-Za-z_$][\w$]*$")
_NO_RECEIVER = "<none>"


@dataclass(frozen=True)
class Sink:
    file: str
    kind: str
    receiver: str
    expression: str

    @property
    def line_hint(self) -> str:
        return f"{self.file} [{self.kind}] receiver={self.receiver!r} rhs={self.expression!r}"


@dataclass(frozen=True)
class Registered:
    """A reviewed write site: file, kind, receiver, right-hand expression (a fullmatch regex) and the reason."""

    file: str
    kind: str
    receiver: str
    rhs: str
    why: str


# The five registered sinks. The second one in focus-chat-thread.tsx is the user's own bubble text; it goes
# through htmlEscape, not renderMd, which only escapes (not quotes) and the input lands only in element text, never
# attributes.
REGISTERED_SINKS: tuple[Registered, ...] = (
    Registered(
        "utils/renderBlobPreview.ts",
        "innerHTML=",
        "frame",
        r"sanitizePreviewSvg\(text\)",
        "SVG file preview",
    ),
    Registered(
        "utils/renderBlobPreview.ts",
        "innerHTML=",
        "article",
        r"renderMd\(bounded\.text\)",
        "Markdown file preview",
    ),
    Registered(
        "haitun-agent/markdown-bubble.tsx",
        "dangerouslySetInnerHTML",
        "div",
        r"html <- useMemo\( \(\) => renderMd\(deferredText, language\), \[deferredText, language\],? \)",
        "assistant bubble (via the `html` variable)",
    ),
    Registered(
        "haitun-agent/focus-chat-thread.tsx",
        "dangerouslySetInnerHTML",
        "div",
        r"renderMd\(stepText, language\)",
        "live step text",
    ),
    Registered(
        "haitun-agent/focus-chat-thread.tsx",
        "dangerouslySetInnerHTML",
        "div",
        r'htmlEscape\(displayText\)\.replace\(/\\n/g, "<br>"\),?',
        "user bubble text (escaped, text position only)",
    ),
)


def _comment_spans(text: str) -> list[tuple[int, int]]:
    spans = [m.span() for m in _BLOCK_COMMENT_RE.finditer(text)]
    for m in _LINE_COMMENT_RE.finditer(text):
        # ``://`` is a URL, not a comment.
        if m.start() > 0 and text[m.start() - 1] == ":":
            continue
        spans.append(m.span())
    return spans


def _in_spans(pos: int, spans: list[tuple[int, int]]) -> bool:
    return any(start <= pos < end for start, end in spans)


def _blank_comments(text: str, spans: list[tuple[int, int]]) -> str:
    chars = list(text)
    for start, end in spans:
        for i in range(start, end):
            if chars[i] != "\n":
                chars[i] = " "
    return "".join(chars)


def _balanced(text: str, start: int, open_ch: str, close_ch: str) -> str:
    """text[start] is open_ch; return the balanced inner text."""
    depth = 0
    for i in range(start, len(text)):
        if text[i] == open_ch:
            depth += 1
        elif text[i] == close_ch:
            depth -= 1
            if depth == 0:
                return text[start + 1 : i]
    return text[start + 1 :]


# If a line ends with these characters, or the next line starts with them, the expression continues.
# ``,`` is excluded: it separates properties in an object literal. A leading ``(`` / ``[`` / backtick does not
# trigger automatic semicolon insertion in JS, so it also continues. A leading ``=`` covers ``==`` / ``===``,
# ``!=`` covers ``!==``, ``<`` / ``>`` cover ``<=`` / ``>=`` / ``>>``; a lone ``!`` does not count
# (``!done && run()`` is a new statement). Leading keyword operators need a word boundary, or ``index = 1`` /
# ``astro()`` / ``assert(ok)`` would be misread as starting with ``in`` / ``as``. Over-reading is the
# conservative direction: it only makes registered entries fail to match, never lets a write through.
_TRAILING_OPS = frozenset("+-*/%&|^<>=?:.")
_LEADING_CONTINUATION_RE = re.compile(r"(?:[+\-*/%&|^?:.=<>(\[`]|!=|(?:instanceof|in|as|satisfies)\b)")


def _continues_after_newline(text: str, start: int, newline: int) -> bool:
    so_far = text[start:newline].rstrip()
    if so_far and so_far[-1] in _TRAILING_OPS:
        return True
    following = text[newline + 1 :].lstrip()
    return bool(following) and _LEADING_CONTINUATION_RE.match(following) is not None


def _statement(text: str, start: int) -> str:
    """Read from start to the end of the expression.

    The end is a ``;`` or ``,`` outside brackets, an unmatched closing bracket, or a newline, except that a
    newline next to a binary operator continues the expression. String literals are not understood: brackets
    inside a string can misplace the boundary, always reading too long or too short, so it never equals a
    registered entry.
    """
    depth = 0
    for i in range(start, len(text)):
        ch = text[i]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            if depth == 0:
                return text[start:i]
            depth -= 1
        elif depth == 0 and (ch in ";," or (ch == "\n" and not _continues_after_newline(text, start, i))):
            return text[start:i]
    return text[start:]


def _resolve_identifier(code: str, name: str, before: int) -> str:
    """Resolve to the nearest declaration above the sink, not the first same-named one in the file."""
    matches = [
        m for m in re.finditer(rf"\b(?:const|let|var)\s+{re.escape(name)}\b\s*(?::[^=]+)?=", code) if m.start() < before
    ]
    if not matches:
        return name
    return _normalize(f"{name} <- {_statement(code, matches[-1].end())}")


def _normalize(expr: str) -> str:
    return " ".join(expr.split())


def _expression(code: str, start: int) -> str:
    expr = _normalize(_statement(code, start))
    if _IDENT_RE.match(expr):
        expr = _resolve_identifier(code, expr, start)
    return expr


def _receiver_chain(code: str, dot: int) -> str:
    """``code[dot]`` is a property-access ``.`` or ``[``; scan left for the full member chain, without whitespace.

    Recognizes identifiers, ``.``, ``?`` / ``!`` marks, and balanced ``(...)`` / ``[...]`` groups (including a
    ``?.`` before a group). Returns ``<none>`` if nothing can be scanned. ``this.frame`` and ``frame`` are
    different receivers.
    """

    def skip_ws(i: int) -> int:
        while i > 0 and code[i - 1].isspace():
            i -= 1
        return i

    def group_start(i: int) -> int:
        closer = code[i - 1]
        opener = "(" if closer == ")" else "["
        depth = 0
        for j in range(i - 1, -1, -1):
            if code[j] == closer:
                depth += 1
            elif code[j] == opener:
                depth -= 1
                if depth == 0:
                    return j
        return 0

    end = skip_ws(dot)
    i = end
    while True:
        while i > 0 and code[i - 1] in "!?":
            i = skip_ws(i - 1)
        if i == 0:
            break
        ch = code[i - 1]
        if ch in ")]":
            i = skip_ws(group_start(i))
            # ``frames?.[0]`` / ``getFrame?.()``: a ``?.`` before a group is also part of the member chain.
            if i > 1 and code[i - 1] == "." and code[i - 2] == "?":
                i = skip_ws(i - 2)
            continue
        if re.match(r"[\w$]", ch):
            j = i
            while j > 0 and re.match(r"[\w$]", code[j - 1]):
                j -= 1
            i = skip_ws(j)
            if i > 0 and code[i - 1] == "." and code[max(0, i - 3) : i] != "...":
                i = skip_ws(i - 1)
                continue
        break
    chain = re.sub(r"\s+", "", code[i:end])
    return chain or _NO_RECEIVER


def _receiver_of_keyword(code: str, keyword_start: int) -> str:
    """``x.srcdoc`` / ``x.insertAdjacentHTML``: a ``.`` before the keyword gives the member chain, otherwise there is
    no receiver.
    """
    i = keyword_start
    while i > 0 and code[i - 1].isspace():
        i -= 1
    if i > 0 and code[i - 1] == ".":
        return _receiver_chain(code, i - 1)
    return _NO_RECEIVER


def _jsx_tag_before(code: str, pos: int) -> str:
    tags = list(re.finditer(r"<([A-Za-z][\w.]*)", code[:pos]))
    return tags[-1].group(1) if tags else _NO_RECEIVER


def find_sinks(relpath: str, text: str) -> tuple[list[Sink], list[str]]:
    """Return (write sites, unrecognized occurrences). A non-empty second item means the scanner cannot read some
    form and a human must look.
    """
    spans = _comment_spans(text)
    code = _blank_comments(text, spans)
    sinks: list[Sink] = []
    unknown: list[str] = []
    claimed: list[tuple[int, int]] = []

    for pattern, form in ((_ASSIGN_DOT_RE, ""), (_ASSIGN_BRACKET_RE, "[]")):
        for m in pattern.finditer(code):
            claimed.append(m.span())
            kind = f"{m.group('prop')}HTML{form}{m.group('op')}"
            sinks.append(Sink(relpath, kind, _receiver_chain(code, m.start()), _expression(code, m.end())))

    for m in _OBJECT_KEY_RE.finditer(code):
        claimed.append(m.span())
        sinks.append(Sink(relpath, f"{m.group('prop')}HTML:", "<object>", _expression(code, m.end())))

    for kind, pattern in _ALWAYS_SINK_RES.items():
        for m in pattern.finditer(code):
            if kind == "dangerouslySetInnerHTML":
                brace = code.find("{", m.end())
                between = code[m.end() : brace].strip() if brace >= 0 else ""
                if between == "=":
                    outer = _balanced(code, brace, "{", "}").strip()
                    if outer.startswith("{"):
                        outer = _balanced(outer, 0, "{", "}")
                    inner = re.search(r"__html\s*:", outer)
                    expr = _normalize(outer[inner.end() :]) if inner else _normalize(outer)
                    if _IDENT_RE.match(expr):
                        expr = _resolve_identifier(code, expr, m.start())
                    sinks.append(Sink(relpath, kind, _jsx_tag_before(code, m.start()), expr))
                else:
                    # ``{ dangerouslySetInnerHTML: ... }`` passed as a props object is also a write.
                    sinks.append(Sink(relpath, kind, "<props>", _expression(code, m.end())))
            else:
                sinks.append(Sink(relpath, kind, _receiver_of_keyword(code, m.start()), _expression(code, m.end())))

    def _claimed(pos: int) -> bool:
        return any(start <= pos < end for start, end in claimed)

    # Quoted innerHTML/outerHTML literals: only reads of the form ``x["innerHTML"]`` pass.
    for m in _QUOTED_NAME_RE.finditer(code):
        if _claimed(m.start()):
            continue
        before = code[: m.start()].rstrip()
        after = code[m.end() :].lstrip()
        if before.endswith("[") and after.startswith("]"):
            tail = after[1:].lstrip()
            if re.match(r"\+?=(?!=)", tail):
                unknown.append(f"{relpath}: bracket write not recognised at offset {m.start()}")
            continue
        unknown.append(f"{relpath}: quoted sink name outside a bracket access at offset {m.start()}")

    # A dot form followed by an assignment that nothing above recognized (e.g. a more complex receiver).
    for m in re.finditer(r"(?:inner|outer)HTML\s*\+?=(?!=)", code):
        if not _claimed(m.start()) and not any(s <= m.start() < e for s, e in claimed):
            unknown.append(f"{relpath}: assignment form not recognised at offset {m.start()}")
    return sinks, unknown


def match_registry(sinks: list[Sink], registry: tuple[Registered, ...]) -> list[tuple[str, str, str]]:
    """The registry reason for each write site; unmatched ones are marked UNREGISTERED. Fields must be equal and the
    expression fully matched.
    """
    used: set[int] = set()
    out: list[tuple[str, str, str]] = []
    for sink in sinks:
        label = "UNREGISTERED"
        for idx, reg in enumerate(registry):
            if idx in used:
                continue
            if (reg.file, reg.kind, reg.receiver) != (sink.file, sink.kind, sink.receiver):
                continue
            if re.fullmatch(reg.rhs, sink.expression):
                used.add(idx)
                label = reg.why
                break
        out.append((sink.file, sink.kind, label))
    return out


def _scan_tree() -> tuple[list[Sink], list[str]]:
    sinks: list[Sink] = []
    unknown: list[str] = []
    for path in sorted(SPA_V2_SRC.rglob("*")):
        if path.suffix not in {".ts", ".tsx"} or ".test." in path.name:
            continue
        rel = path.relative_to(SPA_V2_SRC).as_posix()
        found, odd = find_sinks(rel, path.read_text(encoding="utf-8"))
        sinks.extend(found)
        unknown.extend(odd)
    return sinks, unknown


def test_judged_files_exist() -> None:
    for reg in REGISTERED_SINKS:
        assert (SPA_V2_SRC / reg.file).is_file(), f"找不到 {reg.file} -- 登记表已失效, 请同步路径"


def test_every_html_sink_is_sanitized() -> None:
    sinks, unknown = _scan_tree()
    assert not unknown, f"扫描器看不懂这些写法, 需要人看一眼 (并视情况扩展扫描器): {unknown}"

    matched = match_registry(sinks, REGISTERED_SINKS)
    unregistered = [s.line_hint for s, (_, _, label) in zip(sinks, matched, strict=True) if label == "UNREGISTERED"]
    assert not unregistered, (
        "发现与登记项不完全一致的 HTML 写入点 (文件, 种类, 接收者, 右侧表达式整串都要相等; "
        f"登记表在本文件 REGISTERED_SINKS): {unregistered}"
    )
    # The counts must match too: a registered write that cannot be found means the code changed and this list did
    # not follow.
    assert len(sinks) == len(REGISTERED_SINKS), (
        f"写入点数 {len(sinks)} != 登记数 {len(REGISTERED_SINKS)}: {[s.line_hint for s in sinks]}"
    )
    assert sorted(label for _, _, label in matched) == sorted(r.why for r in REGISTERED_SINKS)


def test_html_deliverable_iframe_is_sandboxed_without_scripts() -> None:
    """HTML file preview is an iframe plus a blob URL, bypasses the sanitizers above, and relies on an empty sandbox
    for isolation.
    """
    path = SPA_V2_SRC / "utils" / "renderBlobPreview.ts"
    raw = path.read_text(encoding="utf-8")
    code = _blank_comments(raw, _comment_spans(raw))
    creations = re.findall(r"createElement\(\s*['\"]iframe['\"]\s*\)", code)
    assert len(creations) == 1, "renderBlobPreview.ts 里 iframe 的创建点变了, 先审它的 sandbox"
    assert re.search(r"setAttribute\(\s*'sandbox'\s*,\s*''\s*\)", code), "iframe 不再带空 sandbox"
    # No other place may create an iframe.
    others = [
        p.relative_to(SPA_V2_SRC).as_posix()
        for p in sorted(SPA_V2_SRC.rglob("*"))
        if p.suffix in {".ts", ".tsx"}
        and ".test." not in p.name
        and p != path
        and re.search(r"createElement\(\s*['\"]iframe['\"]|<iframe\b", p.read_text(encoding="utf-8"))
    ]
    assert not others, f"另有文件创建 iframe: {others}"


# ---------------------------------------------------------------------------
# Reverse control: feed the scanner synthetic source to prove the criteria above can actually fail.
# ---------------------------------------------------------------------------

_RBP = "utils/renderBlobPreview.ts"


def _check(source: str, relpath: str = "x/Probe.tsx") -> list[tuple[str, str, str]]:
    sinks, unknown = find_sinks(relpath, source)
    assert not unknown, unknown
    return match_registry(sinks, REGISTERED_SINKS)


def _unregistered(source: str, relpath: str = _RBP) -> bool:
    labels = _check(source, relpath)
    return bool(labels) and all(label == "UNREGISTERED" for _, _, label in labels)


def test_control_registered_shape_is_accepted() -> None:
    labels = _check("frame.innerHTML = sanitizePreviewSvg(text)\n", _RBP)
    assert labels == [(_RBP, "innerHTML=", "SVG file preview")]


def test_control_unsanitized_assignment_is_not_registered() -> None:
    assert _unregistered("frame.innerHTML = text\n")


def test_control_sanitizer_in_the_wrong_file_does_not_count() -> None:
    assert _unregistered("el.innerHTML = renderMd(text)\n", "somewhere/Else.ts")


def test_control_wrong_receiver_is_not_registered() -> None:
    assert _unregistered("other.innerHTML = sanitizePreviewSvg(text)\n")


def test_control_wrong_argument_is_not_registered() -> None:
    assert _unregistered("frame.innerHTML = sanitizePreviewSvg(raw)\n")


def test_control_extra_concatenation_after_the_sanitizer_is_not_registered() -> None:
    assert _unregistered("frame.innerHTML = sanitizePreviewSvg(text) + tail\n")
    assert _unregistered("frame.innerHTML = sanitizePreviewSvg(text) + '<img onerror=x>'\n")


def test_control_sanitizer_name_inside_another_call_is_not_registered() -> None:
    assert _unregistered("frame.innerHTML = wrap(sanitizePreviewSvg(text))\n")
    assert _unregistered("frame.innerHTML = unsanitizePreviewSvg(text)\n")


def test_control_append_assignment_is_a_write_too() -> None:
    assert _unregistered("frame.innerHTML += sanitizePreviewSvg(text)\n")


def test_control_multiline_continuation_is_part_of_the_expression() -> None:
    """Continuation lines must join the right-hand expression; reading only the first line would take
    ``sanitizePreviewSvg(text)`` as the whole expression.
    """
    for source in (
        "frame.innerHTML = sanitizePreviewSvg(text)\n  + tail\n",
        "frame.innerHTML = sanitizePreviewSvg(text)\n  .concat(tail)\n",
        "frame.innerHTML = sanitizePreviewSvg(text) +\n  tail\n",
        "frame.innerHTML = sanitizePreviewSvg(text)\n  || raw\n",
        "frame.innerHTML = sanitizePreviewSvg(text)\n  ?? raw\n",
        "frame.innerHTML = ok\n  ? sanitizePreviewSvg(text)\n  : raw\n",
    ):
        sinks, unknown = find_sinks(_RBP, source)
        assert not unknown, (source, unknown)
        assert len(sinks) == 1, (source, sinks)
        assert sinks[0].expression != "sanitizePreviewSvg(text)", f"continuation lost: {source!r}"
        assert _unregistered(source), source


def test_control_multiline_argument_list_is_one_expression() -> None:
    sinks, _ = find_sinks(_RBP, "frame.innerHTML = sanitizePreviewSvg(\n  text,\n  extra,\n)\n")
    assert [s.expression for s in sinks] == ["sanitizePreviewSvg( text, extra, )"]
    assert _unregistered("frame.innerHTML = sanitizePreviewSvg(\n  text,\n  extra,\n)\n")


def test_control_a_new_statement_on_the_next_line_is_not_a_continuation() -> None:
    source = "frame.innerHTML = sanitizePreviewSvg(text)\nhost.append(frame)\n"
    sinks, _ = find_sinks(_RBP, source)
    assert [s.expression for s in sinks] == ["sanitizePreviewSvg(text)"]
    assert _check(source, _RBP) == [(_RBP, "innerHTML=", "SVG file preview")]


def test_control_qualified_receiver_is_the_whole_member_chain() -> None:
    expected = {
        "this.frame.innerHTML = x\n": "this.frame",
        "a.frame.innerHTML = x\n": "a.frame",
        "a?.frame!.innerHTML = x\n": "a?.frame!",
        "getFrame().innerHTML = x\n": "getFrame()",
        "frames[0].innerHTML = x\n": "frames[0]",
        "a.b(c, d).e.innerHTML = x\n": "a.b(c,d).e",
        "this . frame . innerHTML = x\n": "this.frame",
        'this.frame["innerHTML"] = x\n': "this.frame",
        "frame.innerHTML = x\n": "frame",
    }
    for source, receiver in expected.items():
        sinks, unknown = find_sinks(_RBP, source)
        assert not unknown, (source, unknown)
        assert [s.receiver for s in sinks] == [receiver], (source, sinks)


def test_control_qualified_receiver_does_not_match_the_registered_bare_one() -> None:
    for receiver in ("this.frame", "a.frame", "a?.frame!", "other.frame"):
        assert _unregistered(f"{receiver}.innerHTML = sanitizePreviewSvg(text)\n"), receiver
        assert _unregistered(f'{receiver}["innerHTML"] = sanitizePreviewSvg(text)\n'), receiver
    assert _check("frame.innerHTML = sanitizePreviewSvg(text)\n", _RBP) == [(_RBP, "innerHTML=", "SVG file preview")]


def test_control_qualified_receiver_for_keyword_sinks() -> None:
    sinks, _ = find_sinks(_RBP, "this.frame.srcdoc = raw\nel.insertAdjacentHTML('beforeend', x)\n")
    assert sorted((s.kind, s.receiver) for s in sinks) == [("insertAdjacentHTML", "el"), ("srcdoc", "this.frame")]


def test_control_leading_comparison_and_keyword_operators_continue_the_expression() -> None:
    """A next line starting with a comparison or keyword operator is still the same expression (``=== raw`` must not
    be dropped).
    """
    for lead in ("===", "==", "!==", "!=", "<", "<=", ">", ">=", ">>", "instanceof", "in", "as", "satisfies"):
        source = f"frame.innerHTML = sanitizePreviewSvg(text)\n  {lead} raw\n"
        sinks, unknown = find_sinks(_RBP, source)
        assert not unknown, (lead, unknown)
        assert len(sinks) == 1, (lead, sinks)
        assert sinks[0].expression == f"sanitizePreviewSvg(text) {lead} raw", (lead, sinks)
        assert _unregistered(source), lead


def test_control_trailing_comparison_operators_continue_the_expression() -> None:
    for trail in ("===", "==", "!==", "!=", "<", ">=", "&&", "||", "??"):
        source = f"frame.innerHTML = sanitizePreviewSvg(text) {trail}\n  raw\n"
        sinks, _ = find_sinks(_RBP, source)
        assert [s.expression for s in sinks] == [f"sanitizePreviewSvg(text) {trail} raw"], (trail, sinks)
        assert _unregistered(source), trail


def test_control_next_statements_that_only_look_like_operators_are_not_continuations() -> None:
    """A lone ``!`` and identifiers starting with in/as are new statements; reading them in would make legitimate
    entries fail to match.
    """
    for nxt in ("!done && run()", "index = 1", "assert(ok)", "astro()", "inner = 1", "instance = 2", "satisfied = 3"):
        source = f"frame.innerHTML = sanitizePreviewSvg(text)\n{nxt}\n"
        sinks, unknown = find_sinks(_RBP, source)
        assert not unknown, (nxt, unknown)
        assert [s.expression for s in sinks] == ["sanitizePreviewSvg(text)"], (nxt, sinks)
        assert _check(source, _RBP) == [(_RBP, "innerHTML=", "SVG file preview")], nxt


def test_control_optional_chaining_segments_stay_in_the_receiver() -> None:
    expected = {
        "frames?.[0].frame.innerHTML = x\n": "frames?.[0].frame",
        "a?.b?.[0]?.(c).frame.innerHTML = x\n": "a?.b?.[0]?.(c).frame",
        "getFrame?.().innerHTML = x\n": "getFrame?.()",
        "frames?.[0]!.frame.innerHTML = x\n": "frames?.[0]!.frame",
        "this.frames?.[i]?.frame.innerHTML = x\n": "this.frames?.[i]?.frame",
        'frames?.[0].frame["innerHTML"] = x\n': "frames?.[0].frame",
        "frames[0].frame.innerHTML = x\n": "frames[0].frame",
        "a.b(c)[d].e.innerHTML = x\n": "a.b(c)[d].e",
    }
    for source, receiver in expected.items():
        sinks, unknown = find_sinks(_RBP, source)
        assert not unknown, (source, unknown)
        assert [s.receiver for s in sinks] == [receiver], (source, sinks)


def test_control_optional_chain_receiver_does_not_match_the_registered_bare_one() -> None:
    for receiver in ("frames?.[0].frame", "a?.frame", "getFrame?.()"):
        assert _unregistered(f"{receiver}.innerHTML = sanitizePreviewSvg(text)\n"), receiver
    sinks, _ = find_sinks(_RBP, "frames?.[0].frame.innerHTML = sanitizePreviewSvg(text)\n")
    assert not sinks[0].receiver.startswith("[") and not sinks[0].receiver.startswith("("), sinks


def test_control_bracket_notation_write_is_detected_and_not_registered() -> None:
    for source in (
        'frame["innerHTML"] = sanitizePreviewSvg(text)\n',
        "frame['innerHTML'] = sanitizePreviewSvg(text)\n",
        "frame[`innerHTML`] = sanitizePreviewSvg(text)\n",
        'frame["outerHTML"] = x\n',
        'frame [ "innerHTML" ] += x\n',
    ):
        sinks, unknown = find_sinks(_RBP, source)
        assert not unknown, (source, unknown)
        assert len(sinks) == 1, (source, sinks)
        assert "[]" in sinks[0].kind, (source, sinks)
        assert _unregistered(source), source


def test_control_object_literal_key_is_detected_and_not_registered() -> None:
    sinks, _ = find_sinks(_RBP, "Object.assign(frame, { innerHTML: sanitizePreviewSvg(text) })\n")
    assert [s.kind for s in sinks] == ["innerHTML:"]
    assert _unregistered("Object.assign(frame, { innerHTML: raw })\n")


def test_control_quoted_sink_name_outside_brackets_is_reported_as_unknown() -> None:
    for source in (
        'Reflect.set(frame, "innerHTML", raw)\n',
        'const key = "innerHTML"\nframe[key] = raw\n',
        "frame.setAttribute('srcdoc', raw)\n",
    ):
        sinks, unknown = find_sinks(_RBP, source)
        assert unknown or sinks, f"scanner saw nothing in: {source!r}"
    _, unknown = find_sinks(_RBP, 'Reflect.set(frame, "innerHTML", raw)\n')
    assert unknown


def test_control_bracket_read_is_not_a_sink() -> None:
    sinks, unknown = find_sinks(_RBP, 'const html = frame["innerHTML"]\nreturn frame["outerHTML"]\n')
    assert sinks == []
    assert unknown == []


def test_control_unsanitized_variable_is_resolved_and_rejected() -> None:
    source = "const html = raw.trim()\nreturn <div dangerouslySetInnerHTML={{ __html: html }} />\n"
    assert _unregistered(source, "haitun-agent/markdown-bubble.tsx")


def test_control_sanitized_variable_is_resolved_and_accepted() -> None:
    source = (
        "const html = useMemo(\n"
        "  () => renderMd(deferredText, language),\n"
        "  [deferredText, language],\n"
        ");\n"
        "return <div\n  className='x'\n  dangerouslySetInnerHTML={{ __html: html }}\n/>\n"
    )
    labels = _check(source, "haitun-agent/markdown-bubble.tsx")
    assert labels == [
        ("haitun-agent/markdown-bubble.tsx", "dangerouslySetInnerHTML", "assistant bubble (via the `html` variable)")
    ]


def test_control_jsx_wrong_tag_is_not_registered() -> None:
    assert _unregistered(
        "return <section dangerouslySetInnerHTML={{ __html: renderMd(stepText, language) }} />\n",
        "haitun-agent/focus-chat-thread.tsx",
    )


def test_control_jsx_props_object_form_is_detected() -> None:
    sinks, _ = find_sinks("x/Probe.tsx", "h('div', { dangerouslySetInnerHTML: { __html: raw } })\n")
    assert [s.kind for s in sinks] == ["dangerouslySetInnerHTML"]
    assert sinks[0].receiver == "<props>"


def test_control_other_write_kinds_are_never_registered() -> None:
    source = "a.insertAdjacentHTML('beforeend', x)\nframe.srcdoc = y\ndocument.write(z)\n"
    sinks, _ = find_sinks("x/Probe.ts", source)
    assert sorted(s.kind for s in sinks) == sorted(["srcdoc", "insertAdjacentHTML", "document.write"])
    assert all(label == "UNREGISTERED" for _, _, label in match_registry(sinks, REGISTERED_SINKS))


def test_control_identifier_resolves_to_the_nearest_declaration_above() -> None:
    source = (
        "function a() { const text = renderMd(x); return text }\n"
        "function b() { const text = raw; frame.innerHTML = text }\n"
    )
    assert _unregistered(source)


def test_control_comments_and_reads_are_not_sinks() -> None:
    source = (
        "// do not assign to innerHTML = raw\n"
        "/* el.innerHTML = raw */\n"
        "const s = root.outerHTML\n"
        "return (root as Element).innerHTML\n"
        "const url = 'https://example.com/a'; el.textContent = url\n"
    )
    sinks, unknown = find_sinks("x/Probe.ts", source)
    assert sinks == []
    assert unknown == []


def test_control_a_sink_after_a_url_string_is_still_found() -> None:
    sinks, _ = find_sinks("x/Probe.ts", "const u = 'https://e.com'; el.innerHTML = raw\n")
    assert [s.kind for s in sinks] == ["innerHTML="]


def test_control_extra_registered_entry_with_no_code_fails_the_count() -> None:
    sinks, _ = _scan_tree()
    ghost = Registered(_RBP, "innerHTML=", "frame", r"nothing\(\)", "ghost")
    matched = match_registry(sinks, (*REGISTERED_SINKS, ghost))
    assert sorted(label for _, _, label in matched) != sorted(r.why for r in (*REGISTERED_SINKS, ghost))
