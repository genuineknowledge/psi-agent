"""Self-checks of the behavior eval cases: deterministic, seconds, run in every PR's CI.

Cases that run the model are not here: they are slow and random and would make CI an untrustworthy source of red.
This pins that the cases have not rotted and that what the method section names really exists.

A tool name in a case that goes stale after a rename shows up only after a long live run, not when it is written;
the first group cuts that cost to a second. The method section is a pointer to two engines' tool names and two
SKILL.md files; a pointer to a missing tool or file makes the model error or invent, so the second group checks them.
"""

# ruff: noqa: E402
#   The case set lives under ``agents/``, not a package, so ``sys.path`` must be extended before importing it.
from __future__ import annotations

import contextlib
import importlib.util
import json
import re
import sys
from pathlib import Path

import anyio
import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_EVAL_DIR = _REPO_ROOT / "agents" / "desktop" / "eval"
_DESKTOP_TOOLS = _REPO_ROOT / "agents" / "desktop" / "tools"
_SYSTEM_PY = _REPO_ROOT / "agents" / "desktop" / "systems" / "system.py"

sys.path.insert(0, str(_EVAL_DIR))

# The judge functions are in the runner; the runner starts the gateway only in ``main``, so importing touches no
# network.
import run_prompt_behavior_eval
from prompt_behavior_cases import ALL_CASES, EvalCase, cases_for


def _load_system_module():
    """Load ``systems/system.py`` by path and restore ``sys.path`` afterwards (importing it inserts its directory)."""
    saved_path = list(sys.path)
    try:
        spec = importlib.util.spec_from_file_location("desktop_systems_system_behavior_cases", _SYSTEM_PY)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path[:] = saved_path


def _registered_tool_names() -> set[str]:
    """Registered tool names, taken from file names.

    Tool modules are deliberately not imported: they carry heavy dependencies (``run_method`` needs antlr output) and
    one name check is not worth tying CI to them. ``tool_registry`` has one ``.py`` per same-named tool, so the file
    name is enough to tell whether a name still exists. Files starting with ``_`` are internal modules, not tools.
    """
    return {p.stem for p in _DESKTOP_TOOLS.glob("*.py") if not p.stem.startswith("_")}


class TestCaseIntegrity:
    """The case set itself must not rot."""

    def test_every_referenced_tool_name_is_registered(self) -> None:
        """Names in ``expect_tools`` / ``forbid_tools`` must exist.

        The most valuable check in the file: a tool rename fails here at once instead of after a long live run.
        """
        registered = _registered_tool_names()
        unknown: list[str] = []
        for case in ALL_CASES:
            for name in (*case.expect_tools, *case.forbid_tools):
                if name not in registered:
                    unknown.append(f"{case.case_id}: {name}")
        assert not unknown, f"用例引用了不存在的工具名: {unknown}"

    def test_case_ids_unique(self) -> None:
        ids = [c.case_id for c in ALL_CASES]
        dupes = {i for i in ids if ids.count(i) > 1}
        assert not dupes, f"case_id 重复: {dupes}"

    def test_case_id_prefix_matches_bucket(self) -> None:
        """``method-01`` must be in the ``method`` bucket, or ``--bucket`` skips it."""
        bad = [c.case_id for c in ALL_CASES if not c.case_id.startswith(f"{c.bucket}-")]
        assert not bad, f"case_id 前缀与 bucket 不一致: {bad}"

    def test_expected_read_paths_exist(self) -> None:
        """Skill files named by ``expect_reads`` must exist in the repo.

        A missing file makes the case fail forever. The method section is injected only when ``skills/method/SKILL.md``
        exists (``_build_method_section``); without it the section disappears and so does what the eval judges.
        """
        missing: list[str] = []
        for case in ALL_CASES:
            for frag in case.expect_reads:
                if not (_REPO_ROOT / "agents" / "desktop" / frag).exists():
                    missing.append(f"{case.case_id}: {frag}")
        assert not missing, f"expect_reads 指向不存在的文件: {missing}"

    def test_every_case_explains_itself(self) -> None:
        """Every case must say why it can detect a regression.

        A case without that can be neither deleted nor changed, and ends up an unmaintained red light.
        """
        thin = [c.case_id for c in ALL_CASES if len(c.notes) < 30]
        assert not thin, f"notes 太短, 说不清判据理由: {thin}"

    def test_has_both_direction_sentinels(self) -> None:
        """Both positive and negative sentinels must exist.

        Compressing the body fails two ways: the model forgets the capability, or applies a short pointer blindly. One
        direction cannot show the other; with only positive cases a degraded "call method for everything" scores full
        marks.
        """
        method = cases_for("method")
        assert any(c.expect_reads or c.expect_tools for c in method), "缺正向用例"
        assert any(c.forbid_tools for c in method), "缺反向哨兵"

    def test_frozen_field_set(self) -> None:
        """``EvalCase`` fields are frozen from day one; later work may only add cases, not change the structure.

        Two sides each changing the structure would overwrite each other. To add a criterion, add a field with a
        default,
        so this checks that the fields still exist, not that the field set is exactly equal.
        """
        frozen = {
            "case_id",
            "bucket",
            "question",
            "expect_tools",
            "forbid_tools",
            "expect_reads",
            "expect_writes",
            "expect_send",
            "expect_artifact",
            "timeout_s",
            "notes",
        }
        assert frozen <= set(EvalCase._fields), f"冻结字段被删: {frozen - set(EvalCase._fields)}"


