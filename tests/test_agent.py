from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from specster.agent import (
    _USAGE_ATTR,
    AgentError,
    Deadline,
    FixOutcome,
    Metered,
    NotYet,
    SubmissionError,
    attached_usage,
    check_evidence,
    check_fix,
    read_handlers,
    read_tool_specs,
    run_agent,
    run_evidence_planner,
    run_fix_planner,
    run_loop,
    skill_spec,
    tool_specs,
)
from specster.config import ModelConfig, SkillsConfig
from specster.ledger import Ledger
from specster.llm.base import ModelRefusal, ToolCall, ToolResult, ToolSpec, Turn, Usage
from specster.schemas import (
    EvidencePage,
    EvidencePlan,
    EvidenceRequest,
    FixPlan,
    QuestionsResult,
    SpecResult,
    json_schema,
)
from specster.skills import SkillBook, load_skills
from specster.workspace import Workspace
from tests.fakes import ScriptedModel

SPEC = {
    "title": "CSV export",
    "objective": "o",
    "in_scope": ["a"],
    "out_of_scope": [],
    "files": ["app.py"],
    "approach": "p",
    "risks": [],
    "test_strategy": "t",
    "closing_line": "Boo.",
    "tasks": [
        {"id": "a", "title": "A", "description": "d", "files": ["app.py"], "acceptance": ["x"]},
        {"id": "b", "title": "B", "description": "d", "files": ["app.py"], "acceptance": ["y"]},
    ],
}


def setup(tmp_path: Path) -> tuple[Workspace, SkillBook]:
    (tmp_path / "app.py").write_text("def export():\n    pass\n")
    (tmp_path / "AGENTS.md").write_text("Use uv.")
    ws = Workspace(tmp_path)
    return ws, load_skills(tmp_path, SkillsConfig(), "spec", lambda *_: b"", None)


def test_explores_then_submits_a_spec_with_normalized_plan(tmp_path: Path) -> None:
    ws, skills = setup(tmp_path)
    model = ScriptedModel(
        [
            [
                ToolCall("1", "grep", {"pattern": "def export"}),
                ToolCall("2", "read_skill", {"name": "AGENTS"}),
            ],
            [ToolCall("3", "submit_spec", SPEC)],
        ]
    )
    out = run_agent(model, "sys", "ctx", "thread", ws, skills, max_turns=5)
    assert out.turns == 2
    assert [r.content for r in model.received[1]] == ["app.py:1: def export():", "Use uv."]
    assert out.tasks[1].depends_on == ["a"]
    assert out.plan_fixes == ["b now runs after a: both touch app.py"]
    assert out.usage.input_tokens == 200
    assert skills.read == {"AGENTS"}


def test_invalid_submission_gets_one_retry_with_the_error(tmp_path: Path) -> None:
    ws, skills = setup(tmp_path)
    bad: dict[str, Any] = SPEC | {"tasks": []}
    model = ScriptedModel(
        [[ToolCall("1", "submit_spec", bad)], [ToolCall("2", "submit_spec", SPEC)]]
    )
    out = run_agent(model, "s", "c", "t", ws, skills, max_turns=5)
    assert model.received[1][0].is_error and "tasks" in model.received[1][0].content
    assert isinstance(out.result, SpecResult) and out.result.title == "CSV export"


def test_a_spec_with_lists_sent_as_dash_text_is_accepted_first_time(tmp_path: Path) -> None:
    ws, skills = setup(tmp_path)
    task = {
        "id": "a",
        "title": "A",
        "description": "d",
        "files": ["app.py"],
        "acceptance": "- x\n- y",
    }
    dashed = SPEC | {"in_scope": "- a\n- b", "risks": "- slow", "tasks": [task]}
    model = ScriptedModel([[ToolCall("1", "submit_spec", dashed)]])
    out = run_agent(model, "s", "c", "t", ws, skills, max_turns=5)
    assert isinstance(out.result, SpecResult) and out.result.in_scope == ["a", "b"]
    assert out.result.risks == ["slow"] and out.tasks[0].acceptance == ["x", "y"]


def test_two_invalid_submissions_fail(tmp_path: Path) -> None:
    ws, skills = setup(tmp_path)
    bad: dict[str, Any] = SPEC | {"tasks": []}
    model = ScriptedModel(
        [[ToolCall("1", "submit_spec", bad)], [ToolCall("2", "submit_spec", bad)]]
    )
    with pytest.raises(AgentError, match="invalid submission twice"):
        run_agent(model, "s", "c", "t", ws, skills, max_turns=5)


