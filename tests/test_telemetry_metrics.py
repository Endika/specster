from collections.abc import Callable
from pathlib import Path

import pytest
from opentelemetry import metrics
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from specster.config import ModelConfig
from specster.llm.base import ChatModel, ToolCall
from specster.metrics import RoleMetrics, RunMetrics
from specster.run import main
from specster.telemetry_metrics import record_run
from tests.conftest import Point
from tests.fakes import FakeTracker, ScriptBook, ScriptedModel
from tests.test_run import SPEC, env, run, tracker
from tests.test_run_build import approve, book, is_reviewer, unprivileged, world
from tests.test_run_cleanup import go as cleanup
from tests.test_run_cleanup import tracker as cleanup_tracker
from tests.test_run_cleanup import world as cleanup_world
from tests.test_run_evidence import go as evidence_go
from tests.test_run_evidence import tracker as evidence_tracker
from tests.test_run_evidence import world as evidence_world
from tests.test_run_fix import Models as FixModels
from tests.test_run_fix import go as fix_go
from tests.test_run_fix import planner as fix_planner
from tests.test_run_fix import tracker as fix_tracker
from tests.test_run_fix import worker as fix_worker
from tests.test_run_fix import world as fix_world

Points = Callable[[], list[Point]]


def named(points: list[Point], name: str, attrs: dict[str, str] | None = None) -> list[Point]:
    want = (attrs or {}).items()
    return [p for p in points if p.name == name and want <= p.attributes.items()]


@pytest.mark.usefixtures("metric_reader")
def test_a_gauge_set_in_one_test_is_left_behind_unread() -> None:
    metrics.get_meter("specster").create_gauge("specster.test.leftover").set(1)


def test_the_next_test_starts_without_the_last_tests_points(metric_points: Points) -> None:
    assert named(metric_points(), "specster.test.leftover") == []
    metrics.get_meter("specster").create_gauge("specster.test.leftover").set(2)
    assert [p.value for p in named(metric_points(), "specster.test.leftover")] == [2]
    assert metric_points() == []


def test_the_gauges_belong_to_the_specster_meter(
    metric_reader: InMemoryMetricReader, metric_points: Points
) -> None:
    metric_points()
    record_run("o/r", "spec", ("spec", None))
    data = metric_reader.get_metrics_data()
    assert data is not None
    scopes = {sm.scope.name for rm in data.resource_metrics for sm in rm.scope_metrics}
    assert scopes == {"specster"}


def test_a_spec_run_records_its_gauges(tmp_path: Path, metric_points: Points) -> None:
    assert run(env(tmp_path), tracker(), ScriptedModel([[ToolCall("1", "submit_spec", SPEC)]])) == 0
    points = metric_points()
    runs = named(points, "specster.runs")
    assert [(p.value, p.attributes) for p in runs] == [
        (1, {"specster.repo": "o/r", "specster.phase": "spec", "specster.outcome": "spec"})
    ]
    tokens = named(points, "specster.run.tokens")
    assert {p.attributes["specster.token.type"] for p in tokens} == {
        "input",
        "output",
        "cache_read",
        "cache_write",
    }
    assert [p.unit for p in named(points, "specster.run.cost")] == ["USD"]
    kinds = {p.attributes["specster.kind"] for p in named(points, "specster.spec.comments")}
    assert kinds == {"included", "untrusted", "after_label", "edited_after_label"}
    assert named(points, "specster.build.tasks") == []
    assert not [k for p in points for k in p.attributes if "issue" in k]


def test_a_build_records_tasks_roles_and_escalation(tmp_path: Path, metric_points: Points) -> None:
    config = "models:\n  escalation: {provider: anthropic, model: claude-opus-5}\n"
    e, tr, _ = world(tmp_path, config)
    stuck = ScriptBook({'id="a"': [["thinking", "still thinking"]]})
    reviewer = approve()

    def make(cfg: ModelConfig) -> ChatModel:
        if cfg.model == "claude-opus-5":
            return book()
        return reviewer if is_reviewer(cfg) else stuck

    assert main(e, tr, make, lambda *_: b"", timer=lambda: 0.0, identity=unprivileged) == 0
    points = metric_points()
    runs = named(
        points, "specster.runs", {"specster.phase": "build", "specster.outcome": "pr_opened"}
    )
    assert len(runs) == 1
    escalated = named(points, "specster.build.tasks", {"specster.state": "escalated"})
    assert [p.value for p in escalated] == [1]
    roles = named(
        points,
        "specster.role.cost",
        {"specster.role": "worker-escalated", "gen_ai.request.model": "claude-opus-5"},
    )
    assert len(roles) == 1 and roles[0].attributes["gen_ai.provider.name"] == "anthropic"
    assert named(points, "specster.spec.comments") == []