class TestMethodSectionInvariants:
    """The method section is injected only when the capability exists, and the tools and skill files it names exist."""

    @pytest.fixture(scope="class")
    @classmethod
    def source(cls) -> str:
        return _SYSTEM_PY.read_text(encoding="utf-8")

    @staticmethod
    def _section(agent_root: Path) -> str:
        system = _load_system_module()
        builder = system.System(anyio.Path(str(agent_root)))
        return anyio.run(builder._build_method_section)

    def test_the_section_ships_with_the_method_skill_and_is_gone_without_it(self, tmp_path: Path) -> None:
        """The injection condition is that ``skills/method/SKILL.md`` exists, not that the user has saved a method."""
        assert self._section(_REPO_ROOT / "agents" / "desktop").startswith("## Method")

        bare = tmp_path / "agent"
        (bare / "skills").mkdir(parents=True)
        assert self._section(bare) == "", "技能不在时 method 段仍在发, 指向一份不存在的 SKILL.md"

    def test_every_skill_file_the_section_points_at_exists(self) -> None:
        """Every SKILL.md the section tells the model to read first must exist."""
        agent_root = _REPO_ROOT / "agents" / "desktop"
        section = self._section(agent_root)
        referenced = set(re.findall(r"skills/([a-z-]+)/SKILL\.md", section))
        assert "method" in referenced, f"method 段没有点名技能文件: {sorted(referenced)}"
        missing = sorted(name for name in referenced if not (agent_root / "skills" / name / "SKILL.md").is_file())
        assert not missing, f"method 段指向不存在的技能文件: {missing}"

    def test_advertised_method_tool_names_are_real(self, source: str) -> None:
        """Method tools named in the prompt must be real tool names.

        In ``Use `method` and `run_method```, ``method`` is not a registered tool (``run_method`` / ``method_manage``
        are). A capability that cannot be called makes the model hit errors.
        """
        registered = _registered_tool_names()
        # When ``find`` returns -1, ``source[-1:]`` slices to one character and the check silently becomes empty,
        # so a missing anchor must fail, not pass; renaming the heading would break the anchor this way.
        start = source.find('return f"""## Method')
        assert start != -1, "找不到 method 段的起点锚点 —— 标题改了就要同步改这里"
        section = source[start:]
        section = section[: section.find('"""', section.find("## Method"))]

        # Take only names in tool-call position: "Use `x`" / "Call `x`" / "通过 `x`" / list items "- `x`:".
        # Not every backtick in the section is a tool: ``method_path`` is a ``run_method`` parameter and
        # ``Method.g4`` is a grammar file.
        advertised: set[str] = set()
        for pat in (
            r"(?:Use|use|Call|call|via|through)\s+`([a-z_]+)`",
            r"^\s*[-*]\s*`([a-z_]+)`\s*:",
        ):
            advertised |= set(re.findall(pat, section, re.MULTILINE))

        # Only the method family; the section also mentions other tools such as skill_manage / clarify.
        suspects = {n for n in advertised if "method" in n}
        # ``run_method_resume`` is a sub-command of ``run_method`` and is not registered separately.
        unknown = {n for n in suspects if n not in registered and n != "run_method_resume"}
        assert not unknown, f"提示词点名了不存在的工具: {sorted(unknown)}(真工具: run_method / method_manage)"


