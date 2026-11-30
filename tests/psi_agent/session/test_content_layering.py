"""Multi-root content layering: skills / triggers / systems are looked up across several roots in declared order.

Each test checks two things, and both are needed:

1. Behavior: the nearest layer wins, and farther layers are still read.
2. Observability: the probe line changes from ``1 of 1`` to ``N of M``.

Behavior alone passes when the probe is blind. The probe alone passes when the log says
``3 of 3`` but only one layer was read.

Rules pinned here:

* Same-name entries are replaced whole, never merged per field
  (``test_override_replaces_whole_entry``).
* systems is single-valued: one system.py wins, so the probe reports ``chosen``.
* ``test_lower_layer_still_reported_under_override`` pins that an overridden layer is still counted.

With ``PSI_CONTENT_ROOTS`` unset, behavior and the probe line shape must not change
(``TestSingleRootUnchanged``).
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest
from loguru import logger

from psi_agent.session import content_roots as cr
from psi_agent.session.content_roots import AGENT_ROOT_NAME, ContentRoot
from psi_agent.session.system_prompt import SystemPrompt
from psi_agent.session.trigger_registry import TriggerRegistry


@pytest.fixture
def probe_lines():
    """Collect loguru INFO messages.

    Uses ``logger.add`` instead of pytest's ``caplog``: loguru does not feed stdlib logging,
    so ``caplog`` captures nothing and negative assertions pass vacuously.
    """
    collected: list[str] = []
    handle = logger.add(lambda m: collected.append(m.record["message"]), level="INFO")
    try:
        yield collected
    finally:
        logger.remove(handle)


def _probe(lines: list[str], kind: str) -> str:
    """The single probe line for *kind*. Two lines would double-count."""
    matched = [m for m in lines if "layer_source" in m and f" {kind}: " in m]
    assert len(matched) == 1, f"expected exactly one {kind} probe line, got {matched}"
    return matched[0]


def _write_trigger(root: Path, name: str, *, event: str = "demo.event", extra: str = "") -> None:
    """Write a minimal loadable TRIGGER.md. *extra* appends frontmatter lines."""
    target = root / "triggers" / name
    target.mkdir(parents=True, exist_ok=True)
    body = textwrap.dedent(f"""\
        ---
        name: {name}
        event: {event}
        {extra}
        ---
        body of {name}
        """)
    (target / "TRIGGER.md").write_text(body, encoding="utf-8")


def _write_system(root: Path, marker: str) -> None:
    """Write a system.py whose ``system_prompt_builder`` returns *marker*.

    Tests must call the builder and compare the result: another module of the same name on
    ``sys.path`` would otherwise satisfy a load-only check.
    """
    target = root / "systems"
    target.mkdir(parents=True, exist_ok=True)
    (target / "system.py").write_text(
        textwrap.dedent(f"""\
            async def system_prompt_builder():
                return {marker!r}
            """),
        encoding="utf-8",
    )


def _roots(*pairs: tuple[str, Path]) -> list[ContentRoot]:
    """Build roots from ``(name, path)`` pairs in ascending priority; the last is nearest."""
    return [ContentRoot(name=name, path=path, priority=i * 10) for i, (name, path) in enumerate(pairs)]


class TestTriggersAcrossRoots:
    """triggers: entries merge across roots; same name is replaced whole."""

    @pytest.mark.anyio
    async def test_merges_entries_from_every_root(self, tmp_path: Path, probe_lines) -> None:
        """Each root has its own trigger: both load and the probe reports 2 of 2."""
        shared, user = tmp_path / "shared", tmp_path / "user"
        _write_trigger(shared, "from-shared")
        _write_trigger(user, "from-user")

        registry = await TriggerRegistry.load_content_roots(_roots(("shared", shared), ("user", user)))

        assert sorted(t.name for t in registry.triggers) == ["from-shared", "from-user"]
        line = _probe(probe_lines, "triggers")
        assert "2 from 2 of 2 roots" in line
        assert "shared=1" in line
        assert "user=1" in line

    @pytest.mark.anyio
    async def test_nearest_root_wins_same_name(self, tmp_path: Path, probe_lines) -> None:
        """Same name: the nearest root (user) wins."""
        shared, user = tmp_path / "shared", tmp_path / "user"
        _write_trigger(shared, "same-name", event="shared.event")
        _write_trigger(user, "same-name", event="user.event")

        registry = await TriggerRegistry.load_content_roots(_roots(("shared", shared), ("user", user)))

        # One entry, not two: identity is the name. Deduplicating by path would fire both.
        assert len(registry.triggers) == 1
        assert registry.triggers[0].event == "user.event"

    @pytest.mark.anyio
    async def test_lower_layer_still_reported_under_override(self, tmp_path: Path, probe_lines) -> None:
        """An overridden layer is still counted: the probe reports per-layer contributions before dedup."""
        shared, user = tmp_path / "shared", tmp_path / "user"
        _write_trigger(shared, "same-name", event="shared.event")
        _write_trigger(user, "same-name", event="user.event")

        registry = await TriggerRegistry.load_content_roots(_roots(("shared", shared), ("user", user)))

        assert len(registry.triggers) == 1
        line = _probe(probe_lines, "triggers")
        assert "shared=1" in line
        assert "user=1" in line
        assert "2 from 2 of 2 roots" in line

    @pytest.mark.anyio
    async def test_override_replaces_whole_entry(self, tmp_path: Path) -> None:
        """Whole-entry replacement, not a field merge.

        The far trigger has ``source: im`` and the near one does not; ``source`` must end up empty.
        """
        shared, user = tmp_path / "shared", tmp_path / "user"
        _write_trigger(shared, "same-name", extra="source: im")
        _write_trigger(user, "same-name")

        registry = await TriggerRegistry.load_content_roots(_roots(("shared", shared), ("user", user)))

        (trigger,) = registry.triggers
        assert trigger.source == "", "字段级 merge 把远层的 source 带过来了"

    @pytest.mark.anyio
    async def test_missing_layer_differs_from_empty_layer(self, tmp_path: Path, probe_lines) -> None:
        """A missing layer and an empty layer produce different probe output.

        Missing is not counted (2 of 3); empty is counted as 0 (``empty=0``).
        """
        shared, empty, absent = tmp_path / "shared", tmp_path / "empty", tmp_path / "absent"
        _write_trigger(shared, "only")
        (empty / "triggers").mkdir(parents=True)  # exists but empty

        registry = await TriggerRegistry.load_content_roots(
            _roots(("shared", shared), ("empty", empty), ("absent", absent))
        )

        assert [t.name for t in registry.triggers] == ["only"]
        line = _probe(probe_lines, "triggers")
        # 3 declared, 2 seen (the absent root has no directory).
        assert "1 from 2 of 3 roots" in line
        assert "empty=0" in line, "存在但空的层必须被看见并报 0"
        assert "absent" not in line, "不存在的层不该出现在逐层计数里"

    @pytest.mark.anyio
    async def test_refresh_targets_the_writable_top_root(self, tmp_path: Path) -> None:
        """``work_dir`` is the nearest root, the only user-writable layer.

        Pointing elsewhere makes ``refresh()`` reload the read-only layer and miss new triggers silently.
        """
        shared, user = tmp_path / "shared", tmp_path / "user"
        _write_trigger(shared, "a")
        _write_trigger(user, "b")

        registry = await TriggerRegistry.load_content_roots(_roots(("shared", shared), ("user", user)))

        assert registry._work_dir == user / "triggers"


class TestSystemsSingleValue:
    """systems: single-valued; one system.py wins, no merge."""

    @pytest.mark.anyio
    async def test_nearest_root_with_a_module_wins(self, tmp_path: Path, probe_lines) -> None:
        """Both roots have system.py: the nearest wins and ``chosen`` names it.

        Calls the builder and checks its return value; a load-only check can pass on a same-named module.
        """
        shared, user = tmp_path / "shared", tmp_path / "user"
        _write_system(shared, "SHARED_SYSTEM")
        _write_system(user, "USER_SYSTEM")

        prompt = await SystemPrompt.from_content_roots(_roots(("shared", shared), ("user", user)), session_id="s1")

        assert await prompt._builder() == "USER_SYSTEM"
        line = _probe(probe_lines, "systems")
        assert "chosen=user" in line

    @pytest.mark.anyio
    async def test_falls_through_to_a_lower_root(self, tmp_path: Path, probe_lines) -> None:
        """When the nearest root has no system.py, lookup falls through to lower roots."""
        shared, user = tmp_path / "shared", tmp_path / "user"
        _write_system(shared, "SHARED_SYSTEM")
        (user / "systems").mkdir(parents=True)  # directory, no system.py

        prompt = await SystemPrompt.from_content_roots(_roots(("shared", shared), ("user", user)), session_id="s2")

        assert await prompt._builder() == "SHARED_SYSTEM"
        line = _probe(probe_lines, "systems")
        assert "chosen=shared" in line

    @pytest.mark.anyio
    async def test_lower_module_still_reported_when_shadowed(self, tmp_path: Path, probe_lines) -> None:
        """A shadowed system.py is still reported; returning at the first hit would hide it."""
        shared, user = tmp_path / "shared", tmp_path / "user"
        _write_system(shared, "SHARED_SYSTEM")
        _write_system(user, "USER_SYSTEM")

        await SystemPrompt.from_content_roots(_roots(("shared", shared), ("user", user)), session_id="s3")

        line = _probe(probe_lines, "systems")
        assert "shared=1" in line
        assert "user=1" in line
        assert "2 from 2 of 2 roots" in line

    @pytest.mark.anyio
    async def test_agent_path_follows_the_winning_root(self, tmp_path: Path) -> None:
        """``agent_path`` is the winning root, not the nearest one.

        hooks resolve ``SOUL.md`` / ``USER.md`` from it (``_agent_kwargs``); the nearest root would leak files.
        """
        shared, user = tmp_path / "shared", tmp_path / "user"
        _write_system(shared, "SHARED_SYSTEM")
        (user / "systems").mkdir(parents=True)

        prompt = await SystemPrompt.from_content_roots(_roots(("shared", shared), ("user", user)), session_id="s4")

        assert prompt._agent_path == shared

    @pytest.mark.anyio
    async def test_no_module_anywhere_reports_no_winner(self, tmp_path: Path, probe_lines) -> None:
        """No system.py anywhere: report 0 of N and no ``chosen``."""
        a, b = tmp_path / "a", tmp_path / "b"
        a.mkdir()
        b.mkdir()

        prompt = await SystemPrompt.from_content_roots(_roots(("shared", a), ("user", b)), session_id="s5")

        assert await prompt._builder() == ""  # default empty prompt
        line = _probe(probe_lines, "systems")
        assert "0 from 0 of 2 roots" in line
        assert "chosen=" not in line


class TestLadderConstruction:
    """Ladder construction is shared by all four content kinds."""

    def test_agent_root_goes_on_top(self, tmp_path: Path) -> None:
        """The agent root is the nearest layer, named by a stable name rather than its path.

        A path-derived name would give every workspace its own layer id and defeat the compile cache.
        """
        roots = cr.parse_content_roots(f"shared={tmp_path / 'o'}")
        ladder = cr.roots_with_agent_top(tmp_path / "agent", roots)

        assert [r.name for r in ladder] == ["shared", AGENT_ROOT_NAME]
        assert ladder[-1].priority > ladder[0].priority

    def test_unset_env_yields_agent_root_alone(self, tmp_path: Path) -> None:
        """No declared roots: a one-step ladder with the agent directory."""
        ladder = cr.roots_with_agent_top(tmp_path / "agent", [])

        assert len(ladder) == 1
        assert ladder[0].path == tmp_path / "agent"

    def test_agent_root_already_declared_is_not_duplicated(self, tmp_path: Path) -> None:
        """An agent root already declared is not appended again; its name and rank are kept.

        A duplicate would double-count the layer and split the cache by layer id.
        """
        agent = tmp_path / "user"
        roots = cr.parse_content_roots(f"shared={tmp_path / 'o'}{__import__('os').pathsep}user={agent}")
        ladder = cr.roots_with_agent_top(agent, roots)

        assert [r.name for r in ladder] == ["shared", "user"]


class TestSingleRootUnchanged:
    """With ``PSI_CONTENT_ROOTS`` unset, behavior and log shape are unchanged."""

    @pytest.mark.anyio
    async def test_trigger_single_root_probe_shape(self, tmp_path: Path, probe_lines) -> None:
        """Single-directory ``load()`` still reports 1 of 1 with the directory name as layer name."""
        _write_trigger(tmp_path, "only")

        registry = await TriggerRegistry.load(tmp_path / "triggers")

        assert [t.name for t in registry.triggers] == ["only"]
        line = _probe(probe_lines, "triggers")
        assert "1 from 1 of 1 roots" in line
        assert "triggers=1" in line

    @pytest.mark.anyio
    async def test_system_single_root_probe_shape(self, tmp_path: Path, probe_lines) -> None:
        """Single-root ``from_workspace()`` still reports 1 of 1 and ``chosen`` is the directory name."""
        _write_system(tmp_path, "ONLY_SYSTEM")

        prompt = await SystemPrompt.from_workspace(tmp_path, session_id="s6")

        assert await prompt._builder() == "ONLY_SYSTEM"
        line = _probe(probe_lines, "systems")
        assert "1 from 1 of 1 roots" in line
        assert f"chosen={tmp_path.name}" in line

    @pytest.mark.anyio
    async def test_one_root_ladder_reports_one_of_one(self, tmp_path: Path, probe_lines) -> None:
        """One root through the layered entry reports 1 of 1, the same shape as the single-root path."""
        _write_trigger(tmp_path, "only")
        ladder = cr.roots_with_agent_top(tmp_path, [])

        registry = await TriggerRegistry.load_content_roots(ladder)

        assert [t.name for t in registry.triggers] == ["only"]
        line = _probe(probe_lines, "triggers")
        assert "1 from 1 of 1 roots" in line