class FailsOnce(FakeTracker):
    failed = False

    def post_comment(self, number: int, body: str) -> None:
        if not self.failed:
            self.failed = True
            raise RuntimeError("GitHub is down")
        super().post_comment(number, body)


def test_a_failed_publish_records_one_error_run(tmp_path: Path, metric_points: Points) -> None:
    base = tracker()
    tr = FailsOnce(issue=base.issue, label_events=base.label_events)
    assert run(env(tmp_path), tr, ScriptedModel([[ToolCall("1", "submit_spec", SPEC)]])) == 1
    runs = named(metric_points(), "specster.runs")
    assert [p.attributes["specster.outcome"] for p in runs] == ["error"]


def test_an_unknown_price_skips_only_the_cost_gauge(tmp_path: Path, metric_points: Points) -> None:
    config = "models:\n  planner: {provider: anthropic, model: claude-unpriced}\n"
    model = ScriptedModel([[ToolCall("1", "submit_spec", SPEC)]])
    assert run(env(tmp_path, config=config), tracker(), model) == 0
    points = metric_points()
    assert named(points, "specster.run.cost") == []
    assert len(named(points, "specster.runs", {"specster.outcome": "spec"})) == 1


def test_cleanup_records_only_the_run(tmp_path: Path, metric_points: Points) -> None:
    e, _, _ = cleanup_world(tmp_path, "specster/issue-3")
    assert cleanup(e, cleanup_tracker()) == 0
    assert [(p.name, p.attributes) for p in metric_points()] == [
        (
            "specster.runs",
            {"specster.repo": "o/r", "specster.phase": "cleanup", "specster.outcome": "skipped"},
        )
    ]


def test_an_evidence_run_records_its_phase_and_evidence(
    tmp_path: Path, metric_points: Points
) -> None:
    e, pull, _ = evidence_world(tmp_path, "{preview}")
    model = ScriptedModel([[ToolCall("s", "submit_evidence", {"why": "Only docs change."})]])
    assert evidence_go(e, evidence_tracker(pull), model) == 0
    points = metric_points()
    base = {"specster.phase": "evidence", "specster.outcome": "evidence_posted"}
    assert len(named(points, "specster.runs", base)) == 1
    assert len(named(points, "specster.role.turns", base | {"specster.role": "planner"})) == 1
    states = {p.attributes["specster.state"] for p in named(points, "specster.build.evidence")}
    assert states == {"items", "pages", "problems"} and named(points, "specster.build.tasks") == []


def test_a_fix_run_records_its_phase_and_its_build(tmp_path: Path, metric_points: Points) -> None:
    e, pull, _ = fix_world(tmp_path)
    models = FixModels(fix_planner(), fix_worker(), approve())
    assert fix_go(e, fix_tracker(pull), models) == 0
    points = metric_points()
    base = {"specster.phase": "fix", "specster.outcome": "fix_pushed"}
    assert len(named(points, "specster.runs", base)) == 1
    done = named(points, "specster.build.tasks", base | {"specster.state": "done"})
    assert [p.value for p in done] == [1] and named(points, "specster.build.evidence") == []


_BASE_KEYS = {"specster.repo", "specster.phase", "specster.outcome"}
Gauges = dict[tuple[str, frozenset[tuple[str, object]]], tuple[float, str]]


def gauges(points: list[Point]) -> Gauges:
    return {
        (p.name, frozenset((k, v) for k, v in p.attributes.items() if k not in _BASE_KEYS)): (
            p.value,
            p.unit,
        )
        for p in points
    }


