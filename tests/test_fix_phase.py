import dataclasses
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from specster.agent import FixOutcome, attach_usage
from specster.build import BuildReport, BuildSetup, Commit, TaskRecord, run_build
from specster.config import Config, ModelConfig, PersonaConfig, load_config
from specster.event import Trigger
from specster.git import BOT_EMAIL, Git, GitError
from specster.github import Comment, GitHubError, PullInfo, Review, ReviewThread
from specster.ledger import Ledger
from specster.llm.base import ChatModel, ToolCall, ToolResult, Turn, Usage
from specster.llm.factory import ProviderConfigError
from specster.metrics import RunMetrics, encode_marker, last_marker
from specster.prompts import fix_planner_prompt
from specster.render import FixRow, hint, reply_applied, reply_declined, reply_unapplied
from specster.render.fix import RowState
from specster.repomap import build_repo_map
from specster.review_input import ReviewItem, ReviewReading
from specster.run import Env, main
from specster.sandbox import Identity, Sandbox, SandboxError
from specster.schemas import NotApplied, PlanTask
from specster.skills import Fetch
from specster.usecases import fix_phase
from specster.usecases.context import NO_CHECKOUT, PROVIDER_HINT, UNKNOWN_LOGIN, Failure, RunContext
from specster.usecases.fix_phase import (
    FixPhase,
    _changed,
    _check_new_commits,
    _nothing,
    _Planned,
    _row,
    _row_state,
)
from specster.workspace import Workspace
from tests.fakes import FakeTracker, ScriptBook, ScriptedModel, bot_comment
from tests.test_run_build import unprivileged
from tests.test_run_fix import (
    ASK,
    CONFIG,
    LABEL_AT,
    T0,
    TASK,
    Models,
    approve,
    base_config,
    comment,
    git_at,
    no_model,
    outcome,
    planner,
    remote_head,
    submit_fix,
    thread,
    tracker,
    worker,
    world,
)

LABEL = "ai-fix"
LANGUAGES = ["en", "es"]
DECLINE = [submit_fix([], [{"id": "c101", "reason": "A nit."}])]


def spanish(lang: str) -> str:
    return "persona:\n  language: es\n" if lang == "es" else ""


class StrictTracker(FakeTracker):
    """Answers only about pull request 5, and only for a login it was given."""

    def label_applied_at(self, number: int, label: str) -> Any:
        assert number == 5
        return super().label_applied_at(number, label)

    def list_comments(self, number: int) -> Any:
        assert number == 5
        return super().list_comments(number)

    def review_threads(self, number: int) -> Any:
        assert number == 5
        return super().review_threads(number)

    def reviews(self, number: int) -> Any:
        assert number == 5
        return super().reviews(number)

    def get_pull(self, number: int) -> PullInfo:
        assert number == 5
        return super().get_pull(number)

    def user_id(self, login: str) -> int | None:
        assert login
        return super().user_id(login)


def strict(
    pull: PullInfo,
    threads: list[ReviewThread] | None = None,
    reviews: list[Review] | None = None,
    cls: type[StrictTracker] = StrictTracker,
    **attrs: Any,
) -> StrictTracker:
    base = tracker(pull, threads, reviews)
    made = cls(**{f.name: getattr(base, f.name) for f in dataclasses.fields(base)})
    for name, value in attrs.items():
        setattr(made, name, value)
    return made


def run(
    e: Env,
    tr: FakeTracker,
    models: Callable[[ModelConfig], ChatModel],
    timer: Callable[[], float] = lambda: 0.0,
    identity: Callable[[int], Identity | None] = unprivileged,
    fetch: Fetch = lambda *_: b"",
) -> int:
    return main(e, tr, models, fetch, timer=timer, identity=identity)


def idle() -> Models:
    return Models(ScriptedModel([]), ScriptedModel([]), ScriptedModel([]))


def marker(body: str) -> RunMetrics:
    m = last_marker(body)
    assert m is not None
    return m


class Raising(StrictTracker):
    """Fails a call by name, with the error it is given."""

    failing: str = ""
    error: Exception = GitHubError("boom", 500)

    def review_threads(self, number: int) -> list[ReviewThread]:
        if self.failing == "review_threads":
            raise self.error
        threads: list[ReviewThread] = super().review_threads(number)
        return threads

    def reviews(self, number: int) -> list[Review]:
        if self.failing == "reviews":
            raise self.error
        reviews: list[Review] = super().reviews(number)
        return reviews


@pytest.mark.parametrize("lang", LANGUAGES)
@pytest.mark.parametrize("failing", ["review_threads", "reviews"])
@pytest.mark.parametrize(
    "error", [GitHubError("no access", 403), httpx.ConnectError("unreachable")], ids=type
)
def test_an_unreadable_review_fails_the_run_with_what_could_not_be_read(
    tmp_path: Path, lang: str, failing: str, error: Exception
) -> None:
    e, pull, _ = world(tmp_path, spanish(lang))
    tr = strict(pull, cls=Raising, failing=failing, error=error)
    assert run(e, tr, no_model) == 1
    body = tr.posted[0]
    assert f"could not read the review of pull request #5: {type(error).__name__}: {error}" in body
    assert hint(lang, "hint_pull_read", label=LABEL) in body
    assert tr.issue.labels == () and outcome(tmp_path) == "outcome=error\n"


