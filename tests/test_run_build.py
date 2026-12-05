import dataclasses
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from specster.browser import Installer
from specster.build import BuildReport, BuildSetup, Outcome, TaskRecord
from specster.config import ModelConfig, load_config
from specster.event import parse_event
from specster.evidence import EvidenceRun, SideProblem
from specster.evidence_branch import EvidenceBranchError
from specster.git import BOT_EMAIL, Author, Git, GitError
from specster.github import Comment, GitHubError, GitHubRest, Issue, PullRequest
from specster.llm.base import ChatModel, ToolCall, Usage
from specster.llm.factory import ProviderConfigError
from specster.metrics import RunMetrics, encode_marker, last_marker
from specster.render import hint
from specster.run import Env, main
from specster.sandbox import Identity, RunResult, Sandbox, SandboxError
from specster.schemas import PlanTask
from specster.skills import Skill, SkillBook
from specster.usecases.build_phase import BuildPhase, give_back, skill_facts
from specster.usecases.context import NO_CHECKOUT, RunContext, describe
from tests.fakes import (
    FakeTracker,
    ScriptBook,
    ScriptedModel,
    bot_comment,
    make_remote,
    make_repo,
    make_repo_log,
    spec_comment_body,
    unix_socket,
)
from tests.test_approved import SPEC, T0, TASK, human
from tests.test_build import (
    BASE_ROUTES,
    HEAD_ROUTES,
    PAGE_ROUTES,
    PAGES,
    FakeInstaller,
    app,
    free_port,
    refuse_install,
    refuse_mise,
)
from tests.test_evidence_branch import ls_tree
from tests.test_render import HOME, NEW, USERS
from tests.test_sandbox import ROOT_ONLY

CHECK = json.dumps([sys.executable, "-c", "import app; assert app.A == 1"])


def world(
    tmp_path: Path,
    config: str = "",
    gate_base: bool = False,
    files: Mapping[str, str] | None = None,
    evidence: list[dict[str, Any]] | None = None,
    pages: list[dict[str, Any]] | None = None,
) -> tuple[Env, FakeTracker, Path]:
    # CHECK fails on the base on purpose, so only the base-gate tests gate.
    allow = "" if gate_base else "  allow_failing_base: true\n"
    text = f"build:\n  test_command: {CHECK}\n{allow}{config}"
    tree = {"app.py": "A = 0\n", ".github/specster/config.yml": text, **(files or {})}
    make_repo(tmp_path / "repo", tree)
    remote = make_remote(tmp_path / "remote" / "o" / "r.git")
    event = tmp_path / "event.json"
    event.write_text(
        json.dumps(
            {
                "action": "labeled",
                "label": {"name": "ai-build"},
                "issue": {"number": 7},
                "sender": {"login": "endika", "type": "User"},
            }
        )
    )
    e = Env(
        workspace=tmp_path / "repo",
        event_name="issues",
        event_path=event,
        repo="o/r",
        run_id="43",
        token="ghs_TOKEN",
        config_path=".github/specster/config.yml",
        dispatch_issue=None,
        api_url="",
        graphql_url="",
        skills_token=None,
        secrets={},
        output_path=tmp_path / "out.txt",
        server_url=str(tmp_path / "remote"),
        ref="refs/heads/main",
    )
    tr = FakeTracker(
        issue=Issue(7, "CSV export", "b", "ana", "NONE", ("ai-build", "spec-ready")),
        comments=[bot_comment(1, spec_comment_body(SPEC, evidence=evidence, pages=pages), T0)],
        label_events={"ai-build": T0 + timedelta(hours=1)},
        login="specster[bot]",
    )
    return e, tr, remote


# Worker and reviewer share a default model; only the reviewer's has an effort.
def is_reviewer(cfg: ModelConfig) -> bool:
    return cfg.effort is not None


def models(worker: ChatModel, reviewer: ChatModel) -> Callable[[ModelConfig], ChatModel]:
    return lambda cfg: reviewer if is_reviewer(cfg) else worker


def unprivileged(_slot: int) -> Identity | None:
    return None


def go(
    e: Env,
    tr: FakeTracker,
    worker: ChatModel,
    reviewer: ChatModel,
    install_browser: Installer = refuse_install,
) -> int:
    return main(
        e,
        tr,
        models(worker, reviewer),
        lambda *_: b"",
        timer=lambda: 0.0,
        identity=unprivileged,
        install_browser=install_browser,
    )


def book() -> ScriptBook:
    return ScriptBook(
        {
            'id="a"': [
                [
                    [ToolCall("1", "write_file", {"path": "app.py", "content": "A = 1\n"})],
                    [
                        ToolCall(
                            "2",
                            "submit_task",
                            {"summary": "Set A.", "commit_subject": "feat(app): set A"},
                        )
                    ],
                ]
            ]
        }
    )


def approve() -> ScriptedModel:
    return ScriptedModel([[ToolCall("r", "submit_review", {"verdict": "approve", "findings": []})]])


def test_an_approved_build_pushes_one_commit_per_task_and_opens_the_pr(tmp_path: Path) -> None:
    e, tr, remote = world(tmp_path)
    assert go(e, tr, book(), approve()) == 0
    title, body, head, base = tr.pulls[0]
    assert (head, base) == ("specster/issue-7", "main") and "Closes #7" in body
    assert title == "CSV"
    assert make_repo_log(remote) == ["chore: init", "feat(app): set A"]
    assert tr.issue.labels == ("ai-pr",) and "pull/1" in tr.posted[-1]
    m = last_marker(tr.posted[-1])
    assert m is not None and m.phase == "build" and m.outcome == "pr_opened"
    assert set(m.roles) == {"worker", "reviewer"} and m.tasks_done == 1 and m.test_runs >= 2
    assert (tmp_path / "out.txt").read_text() == "outcome=pr_opened\n"


def test_a_plan_that_changes_the_configured_config_file_is_refused(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path)
    e = dataclasses.replace(e, config_path="ops/specster.yml")
    spec = SPEC | {"tasks": [TASK | {"files": ["app.py", "ops/specster.yml"]}]}
    tr.comments = [bot_comment(1, spec_comment_body(spec), T0)]
    assert go(e, tr, ScriptedModel([]), ScriptedModel([])) == 1
    assert "ops/specster.yml is Specster's own configuration" in tr.posted[-1]
    assert tr.pulls == []


def test_build_commits_carry_the_bot_accounts_noreply_email(tmp_path: Path) -> None:
    e, tr, remote = world(tmp_path)
    tr.user_ids = {"specster[bot]": 42}
    assert go(e, tr, book(), approve()) == 0
    git = Git(remote, Author("Specster", BOT_EMAIL), tmp_path / "log-home")
    emails = git.run(f"--git-dir={remote}", "log", "--format=%ae", "-1", "specster/issue-7")
    assert emails.strip() == "42+specster[bot]@users.noreply.github.com"


def test_a_red_base_is_reported_with_its_test_output_and_no_model_cost(tmp_path: Path) -> None:
    e, tr, remote = world(tmp_path, gate_base=True)
    assert go(e, tr, ScriptBook({}), ScriptedModel([])) == 0
    body = tr.posted[-1]
    assert "the tests fail on the base commit" in body and "AssertionError" in body
    m = last_marker(body)
    assert m is not None and m.outcome == "build_failed" and m.cost_usd == 0
    assert "needs-human" in tr.issue.labels and not list((remote / "refs" / "heads").iterdir())