def key(name: str, **extra: str) -> tuple[str, frozenset[tuple[str, object]]]:
    return name, frozenset(extra.items())


FULL = RunMetrics(
    run_id="r",
    outcome="spec",
    provider="p",
    model="m",
    input_tokens=11,
    output_tokens=12,
    cache_read_tokens=13,
    cache_write_tokens=14,
    cost_usd=1.5,
    duration_s=2.5,
    turns=3,
    files_read=["a", "b"],
    comments_included=4,
    comments_untrusted=5,
    comments_after_label=6,
    comments_edited_after_label=7,
    hidden_removed=8,
    skills_available=["s1", "s2", "s3"],
    skills_read=["s1"],
    skills_inlined=["s2", "s3"],
    truncations=["t"],
    warnings=["w1", "w2"],
    roles={
        "planner": RoleMetrics(
            provider="anthropic",
            model="claude-x",
            input_tokens=21,
            output_tokens=22,
            cache_read_tokens=23,
            cache_write_tokens=24,
            cost_usd=0.25,
            turns=9,
        )
    },
    tasks_total=31,
    tasks_done=32,
    tasks_escalated=33,
    test_runs=34,
    parallel_used=35,
    review_rounds=36,
    evidence_items=41,
    evidence_pages=42,
    evidence_problems=43,
)
_TOKENS = {"input": 11, "output": 12, "cache_read": 13, "cache_write": 14}
_ROLE_TOKENS = {"input": 21, "output": 22, "cache_read": 23, "cache_write": 24}
_WHO = {
    "specster.role": "planner",
    "gen_ai.provider.name": "anthropic",
    "gen_ai.request.model": "claude-x",
}


def common() -> Gauges:
    out: Gauges = {
        key("specster.runs"): (1, "1"),
        key("specster.run.cost"): (1.5, "USD"),
        key("specster.run.duration"): (2.5, "s"),
        key("specster.run.turns"): (3, "1"),
        key("specster.run.truncations"): (1, "1"),
        key("specster.run.warnings"): (2, "1"),
        key("specster.role.cost", **_WHO): (0.25, "USD"),
        key("specster.role.turns", **_WHO): (9, "1"),
    }
    for kind, n in _TOKENS.items():
        out[key("specster.run.tokens", **{"specster.token.type": kind})] = (n, "1")
    for kind, n in _ROLE_TOKENS.items():
        out[key("specster.role.tokens", **_WHO, **{"specster.token.type": kind})] = (n, "1")
    return out


def test_a_spec_run_records_every_number_with_its_unit(metric_points: Points) -> None:
    record_run("o/r", "spec", ("spec", FULL))
    expected = common()
    for kind, n in (("included", 4), ("untrusted", 5), ("after_label", 6)):
        expected[key("specster.spec.comments", **{"specster.kind": kind})] = (n, "1")
    expected[key("specster.spec.comments", **{"specster.kind": "edited_after_label"})] = (7, "1")
    expected[key("specster.spec.files_read")] = (2, "1")
    expected[key("specster.spec.hidden_removed")] = (8, "1")
    for kind, n in (("available", 3), ("read", 1), ("inlined", 2)):
        expected[key("specster.spec.skills", **{"specster.kind": kind})] = (n, "1")
    assert gauges(metric_points()) == expected


def test_a_build_records_its_tasks_counters_and_evidence(metric_points: Points) -> None:
    record_run("o/r", "build", ("pr_opened", FULL))
    expected = common()
    for state, n in (("total", 31), ("done", 32), ("escalated", 33)):
        expected[key("specster.build.tasks", **{"specster.state": state})] = (n, "1")
    expected[key("specster.build.test_runs")] = (34, "1")
    expected[key("specster.build.parallel")] = (35, "1")
    expected[key("specster.build.review_rounds")] = (36, "1")
    for state, n in (("items", 41), ("pages", 42), ("problems", 43)):
        expected[key("specster.build.evidence", **{"specster.state": state})] = (n, "1")
    assert gauges(metric_points()) == expected


def test_a_run_without_metrics_records_only_the_run(metric_points: Points) -> None:
    record_run("o/r", "build", ("error", None))
    assert gauges(metric_points()) == {key("specster.runs"): (1, "1")}