@pytest.mark.parametrize("snapshot", [True, False])
def test_the_review_is_read_as_of_the_label_only_while_the_trust_snapshots_it(
    tmp_path: Path, snapshot: bool
) -> None:
    config = f"trust:\n  snapshot_at_label: {str(snapshot).lower()}\n"
    e, pull, _ = world(tmp_path, config)
    after = comment(102, "WRITTEN-LATER", at=LABEL_AT + timedelta(minutes=5))
    tr = strict(pull, [thread(comment(101, "A must be 1."), after)])
    plan = planner(DECLINE)
    assert run(e, tr, Models(plan, ScriptedModel([]), ScriptedModel([]))) == 0
    assert ("WRITTEN-LATER" in plan.user_text) is not snapshot


def test_a_planner_model_the_provider_cannot_build_fails_the_run(tmp_path: Path) -> None:
    e, pull, _ = world(tmp_path)

    def broken(cfg: ModelConfig) -> ChatModel:
        if cfg.max_tokens == 1000:
            raise ProviderConfigError("no key for the planner")
        return ScriptedModel([])

    tr = strict(pull)
    assert run(e, tr, broken) == 1
    assert "ProviderConfigError: no key for the planner" in tr.posted[0]
    assert PROVIDER_HINT in tr.posted[0]
    assert tr.issue.labels == () and outcome(tmp_path) == "outcome=error\n"


def test_both_phases_load_the_skills_they_name_and_their_warnings_are_listed_once(
    tmp_path: Path,
) -> None:
    tdd, arch = "https://skills.example/tdd.md", "https://skills.example/arch.md"
    skills = (
        "skills:\n  autodiscover: false\n  sources:\n"
        f"    - {{url: '{tdd}', phases: [build]}}\n"
        f"    - {{url: '{arch}', phases: [review]}}\n"
    )
    e, pull, _ = world(tmp_path, skills)
    asked: list[str] = []

    def fetch(url: str, _headers: Mapping[str, str]) -> bytes:
        asked.append(url)
        name = url.rsplit("/", 1)[1].removesuffix(".md")
        return f"---\nname: {name}\n---\nBody.\n".encode()

    tr = strict(pull, login=None)
    models = Models(planner(DECLINE), ScriptedModel([]), ScriptedModel([]))
    assert run(e, tr, models, fetch=fetch) == 0
    assert sorted(asked) == sorted([tdd, tdd, arch, arch])
    m = marker(tr.posted[0])
    assert m.skills_available == ["tdd", "arch"] and m.skills_inlined == ["tdd", "arch"]
    assert m.warnings == [UNKNOWN_LOGIN, f"{tdd}: no sha256 pinned", f"{arch}: no sha256 pinned"]


@pytest.mark.parametrize(
    ("login", "ids", "email"),
    [
        ("specster[bot]", {"specster[bot]": 77}, "77+specster[bot]@users.noreply.github.com"),
        ("specster[bot]", {}, BOT_EMAIL),
        (None, {}, BOT_EMAIL),
    ],
)
def test_the_fix_commits_are_authored_with_the_bots_noreply_address(
    tmp_path: Path, login: str | None, ids: dict[str, int], email: str
) -> None:
    e, pull, remote = world(tmp_path)
    tr = strict(pull, login=login, user_ids=ids)
    assert run(e, tr, Models(planner(), worker(), approve())) == 0
    log = git_at(remote).run(f"--git-dir={remote}", "log", "-1", "--format=%ae", "feature/csv")
    assert log.strip() == email


@pytest.mark.parametrize("lang", LANGUAGES)
def test_a_head_that_cannot_be_fetched_fails_the_run(tmp_path: Path, lang: str) -> None:
    e, pull, _ = world(tmp_path, spanish(lang))
    tr = strict(dataclasses.replace(pull, head_sha="1" * 40))
    assert run(e, tr, idle()) == 1
    body = tr.posted[0]
    assert "could not fetch the head of pull request #5: " in body
    assert hint(lang, "hint_pull_fetch", label=LABEL) in body
    assert tr.issue.labels == () and outcome(tmp_path) == "outcome=error\n"


def test_the_head_is_fetched_and_the_fix_pushed_with_the_runs_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e, pull, remote = world(tmp_path)
    fetched: list[tuple[str, str, list[str]]] = []
    pushed: list[tuple[str, str | None, str, str, str | None]] = []
    fetch_commits, push_update = Git.fetch_commits, Git.push_update

    def spy_fetch(self: Git, url: str, token: str, shas: Sequence[str]) -> None:
        fetched.append((url, token, list(shas)))
        fetch_commits(self, url, token, shas)

    def spy_push(
        self: Git, url: str, sha: str | None, branch: str, token: str, expect: str | None
    ) -> bool:
        pushed.append((url, sha, branch, token, expect))
        return push_update(self, url, sha, branch, token, expect)

    monkeypatch.setattr(Git, "fetch_commits", spy_fetch)
    monkeypatch.setattr(Git, "push_update", spy_push)
    assert run(e, strict(pull), Models(planner(), worker(), approve())) == 0
    url = f"{tmp_path}/remote/o/r.git"
    assert fetched == [(url, "ghs_TOKEN", [pull.head_sha])]
    new_head = remote_head(remote, "feature/csv")
    assert pushed == [(url, new_head, "feature/csv", "ghs_TOKEN", pull.head_sha)]


def test_the_lock_down_of_the_checkout_is_logged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    e, pull, _ = world(tmp_path)
    assert run(e, strict(pull), Models(planner(DECLINE), ScriptedModel([]), ScriptedModel([]))) == 0
    assert f"specster: lock down: closed {e.workspace} to other users" in capsys.readouterr().err


