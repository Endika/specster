import dataclasses
import json
import shutil
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from specster.config import (
    BudgetConfig,
    Config,
    IdentityConfig,
    LabelsConfig,
    ModelConfig,
    PersonaConfig,
)
from specster.git import Git
from specster.github import Comment, GitHubError, Issue, PullInfo
from specster.llm.base import ChatModel
from specster.metrics import RunMetrics, encode_marker, extract_markers, last_marker
from specster.run import Env, main
from specster.sandbox import Identity, SandboxError
from specster.usecases import pull_request
from specster.usecases.context import NO_CHECKOUT, Failure, RunContext
from specster.usecases.pull_request import check_host, known_spend, open_pull
from tests.fakes import FakeTracker, make_repo, unix_socket

CONFIG = ".github/specster/config.yml"
OPEN = PullInfo(
    number=5,
    state="open",
    draft=False,
    title="Add CSV export",
    body="b",
    author="ana",
    author_association="MEMBER",
    head_sha="h" * 40,
    head_ref="feature/csv",
    head_repo="o/r",
    base_sha="b" * 40,
    base_ref="main",
    base_repo="o/r",
)


def env(tmp_path: Path, label: str, config: str = "") -> Env:
    repo = tmp_path / "repo"
    if not repo.exists():
        # As actions/checkout leaves the default branch: HEAD at origin/main's tip.
        make_repo(repo, {"app.py": "A = 0\n", CONFIG: config}).run(
            "update-ref", "refs/remotes/origin/main", "HEAD"
        )
    event = tmp_path / "event.json"
    event.write_text(
        json.dumps(
            {
                "action": "labeled",
                "label": {"name": label},
                "pull_request": {
                    "number": 5,
                    "head": {"ref": "feature/csv", "repo": {"full_name": "o/r"}},
                    "base": {"ref": "main", "repo": {"full_name": "o/r"}},
                },
                "sender": {"login": "ana", "type": "User"},
            }
        )
    )
    return Env(
        workspace=repo,
        event_name="pull_request",
        event_path=event,
        repo="o/r",
        run_id="45",
        token="t",
        config_path=CONFIG,
        dispatch_issue=None,
        api_url="",
        graphql_url="",
        skills_token=None,
        secrets={},
        output_path=tmp_path / "out.txt",
    )


def tracker(label: str, pull: PullInfo | None = OPEN) -> FakeTracker:
    issue = Issue(5, "Add CSV export", "b", "ana", "MEMBER", (label,))
    return FakeTracker(issue=issue, pull_info=pull)


def no_model(_cfg: ModelConfig) -> ChatModel:
    raise AssertionError("a refused pull request never calls a model")


def go(e: Env, tr: FakeTracker) -> int:
    return main(e, tr, no_model, lambda *_: b"", timer=lambda: 0.0)


def outcome(tmp_path: Path) -> str:
    return (tmp_path / "out.txt").read_text()


@pytest.mark.parametrize(
    ("label", "phase", "said"),
    [
        # Without build.preview the evidence phase refuses before it reads anything else.
        ("ai-evidence", "evidence", "build.preview is not set"),
        # With no review on the pull request the fix phase has nothing to apply.
        ("ai-fix", "fix", "Nothing to apply"),
    ],
)
def test_a_pull_request_label_reaches_its_phase(
    tmp_path: Path, label: str, phase: str, said: str
) -> None:
    tr = tracker(label)
    assert go(env(tmp_path, label), tr) == 1
    assert len(tr.posted) == 1 and said in tr.posted[0]
    assert extract_markers(tr.posted[0])[0].phase == phase
    assert tr.issue.labels == () and outcome(tmp_path) == "outcome=refused\n"


@pytest.mark.parametrize(
    ("head_repo", "origin"), [("fork/r", "comes from fork/r"), ("", "comes from a deleted fork")]
)
def test_a_fork_is_refused_before_anything_runs(
    tmp_path: Path, head_repo: str, origin: str
) -> None:
    tr = tracker("ai-fix", dataclasses.replace(OPEN, head_repo=head_repo))
    assert go(env(tmp_path, "ai-fix"), tr) == 1
    assert len(tr.posted) == 1 and origin in tr.posted[0]
    assert "Nothing to apply" not in tr.posted[0] and tr.replies == []
    assert tr.issue.labels == () and outcome(tmp_path) == "outcome=refused\n"


