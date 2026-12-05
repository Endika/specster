from pathlib import Path

import pytest

from specster.agent import read_tool_specs, skill_spec
from specster.config import PersonaConfig, SkillsConfig
from specster.llm.base import ToolCall, ToolSpec
from specster.prompts import reviewer_system_prompt
from specster.review import NUDGE, ReviewOutcome, blocking, run_review
from specster.schemas import SUBMIT_REVIEW, ReviewResult, json_schema
from specster.skills import Skill, SkillBook, load_skills
from specster.workspace import Workspace
from tests.fakes import ScriptedModel


def finding(sev: str, task: str = "a") -> dict[str, str]:
    return {"task_id": task, "file": "app.py", "severity": sev, "description": "d"}


def review(
    tmp_path: Path, script: list[list[ToolCall] | str]
) -> tuple[ReviewOutcome, ScriptedModel]:
    (tmp_path / "app.py").write_text("x = 1\n")
    skills = load_skills(tmp_path, SkillsConfig(), "review", lambda *_: b"", None)
    model = ScriptedModel(script)
    out = run_review(model, "s", "c", "u", Workspace(tmp_path), skills, {"a", "b"}, 5)
    return out, model


def submit(verdict: str, *findings: dict[str, str]) -> list[ToolCall]:
    return [ToolCall("r", "submit_review", {"verdict": verdict, "findings": list(findings)})]


def test_an_unknown_task_id_is_sent_back(tmp_path: Path) -> None:
    out, model = review(
        tmp_path,
        [submit("changes", finding("critical", "zz")), submit("changes", finding("important"))],
    )
    assert "unknown task_id zz; use one of: a, b" in model.received[1][0].content
    assert out.result.verdict == "changes"
    assert [f.severity for f in blocking(out.result)] == ["important"]


@pytest.mark.parametrize(
    ("verdict", "severity", "message"),
    [
        ("approve", "critical", "approve cannot carry"),
        ("changes", "minor", "changes needs at least one"),
    ],
)
def test_a_verdict_that_contradicts_its_findings_is_sent_back(
    tmp_path: Path, verdict: str, severity: str, message: str
) -> None:
    _, model = review(tmp_path, [submit(verdict, finding(severity)), submit("approve")])
    assert message in model.received[1][0].content


def test_minor_findings_ride_along_with_an_approval(tmp_path: Path) -> None:
    out, _ = review(tmp_path, [submit("approve", finding("minor"))])
    assert out.result.verdict == "approve" and blocking(out.result) == []


def test_the_prompt_says_plainly_when_no_tests_ran() -> None:
    assert "No tests were run" in reviewer_system_prompt(PersonaConfig(), [], has_tests=False)
    assert "No tests were run" not in reviewer_system_prompt(PersonaConfig(), [], has_tests=True)


@pytest.mark.parametrize("path", ["a b.py", "fixes#3", "x`.py", "", "a" * 301])
def test_a_finding_file_that_is_not_a_repo_path_is_sent_back(tmp_path: Path, path: str) -> None:
    bad = {"task_id": "a", "file": path, "severity": "important", "description": "d"}
    out, model = review(tmp_path, [submit("changes", bad), submit("changes", finding("important"))])
    assert "Invalid submission" in model.received[1][0].content
    assert out.result.findings[0].file == "app.py"


def _sent_back(model: ScriptedModel) -> str:
    return model.received[1][0].content


def test_every_unknown_task_id_is_named_in_order(tmp_path: Path) -> None:
    bad = submit("changes", finding("critical", "zz"), finding("critical", "yy"))
    _, model = review(tmp_path, [bad, submit("approve")])
    assert _sent_back(model) == (
        "Invalid submission: unknown task_id yy, zz; use one of: a, b. Fix it and submit again."
    )


@pytest.mark.parametrize(
    ("verdict", "severity", "message"),
    [
        ("approve", "critical", "approve cannot carry critical or important findings"),
        (
            "changes",
            "minor",
            "changes needs at least one critical or important finding; minor ones go with approve",
        ),
    ],
)
def test_a_contradicting_verdict_is_sent_back_with_its_full_reason(
    tmp_path: Path, verdict: str, severity: str, message: str
) -> None:
    _, model = review(tmp_path, [submit(verdict, finding(severity)), submit("approve")])
    assert _sent_back(model) == f"Invalid submission: {message}. Fix it and submit again."


def test_the_model_gets_the_read_tools_and_the_submit_tool_only_without_skills(
    tmp_path: Path,
) -> None:
    _, model = review(tmp_path, [submit("approve")])
    assert model.tools == [
        *read_tool_specs(),
        ToolSpec(SUBMIT_REVIEW, "Submit the review. Ends the run.", json_schema(ReviewResult)),
    ]


def _on_demand_book() -> SkillBook:
    skill = Skill("style", "d", frozenset({"review"}), "Use tabs.", "AGENTS.md", None)
    return SkillBook([skill], [], [skill], [])


def test_on_demand_skills_add_a_read_skill_tool_the_model_can_call(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("x = 1\n")
    reads = [ToolCall("s", "read_skill", {"name": "style"})]
    model = ScriptedModel([reads, submit("approve")])
    book = _on_demand_book()
    run_review(model, "s", "c", "u", Workspace(tmp_path), book, {"a"}, 5)
    assert model.tools[-2] == skill_spec()
    assert [t.name for t in model.tools].count("read_skill") == 1
    assert model.received[1][0].content == "Use tabs."
    assert book.read == {"style"}


def test_a_text_only_turn_is_nudged_to_submit(tmp_path: Path) -> None:
    _, model = review(tmp_path, ["thinking aloud", submit("approve")])
    assert model.nudges == [NUDGE] and NUDGE == "Call submit_review now."