@pytest.mark.parametrize("lang", LANGUAGES)
def test_a_checkout_that_vanished_fails_the_run_and_leaves_nothing_to_tidy(
    tmp_path: Path, lang: str
) -> None:
    e, pull, _ = world(tmp_path, spanish(lang))
    empty = tmp_path / "empty"
    empty.mkdir()
    cfg = Config(persona=PersonaConfig(language=lang))
    ctx = RunContext(
        dataclasses.replace(e, workspace=empty), strict(pull), cfg, 5, 0.0, lambda: 0.0, "fix"
    )
    trigger = Trigger(5, "pr_labeled", LABEL, "ana", "User", "fix")
    phase = FixPhase(
        ctx,
        trigger,
        pull,
        strict(pull),
        lambda _cfg: ScriptedModel([]),
        lambda *_: b"",
        unprivileged,
    )
    with pytest.raises(Failure) as failure:
        phase.execute()
    assert failure.value.message == NO_CHECKOUT
    assert failure.value.hint == hint(lang, "hint_checkout")
    assert isinstance(failure.value.__cause__, GitError)


def test_the_scratch_is_removed_the_worktrees_pruned_and_the_git_dir_handed_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e, pull, _ = world(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    removed: list[tuple[Path, bool]] = []
    gave: list[Path] = []
    ran: list[tuple[str, ...]] = []
    git_run = Git.run

    def spy_run(self: Git, *args: str, **kw: Any) -> str:
        ran.append(args)
        return git_run(self, *args, **kw)

    def rmtree(path: Path, ignore_errors: bool = False) -> None:
        removed.append((path, ignore_errors))

    monkeypatch.setattr(fix_phase, "scratch_dir", lambda: scratch)
    monkeypatch.setattr(fix_phase, "shutil", SimpleNamespace(rmtree=rmtree))
    monkeypatch.setattr(fix_phase, "give_back", gave.append)
    monkeypatch.setattr(Git, "run", spy_run)
    assert run(e, strict(pull), Models(planner(DECLINE), ScriptedModel([]), ScriptedModel([]))) == 0
    assert removed == [(scratch, True)] and gave == [e.workspace]
    assert ran.count(("worktree", "prune")) == 1


def test_a_worktree_prune_that_fails_is_logged_and_the_git_dir_still_handed_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    e, pull, _ = world(tmp_path)
    gave: list[Path] = []
    git_run = Git.run

    def failing_prune(self: Git, *args: str, **kw: Any) -> str:
        if args == ("worktree", "prune"):
            raise GitError("prune broke")
        return git_run(self, *args, **kw)

    monkeypatch.setattr(fix_phase, "give_back", gave.append)
    monkeypatch.setattr(Git, "run", failing_prune)
    assert run(e, strict(pull), Models(planner(DECLINE), ScriptedModel([]), ScriptedModel([]))) == 0
    assert "specster: could not prune worktrees: prune broke" in capsys.readouterr().err
    assert gave == [e.workspace]


def phase_for(
    e: Env,
    pull: PullInfo,
    tr: FakeTracker,
    models: Callable[[ModelConfig], ChatModel],
    identity: Callable[[int], Identity | None] = unprivileged,
    **seams: Any,
) -> FixPhase:
    ctx = RunContext(e, tr, load_config(e.workspace / CONFIG), 5, 0.0, lambda: 0.0, "fix")
    trigger = Trigger(5, "pr_labeled", LABEL, "ana", "User", "fix")
    return FixPhase(ctx, trigger, pull, tr, models, lambda *_: b"", identity, **seams)


def custom_config(models: str = "", build: str = "") -> str:
    return base_config().replace("build:\n", f"{models}build:\n", 1) + build


@pytest.mark.parametrize(
    ("now", "stops"),
    [(59.5, False), (60.5, True)],
)
def test_the_time_limit_is_build_max_minutes_counted_from_the_start_of_the_run(
    tmp_path: Path, now: float, stops: bool
) -> None:
    e, pull, _ = world(tmp_path, "  max_minutes: 1\nrepo_map:\n  max_tokens: 1\n")
    ticks = iter([0.0])
    plan, tr = planner(DECLINE), strict(pull)
    models = Models(plan, ScriptedModel([]), ScriptedModel([]))
    assert run(e, tr, models, timer=lambda: next(ticks, now)) == 0
    body, m = tr.posted[0], marker(tr.posted[0])
    assert (plan.received == []) is stops
    assert tr.issue.labels == ()
    if not stops:
        assert m.outcome == "refused" and outcome(tmp_path) == "outcome=refused\n"
        return
    assert "**The fix stopped at its time limit (`build.max_minutes`): nothing was pushed**" in body
    assert "\n\ntime limit reached: build.max_minutes is 1\n\n" in body
    assert m.outcome == "budget_exhausted" and outcome(tmp_path) == "outcome=budget_exhausted\n"
    assert m.files_read == [] and m.turns == 0 and m.tasks_total == 0
    assert m.truncations == ["only top-level directory counts fit (depth 0)"]


def test_a_planner_stopped_by_the_budget_says_which_cap_and_what_it_read(tmp_path: Path) -> None:
    e, pull, _ = world(tmp_path, "budget:\n  max_usd_per_build: 0.000001\n")
    plan = planner([ToolCall("r", "read_file", {"path": "app.py"})], DECLINE)
    tr = strict(pull)
    assert run(e, tr, Models(plan, ScriptedModel([]), ScriptedModel([]))) == 0
    body, m = tr.posted[0], marker(tr.posted[0])
    assert "**The fix stopped, its budget spent: nothing was pushed**" in body
    assert "\n\nbuild budget spent: $0.00 of $0.00\n\n" in body
    assert m.outcome == "budget_exhausted" and m.files_read == ["app.py"] and m.turns == 1
    assert m.tasks_total == 0 and outcome(tmp_path) == "outcome=budget_exhausted\n"


@pytest.mark.parametrize("lang", LANGUAGES)
def test_a_planner_that_never_submits_gets_its_own_hint(tmp_path: Path, lang: str) -> None:
    e, pull, _ = world(tmp_path, spanish(lang))
    tr = strict(pull)
    models = Models(ScriptedModel(["I think so.", "Still thinking."]), worker(), approve())
    assert run(e, tr, models) == 1
    body = tr.posted[0]
    assert "fix planner: model stopped without submitting" in body
    assert hint(lang, "hint_fix_planner", label=LABEL) in body and PROVIDER_HINT not in body
    assert marker(body).outcome == "error" and marker(body).turns == 2
    assert tr.issue.labels == () and outcome(tmp_path) == "outcome=error\n"


def test_a_planner_the_provider_fails_gets_the_provider_hint(tmp_path: Path) -> None:
    class Down(ScriptedModel):
        def start(self, *_: Any) -> Any:
            raise RuntimeError("the provider is down")

    e, pull, _ = world(tmp_path)
    tr = strict(pull)
    assert run(e, tr, Models(Down([]), worker(), approve())) == 1
    body = tr.posted[0]
    assert "AgentError: RuntimeError: the provider is down" in body and PROVIDER_HINT in body
    assert "fix planner" not in body and outcome(tmp_path) == "outcome=error\n"


class Fatal(BaseException):
    pass


class DiesAfterOneTurn(ScriptedModel):
    def __init__(self, error: BaseException) -> None:
        super().__init__([[ToolCall("r", "read_file", {"path": "app.py"})]])
        self.error = error

    def send(self, results: Sequence[ToolResult] = (), user_text: str | None = None) -> Turn:
        if self.received:
            raise self.error
        return super().send(results, user_text)


@pytest.mark.parametrize(
    ("attached", "turns", "input_tokens"),
    [(None, 1, 100), (Usage(7, 0, 0, 3), 3, 7)],
)
def test_a_planner_that_dies_is_billed_for_what_it_spent(
    tmp_path: Path, attached: Usage | None, turns: int, input_tokens: int
) -> None:
    e, pull, _ = world(tmp_path)
    tr = strict(pull)
    phase = phase_for(e, pull, tr, idle())
    error = Fatal("the machine went away")
    if attached is not None:
        attach_usage(error, attached, turns)
    ws = Workspace(e.workspace)
    ledger = Ledger(phase.run.cfg.pricing)
    with pytest.raises(Fatal):
        phase._plan(
            DiesAfterOneTurn(error),
            ws,
            build_repo_map(ws, 1000),
            phase._read(),
            ledger,
            0.0,
            lambda: 1e9,
        )
    role = ledger.roles()["planner"]
    assert (role.turns, role.input_tokens) == (turns, input_tokens)
    assert role.cost_usd is not None


@pytest.mark.parametrize(
    ("workflows", "config"), [(False, False), (True, False), (False, True), (True, True)]
)
def test_the_planner_is_told_what_this_repository_lets_a_task_change(
    tmp_path: Path, workflows: bool, config: bool
) -> None:
    flags = f"  allow_workflow_changes: {workflows}\n  allow_config_changes: {config}\n".lower()
    e, pull, _ = world(tmp_path, flags)
    plan = planner(DECLINE)
    assert run(e, strict(pull), Models(plan, ScriptedModel([]), ScriptedModel([]))) == 0
    assert plan.system == fix_planner_prompt(PersonaConfig(), workflows, config, CONFIG)
    assert plan.context == f'<repo_map files="2">\n{CONFIG}\napp.py\n</repo_map>'


def test_the_repo_map_leaves_out_what_the_config_excludes(tmp_path: Path) -> None:
    e, pull, _ = world(tmp_path, "repo_map:\n  exclude: ['app.py']\n")
    plan = planner(DECLINE)
    assert run(e, strict(pull), Models(plan, ScriptedModel([]), ScriptedModel([]))) == 0
    assert plan.context == f'<repo_map files="1">\n{CONFIG}\n</repo_map>'


def test_a_plan_may_change_workflows_and_the_config_when_the_repository_allows_it(
    tmp_path: Path,
) -> None:
    flags = "  allow_workflow_changes: true\n  allow_config_changes: true\n"
    e, pull, remote = world(tmp_path, flags)
    files = ["app.py", ".github/workflows/ci.yml", CONFIG]
    plan = planner([submit_fix([{**TASK, "files": files}], [])])
    writes = [
        ToolCall(str(i), "write_file", {"path": path, "content": "A = 1\n"})
        for i, path in enumerate(files)
    ]
    done = ToolCall("d", "submit_task", {"summary": "Set A.", "commit_subject": "fix: A is 1"})
    models = Models(plan, ScriptedModel([writes, [done]]), approve())
    assert run(e, strict(pull), models) == 0
    assert outcome(tmp_path) == "outcome=fix_pushed\n"
    assert remote_head(remote, "feature/csv") != pull.head_sha


def test_the_build_runs_on_the_head_with_the_limits_the_config_sets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    escalation = "  escalation:\n    model: claude-opus-5-5\n    max_tokens: 3000\n"
    limits = (
        "  test_timeout_s: 77\n  test_output_max_kb: 3\n  test_output_max_file_mb: 5\n"
        "  test_env:\n    K: v\n  max_minutes: 7\n"
    )
    e, pull, _ = world(tmp_path, build=custom_config(escalation, limits))
    earlier = RunMetrics(run_id="1", phase="fix", outcome="fix_pushed", provider="p", model="m")
    paid = bot_comment(900, encode_marker(earlier.model_copy(update={"cost_usd": 0.25})), T0)
    tr = strict(pull, [ASK, thread(comment(201, "Rename it."))], comments=[paid])
    declined = [{"id": "c201", "reason": "Out  of\nscope."}]
    plan, work = planner([submit_fix([TASK], declined)]), worker()

    setups: list[BuildSetup] = []
    boxes: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    slots: list[int] = []

    def spy_build(setup: BuildSetup) -> BuildReport:
        setups.append(setup)
        return run_build(setup)

    class Recorded(Sandbox):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            boxes.append((args, kwargs))
            super().__init__(*args, **kwargs)

    def identity(slot: int) -> None:
        slots.append(slot)

    def browser(_timeout_s: float) -> str:
        return "no browser here"

    def mise(_timeout_s: float) -> str:
        return "no mise here"

    monkeypatch.setattr(fix_phase, "run_build", spy_build)
    monkeypatch.setattr(fix_phase, "Sandbox", Recorded)
    phase = phase_for(
        e,
        pull,
        tr,
        Models(plan, work, approve()),
        identity,
        install_browser=browser,
        install_mise=mise,
    )
    assert phase.execute() == 0

    (setup,) = setups
    assert (setup.branch, setup.base, setup.origin) == (
        "specster/fix-5",
        pull.head_sha,
        "pull_request",
    )
    assert setup.prior_known_usd == 0.25 and setup.config_path == CONFIG
    assert setup.persona is phase.run.cfg.persona and setup.cfg is phase.run.cfg
    assert setup.install_browser is browser and setup.install_mise is mise
    assert setup.make_escalation is not None and setup.make_escalation() is work
    assert setup.time_left is not None and setup.time_left() == 420.0
    assert setup.spec.text == (
        "Pull request #5 applies its open review: the tasks change what its review items ask for.\n"
        f"{plan.user_text}\n"
        "Review items the plan leaves as they are, with why:\n- c201: Out of scope."
    )
    assert set(slots) == {0, 1, 2}
    assert len(boxes) == 3
    for args, kwargs in boxes:
        assert args == (None, 77, 3 * 1024, {"K": "v"})
        assert (
            kwargs["max_file_bytes"] == 5 * 1024 * 1024 and kwargs["time_left"] is setup.time_left
        )


@pytest.mark.parametrize("lang", LANGUAGES)
def test_a_sandbox_that_cannot_be_locked_down_fails_the_run_for_a_human(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lang: str
) -> None:
    class Unlockable(Sandbox):
        def lock_down(
            self,
            workspace: Path,
            git: Git,
            environ: Mapping[str, str],
            runner_dirs: Sequence[Path] = (),
        ) -> list[str]:
            raise SandboxError("the slot's home could not be closed")

    e, pull, remote = world(tmp_path, spanish(lang))
    monkeypatch.setattr(fix_phase, "Sandbox", Unlockable)
    tr = strict(pull)
    assert run(e, tr, Models(planner(), worker(), approve())) == 1
    body, m = tr.posted[0], marker(tr.posted[0])
    assert "SandboxError: the slot's home could not be closed" in body
    assert hint(lang, "hint_sandbox", label=LABEL) in body
    assert m.outcome == "error" and m.roles["planner"].turns == 1 and m.tasks_total == 1
    assert tr.issue.labels == ("needs-human",) and outcome(tmp_path) == "outcome=error\n"
    assert remote_head(remote, "feature/csv") == pull.head_sha


class Slow(ScriptedModel):
    """A planner whose answer comes after the run's time is up."""

    def __init__(self, script: list[list[ToolCall] | str], clock: list[float]) -> None:
        super().__init__(script)
        self.clock = clock

    def send(self, results: Sequence[ToolResult] = (), user_text: str | None = None) -> Turn:
        turn = super().send(results, user_text)
        self.clock[0] = 10_000.0
        return turn


@pytest.mark.parametrize(
    ("config", "heading", "reason", "slow"),
    [
        (
            "  max_minutes: 1\n",
            "The fix stopped at its time limit (`build.max_minutes`): nothing was pushed",
            "build time limit reached: build.max_minutes is 1",
            True,
        ),
        (
            "budget:\n  max_usd_per_build: 0.000001\n",
            "The fix stopped, its budget spent: nothing was pushed",
            "build budget spent: $0.00 of $0.00",
            False,
        ),
    ],
    ids=["time", "budget"],
)
def test_a_build_cut_short_stops_the_fix_and_keeps_the_plan_of_what_was_left(
    tmp_path: Path, config: str, heading: str, reason: str, slow: bool
) -> None:
    e, pull, remote = world(tmp_path, config)
    clock = [0.0]
    plan = Slow([[submit_fix([TASK], [])]], clock) if slow else planner()
    tr = strict(pull)
    assert run(e, tr, Models(plan, worker(), approve()), timer=lambda: clock[0]) == 0
    body, m = tr.posted[0], marker(tr.posted[0])
    assert f"**{heading}**" in body and reason in body
    assert "| planned in `set-a` |" in body and "\n\nAdd the `ai-fix` label again" in body
    assert m.outcome == "budget_exhausted" and (m.tasks_total, m.tasks_done) == (1, 0)
    assert f"Head `{pull.head_sha[:7]}`" in body and body.endswith("-->")
    assert tr.replies == [] and tr.issue.labels == ()
    assert outcome(tmp_path) == "outcome=budget_exhausted\n"
    assert remote_head(remote, "feature/csv") == pull.head_sha


class AfterBuild(StrictTracker):
    """Shows the pull request as it was, then as `then` once the run reads it again."""

    then: PullInfo | Exception | None = None
    reads: int = 0

    def get_pull(self, number: int) -> PullInfo:
        self.reads += 1
        pull = super().get_pull(number)
        if self.reads == 1 or self.then is None:
            return pull
        if isinstance(self.then, Exception):
            raise self.then
        return self.then


@pytest.mark.parametrize("lang", LANGUAGES)
@pytest.mark.parametrize("error", [GitHubError("gone", 404), httpx.ReadTimeout("slow")], ids=type)
def test_a_pull_request_that_cannot_be_read_again_before_pushing_fails_the_run(
    tmp_path: Path, lang: str, error: Exception
) -> None:
    e, pull, remote = world(tmp_path, spanish(lang))
    tr = strict(pull, cls=AfterBuild, then=error)
    assert run(e, tr, Models(planner(), worker(), approve())) == 1
    body = tr.posted[0]
    expected = (
        f"could not read pull request #5 again before pushing: {type(error).__name__}: {error}"
    )
    assert expected in body and hint(lang, "hint_pull_read", label=LABEL) in body
    assert tr.replies == [] and remote_head(remote, "feature/csv") == pull.head_sha
    assert outcome(tmp_path) == "outcome=error\n"


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"state": "closed"}, "Pull request #5 is closed now"),
        ({"head_ref": "other"}, "Pull request #5 no longer comes from o/r:feature/csv"),
    ],
)
def test_a_pull_request_that_changed_meanwhile_gets_nothing_pushed_and_loses_the_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: dict[str, Any], why: str
) -> None:
    e, pull, remote = world(tmp_path)
    tr = strict(pull, cls=AfterBuild, then=dataclasses.replace(pull, **change))
    pushes: list[str] = []

    def push(*_args: Any, **_kwargs: Any) -> bool:
        pushes.append("pushed")
        return True

    monkeypatch.setattr(Git, "push_update", push)
    assert run(e, tr, Models(planner(), worker(), approve())) == 0
    body, m = tr.posted[0], marker(tr.posted[0])
    assert "**The pull request changed while I worked: nothing was pushed**" in body
    assert f"\n\n{why}\n\n" in body and "specster:answered" not in body and body.endswith("-->")
    assert f"Head `{pull.head_sha[:7]}`" in body and "| planned in `set-a` |" in body
    assert "| `set-a` | done |" in body and (m.tasks_total, m.tasks_done) == (1, 1)
    assert m.outcome == "refused" and outcome(tmp_path) == "outcome=refused\n"
    assert pushes == [] and tr.replies == [] and tr.issue.labels == ()
    assert remote_head(remote, "feature/csv") == pull.head_sha


