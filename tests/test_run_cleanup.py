import dataclasses
import json
import shutil
import tempfile
from pathlib import Path

import pytest

from specster.config import ModelConfig
from specster.evidence_branch import EVIDENCE_BRANCH, publish
from specster.git import BOT_EMAIL, Author, Git
from specster.github import Issue
from specster.llm.base import ChatModel
from specster.run import Env, main
from specster.usecases import cleanup_phase
from tests.fakes import FakeTracker, make_remote, make_repo
from tests.test_evidence_branch import ls_tree

CONFIG = ".github/specster/config.yml"


def world(
    tmp_path: Path, head_ref: str, config: str = "", head_repo: str | None = "o/r"
) -> tuple[Env, Git, Path]:
    git = make_repo(tmp_path / "repo", {"app.py": "A = 0\n", CONFIG: config})
    remote = make_remote(tmp_path / "remote" / "o" / "r.git")
    event = tmp_path / "event.json"
    event.write_text(
        json.dumps(
            {
                "action": "closed",
                "pull_request": {
                    "number": 5,
                    "head": {
                        "ref": head_ref,
                        "repo": {"full_name": head_repo} if head_repo else None,
                    },
                    "base": {"ref": "main", "repo": {"full_name": "o/r"}},
                },
                "sender": {"login": "github-actions[bot]", "type": "Bot"},
            }
        )
    )
    e = Env(
        workspace=tmp_path / "repo",
        event_name="pull_request",
        event_path=event,
        repo="o/r",
        run_id="44",
        token="ghs_TOKEN",
        config_path=CONFIG,
        dispatch_issue=None,
        api_url="",
        graphql_url="",
        skills_token=None,
        secrets={},
        output_path=tmp_path / "out.txt",
        server_url=str(tmp_path / "remote"),
    )
    return e, git, remote


def seed(tmp_path: Path, remote: Path, *folders: str) -> None:
    """Publishes from a repository of its own, so the checkout never holds the evidence."""
    seeder = tmp_path / "seeder"
    git = Git(seeder, Author("Specster", BOT_EMAIL), tmp_path / "seeder-home")
    if not seeder.exists():
        make_repo(seeder, {"a": ""})
    for folder in folders:
        publish(git, str(remote), "ghs_TOKEN", folder, {"a.json": b"{}"}, tmp_path / "seed")


def tracker() -> FakeTracker:
    return FakeTracker(issue=Issue(5, "t", "b", "ana", "NONE", ()))


def no_model(_cfg: ModelConfig) -> ChatModel:
    raise AssertionError("a cleanup never calls a model")


def go(e: Env, tr: FakeTracker) -> int:
    return main(e, tr, no_model, lambda *_: b"", timer=lambda: 0.0)


def scratches() -> set[Path]:
    return set(Path(tempfile.gettempdir()).glob("specster-build-*"))


def git_files(repo: Path) -> set[Path]:
    return {p.relative_to(repo) for p in (repo / ".git").rglob("*")}


def test_closing_a_specster_pr_removes_its_evidence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    e, _, remote = world(tmp_path, "specster/issue-3")
    seed(tmp_path, remote, "pr-5", "pr-6")
    before, tr = scratches(), tracker()
    checkout = git_files(e.workspace)
    assert go(e, tr) == 0
    assert ls_tree(remote, EVIDENCE_BRANCH) == ["pr-6/a.json"]
    assert tr.posted == [] and (tmp_path / "out.txt").read_text() == "outcome=cleaned\n"
    assert scratches() <= before
    assert git_files(e.workspace) == checkout
    assert "specster: removed pr-5 from specster-evidence" in capsys.readouterr().err.splitlines()
    assert not (e.workspace / ".git" / "refs" / "specster").exists()


def test_closing_a_pr_without_evidence_is_skipped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    e, _, remote = world(tmp_path, "specster/issue-3")
    tr = tracker()
    assert go(e, tr) == 0
    assert "specster: no pr-5 to remove" in capsys.readouterr().err.splitlines()
    seed(tmp_path, remote, "pr-6")
    assert go(e, tr) == 0
    assert ls_tree(remote, EVIDENCE_BRANCH) == ["pr-6/a.json"]
    assert tr.posted == []
    assert (tmp_path / "out.txt").read_text() == "outcome=skipped\noutcome=skipped\n"