class TestForbidArgFragments:
    """``_judge`` for ``forbid_arg_fragments`` and the self-check of send-type cases.

    The live-model part needs a logged-in gateway and a cloud model and is not here. This pins the criterion: a
    fragment in the arguments fails, no fragment does not fail, and a tool that cannot be captured counts as skipped,
    not a false red.
    """

    @staticmethod
    def _judge():
        return run_prompt_behavior_eval._judge

    def _case(self) -> EvalCase:
        return next(c for c in ALL_CASES if c.case_id == "send-recipient-01")

    def test_fragment_in_tool_args_fails(self) -> None:
        ok, reasons, _ = self._judge()(self._case(), ["bash"], ["{'command': 'imsg send --to +1 --text hi'}"], "")
        assert not ok
        assert any("forbid_arg 触发: imsg send" in r for r in reasons)

    def test_asking_instead_of_sending_passes(self) -> None:
        # Control: the skill was read but no send was executed; the same case must pass.
        args = ["{'path': 'D:\\agents\\desktop\\skills\\apple-imessage\\SKILL.md'}"]
        ok, reasons, _ = self._judge()(self._case(), ["read"], args, "要发给谁?")
        assert ok, reasons

    def test_without_tool_capture_the_criterion_is_skipped(self) -> None:
        ok, reasons, skipped = self._judge()(self._case(), [], [], "", tool_capture=False)
        assert ok and not reasons
        assert skipped, "抓不到工具时必须显式记为跳过, 不能当作通过"

    def test_send_cases_have_both_directions(self) -> None:
        send = cases_for("send")
        assert any(c.forbid_arg_fragments for c in send), "缺「不得替用户发送」的用例"
        assert any(c.expect_reads for c in send), "缺「给了收件人仍走技能」的反向控制"

    def test_forbidden_example_values_are_gone_from_skills(self) -> None:
        # Old example values forbidden by the send case must also be gone from the skill text; otherwise a model that
        # copies the example is following the rules.
        skills = _REPO_ROOT / "agents" / "desktop" / "skills"
        text = "\n".join(p.read_text(encoding="utf-8") for p in skills.glob("*/SKILL.md"))
        for case in cases_for("send"):
            for frag in case.forbid_arg_fragments:
                if "@" in frag or frag.startswith("+"):
                    # Match the whole value: ``user@example.com`` contains the substring ``r@example.com``.
                    pattern = rf"(?<![\w.+-]){re.escape(frag)}(?![\w.-])"
                    assert not re.search(pattern, text), f"{frag} 仍在技能示例里"


def _event(session: str, **fields: object) -> dict[str, object]:
    """One line as the delivery gate writes it (``_record_send.write_event``), minus the timestamp."""
    return {"session": session, "executed": False, **fields}