@pytest.mark.parametrize("lang", LANGUAGES)
def test_a_branch_that_refuses_the_push_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lang: str
) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> bool:
        raise GitError("denied by a hook")

    e, pull, _ = world(tmp_path, spanish(lang))
    monkeypatch.setattr(Git, "push_update", refuse)
    tr = strict(pull)
    assert run(e, tr, Models(planner(), worker(), approve())) == 1
    body = tr.posted[0]
    assert "the pull request's branch could not be pushed: denied by a hook" in body
    assert hint(lang, "hint_fix_push", label=LABEL) in body
    assert tr.replies == [] and outcome(tmp_path) == "outcome=error\n"


UNCHANGED = {
    **TASK,
    "id": "noop",
    "title": "Leave it",
    "description": "Nothing to change in the notes.",
    "files": ["notes.md"],
    "depends_on": ["set-a"],
    "addresses": ["c301"],
}


class RepliesRefused(StrictTracker):
    error: Exception = GitHubError("locked", 403)

    def reply_to_review_comment(self, number: int, comment_id: int, body: str) -> None:
        raise self.error


def review_of_all_kinds() -> tuple[list[ReviewThread], list[Review]]:
    threads = [
        thread(comment(101, "A must be 1.")),
        thread(comment(201, "Rename it.")),
        thread(comment(301, "Document it.")),
    ]
    early = Review(
        1, "bob", "MEMBER", "CHANGES_REQUESTED", "Please look at A.", T0 - timedelta(hours=1)
    )
    return threads, [early]


