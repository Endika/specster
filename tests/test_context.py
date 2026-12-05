from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from specster.approved import BuildRefused
from specster.config import (
    Config,
    LabelsConfig,
    ModelConfig,
    ModelsConfig,
    SkillsConfig,
    SkillSource,
)
from specster.event import RunPhase
from specster.github import Comment, Issue
from specster.ledger import Ledger
from specster.llm.base import Usage
from specster.metrics import RunMetrics
from specster.render import RenderContext, render_error, render_refused
from specster.run import Env
from specster.thread import HiddenItem, Thread
from specster.usecases.context import (
    UNKNOWN_LOGIN,
    Failure,
    RunContext,
    describe,
    load_phase_skills,
    login_warnings_for,
    usage_fields,
)
from tests.fakes import FakeTracker

AT = datetime(2026, 1, 1, tzinfo=UTC)
PLANNER = ModelConfig(model="planner-m")
WORKER = ModelConfig(model="worker-m")
CFG = Config(models=ModelsConfig(planner=PLANNER, worker=WORKER))


@dataclass
class Recorder(FakeTracker):
    calls: list[tuple[str, int, Any]] = field(default_factory=list)

    def post_comment(self, number: int, body: str) -> None:
        self.calls.append(("post", number, body))
        super().post_comment(number, body)

    def remove_label(self, number: int, label: str) -> None:
        self.calls.append(("remove", number, label))
        super().remove_label(number, label)

    def add_labels(self, number: int, labels: Any) -> None:
        self.calls.append(("add", number, list(labels)))
        super().add_labels(number, labels)


def recorder() -> Recorder:
    return Recorder(issue=Issue(5, "t", "b", "ana", "NONE", ("ai-spec",)))


def env(tmp_path: Path, skills_token: str | None = None) -> Env:
    return Env(
        workspace=tmp_path,
        event_name="issues",
        event_path=tmp_path / "event.json",
        repo="o/r",
        run_id="9",
        token="t",
        config_path=".github/specster/config.yml",
        dispatch_issue=None,
        api_url="",
        graphql_url="",
        skills_token=skills_token,
        secrets={},
        output_path=tmp_path / "out.txt",
        server_url="https://ghe.example",
    )


def context(
    tmp_path: Path,
    phase: RunPhase = "spec",
    cfg: Config = CFG,
    timer: float = 4.0,
    skills_token: str | None = None,
) -> tuple[RunContext, Recorder]:
    tr = recorder()
    run = RunContext(env(tmp_path, skills_token), tr, cfg, 5, 1.0, lambda: timer, phase)
    return run, tr


def final_metrics(run: RunContext) -> RunMetrics:
    assert run.final is not None and run.final[1] is not None
    return run.final[1]


def test_usage_fields_names_every_counter() -> None:
    assert usage_fields(Usage(1, 2, 3, 4)) == {
        "input_tokens": 1,
        "cache_read_tokens": 2,
        "cache_write_tokens": 3,
        "output_tokens": 4,
    }


def test_a_failure_defaults_to_no_cost_no_turns_and_keeps_its_message() -> None:
    f = Failure("why", "how")
    assert (f.message, f.hint, f.cost, f.turns, f.needs_human) == ("why", "how", 0.0, 0, False)
    assert f.usage == Usage() and str(f) == "why"


def test_login_warnings() -> None:
    assert login_warnings_for(None, None) == [UNKNOWN_LOGIN]
    assert login_warnings_for("app[bot]", None) == []
    assert login_warnings_for(None, "github-actions[bot]") == [
        "Specster posts as github-actions[bot], and so does every workflow in this repository, "
        "so any of them could post a spec; use a GitHub App for builds"
    ]
    assert login_warnings_for("a[bot]", "b[bot]") == [
        "identity.bot_login is a[bot] but the token acts as b[bot]; "
        "Specster won't recognise its own comments"
    ]