def test_a_configured_escalation_model_rescues_a_failed_task_and_the_comment_says_so(
    tmp_path: Path,
) -> None:
    config = "models:\n  escalation: {provider: anthropic, model: claude-opus-5}\n"
    e, tr, _ = world(tmp_path, config)
    stuck = ScriptBook({'id="a"': [["thinking", "still thinking"]]})
    reviewer = approve()

    def make(cfg: ModelConfig) -> ChatModel:
        if cfg.model == "claude-opus-5":
            return book()
        return reviewer if is_reviewer(cfg) else stuck

    code = main(e, tr, make, lambda *_: b"", timer=lambda: 0.0, identity=unprivileged)
    assert code == 0 and tr.pulls
    assert "(escalated to `claude-opus-5`)" in tr.posted[-1]
    m = last_marker(tr.posted[-1])
    assert m is not None and set(m.roles) == {"worker", "worker-escalated", "reviewer"}


def test_a_build_without_approval_pushes_the_branch_and_asks_for_a_human(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path, "  max_review_rounds: 0\n")
    bad = {"task_id": "a", "file": "app.py", "severity": "critical", "description": "wrong value"}
    reviewer = ScriptedModel(
        [[ToolCall("r", "submit_review", {"verdict": "changes", "findings": [bad]})]]
    )
    assert go(e, tr, book(), reviewer) == 0
    assert tr.pulls == [] and tr.issue.labels == ("needs-human", "spec-ready")
    assert "wrong value" in tr.posted[-1] and "tree/specster/issue-7" in tr.posted[-1]


def test_trusted_comments_after_the_spec_refuse_without_calling_a_model(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path)
    tr.comments.append(human(2, T0 + timedelta(minutes=5)))
    worker = ScriptBook({})
    assert go(e, tr, worker, ScriptedModel([])) == 1
    assert worker.sessions == {} and "requested changes" in tr.posted[-1]
    assert "issuecomment-2" in tr.posted[-1] and "ai-build" not in tr.issue.labels


def test_allow_comments_after_spec_builds_and_lists_them_as_not_applied(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path, "  allow_comments_after_spec: true\n")
    tr.comments.append(human(2, T0 + timedelta(minutes=5)))
    assert go(e, tr, book(), approve()) == 0
    assert "not applied" in tr.pulls[0][1] and "issuecomment-2" in tr.posted[-1]


def test_an_existing_remote_branch_fails_before_any_model_call(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path)
    tr.remote_branches.add("specster/issue-7")
    worker = ScriptBook({})
    assert go(e, tr, worker, ScriptedModel([])) == 1
    assert "already exists" in tr.posted[-1] and worker.sessions == {}


@pytest.mark.skipif(
    os.geteuid() == 0, reason="as root the drop succeeds; --isolation-check covers it"
)
def test_the_real_identity_needs_root(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path)
    code = main(e, tr, models(book(), approve()), lambda *_: b"", timer=lambda: 0.0)
    assert code == 1 and "must start as root" in tr.posted[-1]


def test_dispatch_with_phase_build_runs_the_build(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path)
    e = dataclasses.replace(
        e, event_name="workflow_dispatch", dispatch_issue="7", dispatch_phase="build"
    )
    tr.label_events = {}
    assert go(e, tr, book(), approve()) == 0 and tr.pulls


def test_an_unknown_bot_login_refuses_before_any_model_call(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path)
    tr.login = None
    worker = ScriptBook({})
    assert go(e, tr, worker, ScriptedModel([])) == 1
    assert "bot login is unknown" in tr.posted[-1] and worker.sessions == {}
    m = last_marker(tr.posted[-1])
    assert m is not None and m.phase == "build" and m.outcome == "refused"


def test_a_bot_login_the_token_does_not_act_as_is_warned_about(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path, "identity:\n  bot_login: specster[bot]\n")
    tr.login = "other[bot]"
    assert go(e, tr, book(), approve()) == 0
    m = last_marker(tr.posted[-1])
    assert m is not None
    assert (
        "identity.bot_login is specster[bot] but the token acts as other[bot]; "
        "Specster won't recognise its own comments"
    ) in m.warnings


def test_a_run_off_the_default_branch_is_refused(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path)
    e = dataclasses.replace(e, ref="refs/heads/feature")
    worker = ScriptBook({})
    assert go(e, tr, worker, ScriptedModel([])) == 1
    assert "The workflow ran on refs/heads/feature, not on the default branch main" in tr.posted[-1]
    assert worker.sessions == {} and "ai-build" not in tr.issue.labels


def paid(cost: float) -> str:
    m = RunMetrics(run_id="1", outcome="spec", provider="fake", model="fake-1", cost_usd=cost)
    return f"earlier run\n{encode_marker(m)}"


def test_a_spent_issue_budget_stops_before_any_model_call(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path)
    tr.comments.insert(0, bot_comment(0, paid(8.5), T0 - timedelta(days=1)))
    worker = ScriptBook({})
    assert go(e, tr, worker, ScriptedModel([])) == 0
    assert "Budget for this issue is spent" in tr.posted[-1] and worker.sessions == {}
    assert "ai-build" not in tr.issue.labels
    assert (tmp_path / "out.txt").read_text() == "outcome=budget_exhausted\n"


def test_a_build_that_would_outrun_the_issue_budget_starts_with_a_warning(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path)
    tr.comments.insert(0, bot_comment(0, paid(6.0), T0 - timedelta(days=1)))
    assert go(e, tr, book(), approve()) == 0
    m = last_marker(tr.posted[-1])
    assert m is not None and m.outcome == "pr_opened"
    assert any("this build stops at $2.00" in w for w in m.warnings), m.warnings


class Broken(Sandbox):
    """Fails the final tests only, after the worker has been billed."""

    def run(
        self, argv: Sequence[str], cwd: Path, home: Path, label: str, reap: bool = True
    ) -> RunResult:
        if label == "tests final":
            raise SandboxError("uid 61000 survived the kill")
        return super().run(argv, cwd, home, label, reap)


def test_a_sandbox_error_bills_the_run_asks_for_a_human_and_pushes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e, tr, remote = world(tmp_path)
    monkeypatch.setattr("specster.usecases.build_phase.Sandbox", Broken)
    worker = book()
    assert go(e, tr, worker, approve()) == 1
    assert "survived the kill" in tr.posted[-1] and tr.pulls == []
    assert "ai-build" not in tr.issue.labels and "needs-human" in tr.issue.labels
    m = last_marker(tr.posted[-1])
    assert m is not None and m.phase == "build" and m.outcome == "error"
    assert "worker" in m.roles and m.turns > 0
    assert m.tasks_total == 1 and m.tasks_done == 0
    assert (remote / "refs" / "heads").exists() and not list((remote / "refs" / "heads").iterdir())


class BrokenMidTask(Sandbox):
    def run(
        self, argv: Sequence[str], cwd: Path, home: Path, label: str, reap: bool = True
    ) -> RunResult:
        if label == "tests a":
            raise SandboxError("uid 61001 survived the kill")
        return super().run(argv, cwd, home, label, reap)