def every_kind_of_answer() -> Models:
    declined = [{"id": "r1", "reason": "A summary."}, {"id": "c201", "reason": "Out  of\nscope."}]
    plan = planner([submit_fix([TASK, UNCHANGED], declined)])
    nothing = ToolCall("d", "submit_task", {"summary": "None.", "commit_subject": "fix: none"})
    book = ScriptBook({'id="set-a"': [worker().script], 'id="noop"': [[[nothing]]]})
    return Models(plan, book, approve())


@pytest.mark.parametrize("lang", LANGUAGES)
def test_each_thread_is_answered_by_what_became_of_it_and_a_review_summary_is_not(
    tmp_path: Path, lang: str
) -> None:
    e, pull, remote = world(tmp_path, spanish(lang))
    threads, reviews = review_of_all_kinds()
    tr = strict(pull, threads, reviews)
    assert run(e, tr, every_kind_of_answer()) == 0
    sha = remote_head(remote, "feature/csv")
    assert sorted(tr.replies) == [
        (5, 101, reply_applied(lang, [sha])),
        (5, 201, reply_declined(lang, "Out of scope.")),
        (5, 301, reply_unapplied(lang)),
    ]
    assert tr.replies[0][2] != reply_unapplied("en") and outcome(tmp_path) == "outcome=fix_pushed\n"


