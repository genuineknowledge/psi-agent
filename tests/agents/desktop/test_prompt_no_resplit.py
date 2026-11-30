"""Rules must not be stated twice, and conditions must stay honest.

Two things the registry's own shape cannot express.

**The duplication criterion.** Sections that said the same thing in different
places were merged. A later edit that re-adds one of those rules somewhere else
restores the duplication without touching the merged section and without growing
the base enough to trip the size ceiling. So no rule line may appear twice in
the assembled base.

**The condition criterion.** The registry makes gating declarative, which means
a condition can now be wrong in a way that reads fine: a ``WhenTool`` naming a
tool nobody registers is permanently false, and its section silently never
ships. Those are checked against the real registry rather than trusted.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import anyio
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
    return _load("desktop_systems_system_resplit_test", _SYSTEMS / "system.py")


@pytest.fixture(scope="module")
def registry_mod(system_mod):
    """The module object ``system.py`` bound — see ``test_prompt_registry``.

    A second load of the same file gives classes that fail ``isinstance``
    against the registry's conditions, which would make the checks below pass
    without checking anything.
    """
    return sys.modules["prompt_registry"]


@pytest.fixture(scope="module")
def prompt(system_mod) -> str:
    """The real base prompt, as shipped."""
    return anyio.run(system_mod.System(anyio.Path(str(_AGENT_ROOT))).build_system_prompt)


#: Sentences shorter than this are headings, labels or list stubs, which legitimately recur.
_RULE_SENTENCE_MIN_CHARS = 30

#: Sentence boundaries: Western and CJK end punctuation, then any line break. Splitting on
#: sentences rather than lines is what catches a rule re-added *inside* another line.
#: End punctuation may be followed by Markdown emphasis or a closing quote (``.**``, ``."``)
#: before the space, so a bold lead-in label is its own sentence and the rule after it
#: compares equal wherever it is pasted. A break also needs the next sentence to start like
#: one (capital, CJK, backtick, emphasis, bracket, dash), so ``"Great question!" and ...``
#: is not cut inside the quote.
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?\u3002\uff01\uff1f\uff1b;])[*_]*[\"')\]]?\s+(?=[A-Z\u4e00-\u9fff`*\[(-])|\n+")

#: Sentences allowed to repeat, each with the reason. The two hard skill gates (secret,
#: env API key) each end with the same override clause; it qualifies its own gate, so
#: dropping either copy would leave that gate overridable.
_ALLOWED_REPEATS = frozenset({'This gate overrides "if none clearly apply, read none".'})


def _repeated_sentences(text: str) -> dict[str, int]:
    """Rule-length sentences that occur more than once, compared with whitespace collapsed."""
    counts: dict[str, int] = {}
    for raw in _SENTENCE_SPLIT.split(text):
        sentence = " ".join(raw.split())
        if len(sentence) >= _RULE_SENTENCE_MIN_CHARS and sentence not in _ALLOWED_REPEATS:
            counts[sentence] = counts.get(sentence, 0) + 1
    return {sentence: n for sentence, n in counts.items() if n > 1}


def test_no_rule_sentence_is_stated_twice(prompt: str) -> None:
    """A rule re-added in a second section shows up as a repeated sentence, even mid-line."""
    repeated = _repeated_sentences(prompt)
    assert not repeated, "这些规则句在底座里出现了不止一次 —— 同一条规则又在两处说:\n" + "\n".join(
        f"{n}x {sentence[:120]}" for sentence, n in repeated.items()
    )


def test_the_allowed_repeats_still_occur(prompt: str) -> None:
    """Every allowlisted sentence is really repeated; a stale entry would hide a future duplicate."""
    for sentence in _ALLOWED_REPEATS:
        assert prompt.count(sentence) >= 2, f"豁免句已不再重复, 删掉这条豁免: {sentence!r}"


def test_the_duplication_check_catches_a_sentence_inside_another_line(prompt: str) -> None:
    """Reverse control: an existing rule sentence spliced into the middle of a different line trips the check.

    Takes the first rule-length sentence of one line and inserts it between two sentences of a
    later, different line, which is how a merged rule usually comes back.
    """
    sentences = [" ".join(s.split()) for s in _SENTENCE_SPLIT.split(prompt)]
    rule = next(s for s in sentences if len(s) >= _RULE_SENTENCE_MIN_CHARS and s not in _ALLOWED_REPEATS)
    lines = prompt.splitlines()
    host = next(
        i
        for i, line in enumerate(lines)
        if rule not in " ".join(line.split()) and re.search(r"[.!?\u3002\uff01\uff1f] \S", line) and len(line) > 80
    )
    cut = re.search(r"[.!?\u3002\uff01\uff1f] ", lines[host])
    assert cut is not None
    lines[host] = lines[host][: cut.end()] + rule + " " + lines[host][cut.end() :]
    assert _repeated_sentences("\n".join(lines))


# --- Conditions have to be able to fire ---------------------------------


async def test_every_gated_tool_name_is_registered(system_mod, registry_mod) -> None:
    """A ``WhenTool`` naming an unregistered tool can never be true.

    The failure mode the registry introduces: a gate reads as a deliberate
    condition while being permanently false, so its section silently never
    ships and the gate looks like it is working. Prefix modes are matched as
    prefixes, since they name tool *families*.
    """
    registered = set(await system_mod._registered_tool_names(anyio.Path(str(_AGENT_ROOT))))
    assert registered, "注册表是空的 —— 这条判据无从检查"

    unmatched: dict[str, list[str]] = {}
    for section in system_mod._static_registry():
        for cond in _tool_conditions(section.when, registry_mod):
            for name in sorted(cond.names):
                hit = any(t.startswith(name) for t in registered) if cond.mode == "prefix" else name in registered
                if not hit:
                    unmatched.setdefault(section.id, []).append(name)

    assert not unmatched, (
        f"这些闸门引用了注册表里没有的工具名, 条件永假、段永不发: {unmatched}\n"
        "要么工具名写错了, 要么工具已删而闸门没跟着删。"
    )


def _tool_conditions(condition: object, registry_mod) -> list:
    """Flatten ``WhenTool`` conditions out of the combinators."""
    if isinstance(condition, registry_mod.WhenTool):
        return [condition]
    found = []
    for attr in ("options", "parts"):
        for member in getattr(condition, attr, ()):
            found.extend(_tool_conditions(member, registry_mod))
    return found


def test_conditions_evaluate_against_an_empty_world(registry_mod, system_mod) -> None:
    """With nothing visible and no files, only the resident set ships.

    The registry's central claim, checked directly rather than inferred from a
    prompt build: if a gated section still holds under an empty context, its
    condition is not doing anything.
    """
    ctx = registry_mod.AssemblyContext()
    holding = {s.id for s in system_mod._static_registry() if s.when.holds(ctx)}
    expected = {s.id for s in registry_mod.resident(system_mod._static_registry())}

    # The saving gate's fallback half holds under an empty context by design:
    # "no rule set resolved" is exactly the empty world. The pair is resident
    # while neither half is declared ``Always``, which is the one legitimate
    # way a gated section ships here.
    fallback = "static: saving gate (no rule set found)"
    assert fallback in holding, "兜底段在空世界下必须发 —— 否则省钱纪律整段消失"
    holding -= {fallback}

    assert holding == expected, (
        f"空上下文下装配的段与常驻集不一致。\n"
        f"多出来的: {sorted(holding - expected)}\n"
        f"少掉的: {sorted(expected - holding)}"
    )


def test_the_saving_gate_always_ships_exactly_one_half(registry_mod, system_mod) -> None:
    """Either the rule set or its stub, never both and never neither.

    The pair is resident without either half being ``Always``, so the ceiling
    criterion does not cover it and the ``reason`` criterion does not ask it to
    justify itself. This is what stands in for both: a gap would drop the
    saving discipline from the base entirely, and an overlap would state it
    twice in contradictory versions.
    """
    halves = [s for s in system_mod._static_registry() if s.id.startswith("static: saving gate")]
    assert len(halves) == 2, f"省钱闸门应当正好两半, 实际 {len(halves)}"

    for world in (
        registry_mod.AssemblyContext(),
        registry_mod.AssemblyContext(skill_paths={"saving-decision": "F:/x/SKILL.md"}),
    ):
        shipping = [s.id for s in halves if s.when.holds(world)]
        assert len(shipping) == 1, f"{world} 下发了 {shipping} —— 应当正好一半"


def test_a_tool_condition_turns_on_when_its_tool_appears(registry_mod, system_mod) -> None:
    """Gates are conditions, not disguised off-switches.

    The counterpart to the empty-world test: the artifact-routing section is
    the one the shipped manifest actually holds back, so it is the one whose
    recovery proves the gate reads the world rather than a constant.
    """
    sections = {s.id: s for s in system_mod._static_registry()}
    routing = sections["static: artifact routing"]

    assert not routing.when.holds(registry_mod.AssemblyContext())
    assert routing.when.holds(registry_mod.AssemblyContext(visible=frozenset({"write_excel"})))
    # And via the prefix family, which is a separate branch of the condition.
    assert routing.when.holds(registry_mod.AssemblyContext(visible=frozenset({"write_word_from_markdown"})))


def test_the_bootstrap_condition_is_temporal(registry_mod, system_mod) -> None:
    """First-run onboarding ships until the marker lands, then stops.

    A temporal condition in the one shape that needs no turn counter: "first
    run" is "the marker file is absent".
    """
    sections = {s.id: s for s in system_mod._static_registry()}
    pending = sections["static: bootstrap pending"]

    first_run = registry_mod.AssemblyContext(files_present=frozenset({"BOOTSTRAP.md"}))
    later = registry_mod.AssemblyContext(files_present=frozenset({"BOOTSTRAP.md", "BOOTSTRAP_DONE"}))
    no_pack_file = registry_mod.AssemblyContext()

    assert pending.when.holds(first_run), "首轮应该发引导段"
    assert not pending.when.holds(later), "标记已落, 引导段该退场"
    assert not pending.when.holds(no_pack_file), "没有 BOOTSTRAP.md 就没有引导可言"


def test_an_env_condition_defaults_on_and_respects_off(registry_mod) -> None:
    """``WhenEnv`` matches how the runtime reads these flags.

    Unset means on, because that is what the feature itself does; a prompt gate
    that defaulted the other way would withhold guidance for a feature that is
    running.
    """
    cond = registry_mod.WhenEnv("FUSION_MEMORY_ENABLE_JOURNAL")

    assert cond.holds(registry_mod.AssemblyContext())
    assert cond.holds(registry_mod.AssemblyContext(env={"FUSION_MEMORY_ENABLE_JOURNAL": "1"}))
    for off in ("0", "false", "FALSE", "no", "off", " Off "):
        assert not cond.holds(registry_mod.AssemblyContext(env={"FUSION_MEMORY_ENABLE_JOURNAL": off}))


def test_a_skill_condition_is_not_a_file_condition(registry_mod) -> None:
    """``WhenSkill`` is its own kind for a reason.

    Skills resolve against the agent package first and the global skills dir
    second, and in the installer layout the agent root and the user workspace
    are different directories — so a workspace-relative file check would miss a
    skill that is present in the package and drop the section with no error.
    """
    skill = registry_mod.WhenSkill("saving-decision")
    present = registry_mod.AssemblyContext(skill_paths={"saving-decision": "F:/pack/skills/saving-decision/SKILL.md"})

    assert skill.holds(present)
    assert not skill.holds(registry_mod.AssemblyContext())
    # A file of the same name does not satisfy it, and vice versa.
    assert not skill.holds(registry_mod.AssemblyContext(files_present=frozenset({"saving-decision"})))
    # The name set is derived from the paths, so the two cannot disagree.
    assert present.skills_present == frozenset({"saving-decision"})