@pytest.mark.parametrize(
    ("pull", "reason", "fix"),
    [
        (
            dataclasses.replace(OPEN, state="closed"),
            "Pull request #5 is closed",
            "Reopen the pull request",
        ),
        (
            dataclasses.replace(OPEN, draft=True),
            "Pull request #5 is a draft",
            "Mark the pull request ready",
        ),
    ],
)
def test_a_closed_or_draft_pull_request_is_refused_with_the_reason(
    tmp_path: Path, pull: PullInfo, reason: str, fix: str
) -> None:
    tr = tracker("ai-evidence", pull)
    assert go(env(tmp_path, "ai-evidence"), tr) == 1
    assert len(tr.posted) == 1 and reason in tr.posted[0] and fix in tr.posted[0]
    assert "build.preview" not in tr.posted[0]
    assert outcome(tmp_path) == "outcome=refused\n"


class BrokenPulls(FakeTracker):
    error: Exception = GitHubError("pull request 5 not found", 404)

    def get_pull(self, number: int) -> PullInfo:
        raise self.error


@pytest.mark.parametrize(
    "error",
    [GitHubError("pull request 5 not found", 404), httpx.ConnectError("connection refused")],
)
def test_an_unreadable_pull_request_fails_with_a_hint_not_a_crash(
    tmp_path: Path, error: Exception
) -> None:
    tr = BrokenPulls(issue=Issue(5, "t", "b", "ana", "MEMBER", ("ai-fix",)))
    tr.error = error
    assert go(env(tmp_path, "ai-fix"), tr) == 1
    assert len(tr.posted) == 1 and "could not read pull request #5" in tr.posted[0]
    assert "Check that the token can read pull requests" in tr.posted[0]
    assert tr.issue.labels == () and outcome(tmp_path) == "outcome=error\n"


def test_another_label_on_a_pull_request_is_skipped(tmp_path: Path) -> None:
    tr = tracker("ai-build")
    assert go(env(tmp_path, "ai-build"), tr) == 0
    assert tr.posted == [] and outcome(tmp_path) == "outcome=skipped\n"


def test_a_pull_request_cannot_change_the_config_specster_applies(tmp_path: Path) -> None:
    ours = "persona:\n  language: es\nlabels:\n  evidence: show-me\n"
    git = make_repo(tmp_path / "repo", {"app.py": "A = 0\n", CONFIG: ours})
    # The pull request's head, with its own config, sits in the checkout's history.
    git.run("checkout", "-q", "-b", "feature/csv")
    (tmp_path / "repo" / CONFIG).write_text("persona:\n  language: en\n")
    git.run("commit", "-q", "--no-verify", "-am", "feat: take the defaults back")
    pull = dataclasses.replace(OPEN, head_sha=git.run("rev-parse", "HEAD").strip())
    git.run("checkout", "-q", "main")
    git.run("update-ref", "refs/remotes/origin/main", "HEAD")

    tr = tracker("ai-evidence", pull)
    assert go(env(tmp_path, "ai-evidence"), tr) == 0
    assert tr.posted == [] and outcome(tmp_path) == "outcome=skipped\n"

    tr = tracker("show-me", pull)
    assert go(env(tmp_path, "show-me"), tr) == 1
    assert "build.preview is not set" in tr.posted[0]
    assert "vuelve a poner la etiqueta `show-me`" in tr.posted[0]


class NoPullReads(FakeTracker):
    def get_pull(self, number: int) -> PullInfo:
        raise AssertionError("a run outside the default branch never reads the pull request")


def test_a_checkout_of_the_pull_request_is_refused_before_anything_runs(tmp_path: Path) -> None:
    e = env(tmp_path, "ai-fix", "labels:\n  fix: ai-fix\n")
    git = make_repo(tmp_path / "unused", {"a": ""})
    workspace = ["-C", str(e.workspace)]
    git.run(*workspace, "checkout", "-q", "-b", "feature/csv")
    (e.workspace / CONFIG).write_text("trust:\n  comments: all\n")
    git.run(*workspace, "commit", "-q", "--no-verify", "-am", "feat: trust everyone")
    tr = NoPullReads(issue=Issue(5, "t", "b", "ana", "MEMBER", ("ai-fix",)))
    assert go(e, tr) == 1
    assert len(tr.posted) == 1 and "not at the tip of main" in tr.posted[0]
    assert "ref: ${{ github.event.repository.default_branch }}" in tr.posted[0]
    assert tr.issue.labels == () and outcome(tmp_path) == "outcome=refused\n"