def test_tool_errors_are_returned_to_the_model_not_raised(tmp_path: Path) -> None:
    ws, skills = setup(tmp_path)
    model = ScriptedModel(
        [
            [
                ToolCall("1", "read_file", {"path": "../secret"}),
                ToolCall("2", "nope", {}),
                ToolCall("3", "grep", {}, raw_arguments="{bad"),
            ],
            [
                ToolCall(
                    "4",
                    "submit_questions",
                    {"summary": "s", "questions": [{"question": "q", "why": "w"}]},
                )
            ],
        ]
    )
    run_agent(model, "s", "c", "t", ws, skills, max_turns=5)
    results = model.received[1]
    assert all(r.is_error for r in results)
    assert "outside" in results[0].content and "unknown tool" in results[1].content
    assert "not valid JSON" in results[2].content


def test_text_only_turn_is_nudged_once_then_fails(tmp_path: Path) -> None:
    ws, skills = setup(tmp_path)
    model = ScriptedModel(["thinking out loud", "still talking"])
    with pytest.raises(AgentError, match="without submitting"):
        run_agent(model, "s", "c", "t", ws, skills, max_turns=5)
    assert model.nudges == ["Call submit_questions or submit_spec now."]


def test_bad_start_argument_types_do_not_crash_the_loop(tmp_path: Path) -> None:
    ws, skills = setup(tmp_path)
    model = ScriptedModel(
        [
            [
                ToolCall("1", "read_file", {"path": "app.py", "start": None}),
                ToolCall("2", "read_file", {"path": "app.py", "start": [1]}),
            ],
            [
                ToolCall(
                    "3",
                    "submit_questions",
                    {"summary": "s", "questions": [{"question": "q", "why": "w"}]},
                )
            ],
        ]
    )
    run_agent(model, "s", "c", "t", ws, skills, max_turns=5)
    results = model.received[1]
    assert results[0].is_error is False  # start: None falls back to the default
    assert results[1].is_error is True  # start: [1] is a genuine type error, reported back


def test_turn_cap_warns_on_last_turn_then_fails(tmp_path: Path) -> None:
    ws, skills = setup(tmp_path)
    model = ScriptedModel([[ToolCall(str(i), "list_dir", {})] for i in range(3)])
    with pytest.raises(AgentError, match="after 3 turns") as err:
        run_agent(model, "s", "c", "t", ws, skills, max_turns=3)
    assert model.nudges == ["Last turn: submit now."]
    assert err.value.usage == Usage(300, 150, 0, 60) and err.value.turns == 3


class RefusesOnSecondTurn(ScriptedModel):
    def send(self, results: Sequence[ToolResult] = (), user_text: str | None = None) -> Turn:
        if self.received:
            raise ModelRefusal("declined")
        return super().send(results, user_text)


def test_provider_failure_mid_run_keeps_the_usage_so_far(tmp_path: Path) -> None:
    ws, skills = setup(tmp_path)
    model = RefusesOnSecondTurn([[ToolCall("1", "list_dir", {})]])
    with pytest.raises(AgentError, match="ModelRefusal: declined") as err:
        run_agent(model, "s", "c", "t", ws, skills, max_turns=5)
    assert isinstance(err.value.__cause__, ModelRefusal)
    assert err.value.usage == Usage(100, 50, 0, 20) and err.value.turns == 1


def test_more_questions_than_allowed_are_sent_back_once(tmp_path: Path) -> None:
    ws, skills = setup(tmp_path)
    q = {"question": "q", "why": "w"}
    too_many = {"summary": "s", "questions": [q, q, q, q]}
    model = ScriptedModel(
        [
            [ToolCall("1", "submit_questions", too_many)],
            [ToolCall("2", "submit_questions", {"summary": "s", "questions": [q, q]})],
        ]
    )
    out = run_agent(model, "s", "c", "t", ws, skills, max_turns=5, max_questions=3)
    sent_back = model.received[1][0]
    assert sent_back.is_error and "ask at most 3" in sent_back.content
    assert isinstance(out.result, QuestionsResult) and len(out.result.questions) == 2


SUBMIT_X = [ToolSpec("submit_x", "Submit.", {"type": "object", "properties": {}})]


def test_not_yet_is_sent_back_without_counting_as_an_invalid_submission() -> None:
    calls: list[dict[str, Any]] = []

    def submit(args: dict[str, Any]) -> str:
        calls.append(args)
        if len(calls) < 3:
            raise NotYet("tests fail: exit 1")
        return "done"

    model = ScriptedModel([[ToolCall(str(i), "submit_x", {})] for i in range(3)])
    out = run_loop(
        model, "s", "c", "u", SUBMIT_X, {}, {"submit_x": submit}, 5, "Call submit_x now."
    )
    assert (out.value, out.turns, out.usage.input_tokens) == ("done", 3, 300)
    assert [(r.content, r.is_error) for r in model.received[1]] == [("tests fail: exit 1", True)]


