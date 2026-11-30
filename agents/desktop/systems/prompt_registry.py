"""The base prompt as a registry of sections, each with the condition that sends it.

The base prompt stays small only if every section has to justify shipping.
When a new section is one more line in an unconditional ``for`` loop, nothing
asks whether it has to go out on every turn, and deleted or merged guidance
grows back.

So the assembly reads a registry instead. Every section carries:

* ``id`` — stable, independent of wording. Criteria and logs key off it, so
  rewording a section does not move its identity.
* ``when`` — the condition under which it ships, as data rather than as an
  ``if`` at a call site. ``Always`` is a claim that has to be defended.
* ``reason`` — why it is resident. Required when ``when`` is ``Always``, which
  is the whole point: the author of a new section has to answer "why does this go
  out on every single turn" in the diff, not in review.
* ``layer`` — ``base`` for what an agent pack may override, ``pack`` for what
  is private to this one.

The condition kinds here were **not** designed up front. They are the ones
read back off the call sites the registry replaced:

=====================  ==================================================
``Always``             15 sections, the ones no condition could be found for
``WhenTool``           usage guidance, gated on the tool being *visible*
``WhenFile``           operator-dropped files (``BOOTSTRAP.md``, ``USER.md``)
``WhenNotFile``        the ``BOOTSTRAP_DONE`` marker — a *time* condition
``WhenEnv``            Fusion Memory's ``FUSION_MEMORY_ENABLE_JOURNAL``
``WhenSkill``          a skill's ``SKILL.md`` resolved across two roots
=====================  ==================================================

A temporal condition does not need a new kind: "first run" *is* "the marker
file is absent", so ``WhenNotFile`` expresses it. ``WhenEnv`` and
``WhenSkill`` are not forced into the other four: an env var is not a file, and a skill path
resolves against the agent package *then* the global skills dir
(``_resolve_skill_path``), so checking a workspace-relative file would look in
the wrong root under the installer layout and silently drop the section.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Literal, Protocol, runtime_checkable

# ``base`` sections are the ones an agent pack is expected to be able to
# override; ``pack`` marks what is specific to this pack and has no business
# being inherited. Nothing enforces the distinction yet — it is recorded now
# because the information is only cheap to capture while the section is being
# written.
Layer = Literal["base", "pack"]


@runtime_checkable
class Condition(Protocol):
    """When a section ships.

    A protocol rather than a base class so a condition is just data with a
    ``holds`` method: the registry is built at import time, long before there
    is a workspace or a tool list to evaluate against, so the decision has to
    be deferrable to assembly time.
    """

    def holds(self, ctx: AssemblyContext) -> bool:
        """Whether the section this guards goes into the prompt."""
        ...

    def describe(self) -> str:
        """Human-readable form, for failure messages and the itemised log."""
        ...


@dataclass(frozen=True)
class AssemblyContext:
    """Everything the conditions are allowed to look at.

    Passed in rather than read from the environment inside ``holds`` so a test
    can state the world in one literal instead of patching the filesystem, and
    so every input to a gating decision is visible in one place.

    ``visible`` is the surface the model can *see* — the registry narrowed by
    the exposure manifest, already corrected for ``PSI_TOOL_EXPOSURE`` by
    ``_gating_tool_names``. Deliberately not the full registry: gating usage
    text on a tool the model cannot see is what made three sections read as
    conditional while shipping unconditionally.
    """

    visible: frozenset[str] = frozenset()
    """Tool names the model can see this turn."""

    files_present: frozenset[str] = frozenset()
    """Workspace-relative names that exist, e.g. ``BOOTSTRAP.md``."""

    skill_paths: Mapping[str, str] = field(default_factory=dict)
    """Skill name → the resolved ``SKILL.md`` path, for skills that resolved.

    A mapping rather than a name set because the sections that gate on a skill
    also quote its path, and the resolution is the expensive half. Keeping both
    in one place is what stops a section from being told a skill is present and
    then having no path to cite — the two cannot disagree if there is only one
    of them.
    """

    env: Mapping[str, str] = field(default_factory=dict)
    """The environment the env conditions read."""

    @property
    def skills_present(self) -> frozenset[str]:
        """Skill names whose ``SKILL.md`` resolved, e.g. ``saving-decision``."""
        return frozenset(self.skill_paths)


@dataclass(frozen=True)
class Always:
    """Resident. Requires a ``reason`` on the section.

    Not a default to fall back on when no condition comes to mind: this is the
    expensive case, paid on every turn of every conversation, and the ceiling
    criterion sums exactly these.
    """

    def holds(self, ctx: AssemblyContext) -> bool:
        return True

    def describe(self) -> str:
        return "always"


@dataclass(frozen=True)
class WhenTool:
    """Ships when the tools it documents are visible.

    ``mode`` is three-valued because all three shapes are already in use and
    collapsing them would change behaviour:

    * ``any`` — any one of the names (``bash``/``powershell``/``python_run``:
      the section is worth sending if the model has a shell at all).
    * ``all`` — every name (Fusion Memory needs its three tools together; two
      of three is a half-working memory, which is worse than none).
    * ``prefix`` — any name starting with one of them (``subagent_``,
      ``write_word``: the text names a family, and the manifest may declare any
      member of it).
    """

    names: frozenset[str]
    mode: Literal["any", "all", "prefix"] = "any"

    def holds(self, ctx: AssemblyContext) -> bool:
        if self.mode == "all":
            return self.names <= ctx.visible
        if self.mode == "prefix":
            return any(tool.startswith(p) for p in self.names for tool in ctx.visible)
        return bool(self.names & ctx.visible)

    def describe(self) -> str:
        joined = ", ".join(sorted(self.names))
        return f"tool {self.mode}({joined})"


@dataclass(frozen=True)
class WhenFile:
    """Ships while a workspace file exists.

    For operator- and user-placed content only. A file that ships *inside* the
    pack makes this permanently true, which is how ``BOOTSTRAP.md`` kept its
    five first-run sections resident for the life of every conversation — the
    gate was real and the condition was simply always met. Pair with
    ``WhenNotFile`` when the thing being expressed is "not yet done".
    """

    name: str

    def holds(self, ctx: AssemblyContext) -> bool:
        return self.name in ctx.files_present

    def describe(self) -> str:
        return f"file exists({self.name})"


@dataclass(frozen=True)
class WhenNotFile:
    """Ships until a marker file appears. The temporal condition.

    This is the answer to "does ``when`` need to express first-run / turn-N"
    It does, and a marker file is enough:
    ``BOOTSTRAP_DONE`` turns "first run" into a filesystem fact, which is
    inspectable, revertible by deleting one empty file, and needs no turn
    counter threaded through the assembly.
    """

    name: str

    def holds(self, ctx: AssemblyContext) -> bool:
        return self.name not in ctx.files_present

    def describe(self) -> str:
        return f"file absent({self.name})"


@dataclass(frozen=True)
class WhenEnv:
    """Ships unless an env var is switched off.

    ``off_values`` matches the kernel's own parsing of these flags, so a
    deployment that writes ``FUSION_MEMORY_ENABLE_JOURNAL=false`` gets the same
    answer from the prompt gate as from the feature itself. Default-on: an
    unset variable means the feature is on, which is what the runtime does.
    """

    name: str
    off_values: frozenset[str] = frozenset({"0", "false", "no", "off"})

    def holds(self, ctx: AssemblyContext) -> bool:
        raw = ctx.env.get(self.name, "").strip().casefold()
        return raw not in self.off_values if raw else True

    def describe(self) -> str:
        return f"env on({self.name})"


@dataclass(frozen=True)
class WhenSkill:
    """Ships when a skill's ``SKILL.md`` resolves.

    Distinct from ``WhenFile`` on purpose. Skills are looked up in the agent
    package first and the global skills dir second (``_resolve_skill_path``),
    and in the installer layout the agent root and the user workspace are
    different directories. A workspace-relative file check would miss a skill
    that is present in the package, and the section would vanish with no error
    — the same class of silent failure that made the saving rule set resolve
    its path instead of hardcoding one.
    """

    name: str

    def holds(self, ctx: AssemblyContext) -> bool:
        return self.name in ctx.skills_present

    def describe(self) -> str:
        return f"skill resolves({self.name})"


@dataclass(frozen=True)
class Not:
    """Ships when its member does not hold.

    Added for the one shape the other kinds cannot state: an either/or where a
    section is the *fallback* for another section's condition. The saving gate
    is that — a full rule set when ``saving-decision`` resolves, a three-rule
    stub when it does not — and the pair is resident even though neither half
    is, because exactly one always ships.

    Writing the fallback as a separate predicate would let the two drift into
    overlapping or into a gap, and a gap here means the base silently loses the
    saving discipline entirely. Negating the first condition makes that
    impossible by construction.

    ``WhenNotFile`` predates this and stays: bootstrap reads as a statement
    about a marker's absence rather than as the complement of anything.
    """

    inner: Condition

    def holds(self, ctx: AssemblyContext) -> bool:
        return not self.inner.holds(ctx)

    def describe(self) -> str:
        return f"not({self.inner.describe()})"


@dataclass(frozen=True)
class AnyOf:
    """Ships when any member holds.

    Exists for one real case: artifact routing rides on a set of tool names
    *or* a prefix family, which no single ``WhenTool`` mode expresses. Kept
    deliberately thin — a registry whose conditions need arbitrary boolean
    algebra has stopped being inspectable, which was the point of the registry.
    """

    options: tuple[Condition, ...]

    def holds(self, ctx: AssemblyContext) -> bool:
        return any(option.holds(ctx) for option in self.options)

    def describe(self) -> str:
        return " or ".join(option.describe() for option in self.options)


@dataclass(frozen=True)
class AllOf:
    """Ships when every member holds.

    Used by the bootstrap sections, which are "the file is here" *and* "the
    run is not finished" — two conditions of different kinds, which is why
    neither ``WhenFile`` nor ``WhenNotFile`` could carry it alone.
    """

    parts: tuple[Condition, ...]

    def holds(self, ctx: AssemblyContext) -> bool:
        return all(part.holds(ctx) for part in self.parts)

    def describe(self) -> str:
        return " and ".join(part.describe() for part in self.parts)


@dataclass(frozen=True)
class Section:
    """One fragment of the base prompt, with the condition that sends it.

    ``text`` is a callable as often as it is a string: several sections embed a
    resolved absolute path or the tool list, so their text is not known until
    assembly. Holding a thunk keeps those in the registry rather than stranding
    them as special cases outside it — a section the registry cannot describe
    is a section the criteria cannot check.
    """

    id: str
    """Stable identifier. Criteria and logs key off this, not the wording."""

    text: str | Callable[[AssemblyContext], str]
    """The fragment, or a thunk producing it at assembly time."""

    when: Condition
    """The condition under which it ships."""

    layer: Layer = "base"
    """``base`` if an agent pack may override it, ``pack`` if private."""

    reason: str = ""
    """Why it is resident. Mandatory when ``when`` is ``Always``."""

    label: str = ""
    """Budget label. Defaults to ``id``; set when the two must differ to keep
    an existing itemised-log key stable."""

    def budget_label(self) -> str:
        return self.label or self.id

    def render(self, ctx: AssemblyContext) -> str:
        if isinstance(self.text, str):
            return self.text
        return self.text(ctx)


def resident(sections: Iterable[Section]) -> list[Section]:
    """The sections that ship on every turn, whatever the workspace.

    What the ceiling criterion sums. Reads the declared condition rather than
    evaluating against some sample context on purpose: a section that happens
    to be gated-on today is not resident, and counting it as such would make
    the ceiling drift with the exposure manifest.
    """
    return [section for section in sections if isinstance(section.when, Always)]


def env_snapshot(names: Iterable[str]) -> dict[str, str]:
    """The env vars the registry's conditions read, and nothing else.

    Narrowed rather than handing over ``os.environ`` so the context stays a
    value that a test can print and a reader can audit.
    """
    return {name: os.environ.get(name, "") for name in names}
