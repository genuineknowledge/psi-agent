"""The base prompt cannot grow back without someone answering for it.

Without the registry a new resident section is one more line in an
unconditional ``for`` loop and nothing asks whether it has to ship every turn,
so any trimming of the base is one-off. These criteria are the ratchet: a
ceiling, a mandatory reason, unique ids, plus the gating behaviour the
registry has to preserve.

**The ceiling is in characters, not token, and the characters are measured
with absolute paths normalised out.** Both halves matter:

* Token counts carry path noise. Some sections embed the workspace absolute
  path, and two *equal-length* paths still tokenise differently — BPE splits
  on content, not length. CI checks out somewhere else again, so a token
  ceiling would go false-red or false-green on the path alone.
* Raw characters are stable against tokenisation but *not* against path
  length: the same tree measures differently under checkouts of different
  depth. Normalising the paths out gives one number CI can assert anywhere.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_AGENT_ROOT = _REPO_ROOT / "agents" / "desktop"
_SYSTEMS = _AGENT_ROOT / "systems"


def _load(name: str, path: Path):
    saved_path = list(sys.path)
    try:
        for extra in (str(_SYSTEMS), str(_AGENT_ROOT / "tools")):
            if extra not in sys.path:
                sys.path.insert(0, extra)
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path[:] = saved_path


@pytest.fixture(scope="module")
def system_mod():
    # ``system.py`` puts its own dir and the tools dir on ``sys.path`` at import
    # time; left there, the desktop tools shadow other bare helper
    # imports for the rest of a full test run.
    return _load("desktop_systems_system_registry_test", _SYSTEMS / "system.py")


@pytest.fixture(scope="module")
def registry_mod(system_mod):
    """The same module object ``system.py`` bound, not a second copy.

    ``system.py`` does ``from prompt_registry import ...``, so the conditions in
    the registry are instances of *that* load's classes. Loading the file again
    under a test-local name produces classes that are equal in every way except
    identity, and ``isinstance(section.when, Always)`` then answers False for
    every resident section — which reads as "nothing is resident" rather than as
    an error, so the ceiling and empty-world criteria both pass vacuously.
    """
    return sys.modules["prompt_registry"]


@pytest.fixture(scope="module")
def sections(system_mod):
    return system_mod._static_registry()


# --- Criterion 1: the resident set has a ceiling -------------------------

# The baseline is the normalised size of the desktop pack's resident
# sections. The allowance is +10%,
# which buys roughly one more mid-sized section — enough that a genuine
# addition is not blocked by the criterion itself, tight enough that a second
# one has to be paid for by deleting something.
_RESIDENT_CHAR_BASELINE = 18_794
_RESIDENT_CHAR_CEILING = int(_RESIDENT_CHAR_BASELINE * 1.10)

# Windows and POSIX absolute paths. The prompt embeds the resolved workspace
# path in three places, and its length varies per checkout.
_ABS_PATH = re.compile(r"(?:[A-Za-z]:[\\/]|/)[^\s`)\]\"']*")


def _normalised_len(text: str) -> int:
    """Character count with absolute paths collapsed to a fixed token.

    This is the unit the ceiling is in. See the module docstring for why
    neither raw characters nor token work here.
    """
    return len(_ABS_PATH.sub("<ABS>", text))


def test_the_resident_set_stays_under_its_ceiling(registry_mod, sections) -> None:
    """Sum of every ``Always`` section, in normalised characters.

    Fails when a new resident section pushes the base past the allowance.
    The fix is not to raise the number: it is either to give the new section a
    condition, or to delete resident text worth what the new section costs.
    """
    ctx = registry_mod.AssemblyContext()
    resident = registry_mod.resident(sections)
    per_section = {s.id: _normalised_len(s.render(ctx)) for s in resident}
    total = sum(per_section.values())

    assert total <= _RESIDENT_CHAR_CEILING, (
        f"常驻段总量 {total} 字符, 超过上限 {_RESIDENT_CHAR_CEILING}"
        f"(基线 {_RESIDENT_CHAR_BASELINE} +10%)。\n"
        "要么给新段加条件, 要么删掉等量的常驻正文 —— 不要直接抬高这个数。\n"
        f"逐段: {dict(sorted(per_section.items(), key=lambda kv: -kv[1]))}"
    )


def test_the_ceiling_is_not_slack(registry_mod, sections) -> None:
    """The ceiling tracks the real figure.

    A ceiling far above what ships stops being a ratchet — it silently admits
    the next few sections. If a deliberate cut lands, this fails and the
    baseline should be lowered to match, which is the one edit to these
    numbers that is always correct.
    """
    ctx = registry_mod.AssemblyContext()
    total = sum(_normalised_len(s.render(ctx)) for s in registry_mod.resident(sections))

    assert total >= _RESIDENT_CHAR_BASELINE * 0.9, (
        f"常驻段共 {total} 字符, 比基线 {_RESIDENT_CHAR_BASELINE} 低了一成以上。\n"
        "瘦身生效了是好事, 但基线要跟着下调, 否则上限就不再是闸门。"
    )


def test_the_ceiling_unit_is_path_independent(registry_mod, sections) -> None:
    """Normalisation actually removes the path, so CI can assert the number.

    The guard against reintroducing the trap this unit exists to avoid: if the
    regex stops matching the embedded paths, the ceiling goes back to drifting
    with the checkout location and nobody finds out until it fires falsely.
    """

    def render_all(root: str) -> str:
        # Sections that embed a path take it from the context, so varying the
        # root here is the same lever a different CI checkout pulls.
        ctx = registry_mod.AssemblyContext(skill_paths={"saving-decision": f"{root}/skills/saving-decision/SKILL.md"})
        return "\n".join(s.render(ctx) for s in sections)

    short = render_all("F:/a")
    long = render_all("F:/" + "b" * 200)

    assert len(short) != len(long), "路径长度没有影响原始字符数 —— 这条判据测不到东西, 要换个撬动点"
    assert _normalised_len(short) == _normalised_len(long), (
        "路径长度改变了归一化后的字符数 —— 归一化没生效, 上限会随 checkout 路径漂移"
    )


# --- Criterion 2: residency has to be argued for -------------------------


def test_every_resident_section_says_why(registry_mod, sections) -> None:
    """``when=Always`` requires a non-empty ``reason``.

    The point of the registry: a section that ships on every turn of every
    conversation is the expensive case, and the author has to answer "why does
    this go out every time" in the diff rather than in review.
    """
    missing = [s.id for s in registry_mod.resident(sections) if not s.reason.strip()]

    assert not missing, (
        f"这些段无条件常驻但没写 reason: {missing}\nreason 要回答「为什么这段每轮都必须发」, 不是复述这段讲什么。"
    )


def test_a_reason_is_an_argument_not_a_restatement(registry_mod, sections) -> None:
    """Reasons have to carry some actual content.

    A one-word reason passes the emptiness check while defeating its purpose,
    so the floor is set where a genuine argument clears it easily and
    "important" does not.
    """
    too_thin = {s.id: s.reason for s in registry_mod.resident(sections) if len(s.reason.strip()) < 40}

    assert not too_thin, f"这些 reason 短到不像论证: {too_thin}"


def test_only_resident_sections_need_a_reason(registry_mod, sections) -> None:
    """A gated section's condition already is its justification.

    Pins the rule as "``Always`` requires a reason", not "everything requires
    one" — a gated section states when it ships in its ``when``, and demanding
    prose as well would train authors to write filler.
    """
    gated = [s for s in sections if not isinstance(s.when, registry_mod.Always)]

    assert gated, "没有任何按条件装配的段 —— 装配机制退化成了无条件 for 循环"
    for section in gated:
        assert section.when.describe(), f"{section.id} 的条件无法描述"


# --- Criterion 3: ids are unique and stable ------------------------------


def test_section_ids_are_unique(sections) -> None:
    """Two sections sharing an id would silently shadow each other.

    The assembly looks sections up by id, so a duplicate means one of them
    never ships and no error says so.
    """
    seen: dict[str, int] = {}
    for section in sections:
        seen[section.id] = seen.get(section.id, 0) + 1
    duplicates = {sid: n for sid, n in seen.items() if n > 1}

    assert not duplicates, f"id 重复, 后一段会把前一段遮掉: {duplicates}"


def test_section_ids_are_stable_identifiers(sections) -> None:
    """Ids are keys, not prose.

    Criteria, the itemised budget log and the assembly all key off these, so an
    id that reads like a sentence invites rewording it along with the text —
    and that silently retires whatever was keyed to the old one.
    """
    for section in sections:
        assert section.id == section.id.strip(), f"id 带首尾空白: {section.id!r}"
        assert "\n" not in section.id, f"id 跨行: {section.id!r}"
        assert len(section.id) <= 60, f"id 过长, 像正文不像标识: {section.id!r}"


def test_every_assembled_id_exists_in_the_registry(system_mod, sections) -> None:
    """The assembly's ``_emit`` calls and the registry cannot drift apart.

    ``_emit`` resolves by id and would raise ``KeyError`` at request time if an
    id were renamed in only one place. This turns that into a test failure
    rather than a broken prompt build.
    """
    source = (_SYSTEMS / "system.py").read_text(encoding="utf-8")
    emitted = set(re.findall(r'_emit\(\s*"([^"]+)"\s*\)', source))
    known = {s.id for s in sections}

    assert emitted, "没找到任何 _emit 调用 —— 装配可能绕开了登记表"
    assert emitted <= known, f"_emit 引用了登记表里没有的 id: {sorted(emitted - known)}"


def test_the_file_fed_resident_sections_are_a_closed_list(system_mod) -> None:
    """The resident sections the ceiling cannot measure are enumerated instead.

    The ceiling covers the registry's constant-text resident sections. A few
    more ship every turn without being in it, because their text comes from
    files or resolved paths and their size varies per workspace — putting them
    under a fixed number would reintroduce exactly the checkout-dependent drift
    that the normalised unit exists to remove.

    So they get the other kind of guard: the list is closed. One more file-fed
    resident section is a real addition to every request and has to be added
    here deliberately, which is the same question the ``reason`` field asks of
    the measured ones. Without this, the gap between the two guards is the one
    place a new resident section could land unexamined.
    """
    expected = {
        # SOUL.md, read from the agent package. Carries the identity line.
        "identity (SOUL.md)",
        # Workspace paths, resolved per installation.
        "workspace section",
        # The `## Tooling` name list. Label embeds the count, so it is matched
        # by prefix below rather than listed here.
        # The saving-decision skill body and the help guidance are both
        # conditional, so they are not resident and not this test's business.
    }
    source = (_SYSTEMS / "system.py").read_text(encoding="utf-8")
    # Only the unconditional ``budget.add`` calls inside ``build_system_prompt``
    # — ``add_if`` is the gated path, and the turn clock is assembled elsewhere.
    assembly = source.split("async def build_system_prompt")[1].split("\nasync def ")[0]
    labels = set(re.findall(r'^\s{8}budget\.add\(\s*f?"([^"{]+)', assembly, re.MULTILINE))
    dynamic = {label for label in labels if label.startswith("tooling section")}
    assert dynamic, "没找到 tooling 段的无条件 add —— 工具名清单是常驻的, 它消失了说明装配变了"

    assert labels - dynamic == expected, (
        f"常驻段里不在上限统计内的那几段变了。\n"
        f"多出来的: {sorted(labels - dynamic - expected)}\n少掉的: {sorted(expected - labels)}\n"
        "新增一段随文件注入的常驻正文, 等于每轮每个请求都多发 —— 要在这里显式加进来, 并说明为什么必须常驻。"
    )


def test_every_registry_section_is_actually_assembled(system_mod, sections) -> None:
    """A section in the registry that nothing emits is dead weight.

    Catches the other drift direction: a section left in the registry after its
    ``_emit`` call was removed still passes every other criterion here while
    never reaching a prompt.
    """
    source = (_SYSTEMS / "system.py").read_text(encoding="utf-8")
    emitted = set(re.findall(r'_emit\(\s*"([^"]+)"\s*\)', source))
    emitted |= set(re.findall(r'^\s+"([^"]+)",\s*$', source, re.MULTILINE))
    orphans = [s.id for s in sections if s.id not in emitted]

    assert not orphans, f"登记表里有段没被装配引用: {orphans}"


def test_a_thunk_may_assume_its_own_condition(registry_mod, sections) -> None:
    """At least one section's text is only renderable when its gate holds.

    The saving gate quotes ``ctx.skill_paths["saving-decision"]`` and is gated on
    that skill resolving, so rendering it under an empty context raises. That is
    legitimate — the thunk is entitled to the condition that guards it — and it
    is exactly why ``_emit`` has to test the condition *before* it renders
    rather than passing ``render(ctx)`` as an argument to ``budget.add_if``,
    which evaluates it first.

    Pinned as a criterion because the consequence is invisible: the raise
    propagates to ``SystemPromptManager``, which catches it and only logs, so
    the model gets an **empty** system prompt. The end-to-end guard is
    ``test_a_pack_without_the_saving_skill_still_gets_a_whole_prompt``; this one
    records why that guard cannot be replaced by "just render everything".
    """
    ctx = registry_mod.AssemblyContext()
    conditional = [s for s in sections if not s.when.holds(ctx)]
    assert conditional, "空上下文下没有任何段被门控, 这个判据就没有在检查什么"

    def raises(section) -> bool:
        try:
            section.render(ctx)
        except Exception:  # the point is that *something* raises
            return True
        return False

    assert any(raises(s) for s in conditional), (
        "没有任何段在条件为假时渲染失败。那么 _emit 的求值顺序就不再有后果, "
        "这个判据和它守的那条端到端用例都该重新想一遍 —— 不要直接删掉。"
    )