def test_a_sandbox_error_mid_task_bills_the_worker_turns_paid_so_far(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e, tr, _ = world(tmp_path)
    monkeypatch.setattr("specster.usecases.build_phase.Sandbox", BrokenMidTask)
    assert go(e, tr, book(), approve()) == 1
    m = last_marker(tr.posted[-1])
    assert m is not None and m.outcome == "error" and m.roles["worker"].turns == 2
    assert m.cost_usd is not None and m.cost_usd > 0 and m.cost_usd == m.roles["worker"].cost_usd
    assert m.tasks_total == 1 and "0 of 1 tasks" in tr.posted[-1]


def test_a_refused_pull_request_says_the_branch_was_pushed(tmp_path: Path) -> None:
    e, tr, remote = world(tmp_path)
    tr.pull_error = "GitHub Actions is not permitted to create or approve pull requests."
    assert go(e, tr, book(), approve()) == 1
    assert "not permitted" in tr.posted[-1] and "The branch was pushed" in tr.posted[-1]
    assert make_repo_log(remote) == ["chore: init", "feat(app): set A"]
    m = last_marker(tr.posted[-1])
    assert m is not None and m.outcome == "error" and set(m.roles) == {"worker", "reviewer"}


def test_no_low_budget_warning_without_a_per_build_cap(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path, "budget:\n  max_usd_per_build: null\n")
    tr.comments.insert(0, bot_comment(0, paid(6.0), T0 - timedelta(days=1)))
    assert go(e, tr, book(), approve()) == 0
    m = last_marker(tr.posted[-1])
    assert m is not None and m.outcome == "pr_opened"
    assert not any("this build stops at" in w for w in m.warnings), m.warnings


def test_a_pull_request_refused_for_another_reason_names_the_status(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path)
    tr.pull_error, tr.pull_status = "create pull request: HTTP 422: Validation Failed", 422
    assert go(e, tr, book(), approve()) == 1
    assert "refused the pull request (HTTP 422)" in tr.posted[-1]
    assert "Allow GitHub Actions" not in tr.posted[-1]


def test_a_failed_push_after_a_paid_build_asks_for_a_human(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path)
    e = dataclasses.replace(e, server_url=str(tmp_path / "nowhere"))
    assert go(e, tr, book(), approve()) == 1
    assert "the branch could not be pushed: git push failed" in tr.posted[-1] and tr.pulls == []
    assert "ai-build" not in tr.issue.labels and "needs-human" in tr.issue.labels
    m = last_marker(tr.posted[-1])
    assert m is not None and m.outcome == "error" and set(m.roles) == {"worker", "reviewer"}
    assert (m.tasks_total, m.tasks_done) == (1, 1) and m.test_runs >= 2
    assert "Build: 1 of 1 tasks" in tr.posted[-1]
    assert "ghs_TOKEN" not in tr.posted[-1]


def test_build_hints_follow_the_comment_language(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path, "persona:\n  language: es\n")
    tr.remote_branches.add("specster/issue-7")
    assert go(e, tr, ScriptBook({}), ScriptedModel([])) == 1
    assert "Borra la rama (o fusiona su pull request)" in tr.posted[-1]


def behind(repo: Path) -> str:
    """Leave the checkout one commit behind the default branch's tip; return that tip."""
    git = Git(repo, Author("t", BOT_EMAIL), repo.parent / "behind-home")
    (repo / "later.py").write_text("L = 1\n")
    git.run("add", "--", "later.py")
    git.run("commit", "-q", "-m", "feat: later")
    tip = git.head()
    git.run("reset", "-q", "--hard", "HEAD~1")
    return tip


def test_a_checkout_behind_the_remote_default_branch_is_refused(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path)
    tip = behind(e.workspace)
    Git(e.workspace, Author("t", BOT_EMAIL), tmp_path / "h").run(
        "update-ref", "refs/remotes/origin/main", tip
    )
    worker = ScriptBook({})
    assert go(e, tr, worker, ScriptedModel([])) == 1
    assert f"not at the tip of main ({tip[:12]})" in tr.posted[-1] and worker.sessions == {}
    m = last_marker(tr.posted[-1])
    assert m is not None and m.outcome == "refused" and "ai-build" not in tr.issue.labels


def test_a_checkout_other_than_the_event_sha_is_refused(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path)
    e = dataclasses.replace(e, sha=behind(e.workspace))
    assert go(e, tr, ScriptBook({}), ScriptedModel([])) == 1
    assert "not at the tip of main" in tr.posted[-1]


def test_a_checkout_at_the_event_sha_builds(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path)
    head = Git(e.workspace, Author("t", BOT_EMAIL), tmp_path / "h").head()
    e = dataclasses.replace(e, sha=head)
    assert go(e, tr, book(), approve()) == 0 and tr.pulls


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_a_build_past_max_minutes_pushes_what_is_done_and_asks_for_a_human(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e, tr, remote = world(tmp_path, "  max_minutes: 5\n")
    clock = Clock()

    class Late(Sandbox):
        def run(
            self, argv: Sequence[str], cwd: Path, home: Path, label: str, reap: bool = True
        ) -> RunResult:
            res = super().run(argv, cwd, home, label, reap)
            clock.now = 5 * 60.0
            return res

    monkeypatch.setattr("specster.usecases.build_phase.Sandbox", Late)
    reviewer = ScriptedModel([])
    code = main(e, tr, models(book(), reviewer), lambda *_: b"", timer=clock, identity=unprivileged)
    assert code == 0 and tr.pulls == [] and reviewer.sessions_started == 0
    assert "reached its time limit (`build.max_minutes`)" in tr.posted[-1]
    assert "build time limit reached: build.max_minutes is 5" in tr.posted[-1]
    assert make_repo_log(remote) == ["chore: init", "feat(app): set A"]
    assert tr.issue.labels == ("needs-human", "spec-ready")
    m = last_marker(tr.posted[-1])
    assert m is not None and m.outcome == "budget_exhausted" and "worker" in m.roles


def test_a_docker_socket_other_users_can_reach_fails_before_any_model_call(
    tmp_path: Path, short_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e, tr, _ = world(tmp_path)
    sock = unix_socket(short_dir / "d.sock", 0o666)
    monkeypatch.setattr("specster.usecases.build_phase.DOCKER_SOCKET", sock)
    worker = ScriptBook({})
    assert go(e, tr, worker, ScriptedModel([])) == 1
    assert f"{sock} is readable or writable by a sandbox uid" in tr.posted[-1]
    assert "Remove the Docker socket mount" in tr.posted[-1] and worker.sessions == {}


def test_an_opened_pull_request_clears_an_earlier_needs_human(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path)
    tr.issue = dataclasses.replace(tr.issue, labels=("ai-build", "needs-human", "spec-ready"))
    assert go(e, tr, book(), approve()) == 0 and tr.pulls
    assert tr.issue.labels == ("ai-pr",)


def test_the_pull_request_title_is_the_spec_title_with_no_closing_reference(
    tmp_path: Path,
) -> None:
    e, tr, _ = world(tmp_path)
    spec = SPEC | {"title": "Export  CSV & <TSV>\n fixes #3"}
    tr.comments = [bot_comment(1, spec_comment_body(spec), T0)]
    assert go(e, tr, book(), approve()) == 0
    assert tr.pulls[0][0] == "Export CSV & <TSV> fixes issue 3"


@ROOT_ONLY
@pytest.mark.parametrize("broken", [False, True])
def test_every_build_gives_the_git_dir_back_to_the_workspace_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: bool
) -> None:
    e, tr, _ = world(tmp_path)
    for p in [e.workspace, *e.workspace.rglob("*")]:
        os.chown(p, 4321, 4321, follow_symlinks=False)
    if broken:
        monkeypatch.setattr("specster.usecases.build_phase.Sandbox", Broken)
    assert go(e, tr, book(), approve()) == (1 if broken else 0)
    git_dir = e.workspace / ".git"
    assert {(p.lstat().st_uid, p.lstat().st_gid) for p in [git_dir, *git_dir.rglob("*")]} == {
        (4321, 4321)
    }


def test_the_build_footer_names_the_build_and_review_skills(tmp_path: Path) -> None:
    skills = (
        "skills:\n  autodiscover: false\n  sources:\n"
        "    - {path: tdd.md, phases: [build]}\n"
        "    - {path: arch.md, phases: [review]}\n"
    )
    e, tr, _ = world(tmp_path, skills)
    (e.workspace / "tdd.md").write_text("---\nname: tdd\n---\nTest first.\n")
    (e.workspace / "arch.md").write_text("---\nname: arch\n---\nKeep it small.\n")
    assert go(e, tr, book(), approve()) == 0
    m = last_marker(tr.posted[-1])
    assert m is not None and m.skills_available == ["tdd", "arch"]
    assert m.skills_inlined == ["tdd", "arch"]
    assert "- Skills: 2 available; loaded: tdd, arch;" in tr.posted[-1]


# serve.py runs the base routes until the task sets A = 1.
SERVE = 'import runpy, app\nrunpy.run_path("base_app.py" if app.A == 0 else "head_app.py")\n'
EVIDENCE = [
    {"name": "users", "method": "GET", "path": "/users", "why": "w"},
    {"name": "new", "method": "GET", "path": "/new", "why": "w"},
]


def evidence_world(
    tmp_path: Path, pages: list[dict[str, Any]] | None = None
) -> tuple[Env, FakeTracker, Path]:
    port = free_port()
    serve = json.dumps([sys.executable, "serve.py"])
    config = f"  preview:\n    serve_command: {serve}\n"
    config += f"    ready_url: http://127.0.0.1:{port}/users\n"
    files = {
        "serve.py": SERVE,
        "base_app.py": app(port, {**BASE_ROUTES, **PAGE_ROUTES}),
        "head_app.py": app(port, {**HEAD_ROUTES, **PAGE_ROUTES}),
    }
    return world(tmp_path, config, files=files, evidence=EVIDENCE, pages=pages)


@pytest.mark.block_network(allowed_hosts=["127.0.0.1"])
def test_pr_gets_evidence_files_and_links(tmp_path: Path) -> None:
    e, tr, remote = evidence_world(tmp_path)
    assert go(e, tr, book(), approve()) == 0
    body = tr.pulls[0][1]
    assert ls_tree(remote, "specster-evidence") == [
        "pr-1/new.base.txt",
        "pr-1/new.diff",
        "pr-1/new.head.json",
        "pr-1/server-base.log",
        "pr-1/server-head.log",
        "pr-1/users.base.json",
        "pr-1/users.diff",
        "pr-1/users.head.json",
    ]
    assert f"{tmp_path}/remote/o/r/tree/specster-evidence/pr-1" in body
    assert "Before and after" in body and "| `new` | `GET /new` | 404 → 200 | yes |" in body
    assert "could not be uploaded" not in tr.posted[-1]


@pytest.mark.block_network(allowed_hosts=["127.0.0.1"])
def test_pr_shows_the_screenshots_from_the_published_evidence_commit(tmp_path: Path) -> None:
    pages = [p.model_dump() for p in PAGES]
    e, tr, remote = evidence_world(tmp_path, pages)
    assert go(e, tr, book(), approve(), FakeInstaller(tmp_path)) == 0
    shots = [n for n in ls_tree(remote, "specster-evidence") if n.endswith(".png")]
    assert len(shots) == 8 and "pr-1/users-page.head.mobile.png" in shots
    assert {"pr-1/browser-base.log", "pr-1/browser-head.log"} <= set(
        ls_tree(remote, "specster-evidence")
    )
    git = Git(remote, Author("t", BOT_EMAIL), tmp_path / "rev-home")
    sha = git.run(f"--git-dir={remote}", "rev-parse", "specster-evidence").strip()
    blob = f"{tmp_path}/remote/o/r/blob/{sha}/pr-1"
    updated = tr.pulls[0][1]
    assert "screenshot not uploaded" not in updated
    assert "**`users-page`** `/users` \u00b7 Changed: yes" in updated
    assert "**`about`** `/about` \u00b7 Changed: no" in updated
    assert (
        f'| Desktop | <img src="{blob}/users-page.base.desktop.png?raw=true" '
        f'alt="users-page base desktop" width="400"> | <img src="{blob}/users-page.head.desktop.png'
    ) in updated


@pytest.mark.block_network(allowed_hosts=["127.0.0.1"])
def test_upload_failure_keeps_the_pr_and_says_why(tmp_path: Path) -> None:
    e, tr, remote = evidence_world(tmp_path)
    hook = remote / "hooks" / "pre-receive"
    hook.write_text(
        "#!/bin/sh\nwhile read old new ref; do\n"
        '  [ "$ref" = refs/heads/specster-evidence ] && exit 1\ndone\nexit 0\n'
    )
    hook.chmod(0o755)
    assert go(e, tr, book(), approve()) == 0
    body = tr.pulls[0][1]
    assert "Before and after" in body and "specster-evidence" not in body
    assert make_repo_log(remote) == ["chore: init", "feat(app): set A"]
    assert "could not be uploaded" in tr.posted[-1] and "pull/1" in tr.posted[-1]
    m = last_marker(tr.posted[-1])
    assert m is not None and m.outcome == "pr_opened"


class _BlockedScratch(FakeTracker):
    """Puts a file where the evidence upload wants its scratch directory, once the PR exists."""

    def create_pull(self, title: str, body: str, head: str, base: str) -> PullRequest:
        pull = super().create_pull(title, body, head, base)
        (scratch,) = Path(tempfile.gettempdir()).glob("specster-build-*")
        (scratch / "evidence-branch").write_text("in the way")
        return pull


@pytest.mark.block_network(allowed_hosts=["127.0.0.1"])
def test_an_os_error_in_the_upload_still_finishes_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    e, tr, _ = evidence_world(tmp_path)
    tr = _BlockedScratch(**{f.name: getattr(tr, f.name) for f in dataclasses.fields(tr)})
    assert go(e, tr, book(), approve()) == 0
    assert "Before and after" in tr.pulls[0][1] and "specster-evidence" not in tr.pulls[0][1]
    assert "could not be uploaded" in tr.posted[-1] and "File exists" in tr.posted[-1]
    m = last_marker(tr.posted[-1])
    assert m is not None and m.outcome == "pr_opened" and tr.issue.labels == ("ai-pr",)


class _NoPatch(FakeTracker):
    """Updates the pull request through the real client, which GitHub answers with a 502."""

    def update_pull(self, number: int, body: str) -> None:
        down = httpx.MockTransport(lambda _: httpx.Response(502, json={"message": "Server Error"}))
        GitHubRest("o/r", "tok", transport=down).update_pull(number, body)


@pytest.mark.block_network(allowed_hosts=["127.0.0.1"])
def test_a_failed_link_says_the_files_are_on_the_branch(tmp_path: Path) -> None:
    e, tr, remote = evidence_world(tmp_path)
    tr = _NoPatch(**{f.name: getattr(tr, f.name) for f in dataclasses.fields(tr)})
    assert go(e, tr, book(), approve()) == 0
    assert "pr-1/users.diff" in ls_tree(remote, "specster-evidence")
    assert "specster-evidence" not in tr.pulls[0][1]
    comment = tr.posted[-1]
    assert "could not be uploaded" not in comment
    assert "could not be updated with the link: update pull request: HTTP 502" in comment
    m = last_marker(comment)
    assert m is not None and m.outcome == "pr_opened"


ES = "persona:\n  language: es\n"
TASK_A = PlanTask(id="a", title="A", description="d", files=["app.py"], acceptance=["x"])


def stub_report(status: Outcome = "approved", **changes: Any) -> BuildReport:
    report = BuildReport(
        "approved",
        "",
        [TaskRecord(TASK_A, "done")],
        "b" * 40,
        "h" * 40,
        None,
        False,
        None,
        [],
        [],
        0,
        0,
        0,
        [],
        [],
    )
    return dataclasses.replace(report, status=status, **changes)


def stub_build(
    monkeypatch: pytest.MonkeyPatch,
    report: BuildReport | None = None,
    during: Callable[[BuildSetup], None] | None = None,
) -> list[BuildSetup]:
    seen: list[BuildSetup] = []

    def fake(setup: BuildSetup) -> BuildReport:
        seen.append(setup)
        if during is not None:
            during(setup)
        return report or stub_report()

    monkeypatch.setattr("specster.usecases.build_phase.run_build", fake)
    return seen


def new_phase(
    e: Env,
    tr: FakeTracker,
    *,
    identity: Callable[[int], Identity | None] = unprivileged,
    started: float = 0.0,
    now: float = 0.0,
) -> tuple[BuildPhase, RunContext]:
    cfg = load_config(e.workspace / e.config_path)
    trigger = parse_event(e.event_name, json.loads(e.event_path.read_text()), None, None)
    run = RunContext(e, tr, cfg, 7, started, lambda: now, "build")
    phase = BuildPhase(
        run,
        trigger,
        models(book(), approve()),
        lambda *_: b"",
        identity,
        refuse_install,
        refuse_mise,
    )
    return phase, run


def unpriced() -> str:
    m = RunMetrics(run_id="1", outcome="spec", provider="fake", model="fake-1", cost_usd=None)
    return f"earlier run\n{encode_marker(m)}"


def test_the_label_added_before_the_spec_was_posted_refuses_the_build(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path)
    tr.label_events = {"ai-build": T0 - timedelta(hours=1)}
    worker = ScriptBook({})
    assert go(e, tr, worker, ScriptedModel([])) == 1
    assert "The `ai-build` label was added before the spec was posted" in tr.posted[-1]
    assert worker.sessions == {}


def test_a_dispatch_never_asks_when_the_label_was_added(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path)
    e = dataclasses.replace(
        e, event_name="workflow_dispatch", dispatch_issue="7", dispatch_phase="build"
    )
    tr.label_events = {"ai-build": T0 - timedelta(hours=1)}
    assert go(e, tr, book(), approve()) == 0 and tr.pulls


def test_an_issue_body_edited_after_the_spec_refuses_the_build(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path)
    tr.edited_at = T0 + timedelta(hours=2)
    assert go(e, tr, ScriptBook({}), ScriptedModel([])) == 1
    assert "The issue body was edited after the spec" in tr.posted[-1]


def test_a_refusal_off_the_default_branch_speaks_the_comment_language(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path, ES)
    e = dataclasses.replace(e, ref="refs/heads/feature")
    assert go(e, tr, ScriptBook({}), ScriptedModel([])) == 1
    assert hint("es", "hint_default_branch") in tr.posted[-1]


def test_another_bots_runs_do_not_spend_this_issues_budget(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path)
    other = Comment(0, "other[bot]", "Bot", "NONE", paid(8.5), T0, T0)
    tr.comments.insert(0, other)
    assert go(e, tr, book(), approve()) == 0 and tr.pulls


@pytest.mark.parametrize("spent", [8.0, 8.5])
def test_an_issue_budget_that_is_met_exactly_is_spent(tmp_path: Path, spent: float) -> None:
    e, tr, _ = world(tmp_path)
    tr.comments.insert(0, bot_comment(0, paid(spent), T0 - timedelta(days=1)))
    assert go(e, tr, ScriptBook({}), ScriptedModel([])) == 0
    assert f"${spent:.2f} (+1 runs with unknown cost) of $8.00." in tr.posted[-1]
    assert tr.pulls == []


def test_the_spent_budget_comment_counts_unpriced_runs_and_costs_nothing(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path, "models:\n  worker: {provider: anthropic, model: worker-9}\n")
    tr.comments.insert(0, bot_comment(0, paid(8.5), T0 - timedelta(days=1)))
    tr.comments.insert(0, bot_comment(9, unpriced(), T0 - timedelta(days=2)))
    phase, run = new_phase(e, tr)
    assert phase.execute() == 0
    assert "$8.50 (+2 runs with unknown cost) of $8.00." in tr.posted[-1]
    m = last_marker(tr.posted[-1])
    worker = run.cfg.models.worker
    assert worker.model == "worker-9" and run.cfg.models.planner.model != "worker-9"
    assert m is not None and m.outcome == "budget_exhausted" and m.cost_usd == 0.0
    assert (m.provider, m.model) == (worker.provider, worker.model)
    assert m.warnings == ["2 previous runs have unknown cost and are not counted in the budget"]
    assert run.final is not None and run.final[0] == "budget_exhausted" and run.final[1] == m


def test_a_build_with_exactly_its_cap_left_has_no_low_budget_warning(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path)
    tr.comments.insert(0, bot_comment(0, paid(3.0), T0 - timedelta(days=1)))
    assert go(e, tr, book(), approve()) == 0
    m = last_marker(tr.posted[-1])
    assert m is not None
    assert not any("budget has" in w for w in m.warnings), m.warnings


def test_the_low_budget_warning_names_both_amounts(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path)
    tr.comments.insert(0, bot_comment(0, paid(6.0), T0 - timedelta(days=1)))
    assert go(e, tr, book(), approve()) == 0
    m = last_marker(tr.posted[-1])
    assert (
        m is not None
        and (
            "the issue budget has $2.00 left of $8.00, below budget.max_usd_per_build: "
            "this build stops at $2.00"
        )
        in m.warnings
    )


def refuse_root(_identity: Identity | None) -> None:
    raise SandboxError("must start as root")


def a_docker_socket_problem(_path: str) -> str:
    return "the docker socket is open to everyone"


def pull_refused(status: int) -> Callable[[Env, FakeTracker, pytest.MonkeyPatch], Env]:
    def setup(e: Env, tr: FakeTracker, _mp: pytest.MonkeyPatch) -> Env:
        tr.pull_error, tr.pull_status = "create pull request: refused", status
        return e

    return setup


def branch_exists(e: Env, tr: FakeTracker, _mp: pytest.MonkeyPatch) -> Env:
    tr.remote_branches.add("specster/issue-7")
    return e


def not_root(e: Env, _tr: FakeTracker, mp: pytest.MonkeyPatch) -> Env:
    mp.setattr("specster.usecases.build_phase.require_root", refuse_root)
    return e


def docker_open(e: Env, _tr: FakeTracker, mp: pytest.MonkeyPatch) -> Env:
    mp.setattr("specster.usecases.build_phase.docker_socket_problem", a_docker_socket_problem)
    return e


def no_checkout(e: Env, _tr: FakeTracker, _mp: pytest.MonkeyPatch) -> Env:
    shutil.rmtree(e.workspace / ".git")
    return e


def sandbox_breaks(e: Env, _tr: FakeTracker, mp: pytest.MonkeyPatch) -> Env:
    mp.setattr("specster.usecases.build_phase.Sandbox", Broken)
    return e


def push_fails(e: Env, _tr: FakeTracker, _mp: pytest.MonkeyPatch) -> Env:
    return dataclasses.replace(e, server_url=str(e.workspace.parent / "nowhere"))


FAILURES = [
    (branch_exists, "Branch specster/issue-7 already exists", "hint_branch_exists", {}),
    (not_root, "must start as root", "hint_root", {}),
    (docker_open, "the docker socket is open to everyone", "hint_docker_socket", {}),
    (no_checkout, NO_CHECKOUT, "hint_checkout", {}),
    (sandbox_breaks, "survived the kill", "hint_sandbox", {}),
    (push_fails, "the branch could not be pushed", "hint_push", {}),
    (pull_refused(403), "create pull request: refused", "hint_pull_403", {}),
    (pull_refused(422), "create pull request: refused", "hint_pull_other", {"status": 422}),
]


@pytest.mark.parametrize(
    ("setup", "message", "key", "values"),
    FAILURES,
    ids=[f[2] + str(f[3].get("status", "")) for f in FAILURES],
)
def test_every_build_failure_says_what_happened_and_how_to_fix_it_in_the_comment_language(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    setup: Callable[[Env, FakeTracker, pytest.MonkeyPatch], Env],
    message: str,
    key: str,
    values: dict[str, object],
) -> None:
    e, tr, _ = world(tmp_path, ES)
    e = setup(e, tr, monkeypatch)
    assert go(e, tr, book(), approve()) == 1
    comment = tr.posted[-1]
    assert message in comment
    assert f"**C\u00f3mo arreglarlo:** {hint('es', key, label='ai-build', **values)}" in comment


def test_a_checkout_behind_the_default_branch_names_both_commits_and_speaks_the_language(
    tmp_path: Path,
) -> None:
    e, tr, _ = world(tmp_path, ES)
    tip = behind(e.workspace)
    git = Git(e.workspace, Author("t", BOT_EMAIL), tmp_path / "h")
    git.run("update-ref", "refs/remotes/origin/main", tip)
    assert go(e, tr, ScriptBook({}), ScriptedModel([])) == 1
    base = git.head()
    assert f"The checkout is at {base[:12]}, not at the tip of main ({tip[:12]})" in tr.posted[-1]
    assert hint("es", "hint_head", label="ai-build") in tr.posted[-1]


@pytest.mark.parametrize(
    ("broken", "key"),
    [("m-work", "models.worker"), ("m-review", "models.reviewer"), ("m-up", "models.escalation")],
)
def test_a_role_whose_model_cannot_be_made_names_its_setting(
    tmp_path: Path, broken: str, key: str
) -> None:
    config = (
        "models:\n  worker: {provider: anthropic, model: m-work}\n"
        "  reviewer: {provider: anthropic, model: m-review, effort: high}\n"
        "  escalation: {provider: anthropic, model: m-up}\n"
    ) + ES
    e, tr, _ = world(tmp_path, config)

    def make(cfg: ModelConfig) -> ChatModel:
        if cfg.model == broken:
            raise ProviderConfigError(f"no credentials for {cfg.model}")
        return approve() if is_reviewer(cfg) else book()

    assert main(e, tr, make, lambda *_: b"", timer=lambda: 0.0, identity=unprivileged) == 1
    assert f"no credentials for {broken}" in tr.posted[-1]
    assert hint("es", "hint_role_model", key=key) in tr.posted[-1]


def test_without_an_escalation_model_a_stuck_task_is_not_retried(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path)
    stuck = ScriptBook({'id="a"': [["thinking", "still thinking"]]})
    assert go(e, tr, stuck, approve()) == 0
    m = last_marker(tr.posted[-1])
    assert m is not None and m.outcome == "build_failed" and set(m.roles) == {"worker"}


def test_each_phase_fetches_its_skills_and_a_shared_warning_is_reported_once(
    tmp_path: Path,
) -> None:
    url = "https://example.com/tdd.md"
    skills = f"skills:\n  autodiscover: false\n  sources:\n    - {{url: {url}, phases: all}}\n"
    e, tr, _ = world(tmp_path, skills)
    calls: list[tuple[str, Mapping[str, str]]] = []

    def fetch(target: str, headers: Mapping[str, str]) -> bytes:
        calls.append((target, headers))
        return b"---\nname: tdd\n---\nTest first.\n"

    assert (
        main(e, tr, models(book(), approve()), fetch, timer=lambda: 0.0, identity=unprivileged) == 0
    )
    assert calls == [(url, {}), (url, {})]
    m = last_marker(tr.posted[-1])
    assert m is not None and m.warnings[1:] == [f"{url}: no sha256 pinned"]
    assert m.skills_available == ["tdd"]


def test_the_repository_map_leaves_out_what_the_config_excludes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = 'repo_map:\n  exclude: ["secret/"]\n'
    e, tr, _ = world(tmp_path, config, files={"secret/x.py": "S = 1\n"})
    seen = stub_build(monkeypatch)
    phase, _ = new_phase(e, tr)
    assert phase.execute() == 0
    assert "app.py" in seen[0].repo_map.text and "secret" not in seen[0].repo_map.text


def test_without_an_escalation_model_the_build_gets_no_way_to_escalate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e, tr, _ = world(tmp_path)
    seen = stub_build(monkeypatch)
    phase, _ = new_phase(e, tr)
    assert phase.execute() == 0
    assert seen[0].make_escalation is None


def test_a_cut_repository_map_is_reported_ahead_of_the_builds_own_cuts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {f"pkg/deep/f{i:03}.py": "x = 1\n" for i in range(200)}
    e, tr, _ = world(tmp_path, "repo_map:\n  max_tokens: 40\n", files=files)
    seen = stub_build(monkeypatch, stub_report(truncations=["build cut"]))
    phase, _ = new_phase(e, tr)
    assert phase.execute() == 0
    cut = seen[0].repo_map.truncation
    assert cut is not None and "depth" in cut
    m = last_marker(tr.posted[-1])
    assert m is not None and m.truncations == [cut, "build cut"]


def test_the_build_is_given_its_clock_sandboxes_and_installers_from_the_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = "  max_minutes: 30\n  test_timeout_s: 77\n  test_output_max_kb: 3\n"
    config += "  test_output_max_file_mb: 5\n"
    e, tr, _ = world(tmp_path, config)
    slots: list[int] = []
    taken: list[tuple[float, Sandbox, BuildSetup]] = []

    def identity(slot: int) -> Identity | None:
        slots.append(slot)
        return None

    def during(setup: BuildSetup) -> None:
        taken.append((setup.time_left() if setup.time_left else -1.0, setup.make_sandbox(3), setup))

    stub_build(monkeypatch, during=during)
    phase, _ = new_phase(e, tr, identity=identity, started=5.0, now=105.0)
    assert phase.execute() == 0
    [(left, sandbox, setup)] = taken
    assert left == 5.0 + 30 * 60 - 105.0 and slots[-1] == 3
    assert (sandbox._timeout_s, sandbox._max, sandbox._max_file) == (77, 3 * 1024, 5 * 1024 * 1024)
    assert sandbox._time_left is setup.time_left
    assert setup.install_mise is refuse_mise and setup.install_browser is refuse_install
    assert setup.config_path == ".github/specster/config.yml" and setup.prior_known_usd == 0.0


def test_the_lock_down_report_is_logged_line_by_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    e, tr, _ = world(tmp_path)
    monkeypatch.setattr(
        "specster.usecases.build_phase.lock_down", lambda *_: ["closed the checkout"]
    )
    stub_build(monkeypatch)
    phase, _ = new_phase(e, tr)
    assert phase.execute() == 0
    assert "specster: lock down: closed the checkout\n" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        ("not_approved", "not_approved"),
        ("failed", "build_failed"),
        ("budget_exhausted", "budget_exhausted"),
    ],
)
def test_a_build_that_ends_unapproved_finishes_with_its_outcome_and_asks_for_a_human(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: Outcome, outcome: str
) -> None:
    e, tr, _ = world(tmp_path)
    stub_build(monkeypatch, stub_report(status))
    phase, run = new_phase(e, tr)
    assert phase.execute() == 0
    assert (tmp_path / "out.txt").read_text() == f"outcome={outcome}\n"
    assert run.final is not None and run.final[0] == outcome
    assert run.final[1] is not None and run.final[1].outcome == outcome
    assert tr.issue.labels == ("needs-human", "spec-ready") and tr.pulls == []