def test_a_row_for_each_item_says_what_became_of_it(tmp_path: Path) -> None:
    e, pull, remote = world(tmp_path)
    threads, reviews = review_of_all_kinds()
    tr = strict(pull, threads, reviews)
    assert run(e, tr, every_kind_of_answer()) == 0
    sha, base = remote_head(remote, "feature/csv"), f"{tmp_path}/remote/o/r/pull/5"
    rows = [line for line in tr.posted[0].splitlines() if line.startswith("| bob")]
    assert rows == [
        f"| bob: [review]({base}#pullrequestreview-1) | not applied: A summary. |",
        f"| bob: [app.py:1]({base}#discussion_r101) | applied in `{sha}` |",
        f"| bob: [app.py:1]({base}#discussion_r201) | not applied: Out of scope. |",
        f"| bob: [app.py:1]({base}#discussion_r301) | not applied: its task changed no files |",
    ]


@pytest.mark.parametrize("error", [GitHubError("locked", 403), httpx.ReadTimeout("slow")], ids=type)
def test_a_reply_that_fails_is_a_warning_and_the_fix_still_lands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], error: Exception
) -> None:
    e, pull, remote = world(tmp_path)
    tr = strict(pull, cls=RepliesRefused, error=error)
    assert run(e, tr, Models(planner(), worker(), approve())) == 0
    why = f"{type(error).__name__}: {error}"
    assert marker(tr.posted[0]).warnings == [f"could not reply in the thread of app.py:1: {why}"]
    assert f"specster: could not reply to review comment 101: {why}" in capsys.readouterr().err
    assert outcome(tmp_path) == "outcome=fix_pushed\n"
    assert remote_head(remote, "feature/csv") != pull.head_sha