def test_skills_load_with_the_skills_token_for_github_hosts(tmp_path: Path) -> None:
    url = "https://raw.githubusercontent.com/o/r/main/a.md"
    cfg = Config(skills=SkillsConfig(autodiscover=False, sources=[SkillSource(url=url)]))
    run, _ = context(tmp_path, cfg=cfg, skills_token="tok")
    seen: list[dict[str, str]] = []

    def fetch(_: str, headers: Any) -> bytes:
        seen.append(dict(headers))
        return b"rules"

    book = load_phase_skills(run, fetch, "spec")
    assert [s.body for s in book.skills] == ["rules"]
    assert seen == [{"Authorization": "Bearer tok"}]


def test_a_skill_integrity_error_becomes_a_failure_with_the_pin_hint(tmp_path: Path) -> None:
    cfg = Config(skills=SkillsConfig(autodiscover=False, sources=[SkillSource(path="../x.md")]))
    run, _ = context(tmp_path, cfg=cfg)
    with pytest.raises(Failure) as e:
        load_phase_skills(run, lambda *_: b"", "spec")
    assert e.value.message == "SkillIntegrityError: ../x.md: outside the repository"
    assert e.value.hint == "Fix skills.sources: pin the current sha256 or use a path in the repo."


def test_any_other_skill_error_becomes_a_failure_with_the_url_hint(tmp_path: Path) -> None:
    cfg = Config(
        skills=SkillsConfig(autodiscover=False, sources=[SkillSource(url="https://x.example/a.md")])
    )
    run, _ = context(tmp_path, cfg=cfg)

    def broken(_: str, __: Any) -> bytes:
        raise RuntimeError("boom")

    with pytest.raises(Failure) as e:
        load_phase_skills(run, broken, "spec")
    assert e.value.message == describe(RuntimeError("boom")) == "RuntimeError: boom"
    assert e.value.hint == "Check the skills.sources URLs and the skills_auth_token input."


def test_metrics_round_the_duration_to_milliseconds(tmp_path: Path) -> None:
    run, _ = context(tmp_path, timer=10.12345)
    assert run.metrics("spec", 0.5).duration_s == 9.123


@pytest.mark.parametrize(
    ("phase", "model"),
    [
        ("spec", "planner-m"),
        ("evidence", "planner-m"),
        ("build", "worker-m"),
        ("fix", "worker-m"),
    ],
)
def test_a_refusal_is_reported_by_the_model_of_its_phase(
    tmp_path: Path, phase: RunPhase, model: str
) -> None:
    run, _ = context(tmp_path, phase)
    run.warnings.append("w")
    assert run.refuse(BuildRefused("no", "do")) == 1
    assert run.final is not None and run.final[0] == "refused"
    metrics = final_metrics(run)
    assert (metrics.model, metrics.cost_usd, metrics.warnings) == (model, 0.0, ["w"])