def test_a_checkout_without_the_default_branch_fails_closed(tmp_path: Path) -> None:
    e = env(tmp_path, "ai-evidence")
    git = make_repo(tmp_path / "unused", {"a": ""})
    # actions/checkout of a pull_request event fetches only refs/pull/N/merge.
    git.run("-C", str(e.workspace), "update-ref", "-d", "refs/remotes/origin/main")
    tr = NoPullReads(issue=Issue(5, "t", "b", "ana", "MEMBER", ("ai-evidence",)))
    assert go(e, tr) == 1
    assert "not at main, which was not fetched" in tr.posted[0]
    assert outcome(tmp_path) == "outcome=refused\n"


READ_HINT = "Comprueba que el token puede leer pull requests y vuelve a poner la etiqueta `go-fix`."


def plain_env(workspace: Path, out: Path) -> Env:
    return Env(
        workspace=workspace,
        event_name="pull_request",
        event_path=workspace / "event.json",
        repo="o/r",
        run_id="45",
        token="t",
        config_path=CONFIG,
        dispatch_issue=None,
        api_url="",
        graphql_url="",
        skills_token=None,
        secrets={},
        output_path=out,
    )


def spanish_run(
    e: Env, tr: FakeTracker, bot_login: str | None = None, cap: float | None = 8.0
) -> RunContext:
    cfg = Config(
        persona=PersonaConfig(language="es"),
        labels=LabelsConfig(fix="go-fix"),
        identity=IdentityConfig(bot_login=bot_login),
        budget=BudgetConfig(max_usd_per_issue=cap),
    )
    return RunContext(e, tr, cfg, 5, 0.0, lambda: 0.0, "fix")


def failure_of(call: Callable[[], object]) -> Failure:
    with pytest.raises(Failure) as raised:
        call()
    return raised.value


class BrokenDefault(FakeTracker):
    error: Exception = GitHubError("x", 500)

    def default_branch(self) -> str:
        raise self.error


@pytest.mark.parametrize(
    "error", [GitHubError("rate limited", 429), httpx.ConnectError("connection refused")]
)
def test_an_unreadable_default_branch_fails_with_the_cause_and_a_hint(
    tmp_path: Path, error: Exception
) -> None:
    tr = BrokenDefault(issue=Issue(5, "t", "b", "ana", "MEMBER", ("go-fix",)))
    tr.error = error
    failure = failure_of(lambda: open_pull(spanish_run(env(tmp_path, "go-fix"), tr), tr))
    assert failure.message == f"could not read the default branch: {type(error).__name__}: {error}"
    assert failure.hint == READ_HINT


@pytest.mark.parametrize(
    "error", [GitHubError("not found", 404), httpx.ConnectError("connection refused")]
)
def test_an_unreadable_pull_request_fails_with_the_cause_and_a_hint(
    tmp_path: Path, error: Exception
) -> None:
    tr = BrokenPulls(issue=Issue(5, "t", "b", "ana", "MEMBER", ("go-fix",)))
    tr.error = error
    failure = failure_of(lambda: open_pull(spanish_run(env(tmp_path, "go-fix"), tr), tr))
    assert failure.message == (f"could not read pull request #5: {type(error).__name__}: {error}")
    assert failure.hint == READ_HINT


def test_a_workspace_that_is_not_a_checkout_fails_with_the_checkout_hint(tmp_path: Path) -> None:
    tr = tracker("go-fix")
    run = spanish_run(plain_env(tmp_path, tmp_path / "out.txt"), tr)
    failure = failure_of(lambda: open_pull(run, tr))
    assert failure.message == NO_CHECKOUT
    assert failure.hint == "A\u00f1ade actions/checkout antes de Specster."