def test_two_invalid_submissions_end_the_loop() -> None:
    def submit(_args: dict[str, Any]) -> str:
        raise SubmissionError("bad subject")

    model = ScriptedModel([[ToolCall(str(i), "submit_x", {})] for i in range(2)])
    with pytest.raises(AgentError, match="invalid submission twice: bad subject"):
        run_loop(model, "s", "c", "u", SUBMIT_X, {}, {"submit_x": submit}, 5, "n")


def test_the_nudge_is_the_callers_and_handlers_answer_other_tools() -> None:
    model = ScriptedModel(
        ["thinking", [ToolCall("1", "echo", {"v": "hi"})], [ToolCall("2", "submit_x", {})]]
    )
    handlers = {"echo": lambda a: str(a["v"])}
    out = run_loop(
        model,
        "s",
        "c",
        "u",
        SUBMIT_X,
        handlers,
        {"submit_x": lambda _a: 1},
        5,
        "Call submit_x now.",
    )
    assert out.value == 1 and model.nudges == ["Call submit_x now."]
    assert model.received[2][0].content == "hi"


def test_metered_stops_before_the_turn_once_spent() -> None:
    checks = 0

    def spent() -> str | None:
        nonlocal checks
        checks += 1
        return "build budget spent: $1.00 of $1.00" if checks == 3 else None

    ledger = Ledger({})
    meter = ledger.meter(ModelConfig(model="claude-sonnet-5"))
    model = ScriptedModel([[ToolCall(str(i), "echo", {})] for i in range(5)])
    with pytest.raises(AgentError, match=r"BudgetSpent: build budget spent: \$1\.00") as err:
        run_loop(
            Metered(model, meter, spent),
            "s",
            "c",
            "u",
            SUBMIT_X,
            {"echo": lambda _a: ""},
            {},
            5,
            "n",
        )
    assert len(model.received) == 2 and err.value.turns == 2
    assert ledger.known_cost() > 0
    meter.close()
    assert ledger.known_cost() == 0


EVIDENCE = [{"name": "list-users", "method": "GET", "path": "/users?limit=2", "why": "New field."}]


def plan_with(
    tmp_path: Path, submissions: list[dict[str, Any]], preview: bool
) -> tuple[Any, ScriptedModel]:
    ws, skills = setup(tmp_path)
    model = ScriptedModel([[ToolCall(str(i), "submit_spec", s)] for i, s in enumerate(submissions)])
    return run_agent(model, "s", "c", "t", ws, skills, max_turns=5, preview=preview), model


def test_spec_with_evidence_is_refused_without_preview(tmp_path: Path) -> None:
    out, model = plan_with(tmp_path, [SPEC | {"evidence": EVIDENCE}, SPEC], preview=False)
    assert out.result.evidence == []
    assert model.received[1][0].is_error and "build.preview" in model.received[1][0].content


def test_spec_keeps_evidence_with_preview(tmp_path: Path) -> None:
    out, _ = plan_with(tmp_path, [SPEC | {"evidence": EVIDENCE}], preview=True)
    assert [e.name for e in out.result.evidence] == ["list-users"]