def test_a_refusal_posts_links_to_the_comments_and_removes_the_trigger_label(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run, tr = context(tmp_path)
    c = Comment(31, "bea", "User", "MEMBER", "b", AT, AT)
    run.refuse(BuildRefused("no", "do", [c]))
    metrics = final_metrics(run)
    links = [("bea", "https://ghe.example/o/r/issues/5#issuecomment-31")]
    assert tr.calls[0] == (
        "post",
        5,
        render_refused("no", "do", run.context(metrics), links, False),
    )
    assert tr.calls[1:] == [("remove", 5, "ai-spec")]
    assert capsys.readouterr().err == "specster: refused: no\n"
    assert (tmp_path / "out.txt").read_text() == "outcome=refused\n"


@pytest.mark.parametrize(("phase", "pull"), [("spec", False), ("evidence", True), ("fix", True)])
def test_refusals_on_a_pull_request_use_the_pull_wording(
    tmp_path: Path, phase: RunPhase, pull: bool
) -> None:
    run, tr = context(tmp_path, phase)
    run.refuse(BuildRefused("no", "do"))
    metrics = final_metrics(run)
    assert tr.calls[0][2] == render_refused("no", "do", run.context(metrics), [], pull)


def test_the_render_context_carries_the_labels_and_the_threads_findings(tmp_path: Path) -> None:
    run, _ = context(tmp_path)
    metrics = run.metrics("spec", 0.0)
    hidden = (HiddenItem("where", "what"),)
    thread = Thread("t", 1, ("eve",), 0, 0, hidden, (), "n")
    assert run.context(metrics, thread) == RenderContext(
        run.cfg.persona, metrics, hidden, ("eve",), "ai-spec", "ai-build"
    )
    assert run.context(metrics) == RenderContext(
        run.cfg.persona, metrics, (), (), "ai-spec", "ai-build"
    )


def test_the_render_context_carries_the_configured_labels(tmp_path: Path) -> None:
    cfg = CFG.model_copy(update={"labels": LabelsConfig(spec="my-spec", build="my-build")})
    run, _ = context(tmp_path, cfg=cfg)
    ctx = run.context(run.metrics("spec", 0.0))
    assert (ctx.spec_label, ctx.build_label) == ("my-spec", "my-build")


def test_finish_posts_removes_and_adds_on_the_run_issue(tmp_path: Path) -> None:
    run, tr = context(tmp_path)
    metrics = run.metrics("spec", 0.0)
    run.finish("spec", "body", ["a", "b"], ["c"], metrics=metrics)
    assert tr.calls == [
        ("post", 5, "body"),
        ("remove", 5, "a"),
        ("remove", 5, "b"),
        ("add", 5, ["c"]),
    ]
    assert run.final == ("spec", metrics)
    assert (tmp_path / "out.txt").read_text() == "outcome=spec\n"


def test_a_failure_without_a_ledger_reports_what_the_failure_knows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run, tr = context(tmp_path, "build")
    run.warnings.append("w")
    failure = Failure("bad", "fix it", 1.5, Usage(5, 6, 7, 8), 3, needs_human=True)
    assert run.fail(failure) == 1
    metrics = final_metrics(run)
    assert (metrics.model, metrics.cost_usd, metrics.turns, metrics.warnings) == (
        "worker-m",
        1.5,
        3,
        ["w"],
    )
    assert (metrics.input_tokens, metrics.cache_read_tokens) == (5, 6)
    assert (metrics.cache_write_tokens, metrics.output_tokens) == (7, 8)
    assert tr.calls == [
        ("post", 5, render_error("bad", "fix it", run.context(metrics))),
        ("remove", 5, "ai-build"),
        ("add", 5, ["needs-human"]),
    ]
    assert capsys.readouterr().err == "specster: bad\n"
    assert (tmp_path / "out.txt").read_text() == "outcome=error\n"


def test_a_failure_with_a_ledger_reports_the_ledgers_totals_and_the_builds_facts(
    tmp_path: Path,
) -> None:
    run, tr = context(tmp_path, "fix")
    ledger = Ledger({})
    ledger.add("worker", WORKER, Usage(1, 2, 3, 4), 2)
    run.ledger = ledger
    run.warnings.append("w")
    run.build_facts["tasks_total"] = 3
    run.fail(Failure("bad", "fix it", 9.0, Usage(9, 9, 9, 9), 9))
    metrics = final_metrics(run)
    assert (metrics.model, metrics.turns, metrics.warnings, metrics.tasks_total) == (
        "worker-m",
        2,
        ["w"],
        3,
    )
    assert metrics.cost_usd == ledger.cost() != 9.0
    assert metrics.roles == ledger.roles()
    assert (metrics.input_tokens, metrics.cache_read_tokens) == (1, 2)
    assert (metrics.cache_write_tokens, metrics.output_tokens) == (3, 4)
    assert tr.calls == [
        ("post", 5, render_error("bad", "fix it", run.context(metrics))),
        ("remove", 5, "ai-fix"),
    ]