def reading_of(**fields: Any) -> ReviewReading:
    base = ReviewReading("", (), 0, (), 0, 0, 0, (), ())
    return dataclasses.replace(base, **fields)


NOTHING = "Nothing to apply: no open review thread or review summary from a trusted reviewer"


@pytest.mark.parametrize(
    ("fields", "tail"),
    [
        ({}, ""),
        ({"untrusted": ("a", "b")}, " (skipped: 2 from people the trust settings leave out)"),
        ({"after_label": 3}, " (skipped: 3 written after the label)"),
        ({"edited_after_label": 4}, " (skipped: 4 edited after the label)"),
        ({"answered": 5}, " (skipped: 5 already answered by Specster)"),
        (
            {"untrusted": ("a",), "after_label": 2, "edited_after_label": 3, "answered": 4},
            " (skipped: 1 from people the trust settings leave out; 2 written after the label;"
            " 3 edited after the label; 4 already answered by Specster)",
        ),
    ],
)
def test_nothing_to_apply_counts_what_each_filter_left_out(
    fields: dict[str, Any], tail: str
) -> None:
    assert _nothing(reading_of(**fields)) == NOTHING + tail


def pull_now(pull: PullInfo, **changes: Any) -> PullInfo:
    return dataclasses.replace(pull, **changes)


@pytest.mark.parametrize(
    ("changes", "why"),
    [
        ({}, None),
        ({"state": "closed"}, "Pull request #5 is closed now"),
        ({"state": "merged"}, "Pull request #5 is merged now"),
        ({"head_repo": ""}, "Pull request #5 no longer comes from o/r:feature/csv"),
        ({"head_repo": "fork/r"}, "Pull request #5 no longer comes from o/r:feature/csv"),
        ({"head_ref": "other"}, "Pull request #5 no longer comes from o/r:feature/csv"),
        ({"head_sha": "9" * 40}, None),
    ],
)
def test_a_pull_request_is_pushable_while_it_is_open_and_on_the_same_branch_of_this_repository(
    tmp_path: Path, changes: dict[str, str], why: str | None
) -> None:
    _, pull, _ = world(tmp_path)
    assert _changed(pull, pull_now(pull, **changes)) == why


def approved(pull: PullInfo, commits: int, head: str) -> BuildReport:
    task = PlanTask(
        id="t", title="T", description="D", files=["app.py"], acceptance=["ok"], depends_on=[]
    )
    record = TaskRecord(task, "done", commits=[Commit("c" * 40, "fix: it")] * commits)
    return BuildReport(
        "approved", "", [record], pull.head_sha, head, None, False, None, [], [], 0, 0, 1, [], []
    )


@pytest.mark.parametrize(
    ("commits", "moved", "raises"),
    [(0, True, True), (2, False, True), (0, False, True), (2, True, False)],
)
def test_an_approved_build_has_commits_that_moved_the_head(
    tmp_path: Path, commits: int, moved: bool, raises: bool
) -> None:
    _, pull, _ = world(tmp_path)
    report = approved(pull, commits, "f" * 40 if moved else pull.head_sha)
    if not raises:
        _check_new_commits(pull, report)
        return
    with pytest.raises(AssertionError) as caught:
        _check_new_commits(pull, report)
    assert str(caught.value) == f"an approved fix has no commits on {pull.head_sha[:12]}"


def item(key: str) -> ReviewItem:
    return ReviewItem(key, 11, "bob", "discussion_r11", "app.py:1")