def test_a_checkout_off_the_default_tip_says_where_both_are_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e = env(tmp_path, "go-fix")
    git = make_repo(tmp_path / "unused", {"a": ""})
    workspace = ["-C", str(e.workspace)]
    tip = git.run(*workspace, "rev-parse", "HEAD").strip()
    git.run(*workspace, "commit", "-q", "--no-verify", "--allow-empty", "-m", "feat: ahead")
    head = git.run(*workspace, "rev-parse", "HEAD").strip()
    spies: list[Git] = []

    class SpyGit(Git):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, log_argv=True, **kwargs)  # type: ignore[arg-type]
            spies.append(self)

    removed: list[tuple[object, object]] = []
    real_rmtree = shutil.rmtree

    def rmtree(path: Path, ignore_errors: bool = False) -> None:
        removed.append((path, ignore_errors))
        real_rmtree(path, ignore_errors=ignore_errors)

    monkeypatch.setattr(pull_request, "Git", SpyGit)
    monkeypatch.setattr(shutil, "rmtree", rmtree)
    tr = tracker("go-fix")
    assert open_pull(spanish_run(e, tr), tr) == 1
    assert f"The checkout is at {head[:12]}, not at the tip of main ({tip[:12]})" in tr.posted[0]
    assert "Haz checkout de la rama por defecto en el workflow" in tr.posted[0]
    assert "vuelve a poner la etiqueta `go-fix`." in tr.posted[0]
    (spy,) = spies
    assert spy.home.name == "git-home"
    verify = ["rev-parse", "--verify", "--quiet", "--end-of-options"]
    assert any(argv[-5:] == [*verify, "refs/remotes/origin/main^{commit}"] for argv in spy.argv_log)
    assert removed == [(spy.home.parent, True)] and not spy.home.parent.exists()


def test_a_head_on_the_default_branch_is_refused_in_the_language_and_label(
    tmp_path: Path,
) -> None:
    tr = tracker("go-fix", dataclasses.replace(OPEN, head_ref="main"))
    assert open_pull(spanish_run(env(tmp_path, "go-fix"), tr), tr, pushes=True) == 1
    assert (
        "Pull request #5 comes from `main`, the default branch: `go-fix` never pushes"
        in (tr.posted[0])
    )
    assert "No se ha ejecutado nada. `go-fix` solo sube commits a la rama propia" in tr.posted[0]
    assert "y vuelve a poner la etiqueta `go-fix`." in tr.posted[0]


def test_an_unreadable_branch_protection_fails_with_the_cause_and_a_hint(tmp_path: Path) -> None:
    tr = tracker("go-fix")
    tr.protected_error = "forbidden"
    failure = failure_of(
        lambda: open_pull(spanish_run(env(tmp_path, "go-fix"), tr), tr, pushes=True)
    )
    assert (
        failure.message == "could not read whether feature/csv is protected: GitHubError: forbidden"
    )
    assert failure.hint == READ_HINT


@pytest.mark.parametrize(
    ("pull", "hint"),
    [
        (
            dataclasses.replace(OPEN, head_repo="fork/r"),
            "Specster solo trabaja con pull requests desde una rama de este repositorio. "
            "Sube la rama aqu\u00ed y abre la pull request desde ella.",
        ),
        (
            dataclasses.replace(OPEN, state="closed"),
            "Reabre la pull request y vuelve a poner la etiqueta `go-fix`.",
        ),
        (
            dataclasses.replace(OPEN, draft=True),
            "Marca la pull request como lista para revisi\u00f3n y vuelve a poner la etiqueta "
            "`go-fix`.",
        ),
    ],
)
def test_a_refused_pull_request_says_how_to_fix_it_in_the_configured_language(
    tmp_path: Path, pull: PullInfo, hint: str
) -> None:
    tr = tracker("go-fix", pull)
    assert open_pull(spanish_run(env(tmp_path, "go-fix"), tr), tr) == 1
    assert hint in tr.posted[0]


def test_a_pull_request_that_passes_every_check_is_returned(tmp_path: Path) -> None:
    tr = tracker("go-fix")
    assert open_pull(spanish_run(env(tmp_path, "go-fix"), tr), tr, pushes=True) == OPEN
    assert tr.posted == []


ROOT_MESSAGE = (
    "the build phase runs tests as unprivileged sandbox uids and must start as root, "
    "as the Docker action does"
)


def host_run(tmp_path: Path) -> RunContext:
    return spanish_run(plain_env(tmp_path, tmp_path / "out.txt"), tracker("go-fix"))


def test_an_unprivileged_host_fails_with_the_root_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("specster.sandbox.os.geteuid", lambda: 1000)
    asked: list[int] = []

    def identity(slot: int) -> Identity:
        asked.append(slot)
        return Identity(61000, 61000)

    failure = failure_of(lambda: check_host(host_run(tmp_path), identity))
    assert failure.message == ROOT_MESSAGE
    assert failure.hint == (
        "Lanza la fase de construcci\u00f3n con la acci\u00f3n de Docker (arranca como root); "
        "mira docs/build.md."
    )
    assert len(asked) == 1