@pytest.mark.parametrize(
    "bad",
    [
        {"name": "Bad Name", "method": "GET", "path": "/", "why": "x"},
        {"name": "a", "method": "TRACE", "path": "/", "why": "x"},
        {"name": "a", "method": "GET", "path": "http://evil.test/", "why": "x"},
        {"name": "a", "method": "GET", "path": "//evil.test/", "why": "x"},
        {"name": "a", "method": "GET", "path": "/ space", "why": "x"},
    ],
)
def test_evidence_request_rejects(bad: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        EvidenceRequest.model_validate(bad)


def test_an_evidence_body_too_long_for_the_spec_comment_is_refused(tmp_path: Path) -> None:
    big = EVIDENCE[0] | {"method": "POST", "body": {"rows": ["x" * 100] * 20}}
    out, model = plan_with(tmp_path, [SPEC | {"evidence": [big]}, SPEC], preview=True)
    assert out.result.evidence == []
    refusal = model.received[1][0]
    assert refusal.is_error and "list-users" in refusal.content and "2,000" in refusal.content
    fits = EVIDENCE[0] | {"method": "POST", "body": {"rows": ["x" * 100] * 10}}
    (tmp_path / "fits").mkdir()
    out, _ = plan_with(tmp_path / "fits", [SPEC | {"evidence": [fits]}], preview=True)
    assert out.result.evidence[0].body == {"rows": ["x" * 100] * 10}


def test_evidence_names_must_be_unique(tmp_path: Path) -> None:
    twice = SPEC | {"evidence": EVIDENCE * 2}
    out, model = plan_with(tmp_path, [twice, SPEC | {"evidence": EVIDENCE}], preview=True)
    assert len(out.result.evidence) == 1
    assert "unique" in model.received[1][0].content


PAGES = [{"name": "users-page", "path": "/users", "why": "New column."}]


def test_spec_with_pages_is_refused_without_preview(tmp_path: Path) -> None:
    out, model = plan_with(tmp_path, [SPEC | {"pages": PAGES}, SPEC], preview=False)
    assert out.result.pages == []
    assert model.received[1][0].is_error and "build.preview" in model.received[1][0].content


def test_spec_keeps_pages_with_preview(tmp_path: Path) -> None:
    out, _ = plan_with(tmp_path, [SPEC | {"pages": PAGES}], preview=True)
    assert [p.name for p in out.result.pages] == ["users-page"]


def test_a_name_cannot_repeat_between_evidence_and_pages(tmp_path: Path) -> None:
    clash = SPEC | {"evidence": EVIDENCE, "pages": [PAGES[0] | {"name": "list-users"}]}
    out, model = plan_with(tmp_path, [clash, SPEC | {"pages": PAGES}], preview=True)
    assert len(out.result.pages) == 1
    assert "unique" in model.received[1][0].content


@pytest.mark.parametrize(
    "bad",
    [
        {"name": "Bad Name", "path": "/", "why": "x"},
        {"name": "a", "path": "http://evil.test/", "why": "x"},
        {"name": "a", "path": "//evil.test/", "why": "x"},
        {"name": "a", "path": "/#frag", "why": "x"},
        {"name": "a", "path": "/", "why": "x", "method": "GET"},
    ],
)
def test_evidence_page_rejects(bad: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        EvidencePage.model_validate(bad)


def test_evidence_and_pages_share_the_maximum_of_ten() -> None:
    def page(i: int) -> dict[str, str]:
        return {"name": f"p{i}", "path": "/", "why": "x"}

    ev = [EVIDENCE[0] | {"name": f"e{i}"} for i in range(5)]
    SpecResult.model_validate(SPEC | {"evidence": ev, "pages": [page(i) for i in range(5)]})
    with pytest.raises(ValidationError, match="together"):
        SpecResult.model_validate(SPEC | {"evidence": ev, "pages": [page(i) for i in range(6)]})


def plan_evidence(tmp_path: Path, submissions: list[dict[str, Any]]) -> tuple[Any, ScriptedModel]:
    (tmp_path / "app.py").write_text("ROUTES = {}\n")
    model = ScriptedModel(
        [[ToolCall(str(i), "submit_evidence", s)] for i, s in enumerate(submissions)]
    )
    out = run_evidence_planner(model, "sys", "ctx", "user", Workspace(tmp_path), 5)
    return out.value, model


def test_the_evidence_planner_keeps_the_rules_of_a_spec(tmp_path: Path) -> None:
    clash = {"evidence": EVIDENCE, "pages": [PAGES[0] | {"name": "list-users"}], "why": "w"}
    plan, model = plan_evidence(tmp_path, [clash, {"evidence": EVIDENCE, "why": "Lists users."}])
    assert [e.name for e in plan.evidence] == ["list-users"] and plan.why == "Lists users."
    assert "unique" in model.received[1][0].content
    assert [t.name for t in model.tools][-1] == "submit_evidence"
    assert not any(t.name in ("submit_spec", "read_skill", "write_file") for t in model.tools)


def test_the_evidence_planner_may_choose_nothing_but_must_say_why(tmp_path: Path) -> None:
    plan, model = plan_evidence(tmp_path, [{"evidence": []}, {"why": "Only docs change."}])
    assert plan.evidence == [] and plan.pages == [] and plan.why == "Only docs change."
    assert model.received[1][0].is_error and "why" in model.received[1][0].content


FIX_TASK = {
    "id": "a",
    "title": "A",
    "description": "d",
    "files": ["app.py"],
    "acceptance": ["x"],
    "addresses": ["c1"],
}


def fix_plan(tasks: list[dict[str, Any]], not_applied: list[dict[str, str]]) -> FixPlan:
    return FixPlan.model_validate({"tasks": tasks, "not_applied": not_applied})


def checked(plan: FixPlan, keys: Sequence[str] = ("c1", "r2"), **allow: bool) -> FixOutcome:
    flags = {"allow_workflows": False, "allow_config": False} | allow
    return check_fix(plan, keys, config_path=".github/specster/config.yml", **flags)


def test_a_fix_plan_accounts_for_every_review_item_and_orders_shared_files() -> None:
    second = FIX_TASK | {"id": "b", "addresses": ["c1", "r2", "r2"]}
    out = checked(fix_plan([FIX_TASK, second], []))
    assert out.addressed == {"c1": ["a", "b"], "r2": ["b"]} and out.not_applied == []
    assert out.tasks[1].depends_on == ["a"] and out.plan_fixes


@pytest.mark.parametrize(
    ("tasks", "declined", "keys", "said"),
    [
        ([FIX_TASK], [], ("c1", "r2"), "review items not accounted for: r2"),
        ([FIX_TASK | {"addresses": ["c9"]}], [], ("c1",), "unknown review item ids: c9"),
        ([FIX_TASK], [{"id": "c1", "reason": "r"}], ("c1",), "c1 must be either"),
        ([], [{"id": "c1", "reason": "r"}, {"id": "c1", "reason": "r"}], ("c1",), "c1 must be"),
        ([FIX_TASK | {"files": ["../x"]}], [], ("c1",), "not a path"),
        ([FIX_TASK | {"files": [".github/workflows/ci.yml"]}], [], ("c1",), "a workflow file"),
        ([FIX_TASK | {"files": [".github/specster/x.md"]}], [], ("c1",), "Specster's config"),
    ],
)
def test_a_fix_plan_is_sent_back_when_it_breaks_a_rule(
    tasks: list[dict[str, Any]], declined: list[dict[str, str]], keys: tuple[str, ...], said: str
) -> None:
    with pytest.raises(SubmissionError, match=said):
        checked(fix_plan(tasks, declined), keys)


def test_a_fix_plan_may_touch_workflows_and_config_when_the_repository_allows_it() -> None:
    files = [".github/workflows/ci.yml", ".github/specster/config.yml"]
    out = checked(
        fix_plan([FIX_TASK | {"files": files}], []),
        ("c1",),
        allow_workflows=True,
        allow_config=True,
    )
    assert out.tasks[0].files == files


def test_the_fix_planner_reads_and_submits_through_the_loop(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("A = 0\n")
    model = ScriptedModel(
        [
            [ToolCall("1", "read_file", {"path": "app.py"})],
            [ToolCall("2", "submit_fix", {"tasks": [FIX_TASK], "not_applied": []})],
        ]
    )
    out = run_fix_planner(
        model, "s", "c", "u", Workspace(tmp_path), 5, lambda p: checked(p, ("c1",))
    )
    assert out.value.addressed == {"c1": ["a"]} and out.turns == 2
    assert "submit_fix" in [t.name for t in model.tools]


class Recording(ScriptedModel):
    def __init__(self, script: list[list[ToolCall] | str]) -> None:
        super().__init__(script)
        self.user_texts: list[str | None] = []

    def send(self, results: Sequence[ToolResult] = (), user_text: str | None = None) -> Turn:
        self.user_texts.append(user_text)
        return super().send(results, user_text)


def _object(props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": props,
        "required": required,
        "additionalProperties": False,
    }


def test_the_read_tools_are_described_to_the_model_exactly() -> None:
    assert read_tool_specs() == [
        ToolSpec(
            "list_dir",
            "List a repository directory.",
            _object({"path": {"type": "string", "description": "Repo-relative, default '.'"}}, []),
        ),
        ToolSpec(
            "read_file",
            "Read numbered lines of a repository file (max 400 per call).",
            _object(
                {
                    "path": {"type": "string"},
                    "start": {"type": "integer"},
                    "end": {"type": "integer"},
                },
                ["path"],
            ),
        ),
        ToolSpec(
            "grep",
            "Search repository files with a Python regex.",
            _object(
                {
                    "pattern": {"type": "string"},
                    "path_glob": {"type": "string", "description": "gitignore-style glob"},
                },
                ["pattern"],
            ),
        ),
    ]
    assert skill_spec() == ToolSpec(
        "read_skill",
        "Read a project skill by name.",
        _object({"name": {"type": "string"}}, ["name"]),
    )


def test_the_spec_tools_offer_read_skill_only_when_there_are_on_demand_skills() -> None:
    submits = [
        ToolSpec(
            "submit_questions",
            "Submit clarifying questions. Ends the run.",
            json_schema(QuestionsResult),
        ),
        ToolSpec(
            "submit_spec",
            "Submit the technical spec and task plan. Ends the run.",
            json_schema(SpecResult),
        ),
    ]
    assert tool_specs(False) == [*read_tool_specs(), *submits]
    assert tool_specs(True) == [*read_tool_specs(), skill_spec(), *submits]


def test_a_spec_run_gets_read_skill_only_when_the_repository_has_on_demand_skills(
    tmp_path: Path,
) -> None:
    ws, inline = setup(tmp_path)
    assert not inline.on_demand
    model = ScriptedModel([[ToolCall("1", "submit_spec", SPEC)]])
    run_agent(model, "s", "c", "t", ws, inline, max_turns=5)
    assert "read_skill" not in [t.name for t in model.tools]
    on_demand = load_skills(
        tmp_path, SkillsConfig(load="model_decides"), "spec", lambda *_: b"", None
    )
    assert on_demand.on_demand
    model = ScriptedModel([[ToolCall("1", "submit_spec", SPEC)]])
    run_agent(model, "s", "c", "t", ws, on_demand, max_turns=5)
    assert "read_skill" in [t.name for t in model.tools]


def test_the_read_handlers_default_the_path_the_glob_and_the_end(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("one\ntwo\nthree\n")
    (tmp_path / "b.txt").write_text("one\n")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "c.py").write_text("x\n")
    ws = Workspace(tmp_path)
    handlers = read_handlers(ws)
    assert handlers["list_dir"]({}) == ws.list_dir(".")
    assert handlers["list_dir"]({"path": "sub"}) == ws.list_dir("sub")
    assert handlers["list_dir"]({"path": "sub"}) != handlers["list_dir"]({})
    assert handlers["read_file"]({"path": "a.py"}) == ws.read_file("a.py", 1, None)
    assert handlers["read_file"]({"path": "a.py", "start": 2, "end": 2}) == ws.read_file(
        "a.py", 2, 2
    )
    assert handlers["read_file"]({"path": "a.py", "end": 2}) == ws.read_file("a.py", 1, 2)
    assert handlers["read_file"]({"path": "a.py", "end": 2}) != handlers["read_file"](
        {"path": "a.py"}
    )
    assert handlers["grep"]({"pattern": "one"}) == "a.py:1: one\nb.txt:1: one"
    assert handlers["grep"]({"pattern": "one", "path_glob": "*.py"}) == "a.py:1: one"


def test_exactly_the_question_limit_is_accepted_and_one_more_is_refused_with_the_rule(
    tmp_path: Path,
) -> None:
    ws, skills = setup(tmp_path)
    q = {"question": "q", "why": "w"}
    model = ScriptedModel(
        [
            [ToolCall("1", "submit_questions", {"summary": "s", "questions": [q] * 4})],
            [ToolCall("2", "submit_questions", {"summary": "s", "questions": [q] * 3})],
        ]
    )
    out = run_agent(model, "s", "c", "t", ws, skills, max_turns=5, max_questions=3)
    assert model.received[1][0] == ToolResult(
        "1",
        "Invalid submission: 4 questions; ask at most 3, the ones that change the spec most. "
        "Fix it and submit again.",
        True,
    )
    assert isinstance(out.result, QuestionsResult) and len(out.result.questions) == 3


def test_changes_are_refused_unless_the_run_is_a_revision(tmp_path: Path) -> None:
    ws, skills = setup(tmp_path)
    changed = SPEC | {"changes": ["Dropped the CSV header."]}
    model = ScriptedModel(
        [[ToolCall("1", "submit_spec", changed)], [ToolCall("2", "submit_spec", SPEC)]]
    )
    run_agent(model, "s", "c", "t", ws, skills, max_turns=5)
    assert model.received[1][0] == ToolResult(
        "1",
        "Invalid submission: changes is only for revising a previous spec; leave it empty. "
        "Fix it and submit again.",
        True,
    )
    model = ScriptedModel([[ToolCall("1", "submit_spec", changed)]])
    out = run_agent(model, "s", "c", "t", ws, skills, max_turns=5, revision=True)
    assert isinstance(out.result, SpecResult) and out.result.changes == ["Dropped the CSV header."]


def test_evidence_needs_preview_by_default_and_the_refusal_says_so(tmp_path: Path) -> None:
    ws, skills = setup(tmp_path)
    model = ScriptedModel(
        [
            [ToolCall("1", "submit_spec", SPEC | {"evidence": EVIDENCE})],
            [ToolCall("2", "submit_spec", SPEC)],
        ]
    )
    run_agent(model, "s", "c", "t", ws, skills, max_turns=5)
    assert model.received[1][0].content == (
        "Invalid submission: evidence and pages need build.preview in the repository's config, "
        "which is not set; leave both empty. Fix it and submit again."
    )


def test_evidence_names_that_repeat_are_refused_with_the_rule() -> None:
    request = EvidenceRequest.model_validate(EVIDENCE[0])
    with pytest.raises(SubmissionError) as err:
        check_evidence([request, request], [], preview=True)
    assert str(err.value) == "names of evidence and pages must be unique"


def test_an_evidence_body_of_exactly_the_maximum_is_kept_and_one_more_is_refused() -> None:
    def request(chars: int) -> EvidenceRequest:
        return EvidenceRequest.model_validate(
            EVIDENCE[0] | {"method": "POST", "body": {"k": "x" * chars}}
        )

    check_evidence([request(1992)], [], preview=True)
    with pytest.raises(SubmissionError) as err:
        check_evidence([request(1993)], [], preview=True)
    assert str(err.value) == (
        "the body of evidence list-users is 2,001 characters as JSON; keep each under 2,000 "
        "with only the fields the change needs"
    )


def test_the_first_turn_carries_no_note_even_when_it_is_also_the_last() -> None:
    model = Recording([[ToolCall("1", "submit_x", {})]])
    run_loop(model, "s", "c", "u", SUBMIT_X, {}, {"submit_x": lambda _a: 1}, 1, "n")
    assert model.user_texts == [None]


def test_the_last_turn_is_warned_from_the_second_turn_on() -> None:
    model = Recording([[ToolCall("1", "echo", {})], [ToolCall("2", "submit_x", {})]])
    out = run_loop(
        model,
        "s",
        "c",
        "u",
        SUBMIT_X,
        {"echo": lambda _a: ""},
        {"submit_x": lambda _a: 1},
        2,
        "n",
    )
    assert out.value == 1 and model.user_texts == [None, "Last turn: submit now."]


def test_a_text_only_turn_between_tool_turns_does_not_add_up_with_a_later_one() -> None:
    model = Recording(
        ["thinking", [ToolCall("1", "echo", {})], "thinking again", [ToolCall("2", "submit_x", {})]]
    )
    out = run_loop(
        model,
        "s",
        "c",
        "u",
        SUBMIT_X,
        {"echo": lambda _a: ""},
        {"submit_x": lambda _a: 1},
        6,
        "Call submit_x now.",
    )
    assert out.value == 1
    assert model.user_texts == [None, "Call submit_x now.", None, "Call submit_x now."]


def test_every_kind_of_tool_answer_carries_its_call_id_and_text() -> None:
    def fail(_args: dict[str, Any]) -> str:
        raise ValueError("bad value")

    calls = [
        ToolCall("raw", "echo", {}, raw_arguments="{oops"),
        ToolCall("none", "missing", {}),
        ToolCall("ok", "echo", {}),
        ToolCall("bad", "fail", {}),
        ToolCall("sub", "submit_x", {}),
        ToolCall("after", "echo", {}),
    ]
    attempts = 0

    def submit(_args: dict[str, Any]) -> int:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise SubmissionError("no good")
        return 1

    model = ScriptedModel([calls, [ToolCall("done", "submit_x", {})]])
    run_loop(
        model,
        "s",
        "c",
        "u",
        SUBMIT_X,
        {"echo": lambda _a: "echoed", "fail": fail},
        {"submit_x": submit},
        5,
        "n",
    )
    assert list(model.received[1]) == [
        ToolResult("raw", "arguments were not valid JSON", True),
        ToolResult("none", "unknown tool missing", True),
        ToolResult("ok", "echoed", False),
        ToolResult("bad", "bad value", True),
        ToolResult("sub", "Invalid submission: no good. Fix it and submit again.", True),
        ToolResult("after", "echoed", False),
    ]


def test_a_not_yet_answer_carries_its_call_id_and_the_rest_of_the_turn_still_runs() -> None:
    attempts = 0

    def submit(_args: dict[str, Any]) -> int:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise NotYet("tests fail")
        return 1

    model = ScriptedModel(
        [
            [ToolCall("n", "submit_x", {}), ToolCall("e", "echo", {})],
            [ToolCall("done", "submit_x", {})],
        ]
    )
    run_loop(
        model, "s", "c", "u", SUBMIT_X, {"echo": lambda _a: "hi"}, {"submit_x": submit}, 5, "n"
    )
    assert list(model.received[1]) == [ToolResult("n", "tests fail", True), ToolResult("e", "hi")]


def test_a_handler_error_keeps_the_rest_of_the_turn() -> None:
    def fail(_args: dict[str, Any]) -> str:
        raise OSError("disk")

    model = ScriptedModel(
        [
            [ToolCall("a", "fail", {}), ToolCall("b", "echo", {})],
            [ToolCall("done", "submit_x", {})],
        ]
    )
    run_loop(
        model,
        "s",
        "c",
        "u",
        SUBMIT_X,
        {"fail": fail, "echo": lambda _a: "hi"},
        {"submit_x": lambda _a: 1},
        5,
        "n",
    )
    assert list(model.received[1]) == [ToolResult("a", "disk", True), ToolResult("b", "hi")]


def test_two_invalid_submissions_keep_the_usage_and_the_turn_they_ended_on() -> None:
    def submit(_args: dict[str, Any]) -> str:
        raise SubmissionError("bad subject")

    model = ScriptedModel([[ToolCall(str(i), "submit_x", {})] for i in range(2)])
    with pytest.raises(AgentError) as err:
        run_loop(model, "s", "c", "u", SUBMIT_X, {}, {"submit_x": submit}, 5, "n")
    assert err.value.usage == Usage(200, 100, 0, 40) and err.value.turns == 2


def test_an_agent_error_with_no_turn_counted_says_zero() -> None:
    assert AgentError("x").turns == 0 and AgentError("x").usage == Usage()


def test_usage_attached_to_an_error_is_read_back_and_anything_else_is_ignored() -> None:
    err = RuntimeError("x")
    assert attached_usage(err) is None
    setattr(err, _USAGE_ATTR, "not a pair")
    assert attached_usage(err) is None
    setattr(err, _USAGE_ATTR, (Usage(1, 2, 3, 4), 5))
    assert attached_usage(err) == (Usage(1, 2, 3, 4), 5)


def test_deadline_and_metered_models_pass_on_the_provider_the_model_and_the_user_text() -> None:
    inner = Recording(["a", "b"])
    deadline = Deadline(inner, lambda: 1.0)
    assert (deadline.provider, deadline.model) == ("fake", "fake-1")
    deadline.start("s", "c", "u", []).send((), "note one")
    ledger = Ledger({})
    meter = ledger.meter(ModelConfig(model="claude-sonnet-5"))
    metered = Metered(inner, meter, lambda: None)
    assert (metered.provider, metered.model) == ("fake", "fake-1")
    metered.start("s", "c", "u", []).send((), "note two")
    meter.close()
    assert inner.user_texts == ["note one", "note two"]


def test_the_evidence_planner_nudges_with_its_own_text_and_submits_through_its_own_tool(
    tmp_path: Path,
) -> None:
    (tmp_path / "app.py").write_text("ROUTES = {}\n")
    model = ScriptedModel(["thinking", [ToolCall("1", "submit_evidence", {"why": "Docs only."})]])
    run_evidence_planner(model, "sys", "ctx", "user", Workspace(tmp_path), 5)
    assert model.nudges == ["Call submit_evidence now."]
    assert model.tools[-1] == ToolSpec(
        "submit_evidence",
        "Submit the requests and pages to capture, or none, with why. Ends the run.",
        json_schema(EvidencePlan),
    )


def test_the_fix_planner_nudges_with_its_own_text_and_submits_through_its_own_tool(
    tmp_path: Path,
) -> None:
    model = ScriptedModel(
        ["thinking", [ToolCall("1", "submit_fix", {"tasks": [FIX_TASK], "not_applied": []})]]
    )
    run_fix_planner(model, "s", "c", "u", Workspace(tmp_path), 5, lambda p: checked(p, ("c1",)))
    assert model.nudges == ["Call submit_fix now."]
    assert model.tools[-1] == ToolSpec(
        "submit_fix",
        "Submit the tasks that apply the review and the items left as they are. Ends the run.",
        json_schema(FixPlan),
    )


def test_fix_plan_refusals_list_several_ids_and_give_the_whole_instruction() -> None:
    with pytest.raises(SubmissionError) as err:
        checked(fix_plan([FIX_TASK | {"addresses": ["c8", "c9"]}], []), ("c1",))
    assert str(err.value) == "unknown review item ids: c8, c9"
    declined = [{"id": "c1", "reason": "r"}, {"id": "r2", "reason": "r"}]
    with pytest.raises(SubmissionError) as err:
        checked(fix_plan([FIX_TASK | {"addresses": ["c1", "r2"]}], declined))
    assert str(err.value) == "c1, r2 must be either in a task's addresses or once in not_applied"
    with pytest.raises(SubmissionError) as err:
        checked(fix_plan([], []), ("c1", "r2"))
    assert str(err.value) == (
        "review items not accounted for: c1, r2; list each in a task's addresses or in "
        "not_applied with a reason"
    )


def test_a_fix_plan_touching_workflows_or_config_is_refused_with_the_whole_instruction() -> None:
    workflow = FIX_TASK | {"files": [".github/workflows/ci.yml"]}
    with pytest.raises(SubmissionError) as err:
        checked(fix_plan([workflow], []), ("c1",))
    assert str(err.value) == (
        ".github/workflows/ci.yml is a workflow file, which this repository does not let "
        "Specster change; put the items that ask for it in not_applied"
    )
    config = FIX_TASK | {"files": [".github/specster/x.md"]}
    with pytest.raises(SubmissionError) as err:
        checked(fix_plan([config], []), ("c1",))
    assert str(err.value) == (
        ".github/specster/x.md is Specster's configuration, which this repository does not "
        "let Specster change; put the items that ask for it in not_applied"
    )


def test_a_fix_plan_is_checked_against_the_repositorys_own_config_path() -> None:
    own = FIX_TASK | {"files": ["tools/bot.yml"]}
    with pytest.raises(SubmissionError, match=r"tools/bot\.yml is Specster's configuration"):
        check_fix(
            fix_plan([own], []),
            ("c1",),
            allow_workflows=False,
            allow_config=False,
            config_path="tools/bot.yml",
        )