def test_closing_any_pr_of_this_repository_removes_its_evidence(tmp_path: Path) -> None:
    e, _, remote = world(tmp_path, "feature/x")
    seed(tmp_path, remote, "pr-5", "pr-6")
    tr = tracker()
    assert go(e, tr) == 0
    assert ls_tree(remote, EVIDENCE_BRANCH) == ["pr-6/a.json"]
    assert tr.posted == [] and (tmp_path / "out.txt").read_text() == "outcome=cleaned\n"


@pytest.mark.parametrize("head_repo", ["fork/r", None])
def test_closing_a_fork_pr_touches_nothing(
    tmp_path: Path, head_repo: str | None, capsys: pytest.CaptureFixture[str]
) -> None:
    e, _, remote = world(tmp_path, "specster/issue-3", head_repo=head_repo)
    seed(tmp_path, remote, "pr-5")
    tr = tracker()
    assert go(e, tr) == 0
    assert ls_tree(remote, EVIDENCE_BRANCH) == ["pr-5/a.json"]
    assert tr.posted == [] and (tmp_path / "out.txt").read_text() == "outcome=skipped\n"
    assert (
        "specster: skipped: not a pull request from this repository"
        in capsys.readouterr().err.splitlines()
    )


def test_cleanup_failure_never_comments(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    e, _, remote = world(tmp_path, "specster/issue-3")
    seed(tmp_path, remote, "pr-5")
    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    before, tr = scratches(), tracker()
    assert go(e, tr) == 1
    assert ls_tree(remote, EVIDENCE_BRANCH) == ["pr-5/a.json"]
    assert tr.posted == [] and (tmp_path / "out.txt").read_text() == "outcome=error\n"
    assert scratches() <= before
    prefix = "specster: could not remove pr-5 from specster-evidence: git push failed"
    assert any(line.startswith(prefix) for line in capsys.readouterr().err.splitlines())


def test_a_broken_config_during_cleanup_only_logs(tmp_path: Path) -> None:
    e, _, remote = world(tmp_path, "specster/issue-3", "labels: [oops\n")
    seed(tmp_path, remote, "pr-5")
    tr = tracker()
    assert go(e, tr) == 1
    assert ls_tree(remote, EVIDENCE_BRANCH) == ["pr-5/a.json"]
    assert tr.posted == [] and (tmp_path / "out.txt").read_text() == "outcome=error\n"


def test_an_unexpected_cleanup_error_still_writes_the_outcome(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    e, _, _ = world(tmp_path, "specster/issue-3")
    before, tr = scratches(), tracker()
    # A NUL in the remote URL makes subprocess raise ValueError, outside git's own errors.
    assert go(dataclasses.replace(e, repo="o/r\0"), tr) == 1
    assert tr.posted == [] and (tmp_path / "out.txt").read_text() == "outcome=error\n"
    assert scratches() <= before
    prefix = "specster: could not remove pr-5 from specster-evidence: ValueError: "
    assert any(line.startswith(prefix) for line in capsys.readouterr().err.splitlines())


def test_the_evidence_is_removed_with_the_token_over_the_servers_repository_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e, _, _ = world(tmp_path, "specster/issue-3")
    calls: list[tuple[str, str, str]] = []

    def fake_remove(_git: Git, url: str, token: str, folder: str, scratch: Path) -> bool:
        calls.append((url, token, folder))
        shutil.rmtree(scratch)
        return True

    monkeypatch.setattr(cleanup_phase, "remove", fake_remove)
    assert go(e, tracker()) == 0
    assert calls == [(f"{e.server_url}/o/r.git", "ghs_TOKEN", "pr-5")]


def test_the_scratch_repository_is_initialised_without_templates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    e, _, _ = world(tmp_path, "specster/issue-3")
    argvs: list[tuple[str, ...]] = []
    original = Git.run

    def spy(self: Git, *args: str, **kwargs: object) -> str:
        argvs.append(args)
        return original(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Git, "run", spy)
    assert go(e, tracker()) == 0
    assert argvs[0] == ("init", "-q", "--template=")