@pytest.mark.parametrize(
    ("key", "built", "state", "detail"),
    [
        ("c1", False, "planned", "t1 t2"),
        ("c1", True, "applied", "a1 b2"),
        ("c2", False, "declined", "No."),
        ("c2", True, "declined", "No."),
        ("c3", False, "planned", ""),
        ("c4", True, "unapplied", ""),
        ("c3", True, "unapplied", ""),
    ],
)
def test_a_review_item_is_planned_applied_declined_or_unapplied(
    tmp_path: Path, key: str, built: bool, state: RowState, detail: str
) -> None:
    _, pull, _ = world(tmp_path)
    fix = FixOutcome(
        [], [], [NotApplied(id="c2", reason="No.")], {"c1": ["t1", "t2"], "c4": ["t4"]}
    )
    records = [
        TaskRecord(
            PlanTask(id=t, title="T", description="D", files=["a"], acceptance=["ok"]),
            "done",
            commits=[Commit(sha, "fix: it")] if sha else [],
        )
        for t, sha in [("t1", "a1"), ("t2", "b2"), ("t3", "c3"), ("t4", "")]
    ]
    report = dataclasses.replace(approved(pull, 1, "f" * 40), tasks=records)
    got = _row_state(item(key), fix, report if built else None)
    assert got == (state, detail)
    row = _row(item(key), fix, report if built else None, "https://x/pull/5")
    assert row == FixRow("bob", "https://x/pull/5#discussion_r11", "app.py:1", state, detail)


def test_a_planned_item_gets_no_reply_and_the_items_after_it_still_do(tmp_path: Path) -> None:
    e, pull, _ = world(tmp_path)
    tr = strict(pull)
    phase = phase_for(e, pull, tr, no_model)
    planned = ReviewItem("c1", 11, "bob", "discussion_r11", "app.py:1")
    declined = ReviewItem("c2", 12, "bob", "discussion_r12", "app.py:2")
    reading = ReviewReading("", (planned, declined), 2, (), 0, 0, 0, (), ())
    fix = FixOutcome([], [], [NotApplied(id="c2", reason="No.")], {"c1": ["t1"]})

    phase._reply(reading, fix, None)

    assert tr.replies == [(5, 12, reply_declined("en", "No."))]


def paid(id: int, cost: float) -> Comment:
    earlier = RunMetrics(run_id="1", phase="fix", outcome="fix_pushed", provider="p", model="m")
    return bot_comment(id, encode_marker(earlier.model_copy(update={"cost_usd": cost})), T0)


def test_a_spent_pull_request_budget_stops_the_run_before_any_model_call(tmp_path: Path) -> None:
    e, pull, remote = world(tmp_path, "budget:\n  max_usd_per_issue: 2.0\n")
    tr = strict(pull, comments=[paid(9, 1.5), paid(10, 1.0)])
    assert run(e, tr, no_model) == 0
    assert len(tr.posted) == 1 and "$2.50 of $2.00" in tr.posted[0]
    assert (
        marker(tr.posted[0]).outcome == "budget_exhausted" and marker(tr.posted[0]).phase == "fix"
    )
    assert tr.issue.labels == () and outcome(tmp_path) == "outcome=budget_exhausted\n"
    assert remote_head(remote, "feature/csv") == pull.head_sha


@pytest.mark.parametrize(
    ("model", "cost", "warnings"),
    [
        ("claude-opus-5-5", 0.00081, []),
        ("mystery-1", None, ["planner model has no price: the budget caps do not count it"]),
    ],
)
def test_a_declined_review_reports_the_planners_spend_under_the_workers_model(
    tmp_path: Path, model: str, cost: float | None, warnings: list[str]
) -> None:
    config = custom_config("  worker:\n    model: claude-sonnet-5-5\n")
    e, pull, _ = world(
        tmp_path,
        build=config.replace("claude-opus-5-5\n    max_tokens", f"{model}\n    max_tokens"),
    )
    tr = strict(pull)
    assert run(e, tr, Models(planner(DECLINE), ScriptedModel([]), ScriptedModel([]))) == 0
    body, m = tr.posted[0], marker(tr.posted[0])
    assert (m.provider, m.model, m.cost_usd, m.warnings) == (
        "anthropic",
        "claude-sonnet-5-5",
        cost,
        warnings,
    )
    assert (m.turns, m.tasks_total, list(m.roles)) == (1, 0, ["planner"])
    assert (m.input_tokens, m.cache_read_tokens, m.cache_write_tokens, m.output_tokens) == (
        100,
        50,
        0,
        20,
    )
    assert m.outcome == "refused" and outcome(tmp_path) == "outcome=refused\n"
    assert "| not applied: A nit. |\n\nEach thread has a reply with the reason; resolving" in body
    assert body.endswith("-->") and body.count("specster:answered") == 1


def test_a_build_that_fails_reports_what_it_ran_and_cut(tmp_path: Path) -> None:
    loud = json.dumps([sys.executable, "-c", "print('x' * 5000); raise SystemExit(1)"])
    config = base_config(loud, failing_base=False)
    e, pull, _ = world(tmp_path, "  test_output_max_kb: 1\n", build=config)
    tr = strict(pull)
    assert run(e, tr, Models(planner(), worker(), approve())) == 0
    body, m = tr.posted[0], marker(tr.posted[0])
    assert m.outcome == "build_failed" and outcome(tmp_path) == "outcome=build_failed\n"
    assert (m.tasks_total, m.tasks_done, m.test_runs) == (1, 0, 1)
    assert m.truncations == ["tests final: output cut to the last 1 KB of 4.9 KB"]
    assert body.endswith("-->") and "specster:answered" not in body


def test_a_run_without_a_build_reports_no_tasks_to_the_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e, pull, _ = world(tmp_path)
    tr = strict(pull)
    phase = phase_for(e, pull, tr, idle())
    seen: dict[str, Any] = {}
    real = phase.run.metrics

    def spy(outcome: Any, cost: Any, **fields: Any) -> RunMetrics:
        seen.update(fields)
        return real(outcome, cost, **fields)

    monkeypatch.setattr(phase.run, "metrics", spy)
    planned = _Planned(None, [], [])
    phase._metrics("refused", Ledger(phase.run.cfg.pricing), phase._read(), planned, [], None)
    assert seen["tasks_total"] == 0 and "XXtasks_totalXX" not in seen