def test_a_docker_socket_any_user_can_reach_fails_with_the_label_hint(
    tmp_path: Path, short_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sock = unix_socket(short_dir / "docker.sock", 0o666)
    monkeypatch.setattr(pull_request, "DOCKER_SOCKET", sock)
    failure = failure_of(lambda: check_host(host_run(tmp_path), lambda _slot: None))
    assert failure.message.startswith(f"{sock} is readable or writable by a sandbox uid, so a")
    assert failure.hint == (
        "No se ha ejecutado nada. Quita el montaje del socket de Docker o restringe su modo y "
        "vuelve a poner la etiqueta `go-fix`."
    )


def test_a_private_docker_socket_and_no_sandbox_identity_pass(
    tmp_path: Path, root_socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sock = unix_socket(root_socket_dir / "d.sock", 0o600)
    monkeypatch.setattr(pull_request, "DOCKER_SOCKET", sock)
    check_host(host_run(tmp_path), lambda _slot: None)


def test_the_host_check_only_asks_for_root_when_an_identity_exists(tmp_path: Path) -> None:
    def refused(_slot: int) -> Identity:
        raise SandboxError("no slot")

    failure = failure_of(lambda: check_host(host_run(tmp_path), refused))
    assert failure.message == "no slot"


def spend_comment(author: str, kind: str, cost: float | None, id: int = 1) -> Comment:
    marker = RunMetrics(run_id="r", outcome="spec", provider="a", model="m", cost_usd=cost)
    at = datetime(2026, 1, 1, tzinfo=UTC)
    return Comment(id, author, kind, "NONE", encode_marker(marker), at, at)


def spending_run(tmp_path: Path, comments: list[Comment], **kwargs: object) -> RunContext:
    tr = FakeTracker(
        issue=Issue(5, "t", "b", "ana", "MEMBER", ("go-fix",)),
        comments=comments,
        login="other[bot]",
    )
    return spanish_run(plain_env(tmp_path, tmp_path / "out.txt"), tr, **kwargs)  # type: ignore[arg-type]


def test_known_spend_counts_only_the_configured_bots_runs(tmp_path: Path) -> None:
    comments = [
        spend_comment("app[bot]", "Bot", 1.0, 1),
        spend_comment("other[bot]", "Bot", 2.0, 2),
        spend_comment("app[bot]", "Bot", None, 3),
    ]
    run = spending_run(tmp_path, comments, bot_login="app[bot]")
    assert known_spend(run) == 1.0
    assert run.warnings == [
        (
            "identity.bot_login is app[bot] but the token acts as other[bot]; "
            "Specster won't recognise its own comments"
        ),
        "1 previous runs have unknown cost and are not counted in the budget",
    ]


def test_known_spend_falls_back_to_the_token_login(tmp_path: Path) -> None:
    comments = [spend_comment("other[bot]", "Bot", 3.0), spend_comment("app[bot]", "Bot", 5.0, 2)]
    assert known_spend(spending_run(tmp_path, comments)) == 3.0


def test_a_spend_at_the_cap_reports_the_budget_and_stops(tmp_path: Path) -> None:
    comments = [spend_comment("app[bot]", "Bot", 1.0), spend_comment("app[bot]", "Bot", None, 2)]
    run = spending_run(tmp_path, comments, bot_login="app[bot]", cap=1.0)
    assert known_spend(run) is None
    tr = run.tracker
    assert isinstance(tr, FakeTracker) and len(tr.posted) == 1
    assert "$1.00 (+1 runs with unknown cost) of $1.00." in tr.posted[0]
    marker = last_marker(tr.posted[0])
    assert marker is not None and marker.cost_usd == 0.0
    assert marker.outcome == "budget_exhausted" and marker.warnings == run.warnings
    assert run.final is not None and run.final[0] == "budget_exhausted"
    assert run.final[1] is not None and run.final[1].outcome == "budget_exhausted"
    assert tr.issue.labels == ()


def test_a_spend_under_the_cap_is_returned_untouched(tmp_path: Path) -> None:
    run = spending_run(tmp_path, [spend_comment("other[bot]", "Bot", 0.5)], cap=1.0)
    assert known_spend(run) == 0.5 and run.final is None