def test_the_run_metrics_carry_what_the_build_did(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e, tr, _ = world(tmp_path, "models:\n  worker: {provider: anthropic, model: worker-9}\n")

    def during(setup: BuildSetup) -> None:
        setup.ledger.add("worker", setup.cfg.models.worker, Usage(10, 20, 30, 40), 2)

    report = stub_report(
        review_rounds=2, test_runs=4, parallel_used=3, truncations=["cut"], warnings=["w"]
    )
    stub_build(monkeypatch, report, during)
    phase, run = new_phase(e, tr)
    assert phase.execute() == 0
    m = last_marker(tr.posted[-1])
    assert m is not None and m.phase == "build" and m.outcome == "pr_opened"
    assert (m.provider, m.model) == ("anthropic", "worker-9") and set(m.roles) == {"worker"}
    assert (m.input_tokens, m.cache_read_tokens, m.cache_write_tokens) == (10, 20, 30)
    assert (m.output_tokens, m.turns) == (40, 2)
    assert (m.review_rounds, m.test_runs, m.parallel_used) == (2, 4, 3)
    assert (m.tasks_total, m.tasks_done, m.tasks_escalated) == (1, 1, 0)
    assert (m.evidence_items, m.evidence_pages, m.evidence_problems) == (0, 0, 0)
    unknown = "1 previous runs have unknown cost and are not counted in the budget"
    assert m.truncations == ["cut"] and m.warnings == [unknown, "w"]
    assert run.final is not None and run.final[0] == "pr_opened"
    assert run.final[1] is not None and run.final[1].parallel_used == 3


def test_the_run_metrics_count_the_evidence_and_the_escalated_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e, tr, _ = world(tmp_path)
    problem = SideProblem("base", "not ready", "log")
    evidence = EvidenceRun((USERS, NEW), (problem,), {}, (HOME,))
    record = TaskRecord(TASK_A, "done", escalated_to="big-1")
    stub_build(monkeypatch, stub_report(evidence=evidence, tasks=[record]))
    monkeypatch.setattr("specster.usecases.build_phase.publish", lambda *_: "c0ffee")
    phase, _ = new_phase(e, tr)
    assert phase.execute() == 0
    m = last_marker(tr.posted[-1])
    assert m is not None and (m.evidence_items, m.evidence_pages, m.evidence_problems) == (2, 1, 1)
    assert m.tasks_escalated == 1


def test_the_branch_is_pushed_with_the_token_and_linked_from_the_comment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e, tr, _ = world(tmp_path)
    pushes: list[tuple[str, str, str]] = []
    real = Git.push

    def spy(self: Git, url: str, branch: str, token: str) -> None:
        pushes.append((url, branch, token))
        real(self, url, branch, token)

    monkeypatch.setattr(Git, "push", spy)
    reviewer = ScriptedModel(
        [[ToolCall("r", "submit_review", {"verdict": "changes", "findings": []})]]
    )
    assert go(e, tr, book(), reviewer) == 0
    assert pushes == [(f"{tmp_path}/remote/o/r.git", "specster/issue-7", "ghs_TOKEN")]
    assert f"[`specster/issue-7`]({tmp_path}/remote/o/r/tree/specster/issue-7)" in tr.posted[-1]


def untitled(body: str) -> str:
    """The same approved plan, with no title line and no objective paragraph to show."""
    return body.replace("### CSV", "###").replace("**Objective.**", "**Aim.**")


def test_comments_after_the_spec_link_to_the_issue_and_the_spec_without_an_objective(
    tmp_path: Path,
) -> None:
    e, tr, _ = world(tmp_path, "  allow_comments_after_spec: true\n")
    tr.comments[0] = bot_comment(1, untitled(tr.comments[0].body), T0)
    tr.comments.append(human(2, T0 + timedelta(minutes=5)))
    assert go(e, tr, book(), approve()) == 0
    issue = f"{tmp_path}/remote/o/r/issues/7"
    assert f"**Spec:** {issue}#issuecomment-1\n" in tr.pulls[0][1]
    assert f"- bea: {issue}#issuecomment-2\n" in tr.pulls[0][1]


def test_a_spec_without_a_title_gives_the_pr_the_issue_title_with_no_closing_reference(
    tmp_path: Path,
) -> None:
    e, tr, _ = world(tmp_path)
    tr.comments[0] = bot_comment(1, untitled(tr.comments[0].body), T0)
    tr.issue = Issue(7, "  Fixes  #3\nfor  all ", "b", "ana", "NONE", ("ai-build", "spec-ready"))
    assert go(e, tr, book(), approve()) == 0
    assert tr.pulls[0][0] == "Fixes issue 3 for all"


def test_a_pull_request_forbidden_to_the_token_says_to_enable_the_setting(tmp_path: Path) -> None:
    e, tr, _ = world(tmp_path)
    tr.pull_error = "create pull request: forbidden"
    assert go(e, tr, book(), approve()) == 1
    assert hint("en", "hint_pull_403") in tr.posted[-1]
    assert "(HTTP 403)" not in tr.posted[-1]


def test_the_evidence_upload_failure_is_logged_and_told_in_the_comment_language(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    e, tr, _ = world(tmp_path, ES)
    sent: list[tuple[str, str, str]] = []

    def refuse(
        _git: Git, url: str, token: str, folder: str, _files: Mapping[str, bytes], _s: Path
    ) -> str:
        sent.append((url, token, folder))
        raise EvidenceBranchError("the branch is protected")

    monkeypatch.setattr("specster.usecases.build_phase.publish", refuse)
    stub_build(monkeypatch, stub_report(evidence=EvidenceRun((USERS,), (), {}, ())))
    phase, _ = new_phase(e, tr)
    assert phase.execute() == 0
    assert sent == [(f"{tmp_path}/remote/o/r.git", "ghs_TOKEN", "pr-1")]
    note = hint("es", "evidence_upload_failed", why="the branch is protected")
    assert note in tr.posted[-1]
    log = capsys.readouterr().err
    assert "specster: could not upload the evidence files: the branch is protected\n" in log


def test_a_pull_request_that_cannot_be_updated_with_the_links_is_logged_and_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    e, tr, _ = world(tmp_path, ES)

    def refuse(_number: int, _body: str) -> None:
        raise GitHubError("update pull request: HTTP 502", 502)

    monkeypatch.setattr(tr, "update_pull", refuse)
    monkeypatch.setattr("specster.usecases.build_phase.publish", lambda *_: "c0ffee")
    stub_build(monkeypatch, stub_report(evidence=EvidenceRun((USERS,), (), {}, ())))
    phase, _ = new_phase(e, tr)
    assert phase.execute() == 0
    note = hint("es", "evidence_link_failed", why="update pull request: HTTP 502")
    assert note in tr.posted[-1]
    log = capsys.readouterr().err
    expected = "specster: could not link the evidence files from the pull request: "
    assert f"{expected}update pull request: HTTP 502\n" in log


def test_the_scratch_directory_and_worktrees_are_cleaned_and_the_git_dir_handed_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e, tr, _ = world(tmp_path)
    handed: list[Path] = []
    ran: list[tuple[str, ...]] = []
    real = Git.run

    def spy(self: Git, *args: str, **kwargs: Any) -> str:
        ran.append(args)
        return real(self, *args, **kwargs)

    monkeypatch.setattr("specster.usecases.build_phase.give_back", handed.append)
    monkeypatch.setattr(Git, "run", spy)
    seen = stub_build(monkeypatch)
    phase, _ = new_phase(e, tr)
    assert phase.execute() == 0
    assert handed == [e.workspace] and ("worktree", "prune") in ran
    assert not seen[0].scratch.exists()


def test_a_scratch_directory_that_is_already_gone_does_not_fail_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e, tr, _ = world(tmp_path)
    stub_build(monkeypatch, during=lambda setup: shutil.rmtree(setup.scratch))
    phase, _ = new_phase(e, tr)
    assert phase.execute() == 0


def test_a_failing_worktree_prune_is_logged_and_the_git_dir_still_handed_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    e, tr, _ = world(tmp_path)
    handed: list[Path] = []
    real = Git.run

    def failing(self: Git, *args: str, **kwargs: Any) -> str:
        if args == ("worktree", "prune"):
            raise GitError("prune said no")
        return real(self, *args, **kwargs)

    monkeypatch.setattr("specster.usecases.build_phase.give_back", handed.append)
    monkeypatch.setattr(Git, "run", failing)
    stub_build(monkeypatch)
    phase, _ = new_phase(e, tr)
    assert phase.execute() == 0
    assert "specster: could not prune worktrees: prune said no\n" in capsys.readouterr().err
    assert handed == [e.workspace]


def test_a_failure_before_the_checkout_is_in_use_has_nothing_to_tidy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e, tr, _ = world(tmp_path)

    def refuse(_login: str) -> int | None:
        raise GitHubError("users: HTTP 500", 500)

    monkeypatch.setattr(tr, "user_id", refuse)
    phase, _ = new_phase(e, tr)
    with pytest.raises(GitHubError, match="users: HTTP 500"):
        phase.execute()


def test_the_remote_default_branch_tip_is_asked_for_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e, tr, _ = world(tmp_path)
    ran: list[tuple[str, ...]] = []
    real = Git.run

    def spy(self: Git, *args: str, **kwargs: Any) -> str:
        ran.append(args)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Git, "run", spy)
    stub_build(monkeypatch)
    phase, _ = new_phase(e, tr)
    assert phase.execute() == 0
    assert (
        "rev-parse",
        "--verify",
        "--quiet",
        "--end-of-options",
        "refs/remotes/origin/main^{commit}",
    ) in ran


def test_giving_the_git_dir_back_moves_it_to_the_workspace_owner_and_says_how_many(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[tuple[Path, int, int]] = []

    def restore(top: Path, uid: int, gid: int) -> list[str]:
        seen.append((top, uid, gid))
        return ["a", "b"]

    monkeypatch.setattr("specster.usecases.build_phase.restore_owner", restore)
    give_back(tmp_path)
    owner = tmp_path.stat()
    assert seen == [(tmp_path / ".git", owner.st_uid, owner.st_gid)]
    assert capsys.readouterr().err == f"specster: gave 2 .git entries back to uid {owner.st_uid}\n"


def test_giving_back_nothing_is_not_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("specster.usecases.build_phase.restore_owner", lambda *_: [])
    give_back(tmp_path)
    assert capsys.readouterr().err == ""


def test_a_git_dir_that_cannot_be_given_back_is_logged_never_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    denied = PermissionError(1, "denied")

    def restore(*_: object) -> list[str]:
        raise denied

    monkeypatch.setattr("specster.usecases.build_phase.restore_owner", restore)
    give_back(tmp_path)
    expected = f"specster: could not give .git back to the workspace owner: {describe(denied)}\n"
    assert capsys.readouterr().err == expected
    give_back(tmp_path / "missing")
    assert "could not give .git back to the workspace owner: FileNotFoundError" in (
        capsys.readouterr().err
    )


def skill(name: str) -> Skill:
    return Skill(name, "d", frozenset({"build"}), "body", name, None)


def test_the_skill_facts_list_each_skill_once_as_offered_loaded_and_read() -> None:
    build = SkillBook([], [skill("tdd")], [skill("arch")], [], {"arch"})
    review = SkillBook([], [skill("tdd"), skill("lint")], [], [], {"arch", "lint"})
    assert skill_facts([build, review]) == {
        "skills_available": ["tdd", "arch", "lint"],
        "skills_inlined": ["tdd", "lint"],
        "skills_read": ["arch", "lint"],
    }
