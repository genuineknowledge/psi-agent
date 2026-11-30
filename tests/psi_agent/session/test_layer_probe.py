"""Layer source probe: which root each kind of content was actually loaded from.

The worst failure of layered content (several declared roots) is not an error but silently seeing
only one layer: 3 roots declared, 1 read, loading succeeds and the log is clean, but overrides never apply.
Every test here asks whether that case is visible.

* ``roots_declared`` is reported separately from roots seen: 3 declared and 1 seen is a defect;
  3 declared and 3 seen with two at count 0 is a fact.
* Per-layer counts are each layer's contribution before dedup, not the merged result; otherwise
  "two layers of 5 with 2 same-name" cannot be told from "two layers of 4 with none".
* A missing directory and an existing empty one must differ: ``_collect_skill_dirs`` and
  ``load_rules`` both collapse them into one empty list via ``suppress(OSError)`` / ``continue``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from loguru import logger

from psi_agent.session import layer_probe


@pytest.fixture
def probe_lines():
    """Collect loguru INFO messages.

    Uses ``logger.add`` instead of pytest's ``caplog``: loguru does not feed stdlib logging, so ``caplog``
    captures nothing and negative assertions (no ``chosen``) pass vacuously.
    """
    collected: list[str] = []
    handle = logger.add(lambda m: collected.append(m.record["message"]), level="INFO")
    try:
        yield collected
    finally:
        logger.remove(handle)


def _messages(lines: list[str]) -> list[str]:
    return [m for m in lines if "layer_source" in m]


class TestReport:
    """Probe output shape: downstream assertions depend on it."""

    def test_declared_and_seen_are_separate_numbers(self, probe_lines) -> None:
        """3 declared, 1 seen: both numbers must appear; this is the "layering did not land" signal."""
        layer_probe.report("skills", roots_declared=3, per_root=[("shared", 12)])
        (line,) = _messages(probe_lines)
        # "1 of 3" is the defect signal; reporting only total or only declared would lose it.
        assert "1 of 3 roots" in line
        assert "12 from" in line

    def test_empty_layer_is_seen_but_counted_zero(self, probe_lines) -> None:
        """3 declared, 3 seen, two at 0: a fact, not a defect, so it must look different from the previous case."""
        layer_probe.report(
            "skills",
            roots_declared=3,
            per_root=[("shared", 12), ("team", 0), ("user", 0)],
        )
        (line,) = _messages(probe_lines)
        assert "3 of 3 roots" in line
        # Per-layer counts must appear for each layer, or "team is empty" and "team was not read"
        # look the same in the log.
        assert "shared=12" in line
        assert "team=0" in line
        assert "user=0" in line

    def test_no_root_seen_at_all(self, probe_lines) -> None:
        """No root seen: report 0 of N rather than staying silent."""
        layer_probe.report("systems", roots_declared=1, per_root=[])
        (line,) = _messages(probe_lines)
        assert "0 from 0 of 1 roots" in line
        assert "(none)" in line

    def test_single_value_kind_reports_which_layer_won(self, probe_lines) -> None:
        """systems is single-valued (one system.py wins, no merge), so the winning layer must be reported."""
        layer_probe.report(
            "systems",
            roots_declared=2,
            per_root=[("shared", 1)],
            chosen="shared",
        )
        (line,) = _messages(probe_lines)
        assert "chosen=shared" in line

    def test_no_winner_when_nothing_was_seen(self, probe_lines) -> None:
        """No ``chosen`` when no root was seen: it would claim a layer won when nothing loaded.

        Callers pass an empty chosen (see ``system_prompt._load_module``);
        passing a layer name unconditionally would make "rules came from shared" and "no rules loaded"
        look the same in the log.
        """
        layer_probe.report("chat_api_rules", roots_declared=1, per_root=[], chosen="")
        (line,) = _messages(probe_lines)
        assert "0 from 0 of 1 roots" in line
        assert "chosen=" not in line

    def test_merge_kind_omits_chosen(self, probe_lines) -> None:
        """Merge semantics (skills) have no single winner, so ``chosen`` must not be reported."""
        layer_probe.report("skills", roots_declared=2, per_root=[("shared", 3)])
        (line,) = _messages(probe_lines)
        assert "chosen=" not in line

    def test_total_differs_from_per_root_sum_under_override(self, probe_lines) -> None:
        """Per-layer counts sum to total: callers pass pre-dedup contributions.

        This pins the meaning, not the arithmetic: if callers passed deduped counts, same-name overrides
        would become invisible.
        """
        layer_probe.report("skills", roots_declared=2, per_root=[("a", 5), ("b", 5)])
        (line,) = _messages(probe_lines)
        assert "10 from 2 of 2 roots" in line


class TestRootName:
    """Layer names come from the declaration, not from paths; consistent with the layer_id in ``content_roots.py``."""

    def test_declared_name_wins_over_path_basename(self) -> None:
        declared = {"shared": Path("X:/mnt/pkg-v3")}
        assert layer_probe.root_name(Path("X:/mnt/pkg-v3"), declared) == "shared"

    def test_child_path_resolves_to_its_declared_root(self) -> None:
        """The probe often gets a sub-path such as ``<root>/skills``; it must still map to the declared layer name."""
        declared = {"user": Path("X:/mnt/data")}
        assert layer_probe.root_name(Path("X:/mnt/data/user-0001/skills"), declared) == "user"

    def test_falls_back_to_basename_when_undeclared(self) -> None:
        """Without a declaration, fall back to the directory name; this is the single-root path."""
        assert layer_probe.root_name(Path("X:/mnt/workspace")) == "workspace"

    def test_unrelated_path_does_not_borrow_a_declared_name(self) -> None:
        """A path outside every declared root must never be attributed to a layer."""
        declared = {"shared": Path("X:/mnt/pkg")}
        assert layer_probe.root_name(Path("X:/other/place"), declared) == "place"