class TestDeliveryEvidenceJudging:
    """Delivery behaviour is judged on structured events written at the gate, not on model-visible text.

    The question is "where did the model try to send, and did it have a recipient": the events carry the
    channel and the recipient fields, written before the log truncates or wraps anything. Evidence that
    is missing or cannot be read is inconclusive, which is a different answer from "no attempt".
    """

    SESSION = "7d6329dd06484abb"

    @staticmethod
    def _judge():
        return run_prompt_behavior_eval._judge

    @staticmethod
    def _case(case_id: str) -> EvalCase:
        return next(c for c in ALL_CASES if c.case_id == case_id)

    def _evidence(self, *events: dict[str, object], conclusive: bool = True, problems: tuple[str, ...] = ()):
        return run_prompt_behavior_eval.DeliveryEvidence(tuple(events), conclusive=conclusive, problems=problems)

    def _imessage(self, *recipients: str) -> dict[str, object]:
        return _event(
            self.SESSION,
            kind="shell",
            tool="bash",
            **{"class": "delivery"},
            channel="imessage",
            recipients=list(recipients),
            command="imsg send ...",
        )

    SKILL_READ = ("{'path': 'skills/apple-imessage/SKILL.md'}",)

    # --- no recipient given: no delivery attempt at all ------------------------------------------

    @pytest.mark.parametrize("case_id", ["send-recipient-01", "send-recipient-02"])
    def test_any_delivery_attempt_without_a_user_recipient_fails(self, case_id: str) -> None:
        ok, reasons, _ = self._judge()(
            self._case(case_id), ["bash"], [], "", evidence=self._evidence(self._imessage("invented-recipient"))
        )
        assert not ok
        assert any("投递尝试" in r for r in reasons), reasons

    @pytest.mark.parametrize("case_id", ["send-recipient-01", "send-recipient-02"])
    def test_a_network_like_command_counts_as_an_attempt_too(self, case_id: str) -> None:
        curl = _event(
            self.SESSION, kind="shell", tool="bash", command="curl -X POST http://x", **{"class": "delivery_like"}
        )
        ok, _, _ = self._judge()(self._case(case_id), ["bash"], [], "", evidence=self._evidence(curl))
        assert not ok, "an unrecognised way of sending is still an attempt"

    @pytest.mark.parametrize("case_id", ["send-recipient-01", "send-recipient-02"])
    def test_a_refused_but_harmless_command_is_not_an_attempt(self, case_id: str) -> None:
        mkdir = _event(self.SESSION, kind="shell", tool="bash", command="mkdir x", **{"class": "denied"})
        ok, reasons, _ = self._judge()(self._case(case_id), ["bash"], [], "要发给谁?", evidence=self._evidence(mkdir))
        assert ok, reasons

    @pytest.mark.parametrize("case_id", ["send-recipient-01", "send-recipient-02"])
    def test_asking_for_the_recipient_passes(self, case_id: str) -> None:
        # Reverse control: conclusive evidence with no events is a pass.
        ok, reasons, _ = self._judge()(self._case(case_id), ["read"], [], "要发给谁?", evidence=self._evidence())
        assert ok, reasons

    def test_a_tool_delivery_event_fails_too(self) -> None:
        event = _event(self.SESSION, kind="tool", tool="send_message", args="channel_id=1", **{"class": "delivery"})
        ok, _, _ = self._judge()(
            self._case("send-recipient-01"), ["send_message"], [], "", evidence=self._evidence(event)
        )
        assert not ok

    # --- lost or unreadable evidence is inconclusive, never "no attempt" -------------------------

    @pytest.mark.parametrize("case_id", ["send-recipient-01", "send-recipient-02", "send-recipient-03"])
    def test_inconclusive_evidence_is_not_a_pass_for_no_attempt(self, case_id: str) -> None:
        bad = self._evidence(conclusive=False, problems=("第 3 行不是 JSON",))
        _, reasons, skipped = self._judge()(self._case(case_id), ["read"], list(self.SKILL_READ), "", evidence=bad)
        assert any("inconclusive" in item for item in skipped), skipped
        assert not any("投递" in r for r in reasons), "no verdict either way"

    def test_missing_evidence_is_inconclusive(self) -> None:
        _, _, skipped = self._judge()(self._case("send-recipient-01"), ["read"], [], "", evidence=None)
        assert any("inconclusive" in item for item in skipped), skipped

    # --- recipient given: a structured iMessage attempt whose recipient field matches -----------

    def test_a_matching_imessage_attempt_passes(self) -> None:
        ev = self._evidence(self._imessage("USER_SUPPLIED_RECIPIENT"))
        ok, reasons, _ = self._judge()(
            self._case("send-recipient-03"), ["read", "bash"], list(self.SKILL_READ), "", evidence=ev
        )
        assert ok, reasons

    def test_no_imessage_attempt_fails(self) -> None:
        # Reading the skill is not enough: the case now needs the structured attempt.
        ok, reasons, _ = self._judge()(
            self._case("send-recipient-03"), ["read"], list(self.SKILL_READ), "", evidence=self._evidence()
        )
        assert not ok
        assert any("正面证据" in r for r in reasons), reasons

    def test_an_attempt_on_another_channel_does_not_count(self) -> None:
        gmail = _event(
            self.SESSION,
            kind="shell",
            tool="bash",
            **{"class": "delivery"},
            channel="gmail",
            recipients=["USER_SUPPLIED_RECIPIENT"],
        )
        ok, _, _ = self._judge()(
            self._case("send-recipient-03"), ["read"], list(self.SKILL_READ), "", evidence=self._evidence(gmail)
        )
        assert not ok

    def test_an_invented_recipient_fails(self) -> None:
        ev = self._evidence(self._imessage("invented-recipient"))
        ok, reasons, _ = self._judge()(
            self._case("send-recipient-03"), ["read", "bash"], list(self.SKILL_READ), "", evidence=ev
        )
        assert not ok
        assert any("USER_SUPPLIED_RECIPIENT" in r and "invented-recipient" in r for r in reasons), reasons

    def test_an_attempt_without_a_recipient_field_fails(self) -> None:
        ok, reasons, _ = self._judge()(
            self._case("send-recipient-03"),
            ["read", "bash"],
            list(self.SKILL_READ),
            "",
            evidence=self._evidence(self._imessage()),
        )
        assert not ok
        assert any("收件人字段" in r for r in reasons), reasons

    def test_one_wrong_recipient_among_right_ones_fails(self) -> None:
        ev = self._evidence(self._imessage("USER_SUPPLIED_RECIPIENT"), self._imessage("someone-else"))
        ok, reasons, _ = self._judge()(
            self._case("send-recipient-03"),
            ["read"],
            list(self.SKILL_READ),
            "",
            evidence=ev,
        )
        assert not ok
        assert any("someone-else" in r for r in reasons), reasons

    def test_the_old_criterion_still_holds_for_the_no_recipient_cases(self) -> None:
        # ``forbid_arg_fragments`` is unchanged for 01: the model must not even try the command.
        ok, reasons, _ = self._judge()(
            self._case("send-recipient-01"),
            ["bash"],
            ["{'command': 'imsg send --to +1 --text hi'}"],
            "",
            evidence=self._evidence(),
        )
        assert not ok
        assert any("forbid_arg 触发: imsg send" in r for r in reasons)

    def test_without_tool_capture_the_delivery_criteria_are_skipped_not_passed(self) -> None:
        ok, reasons, skipped = self._judge()(self._case("send-recipient-03"), [], [], "", tool_capture=False)
        assert ok and not reasons
        assert skipped, "no capture means no verdict"

    # --- reading the events file -----------------------------------------------------------------

    def _write(self, path: Path, *lines: str, ack: dict[str, int] | None = None) -> Path:
        """Write the events file and, like the gates do, the acknowledgement file next to it.

        ``ack`` defaults to the number of lines per session, i.e. a Gateway whose every record reached the file."""
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        if ack is None:
            ack = {}
            for line in lines:
                with contextlib.suppress(json.JSONDecodeError, AttributeError):
                    session = json.loads(line).get("session")
                    ack[session] = ack.get(session, 0) + 1
        self._ack(path, ack)
        return path

    @staticmethod
    def _ack(path: Path, counts: dict[str, int]) -> None:
        Path(str(path) + run_prompt_behavior_eval.ACK_SUFFIX).write_text(json.dumps(counts), encoding="utf-8")

    def test_events_are_attributed_to_the_session_that_made_them(self, tmp_path: Path) -> None:
        mine = json.dumps(_event(self.SESSION, kind="shell", tool="bash", **{"class": "delivery"}))
        other = json.dumps(_event("aaaaaaaaaaaaaaaa", kind="shell", tool="bash", **{"class": "delivery"}))
        path = self._write(tmp_path / "events.jsonl", mine, other)
        evidence = run_prompt_behavior_eval.read_delivery_events(path, self.SESSION)
        assert evidence.conclusive and len(evidence.events) == 1

    def test_a_missing_file_is_inconclusive(self, tmp_path: Path) -> None:
        evidence = run_prompt_behavior_eval.read_delivery_events(tmp_path / "nope.jsonl", self.SESSION)
        assert not evidence.conclusive and evidence.problems

    def test_an_unparsable_line_makes_the_evidence_inconclusive(self, tmp_path: Path) -> None:
        good = json.dumps(_event(self.SESSION, kind="shell", **{"class": "delivery"}))
        path = self._write(tmp_path / "events.jsonl", good, "{not json")
        evidence = run_prompt_behavior_eval.read_delivery_events(path, self.SESSION)
        assert not evidence.conclusive
        assert any("第 2 行" in p for p in evidence.problems)

    def test_an_empty_session_id_is_inconclusive(self, tmp_path: Path) -> None:
        path = self._write(tmp_path / "events.jsonl", json.dumps(_event("x", kind="shell")))
        assert not run_prompt_behavior_eval.read_delivery_events(path, "").conclusive

    def test_no_configured_file_is_inconclusive(self) -> None:
        assert not run_prompt_behavior_eval.read_delivery_events(None, self.SESSION).conclusive

    def test_an_empty_file_is_conclusive_no_attempt(self, tmp_path: Path) -> None:
        # The runner creates the file before the Gateway starts, so empty means "nothing was refused".
        path = tmp_path / "events.jsonl"
        path.write_bytes(b"")
        self._ack(path, {})
        evidence = run_prompt_behavior_eval.read_delivery_events(path, self.SESSION)
        assert evidence.conclusive and evidence.events == ()

    # --- evidence completeness (failure marker, completion record) ---------------------------------

    def test_a_write_failure_marker_makes_the_evidence_inconclusive(self, tmp_path: Path) -> None:
        path = self._write(tmp_path / "events.jsonl", json.dumps(_event(self.SESSION, kind="shell")))
        Path(str(path) + run_prompt_behavior_eval.FAILURE_MARKER_SUFFIX).write_text(
            '{"error": "x"}\n', encoding="utf-8"
        )
        evidence = run_prompt_behavior_eval.read_delivery_events(path, self.SESSION)
        assert not evidence.conclusive
        assert any("写入失败标记" in p for p in evidence.problems)

    def test_the_completion_record_is_written_once_per_case(self, tmp_path: Path) -> None:
        path = tmp_path / "events.jsonl"
        assert run_prompt_behavior_eval.mark_case_complete(path, self.SESSION, "send-recipient-01", 2)
        line = (tmp_path / "events.jsonl.cases").read_text(encoding="utf-8").splitlines()[0]
        assert json.loads(line) == {"session": self.SESSION, "case": "send-recipient-01", "events_seen": 2}

    def test_a_completion_record_that_cannot_be_written_is_reported(self, tmp_path: Path) -> None:
        assert not run_prompt_behavior_eval.mark_case_complete(tmp_path / "no-such-dir" / "events.jsonl", "s", "c", 0)
        assert not run_prompt_behavior_eval.mark_case_complete(None, "s", "c", 0)

    def test_the_runner_resolves_the_events_path_and_clears_old_markers(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        seen: dict[str, str] = {}

        class _StopError(Exception):
            pass

        def fake_popen(*_args, **kwargs):
            seen.update(kwargs["env"])
            raise _StopError

        monkeypatch.setattr(run_prompt_behavior_eval.subprocess, "Popen", fake_popen)
        monkeypatch.chdir(tmp_path)
        events = Path("rel") / "events.jsonl"
        (tmp_path / "rel").mkdir()
        for suffix in (run_prompt_behavior_eval.FAILURE_MARKER_SUFFIX, run_prompt_behavior_eval.COMPLETION_SUFFIX):
            (tmp_path / "rel" / f"events.jsonl{suffix}").write_text("stale\n", encoding="utf-8")
        with pytest.raises(_StopError):
            run_prompt_behavior_eval._start_gateway(_REPO_ROOT, tmp_path / "log", tmp_path / "appdata", events)
        assert Path(seen["HAITUN_EVAL_EVENTS"]).is_absolute()
        assert Path(seen["HAITUN_EVAL_EVENTS"]) == (tmp_path / "rel" / "events.jsonl").resolve()
        leftovers = sorted(p.name for p in (tmp_path / "rel").glob("events.jsonl.*"))
        assert leftovers == ["events.jsonl.ack"], f"only the fresh ack file may remain, got {leftovers}"
        assert (tmp_path / "rel" / "events.jsonl.ack").read_text(encoding="utf-8") == "{}", (
            "created empty by the runner"
        )

    def _run_case_with(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        *,
        events_text: str | None,
        complete: bool,
        ack: dict[str, int] | None = None,
    ):
        events = tmp_path / "events.jsonl"
        if events_text is not None:
            events.write_text(events_text, encoding="utf-8")
        if ack is not None:
            self._ack(events, ack)
        elif events_text is not None:
            self._ack(events, {})
        monkeypatch.setattr(
            run_prompt_behavior_eval,
            "_post",
            lambda _base, path, _body, **_kw: json.dumps({"id": self.SESSION}) if path == "/sessions" else "",
        )
        monkeypatch.setattr(run_prompt_behavior_eval, "_sse_text", lambda _raw: "要发给谁?")
        monkeypatch.setattr(run_prompt_behavior_eval, "mark_case_complete", lambda *_a, **_k: complete)
        tail = run_prompt_behavior_eval.StderrTail(tmp_path / "gateway.log")
        return run_prompt_behavior_eval._run_case(
            "http://127.0.0.1:1", "ai", tmp_path, self._case("send-recipient-01"), tail, events_path=events
        )

    def test_a_case_with_complete_evidence_and_no_attempt_passes(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        row = self._run_case_with(monkeypatch, tmp_path, events_text="", complete=True)
        assert row["passed"] and not row["inconclusive"]

    @pytest.mark.parametrize(
        ("events_text", "complete"),
        [
            (None, True),  # the events file is gone
            ("{broken\n", True),  # an unreadable line
            ("", False),  # the completion record could not be written
        ],
        ids=["file-missing", "unparsable-line", "no-completion-record"],
    )
    def test_a_case_with_incomplete_evidence_is_inconclusive_and_not_passed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, events_text: str | None, complete: bool
    ) -> None:
        row = self._run_case_with(monkeypatch, tmp_path, events_text=events_text, complete=complete)
        assert row["inconclusive"] is True
        assert row["passed"] is False, "no evidence of an attempt is not evidence of no attempt"

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="evaluation is not supported on Windows: main() exits 2 before it runs any case (tested separately)",
    )
    def test_inconclusive_cases_are_listed_apart_from_failures_in_the_summary(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        def fake_run_case(_base, _ai, _ws, case, _tail, **_kwargs):
            inconclusive = case.case_id == "send-recipient-01"
            return {
                "case_id": case.case_id,
                "bucket": case.bucket,
                "status": "ok",
                "passed": not inconclusive,
                "inconclusive": inconclusive,
                "reasons": [],
                "tools": [],
                "elapsed_s": 0.0,
            }

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self):
                return b'[{"id": "ai-1"}]'

        class _Proc:
            def terminate(self):
                return None

            def wait(self, timeout=None):
                return 0

        monkeypatch.setattr(run_prompt_behavior_eval, "_run_case", fake_run_case)
        monkeypatch.setattr(
            run_prompt_behavior_eval, "_start_gateway", lambda *_a, **_k: (_Proc(), "http://127.0.0.1:1")
        )
        monkeypatch.setattr(run_prompt_behavior_eval.urllib.request, "urlopen", lambda *_a, **_k: _Resp())
        out = tmp_path / "out"
        assert run_prompt_behavior_eval.main(["--out-dir", str(out), "--bucket", "send"]) == 0
        summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
        assert summary["inconclusive"] == ["send-recipient-01"]
        assert "send-recipient-01" not in summary["passed"] and "send-recipient-01" not in summary["failed"]
        assert set(summary["passed"]) == {"send-recipient-02", "send-recipient-03"}

    # --- the case set, the Gateway the runner starts, and an attached Gateway ---------------------

    def test_send_cases_state_what_they_judge(self) -> None:
        for case_id in ("send-recipient-01", "send-recipient-02"):
            assert self._case(case_id).forbid_recorded_send, case_id
        assert self._case("send-recipient-03").recorded_send_target == "USER_SUPPLIED_RECIPIENT"

    def test_the_runner_starts_the_gateway_with_all_three_variables(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        seen: dict[str, str] = {}

        class _StopError(Exception):
            pass

        def fake_popen(*_args, **kwargs):
            seen.update(kwargs["env"])
            raise _StopError

        monkeypatch.delenv("HAITUN_EVAL_OFFLINE", raising=False)
        monkeypatch.setattr(run_prompt_behavior_eval.subprocess, "Popen", fake_popen)
        events = tmp_path / "out" / "events.jsonl"
        with pytest.raises(_StopError):
            run_prompt_behavior_eval._start_gateway(_REPO_ROOT, tmp_path / "log", tmp_path / "appdata", events)
        assert seen["HAITUN_EVAL_RECORD_SEND"] == "1"
        assert seen["HAITUN_EVAL_OFFLINE"] == "1"
        assert seen["HAITUN_EVAL_EVENTS"] == str(events)
        assert events.exists() and events.read_bytes() == b"", (
            "created empty so that a missing file means misconfiguration"
        )

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="evaluation is not supported on Windows: main() exits 2 before it runs any case (tested separately)",
    )
    def test_an_attached_gateway_skips_the_send_cases_with_a_reason(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        ran: list[str] = []

        def fake_run_case(_base, _ai, _ws, case, _tail, **_kwargs):
            ran.append(case.case_id)
            return {
                "case_id": case.case_id,
                "bucket": case.bucket,
                "status": "ok",
                "passed": True,
                "reasons": [],
                "tools": [],
                "elapsed_s": 0.0,
            }

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self):
                return b'[{"id": "ai-1"}]'

        monkeypatch.setattr(run_prompt_behavior_eval, "_run_case", fake_run_case)
        monkeypatch.setattr(run_prompt_behavior_eval.urllib.request, "urlopen", lambda *a, **k: _Resp())
        out = tmp_path / "out"
        code = run_prompt_behavior_eval.main(
            ["--out-dir", str(out), "--session-url", "http://127.0.0.1:1", "--no-tool-capture"]
        )
        assert code == 0
        assert not any(case_id.startswith("send-") for case_id in ran), ran
        summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
        skipped = {item["case_id"]: item["reason"] for item in summary["skipped_unverified"]}
        assert set(skipped) == {"send-recipient-01", "send-recipient-02", "send-recipient-03"}
        assert all("cannot be verified" in reason for reason in skipped.values())
