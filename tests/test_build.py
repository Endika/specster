import json
import os
import re
import shutil
import socket
import stat
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, NoReturn

import pytest

from specster.agent import attach_usage
from specster.approved import ApprovedSpec
from specster.browser import INSTALL_MAX_S, SCRIPT, BrowserEnv, Installer
from specster.build import (
    BuildConflict,
    BuildSetup,
    _Build,
    _freeze,
    _test_text,
    apply_changes,
    bill_fatal,
    budget_cut,
    budget_stop,
    commit_changes,
    install_tools,
    run_build,
)
from specster.config import (
    ALL_PHASES,
    BudgetConfig,
    BuildConfig,
    Config,
    ModelConfig,
    PreviewConfig,
    SkillsConfig,
)
from specster.evidence import files
from specster.git import BOT_EMAIL, Author, Git, GitError
from specster.ledger import Ledger
from specster.llm.base import ChatModel, ToolCall, ToolResult, ToolSpec, Turn, Usage
from specster.mise import MiseInstaller
from specster.pricing import cost_usd
from specster.prompts import context_block, reviewer_system_prompt, worker_system_prompt
from specster.repomap import RepoMap
from specster.sandbox import Identity, RunResult, Sandbox, SandboxError
from specster.schemas import EvidencePage, EvidenceRequest, PlanTask
from specster.skills import Skill, SkillBook, load_skills
from specster.worker import WorkerResult
from specster.workspace import CONFIG_PATH, FILE_MAX_BYTES
from tests.fakes import ScriptBook, ScriptedModel, make_repo
from tests.test_approved import T0, human

PASS = [sys.executable, "-c", "pass"]


def task(id: str, file: str, deps: list[str] | None = None) -> PlanTask:
    return PlanTask(
        id=id,
        title=id.upper(),
        description="d",
        files=[file],
        acceptance=["x"],
        depends_on=deps or [],
    )


def write(path: str, content: str, n: str = "w") -> list[ToolCall]:
    return [ToolCall(n, "write_file", {"path": path, "content": content})]


def done(subject: str, summary: str = "ok") -> list[ToolCall]:
    return [ToolCall("s", "submit_task", {"summary": summary, "commit_subject": subject})]


def verdict(v: str, *findings: dict[str, str]) -> list[ToolCall]:
    return [ToolCall("r", "submit_review", {"verdict": v, "findings": list(findings)})]


WORKER = Config().models.worker
# What each ScriptedModel turn costs at the worker's (and the reviewer's) default price.
TURN_USD = cost_usd(WORKER.provider, WORKER.model, Usage(100, 50, 0, 20), {}) or 0.0


def reads(file: str, n: int) -> list[list[ToolCall] | str]:
    return [[ToolCall(str(i), "read_file", {"path": file})] for i in range(n)]


def lock(sb: Sandbox, repo: Path) -> Sandbox:
    sb.lock_down(repo, Git(repo, Author("t", BOT_EMAIL), repo.parent / "lock-home"), {})
    return sb


def refuse_mise(_timeout_s: float) -> Path | str:
    raise AssertionError("mise was not expected to be installed")


def refuse_install(timeout_s: float) -> BrowserEnv | str:
    raise AssertionError(f"no test installs a real browser ({timeout_s:g} s)")


def setup(
    tmp_path: Path,
    tasks: list[PlanTask],
    workers: ScriptBook,
    reviewer: ChatModel,
    build: BuildConfig | None = None,
    budget: BudgetConfig | None = None,
    sandboxes: Callable[[int], Sandbox] | None = None,
    time_left: Callable[[], float] | None = None,
    gate_base: bool = False,
    files: Mapping[str, str] | None = None,
    escalation: ChatModel | None = None,
    evidence: Sequence[EvidenceRequest] = (),
    pages: Sequence[EvidencePage] = (),
    install_browser: Installer = refuse_install,
    install_mise: MiseInstaller = refuse_mise,
) -> BuildSetup:
    repo = tmp_path / "repo"
    git = make_repo(repo, {"app.py": "A = 0\n", "util.py": "B = 0\n", **(files or {})})
    # The fixtures' test commands fail on the base on purpose, so only the base-gate tests gate.
    build = (build or BuildConfig()).model_copy(update={"allow_failing_base": not gate_base})
    cfg = Config(build=build, budget=budget or BudgetConfig())
    if escalation is not None:
        stronger = ModelConfig(provider="anthropic", model="claude-opus-5-5")
        cfg = cfg.model_copy(
            update={"models": cfg.models.model_copy(update={"escalation": stronger})}
        )
    skills = load_skills(repo, SkillsConfig(), "build", lambda *_: b"", None)
    spec = ApprovedSpec(
        human(1, T0), tasks, "0" * 64, "The spec text.", tuple(evidence), tuple(pages)
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    def locked(_slot: int) -> Sandbox:
        return lock(Sandbox(None, 60, 20_000, {}), repo)

    return BuildSetup(
        cfg,
        spec,
        git,
        sandboxes or locked,
        Ledger({}),
        lambda: workers,
        lambda: reviewer,
        skills,
        skills,
        RepoMap("", None, 0),
        "specster/issue-7",
        git.head(),
        scratch,
        0.0,
        cfg.persona,
        time_left,
        CONFIG_PATH,
        (lambda: escalation) if escalation is not None else None,
        install_browser,
        install_mise,
    )


def subjects(git: Git, base: str) -> list[str]:
    return git.run("log", "--format=%s", "--reverse", f"{base}..specster/issue-7").split("\n")[:-1]


def test_a_level_runs_in_parallel_worktrees_and_commits_once_per_task(tmp_path: Path) -> None:
    book = ScriptBook(
        {
            'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]],
            'id="b"': [[write("util.py", "B = 1\n"), done("feat(b): set B")]],
        },
        barrier=threading.Barrier(2),
    )
    reviewer = ScriptedModel(
        [
            verdict(
                "approve",
                {"task_id": "a", "file": "app.py", "severity": "minor", "description": "naming"},
            )
        ]
    )
    s = setup(tmp_path, [task("a", "app.py"), task("b", "util.py")], book, reviewer)
    report = run_build(s)
    assert report.status == "approved" and report.parallel_used == 2
    assert subjects(s.git, s.base) == ["feat(a): set A", "feat(b): set B"]
    assert [f.description for f in report.minor] == ["naming"] and report.final_tests is None
    assert "No tests were run" in reviewer.system and "+A = 1" in reviewer.user_text
    assert set(s.ledger.roles()) == {"worker", "reviewer"}


def test_a_level_starts_from_the_previous_level_and_a_failure_skips_dependents(
    tmp_path: Path,
) -> None:
    read = [ToolCall("r", "read_file", {"path": "app.py"})]
    book = ScriptBook(
        {
            'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]],
            'id="b"': [[read, "no", "still no"]],
            'id="c"': [[done("feat(c): nothing")]],
        }
    )
    tasks = [task("a", "app.py"), task("b", "util.py", ["a"]), task("c", "other.py", ["b"])]
    report = run_build(setup(tmp_path, tasks, book, ScriptedModel([])))
    assert "1: A = 1" in book.sessions['id="b"'][0].received[1][0].content
    assert report.status == "failed" and report.review is None
    assert [r.status for r in report.tasks] == ["done", "failed", "skipped"]
    assert report.tasks[2].reason == "depends on b, which did not finish"


def test_a_failed_task_keeps_its_last_test_run_for_the_comment(tmp_path: Path) -> None:
    fail = [sys.executable, "-c", "raise SystemExit(3)"]
    book = ScriptBook({'id="a"': [[done("feat(a): set A"), done("feat(a): set A")]]})
    build = BuildConfig(test_command=fail, max_turns_per_task=2)
    report = run_build(setup(tmp_path, [task("a", "app.py")], book, ScriptedModel([]), build))
    last = report.tasks[0].last_tests
    assert report.tasks[0].status == "failed" and last is not None and last.exit_code == 3


FAKE_MISE = """\
import os, pathlib, shutil, sys
pathlib.Path(sys.argv[0]).with_name("calls").open("a").write(sys.argv[1] + "\\n")
data = pathlib.Path(os.environ["MISE_DATA_DIR"])
bin_dir = data / "installs" / "faketool" / "1" / "bin"
if sys.argv[1] == "install":
    if "broken" in pathlib.Path(os.environ["MISE_GLOBAL_CONFIG_FILE"]).read_text():
        sys.exit("mise ERROR no such tool: broken")
    bin_dir.mkdir(parents=True)
    tool = bin_dir / "faketool"
    tool.write_text("#!/bin/sh\\nexit 0\\n")
    tool.chmod(0o755)
    shutil.copy(os.environ["MISE_GLOBAL_CONFIG_FILE"], pathlib.Path(sys.argv[0]).with_name("asked"))
else:
    print("mise WARN a newer mise is available")
    print(bin_dir)
    print("/etc")
"""


def fake_mise(tmp_path: Path) -> Path:
    mise = tmp_path / "mise"
    mise.write_text(f"#!{sys.executable}\n{FAKE_MISE}")
    mise.chmod(0o755)
    return mise


def provides(binary: Path) -> MiseInstaller:
    return lambda _timeout_s: binary


def test_declared_toolchains_are_installed_once_and_put_on_every_command_path(
    tmp_path: Path,
) -> None:
    mise = fake_mise(tmp_path)
    fake_asked = mise.with_name("asked")
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    build = BuildConfig(test_command=["faketool"], tools={"node": "22"})
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        ScriptedModel([verdict("approve")]),
        build,
        install_mise=provides(mise),
    )
    report = run_build(s)
    assert report.status == "approved" and report.final_tests is not None
    assert report.final_tests.ok
    assert fake_asked.read_text() == '[tools]\nnode = "22"\n'
    assert not (s.scratch / "tools").exists()


def test_a_version_file_in_the_repo_is_enough_to_install_its_toolchain(tmp_path: Path) -> None:
    mise = fake_mise(tmp_path)
    calls = mise.with_name("calls")
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        ScriptedModel([verdict("approve")]),
        BuildConfig(test_command=["faketool"]),
        files={".nvmrc": "22\n"},
        install_mise=provides(mise),
    )
    assert run_build(s).status == "approved" and calls.read_text() == "install\nbin-paths\n"


def test_a_repo_that_declares_no_toolchain_never_installs_or_runs_mise(tmp_path: Path) -> None:
    calls = fake_mise(tmp_path).with_name("calls")
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    build = BuildConfig(test_command=PASS)
    s = setup(tmp_path, [task("a", "app.py")], book, ScriptedModel([verdict("approve")]), build)
    assert run_build(s).status == "approved" and not calls.exists()


def test_toolchains_that_fail_to_install_stop_the_build_with_mise_output(tmp_path: Path) -> None:
    mise = fake_mise(tmp_path)
    book = ScriptBook({'id="a"': [[done("feat(a): set A")]]})
    build = BuildConfig(test_command=PASS, tools={"broken": "1"})
    s = setup(
        tmp_path, [task("a", "app.py")], book, ScriptedModel([]), build, install_mise=provides(mise)
    )
    report = run_build(s)
    assert report.status == "failed" and report.reason == "the toolchains could not be installed"
    assert report.final_tests is not None and "no such tool: broken" in report.final_tests.output
    assert book.sessions == {}


def test_no_build_time_left_skips_the_toolchains_without_installing(tmp_path: Path) -> None:
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    build = BuildConfig(test_command=PASS, tools={"node": "22"})
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        ScriptedModel([verdict("approve")]),
        build,
        time_left=lambda: 0.0,
    )
    report = run_build(s)
    assert (
        "toolchains are declared, but mise could not be installed: no build time is left"
    ) in report.warnings


def test_a_mise_that_cannot_be_installed_is_a_warning_and_skips_the_toolchains(
    tmp_path: Path,
) -> None:
    asked: list[float] = []

    def failing(timeout_s: float) -> Path | str:
        asked.append(timeout_s)
        return "the download failed: ReadTimeout: slow"

    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    build = BuildConfig(test_command=PASS, tools={"node": "22"})
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        ScriptedModel([verdict("approve")]),
        build,
        install_mise=failing,
        time_left=lambda: 30.0,
    )
    report = run_build(s)
    assert report.status == "approved"
    assert asked == [30.0]
    assert (
        "toolchains are declared, but mise could not be installed: "
        "the download failed: ReadTimeout: slow"
    ) in report.warnings


@dataclass
class Chowns:
    calls: list[tuple[Path, int, int, bool]] = field(default_factory=list)

    def __call__(self, path: Path, uid: int, gid: int, *, follow_symlinks: bool = True) -> None:
        self.calls.append((Path(path), uid, gid, follow_symlinks))


@pytest.fixture
def chowns(monkeypatch: pytest.MonkeyPatch) -> Chowns:
    recorded = Chowns()
    monkeypatch.setattr(os, "chown", recorded)
    return recorded


def test_frozen_toolchains_belong_to_root_with_no_setuid_bit(
    tmp_path: Path, chowns: Chowns
) -> None:
    root = tmp_path / "tools"
    (root / "bin").mkdir(parents=True)
    (root / "bin").chmod(0o2775)
    tool = root / "bin" / "tool"
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o6777)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "inner").write_text("x")
    outside.chmod(0o777)
    (root / "out").symlink_to(outside)
    (root / "dangling").symlink_to(tmp_path / "nowhere")
    _freeze(root)
    entries = [root, root / "bin", tool, root / "out", root / "dangling"]
    assert set(chowns.calls) == {(p, 0, 0, False) for p in entries}
    assert stat.S_IMODE(tool.stat().st_mode) == 0o755
    assert stat.S_IMODE((root / "bin").stat().st_mode) == 0o755
    assert stat.S_IMODE(outside.stat().st_mode) == 0o777


def test_a_red_base_stops_the_build_before_any_worker_is_paid(tmp_path: Path) -> None:
    fail = [sys.executable, "-c", "raise SystemExit(4)"]
    book = ScriptBook({'id="a"': [[done("feat(a): set A")]]})
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        ScriptedModel([]),
        BuildConfig(test_command=fail),
        gate_base=True,
    )
    report = run_build(s)
    assert report.status == "failed" and "the tests fail on the base commit" in report.reason
    assert "build.allow_failing_base: true" in report.reason
    assert report.final_tests is not None and report.final_tests.exit_code == 4
    assert book.sessions == {} and s.ledger.turns() == 0 and report.test_runs == 1


def test_a_green_base_is_checked_once_and_the_build_goes_on(tmp_path: Path) -> None:
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    reviewer = ScriptedModel([verdict("approve")])
    build = BuildConfig(test_command=PASS)
    report = run_build(
        setup(tmp_path, [task("a", "app.py")], book, reviewer, build, gate_base=True)
    )
    assert report.status == "approved" and report.test_runs == 3


def never_submits() -> list[list[ToolCall] | str]:
    return ["thinking", "still thinking"]


def test_a_failed_task_gets_one_more_try_with_the_escalation_model(tmp_path: Path) -> None:
    book = ScriptBook({'id="a"': [never_submits()]})
    stronger = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        ScriptedModel([verdict("approve")]),
        escalation=stronger,
    )
    report = run_build(s)
    assert report.status == "approved" and report.tasks[0].escalated_to == "claude-opus-5-5"
    assert set(s.ledger.roles()) == {"worker", "worker-escalated", "reviewer"}
    assert subjects(s.git, s.base) == ["feat(a): set A"]


def test_a_task_that_fails_with_both_models_stays_failed(tmp_path: Path) -> None:
    book = ScriptBook({'id="a"': [never_submits()]})
    stronger = ScriptBook({'id="a"': [never_submits()]})
    s = setup(tmp_path, [task("a", "app.py")], book, ScriptedModel([]), escalation=stronger)
    report = run_build(s)
    assert report.status == "failed" and report.tasks[0].status == "failed"
    assert report.tasks[0].escalated_to == "claude-opus-5-5"
    assert len(stronger.sessions['id="a"']) == 1


def test_without_an_escalation_model_a_failed_task_is_not_retried(tmp_path: Path) -> None:
    book = ScriptBook({'id="a"': [never_submits()]})
    report = run_build(setup(tmp_path, [task("a", "app.py")], book, ScriptedModel([])))
    assert report.status == "failed" and report.tasks[0].escalated_to is None
    assert len(book.sessions['id="a"']) == 1


def test_a_spent_build_budget_skips_the_escalation_and_says_so(tmp_path: Path) -> None:
    book = ScriptBook({'id="a"': [never_submits()]})
    stronger = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    # The second turn still starts under the cap; billing it spends the budget.
    budget = BudgetConfig(max_usd_per_build=1.5 * TURN_USD)
    s = setup(
        tmp_path, [task("a", "app.py")], book, ScriptedModel([]), budget=budget, escalation=stronger
    )
    report = run_build(s)
    assert report.tasks[0].escalated_to is None and "a" not in stronger.sessions
    assert any(w.startswith("a was not escalated: ") for w in report.warnings)


def test_a_task_blocked_again_after_a_correction_round_is_escalated(tmp_path: Path) -> None:
    bad = {"task_id": "a", "file": "app.py", "severity": "important", "description": "A must be 3"}
    book = ScriptBook(
        {
            'id="a"': [
                [write("app.py", "A = 1\n"), done("feat(a): set A")],
                [write("app.py", "A = 2\n"), done("fix(a): set A to 2")],
            ]
        }
    )
    stronger = ScriptBook({'id="a"': [[write("app.py", "A = 3\n"), done("fix(a): set A to 3")]]})
    reviewer = ScriptedModel([verdict("changes", bad), verdict("changes", bad), verdict("approve")])
    s = setup(tmp_path, [task("a", "app.py")], book, reviewer, escalation=stronger)
    report = run_build(s)
    assert report.status == "approved" and report.review_rounds == 2
    assert subjects(s.git, s.base) == ["feat(a): set A", "fix(a): set A to 2", "fix(a): set A to 3"]
    assert report.tasks[0].escalated_to == "claude-opus-5-5"


def test_blocking_findings_go_back_to_their_task_for_a_correction_round(tmp_path: Path) -> None:
    bad = {"task_id": "a", "file": "app.py", "severity": "important", "description": "A must be 2"}
    book = ScriptBook(
        {
            'id="a"': [
                [write("app.py", "A = 1\n"), done("feat(a): set A")],
                [write("app.py", "A = 2\n"), done("fix(a): set A to 2")],
            ]
        }
    )
    reviewer = ScriptedModel([verdict("changes", bad), verdict("approve")])
    s = setup(tmp_path, [task("a", "app.py")], book, reviewer)
    report = run_build(s)
    assert "A must be 2" in book.sessions['id="a"'][1].user_text
    assert report.status == "approved" and report.review_rounds == 1
    assert subjects(s.git, s.base) == ["feat(a): set A", "fix(a): set A to 2"]


def test_no_approval_after_the_last_round_leaves_the_findings_pending(tmp_path: Path) -> None:
    bad = {"task_id": "a", "file": "app.py", "severity": "critical", "description": "wrong"}
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    report = run_build(
        setup(
            tmp_path,
            [task("a", "app.py")],
            book,
            ScriptedModel([verdict("changes", bad)]),
            build=BuildConfig(max_review_rounds=0),
        )
    )
    assert report.status == "not_approved" and [f.description for f in report.pending] == ["wrong"]
    assert report.reason == "1 blocking finding left after 0 correction rounds"


def test_the_last_round_names_one_correction_round_in_the_singular(tmp_path: Path) -> None:
    bad = {"task_id": "a", "file": "app.py", "severity": "critical", "description": "wrong"}
    worse = bad | {"description": "worse"}
    book = ScriptBook(
        {
            'id="a"': [
                [write("app.py", "A = 1\n"), done("feat(a): set A")],
                [write("app.py", "A = 2\n"), done("fix(a): set A to 2")],
            ]
        }
    )
    reviewer = ScriptedModel([verdict("changes", bad), verdict("changes", bad, worse)])
    s = setup(
        tmp_path, [task("a", "app.py")], book, reviewer, build=BuildConfig(max_review_rounds=1)
    )
    report = run_build(s)
    assert report.reason == "2 blocking findings left after 1 correction round"
    exports = [a for a in s.git.argv_log if "checkout-index" in a]
    assert exports and all(not x.startswith("--work-tree") for a in exports for x in a)


def test_the_build_budget_stops_between_tasks(tmp_path: Path) -> None:
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    tasks = [task("a", "app.py"), task("b", "util.py", ["a"])]
    report = run_build(
        setup(
            tmp_path,
            tasks,
            book,
            ScriptedModel([]),
            budget=BudgetConfig(max_usd_per_build=1.5 * TURN_USD),
        )
    )
    assert report.status == "budget_exhausted" and report.commits == 1
    assert (
        report.tasks[1].status == "not_started" and "build budget spent" in report.tasks[1].reason
    )


def test_final_tests_run_on_the_integrated_branch(tmp_path: Path) -> None:
    book = ScriptBook(
        {
            'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]],
            'id="b"': [[write("util.py", "B = 1\n"), done("feat(b): set B")]],
        }
    )
    reviewer = ScriptedModel([verdict("approve")])
    report = run_build(
        setup(
            tmp_path,
            [task("a", "app.py"), task("b", "util.py")],
            book,
            reviewer,
            build=BuildConfig(test_command=PASS),
        )
    )
    assert report.final_tests is not None and report.final_tests.ok and report.test_runs == 3
    assert "exit 0" in reviewer.user_text


def test_applying_onto_a_file_that_moved_is_a_specster_bug(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("changed\n")
    with pytest.raises(BuildConflict, match=r"app\.py"):
        apply_changes(tmp_path, {"app.py": "A = 1\n"}, {"app.py": b"A = 0\n"})


def test_applying_writes_every_change_and_creates_new_files(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("A = 0\n")
    changes = {"pkg/new.py": "N = 1\n", "app.py": "A = 1\n"}
    paths = apply_changes(tmp_path, changes, {"app.py": b"A = 0\n", "pkg/new.py": None})
    assert paths == ["app.py", "pkg/new.py"]
    assert (tmp_path / "app.py").read_text() == "A = 1\n"
    assert (tmp_path / "pkg" / "new.py").read_text() == "N = 1\n"
    with pytest.raises(BuildConflict, match=r"new\.py"):
        apply_changes(tmp_path, {"pkg/new.py": "N = 2\n"}, {"pkg/new.py": None})


def test_applying_never_follows_a_symlink_in_the_integration_tree(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "pkg").symlink_to(outside)
    with pytest.raises(BuildConflict, match="symlink"):
        apply_changes(tree, {"pkg/x.py": "X = 1\n"}, {"pkg/x.py": None})
    assert not (outside / "x.py").exists()


def test_the_budget_stop_names_the_cap_that_was_reached() -> None:
    ledger = Ledger({})
    assert budget_stop(ledger, BudgetConfig(), 0.0) is None
    ledger.add("worker", ModelConfig(model="claude-sonnet-5"), Usage(1_000_000, 0, 0, 0), 1)
    assert budget_stop(ledger, BudgetConfig(max_usd_per_build=2.0), 0.0) == (
        "build budget spent: $2.00 of $2.00"
    )
    assert budget_stop(ledger, BudgetConfig(max_usd_per_issue=3.0), 1.5) == (
        "issue budget spent: $3.50 of $3.00"
    )
    assert budget_stop(ledger, BudgetConfig(max_usd_per_issue=3.0), 1.0) == (
        "issue budget spent: $3.00 of $3.00"
    )
    assert budget_stop(ledger, BudgetConfig(max_usd_per_issue=3.0), 0.5) is None
    assert (
        budget_stop(ledger, BudgetConfig(max_usd_per_build=None, max_usd_per_issue=None), 9) is None
    )


def test_a_test_run_cannot_change_the_originals_the_changes_are_checked_against(
    tmp_path: Path,
) -> None:
    clobber = [sys.executable, "-c", "open('app.py', 'w').write('A = 9\\n')"]
    run_tests = [ToolCall("t", "run_tests", {})]
    book = ScriptBook(
        {'id="a"': [[run_tests, write("app.py", "A = 1\n") + done("feat(a): set A")]]}
    )
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        ScriptedModel([verdict("approve")]),
        build=BuildConfig(test_command=clobber),
    )
    report = run_build(s)
    assert report.status == "approved" and report.commits == 1
    assert s.git.run("show", "specster/issue-7:app.py") == "A = 1\n"


def test_each_worker_tree_is_a_fresh_repo_in_an_enclosure_and_is_removed_after(
    tmp_path: Path,
) -> None:
    check = [
        sys.executable,
        "-c",
        (
            "import os, subprocess\n"
            "assert os.path.isdir('.git'), 'not a repo of its own'\n"
            "assert os.stat('..').st_mode & 0o777 == 0o750, oct(os.stat('..').st_mode)\n"
            "git = lambda *a: subprocess.run(['git', *a], capture_output=True, text=True).stdout\n"
            "assert git('remote') == '', git('remote')\n"
            "assert len(git('log', '--format=%H').split()) == 1\n"
            "assert git('status', '--porcelain') == '', git('status', '--porcelain')\n"
        ),
    ]
    book = ScriptBook({'id="a"': [[done("feat(a): nothing yet")]]})
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        ScriptedModel([]),
        build=BuildConfig(test_command=check),
    )
    report = run_build(s)
    assert report.tasks[0].status == "done", report.tasks[0].reason
    assert report.warnings == ["a changed no files"] and report.status == "failed"
    assert list(s.scratch.iterdir()) == []
    assert s.git.run("worktree", "list", "--porcelain").count("worktree ") == 1


class SlotSandbox(Sandbox):
    """Records which slot each run used and whether two runs ever shared a slot at once."""

    def __init__(self, slot: int, repo: Path, log: "SlotLog", output_max: int = 20_000) -> None:
        super().__init__(None, 60, output_max, {})
        self.slot, self.log = slot, log
        lock(self, repo)

    def hand_over(self, tree: Path, keep_root: Sequence[str] = ()) -> None:
        self.log.handed.append(tree)
        super().hand_over(tree, keep_root)

    def new_home(self, parent: Path, name: str) -> Path:
        self.log.homes.append((parent, name))
        return super().new_home(parent, name)

    def run(
        self, argv: Sequence[str], cwd: Path, home: Path, label: str, reap: bool = True
    ) -> RunResult:
        with self.log.lock:
            self.log.active[self.slot] = self.log.active.get(self.slot, 0) + 1
            self.log.shared |= self.log.active[self.slot] > 1
            self.log.runs.append((self.slot, label))
            self.log.ran.append((list(argv), cwd, home, label))
        try:
            return super().run(argv, cwd, home, label, reap)
        finally:
            with self.log.lock:
                self.log.active[self.slot] -= 1


class SlotLog:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.active: dict[int, int] = {}
        self.runs: list[tuple[int, str]] = []
        self.ran: list[tuple[list[str], Path, Path, str]] = []
        self.handed: list[Path] = []
        self.homes: list[tuple[Path, str]] = []
        self.shared = False
        self.made: list[int] = []

    def sandboxes(self, repo: Path, output_max: int = 20_000) -> Callable[[int], Sandbox]:
        def make(slot: int) -> Sandbox:
            self.made.append(slot)
            return SlotSandbox(slot, repo, self, output_max)

        return make


def test_workers_and_final_tests_each_hold_a_sandbox_slot_of_their_own(tmp_path: Path) -> None:
    book = ScriptBook(
        {
            'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]],
            'id="b"': [[write("util.py", "B = 1\n"), done("feat(b): set B")]],
        },
        barrier=threading.Barrier(2),
    )
    log = SlotLog()
    slow = [sys.executable, "-c", "import time; time.sleep(0.2)"]

    def make(slot: int) -> Sandbox:
        log.made.append(slot)
        return SlotSandbox(slot, tmp_path / "repo", log)

    s = setup(
        tmp_path,
        [task("a", "app.py"), task("b", "util.py")],
        book,
        ScriptedModel([verdict("approve")]),
        build=BuildConfig(test_command=slow),
        sandboxes=make,
    )
    report = run_build(s)
    assert report.status == "approved" and report.parallel_used == 2 and not log.shared
    workers = {slot for slot, label in log.runs if label.startswith("tests ") and slot != 0}
    assert workers == {1, 2} and sorted(set(log.made)) == [0, 1, 2]
    assert [slot for slot, label in log.runs if label == "tests final"] == [0]


def test_a_sandbox_error_in_a_worker_is_fatal_for_the_build(tmp_path: Path) -> None:
    book = ScriptBook({'id="a"': [[done("feat(a): set A")]]})
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        ScriptedModel([]),
        build=BuildConfig(test_command=PASS),
        sandboxes=lambda _slot: Sandbox(None, 60, 20_000, {}),
    )
    with pytest.raises(SandboxError, match="lock_down"):
        run_build(s)
    assert list(s.scratch.iterdir()) == []


def test_a_sandbox_error_in_the_final_tests_is_fatal_for_the_build(tmp_path: Path) -> None:
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})

    def make(slot: int) -> Sandbox:
        sb = Sandbox(None, 60, 20_000, {})
        return sb if slot == 0 else lock(sb, tmp_path / "repo")

    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        ScriptedModel([verdict("approve")]),
        build=BuildConfig(test_command=PASS),
        sandboxes=make,
    )
    with pytest.raises(SandboxError, match="lock_down"):
        run_build(s)


def test_the_reviewer_gets_a_nonce_no_worker_ever_saw(tmp_path: Path) -> None:
    bad = {"task_id": "a", "file": "app.py", "severity": "important", "description": "A must be 2"}
    book = ScriptBook(
        {
            'id="a"': [
                [write("app.py", "A = 1\n"), done("feat(a): set A")],
                [write("app.py", "A = 2\n"), done("fix(a): set A to 2")],
            ],
            'id="b"': [[write("util.py", "B = 1\n"), done("feat(b): set B")]],
        }
    )
    reviewer = ScriptBook({"<diff-": [[verdict("changes", bad)], [verdict("approve")]]})
    report = run_build(setup(tmp_path, [task("a", "app.py"), task("b", "util.py")], book, reviewer))
    assert report.status == "approved"
    workers = [m.user_text for sessions in book.sessions.values() for m in sessions]
    reviews = [m.user_text for m in reviewer.sessions["<diff-"]]
    task_nonces = [re.findall(r"<task-([0-9a-f]{16}) ", u)[0] for u in workers]
    review_nonces = [re.findall(r"<diff-([0-9a-f]{16})>", u)[0] for u in reviews]
    assert len(task_nonces) == 3 and len(review_nonces) == 2
    assert len(set(task_nonces + review_nonces)) == 5


def test_a_diff_over_the_cap_is_cut_and_reported(tmp_path: Path) -> None:
    big = "".join(f"LINE_{i} = {i}\n" for i in range(12_000))
    book = ScriptBook({'id="a"': [[write("app.py", big), done("feat(a): grow A")]]})
    reviewer = ScriptedModel([verdict("approve")])
    s = setup(tmp_path, [task("a", "app.py")], book, reviewer)
    report = run_build(s)
    total = len(s.git.diff(s.base, "specster/issue-7"))
    note = f"diff cut to the first 150,000 of {total:,} characters"
    assert total > 150_000 and report.truncations == [note] and note in reviewer.user_text


def test_applying_refuses_a_git_path_component(tmp_path: Path) -> None:
    with pytest.raises(BuildConflict) as refused:
        apply_changes(tmp_path, {"sub/.GIT": "gitdir: /x\n"}, {"sub/.GIT": None})
    assert str(refused.value) == "sub/.GIT: a .git path component"
    assert not (tmp_path / "sub").exists()


def test_a_path_the_commit_dropped_is_a_conflict_never_a_silent_loss(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "A = 0\n"})
    other = make_repo(tmp_path / "other", {"o.py": "O = 0\n"})
    (git.repo / "sub").mkdir()
    (git.repo / "sub" / ".git").write_text(f"gitdir: {other.repo / '.git'}\n")
    changes = {"app.py": "A = 1\n", "sub/x.py": "X = 1\n", "sub/y.py": "Y = 1\n"}
    originals = {"app.py": b"A = 0\n", "sub/x.py": None, "sub/y.py": None}
    with pytest.raises(BuildConflict) as dropped:
        commit_changes(git, git.repo, changes, originals, "feat: x")
    assert str(dropped.value) == "commit dropped paths: sub/x.py, sub/y.py"


def test_an_unchanged_rewrite_is_not_a_dropped_path(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "A = 0\n", "util.py": "B = 0\n"})
    changes = {"app.py": "A = 1\n", "util.py": "B = 0\n"}
    sha = commit_changes(
        git, git.repo, changes, {"app.py": b"A = 0\n", "util.py": b"B = 0\n"}, "feat: a"
    )
    assert sha is not None and git.run("show", "--name-only", "--format=", sha) == "app.py\n"
    same = {"app.py": "A = 1\n"}
    assert commit_changes(git, git.repo, same, {"app.py": b"A = 1\n"}, "feat: b") is None


def test_a_fatal_error_stops_the_queued_workers_of_the_level(tmp_path: Path) -> None:
    book = ScriptBook({f'id="{t}"': [[done(f"feat({t}): x")]] for t in "abc"})
    tasks = [task("a", "app.py"), task("b", "util.py"), task("c", "other.py")]
    s = setup(
        tmp_path,
        tasks,
        book,
        ScriptedModel([]),
        build=BuildConfig(test_command=PASS, max_parallel=1),
        sandboxes=lambda _slot: Sandbox(None, 60, 20_000, {}),
    )
    with pytest.raises(SandboxError, match="lock_down"):
        run_build(s)
    assert list(book.sessions) == ['id="a"']


def test_a_failure_right_after_taking_a_slot_gives_it_back_and_stops_the_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    book = ScriptBook({f'id="{t}"': [[done(f"feat({t}): x")]] for t in "abc"})
    tasks = [task("a", "app.py"), task("b", "util.py"), task("c", "other.py")]
    s = setup(tmp_path, tasks, book, ScriptedModel([]), build=BuildConfig(max_parallel=1))

    def broken(*_: object) -> NoReturn:
        raise RuntimeError("no role")

    monkeypatch.setattr(_Build, "_worker_role", broken)
    with pytest.raises(RuntimeError) as failed:
        run_build(s)
    assert str(failed.value) == "no role" and book.sessions == {}


class Fatal(BaseException):
    pass


def test_a_fatal_error_stops_a_running_worker_before_its_next_paid_turn(tmp_path: Path) -> None:
    reading, failing = threading.Event(), threading.Event()

    class FailsOnceOtherStarted(ScriptedModel):
        def send(self, results: Sequence[ToolResult] = (), user_text: str | None = None) -> Turn:
            reading.wait(5)
            failing.set()
            raise Fatal("the worker's machine went away")

    class KeepsReading(ScriptedModel):
        def send(self, results: Sequence[ToolResult] = (), user_text: str | None = None) -> Turn:
            if not self.received:
                reading.set()
                failing.wait(5)
                time.sleep(0.2)
            return super().send(results, user_text)

    read = [ToolCall("r", "read_file", {"path": "util.py"})]
    reader = KeepsReading([read] * 8)

    class Book(ScriptBook):
        def start(self, system: str, context: str, user: str, tools: Sequence[ToolSpec]) -> Any:
            model = FailsOnceOtherStarted([]) if 'id="a"' in user else reader
            model.start(system, context, user, tools)
            return model

    tasks = [task("a", "app.py"), task("b", "util.py")]
    s = setup(tmp_path, tasks, Book({}), ScriptedModel([]), build=BuildConfig(max_parallel=2))
    with pytest.raises(Fatal):
        run_build(s)
    assert len(reader.received) == 1 and reader.script


def test_a_failing_worktree_drop_never_masks_the_build_or_its_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(_path: Path) -> None:
        raise GitError("git worktree failed (1): prune broke")

    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    s = setup(tmp_path, [task("a", "app.py")], book, ScriptedModel([verdict("approve")]))
    monkeypatch.setattr(s.git, "drop_worktree", broken)
    assert run_build(s).status == "approved"
    assert "could not drop the integration worktree: git worktree failed" in capsys.readouterr().err
    fatal = setup(
        tmp_path / "b",
        [task("a", "app.py")],
        ScriptBook({'id="a"': [[done("feat(a): set A")]]}),
        ScriptedModel([]),
        build=BuildConfig(test_command=PASS),
        sandboxes=lambda _slot: Sandbox(None, 60, 20_000, {}),
    )
    monkeypatch.setattr(fatal.git, "drop_worktree", broken)
    with pytest.raises(SandboxError, match="lock_down"):
        run_build(fatal)


class FailsOnWorkerTests(Sandbox):
    def run(
        self, argv: Sequence[str], cwd: Path, home: Path, label: str, reap: bool = True
    ) -> RunResult:
        if label == "tests a":
            raise SandboxError("uid 61001 survived the kill")
        return super().run(argv, cwd, home, label, reap)


def test_a_sandbox_error_mid_task_still_bills_the_worker_turns(tmp_path: Path) -> None:
    run_tests = [ToolCall("t", "run_tests", {})]
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), run_tests]]})
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        ScriptedModel([]),
        build=BuildConfig(test_command=PASS),
        sandboxes=lambda _slot: lock(FailsOnWorkerTests(None, 60, 20_000, {}), tmp_path / "repo"),
    )
    with pytest.raises(SandboxError, match="survived the kill"):
        run_build(s)
    worker = s.ledger.roles()["worker"]
    assert worker.turns == 2 and worker.input_tokens == 200
    assert worker.cost_usd is not None and worker.cost_usd > 0
    assert s.ledger.cost() == s.ledger.known_cost() == worker.cost_usd


def test_a_worker_that_dies_without_its_usage_makes_the_cost_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_args: object) -> object:
        raise RuntimeError("boom")

    monkeypatch.setattr("specster.build.run_worker", boom)
    s = setup(tmp_path, [task("a", "app.py")], ScriptBook({}), ScriptedModel([]))
    with pytest.raises(RuntimeError, match="boom"):
        run_build(s)
    assert s.ledger.cost() is None and "worker" in s.ledger.roles()


def test_a_reviewer_that_fails_is_still_billed(tmp_path: Path) -> None:
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    s = setup(tmp_path, [task("a", "app.py")], book, ScriptedModel(["no", "still no"]))
    report = run_build(s)
    assert report.status == "failed" and report.reason.startswith("reviewer:")
    assert s.ledger.roles()["reviewer"].turns == 2


def test_two_parallel_workers_stop_within_one_turn_of_the_cap(tmp_path: Path) -> None:
    book = ScriptBook(
        {'id="a"': [reads("app.py", 10)], 'id="b"': [reads("util.py", 10)]},
        barrier=threading.Barrier(2),
    )
    stronger = ScriptedModel([])
    cap = 3.5 * TURN_USD
    s = setup(
        tmp_path,
        [task("a", "app.py"), task("b", "util.py")],
        book,
        ScriptedModel([]),
        build=BuildConfig(max_parallel=2),
        budget=BudgetConfig(max_usd_per_build=cap),
        escalation=stronger,
    )
    report = run_build(s)
    assert report.status == "budget_exhausted" and "build budget spent" in report.reason
    assert all(r.status == "failed" and "build budget spent" in r.reason for r in report.tasks)
    assert cap <= s.ledger.known_cost() < cap + 2 * TURN_USD
    assert stronger.sessions_started == 0 and not report.warnings


def test_the_issue_cap_counts_the_running_workers(tmp_path: Path) -> None:
    book = ScriptBook({'id="a"': [reads("app.py", 10)]})
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        ScriptedModel([]),
        budget=BudgetConfig(max_usd_per_issue=1.0),
    )
    report = run_build(replace(s, prior_known_usd=1.0 - 2.5 * TURN_USD))
    assert report.status == "budget_exhausted" and "issue budget spent" in report.reason
    assert report.tasks[0].status == "failed" and s.ledger.turns() == 3


def test_metrics_after_a_budget_cut_sum_the_turns_made(tmp_path: Path) -> None:
    book = ScriptBook({'id="a"': [reads("app.py", 10)]})
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        ScriptedModel([]),
        budget=BudgetConfig(max_usd_per_build=2.5 * TURN_USD),
    )
    assert run_build(s).status == "budget_exhausted"
    worker = s.ledger.roles()["worker"]
    assert (worker.turns, worker.input_tokens, worker.cache_read_tokens) == (3, 300, 150)
    assert worker.output_tokens == 60 and s.ledger.cost() == s.ledger.known_cost()
    assert worker.cost_usd == s.ledger.known_cost() == round(3 * TURN_USD, 6)


def test_a_reviewer_cut_by_the_budget_ends_budget_exhausted(tmp_path: Path) -> None:
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    reviewer = ScriptedModel(reads("app.py", 8))
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        reviewer,
        budget=BudgetConfig(max_usd_per_build=4.5 * TURN_USD),
    )
    report = run_build(s)
    assert report.status == "budget_exhausted" and not report.out_of_time
    assert report.reason.startswith("build budget spent") and report.commits == 1
    assert len(reviewer.received) == 3 and s.ledger.roles()["reviewer"].turns == 3


def test_a_worker_that_dies_closes_its_meter(tmp_path: Path) -> None:
    class DiesOnItsThirdTurn(ScriptedModel):
        def send(self, results: Sequence[ToolResult] = (), user_text: str | None = None) -> Turn:
            if len(self.received) == 2:
                raise Fatal("the worker's machine went away")
            return super().send(results, user_text)

    worker = DiesOnItsThirdTurn(reads("app.py", 5))

    class Book(ScriptBook):
        def start(self, system: str, context: str, user: str, tools: Sequence[ToolSpec]) -> Any:
            worker.start(system, context, user, tools)
            return worker

    s = setup(tmp_path, [task("a", "app.py")], Book({}), ScriptedModel([]))
    with pytest.raises(Fatal):
        run_build(s)
    assert len(worker.received) == 2 and s.ledger.roles()["worker"].turns == 2
    assert s.ledger.known_cost() == s.ledger.cost() == 2 * TURN_USD
    assert budget_stop(s.ledger, BudgetConfig(max_usd_per_build=2 * TURN_USD), 0.0) is not None


def test_a_reviewer_that_dies_mid_review_is_billed_for_its_metered_turns(tmp_path: Path) -> None:
    class DiesOnItsSecondTurn(ScriptedModel):
        def send(self, results: Sequence[ToolResult] = (), user_text: str | None = None) -> Turn:
            if len(self.received) == 1:
                raise Fatal("the reviewer's machine went away")
            return super().send(results, user_text)

    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    s = setup(tmp_path, [task("a", "app.py")], book, DiesOnItsSecondTurn(reads("app.py", 5)))
    with pytest.raises(Fatal):
        run_build(s)
    reviewer = s.ledger.roles()["reviewer"]
    assert reviewer.turns == 1 and reviewer.cost_usd == TURN_USD
    assert s.ledger.known_cost() == s.ledger.cost()


def test_a_worker_subject_that_closes_an_issue_never_reaches_the_commit(tmp_path: Path) -> None:
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("fix(a): fix #3")]]})
    s = setup(tmp_path, [task("a", "app.py")], book, ScriptedModel([verdict("approve")]))
    assert run_build(s).status == "approved"
    assert subjects(s.git, s.base) == ["feat(a): A"]


class Clock:
    """Seconds left before build.max_minutes; a test run of `label` uses them all up."""

    def __init__(self, label: str) -> None:
        self.label, self.left = label, 3600.0

    def time_left(self) -> float:
        return self.left


class LateSandbox(Sandbox):
    def __init__(self, repo: Path, clock: Clock) -> None:
        super().__init__(None, 60, 20_000, {}, time_left=clock.time_left)
        self.clock = clock
        lock(self, repo)

    def run(
        self, argv: Sequence[str], cwd: Path, home: Path, label: str, reap: bool = True
    ) -> RunResult:
        res = super().run(argv, cwd, home, label, reap)
        if label == self.clock.label:
            self.clock.left = 0.0
        return res


def late_setup(
    tmp_path: Path,
    clock: Clock,
    tasks: list[PlanTask],
    book: ScriptBook,
    reviewer: ChatModel | None = None,
) -> BuildSetup:
    repo = tmp_path / "repo"
    return setup(
        tmp_path,
        tasks,
        book,
        reviewer or ScriptedModel([]),
        build=BuildConfig(test_command=PASS, max_minutes=1),
        sandboxes=lambda _slot: LateSandbox(repo, clock),
        time_left=clock.time_left,
    )


def test_the_time_limit_stops_between_tasks_like_the_budget(tmp_path: Path) -> None:
    clock = Clock("tests a")
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    tasks = [task("a", "app.py"), task("b", "util.py", ["a"])]
    report = run_build(late_setup(tmp_path, clock, tasks, book))
    assert report.status == "budget_exhausted" and report.out_of_time and report.commits == 1
    assert report.tasks[1].status == "not_started"
    assert report.tasks[1].reason == "build time limit reached: build.max_minutes is 1"


def test_the_time_limit_stops_a_worker_before_its_next_paid_turn(tmp_path: Path) -> None:
    clock = Clock("tests a")
    run_tests = [ToolCall("t", "run_tests", {})]
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), run_tests, done("feat(a): set A")]]})
    s = late_setup(tmp_path, clock, [task("a", "app.py")], book)
    report = run_build(s)
    assert report.status == "budget_exhausted" and report.out_of_time and report.commits == 0
    assert report.reason == "build time limit reached: build.max_minutes is 1"
    assert "build.max_minutes" in report.tasks[0].reason
    assert s.ledger.turns() == 2


class LateReviewer(ScriptedModel):
    """Reads a file on its first turn, and the build's time runs out while it does."""

    def __init__(self, clock: Clock) -> None:
        super().__init__([[ToolCall("r", "read_file", {"path": "app.py"})], *[verdict("approve")]])
        self.clock = clock

    def send(self, results: Sequence[ToolResult] = (), user_text: str | None = None) -> Turn:
        turn = super().send(results, user_text)
        self.clock.left = 0.0
        return turn


def test_the_time_limit_stops_the_reviewer_before_its_next_paid_turn(tmp_path: Path) -> None:
    clock = Clock("never")
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    reviewer = LateReviewer(clock)
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        reviewer,
        build=BuildConfig(max_minutes=1),
        time_left=clock.time_left,
    )
    report = run_build(s)
    assert report.status == "budget_exhausted" and report.out_of_time and report.commits == 1
    assert report.reason == "build time limit reached: build.max_minutes is 1"
    assert len(reviewer.received) == 1 and s.ledger.roles()["reviewer"].turns == 1


def test_the_time_limit_stops_after_the_final_tests(tmp_path: Path) -> None:
    clock = Clock("tests final")
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    reviewer = ScriptedModel([verdict("approve")])
    report = run_build(late_setup(tmp_path, clock, [task("a", "app.py")], book, reviewer))
    assert report.status == "budget_exhausted" and report.out_of_time and report.commits == 1
    assert report.final_tests is not None and report.review is None
    assert report.reason == "build time limit reached: build.max_minutes is 1"
    assert reviewer.sessions_started == 0


LOCAL = pytest.mark.block_network(allowed_hosts=["127.0.0.1"])
EVIDENCE = [
    EvidenceRequest(name="users", method="GET", path="/users", why="w"),
    EvidenceRequest(name="new", method="GET", path="/new", why="w"),
]
# {start} runs before the server; {routes} maps a path to its JSON answer.
APP = """\
import json, os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
{start}
ROUTES = {routes!r}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        found = self.path in ROUTES
        body = json.dumps(ROUTES[self.path]).encode() if found else b"missing"
        self.send_response(200 if found else 404)
        self.send_header("Content-Type", "application/json" if found else "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


HTTPServer(("127.0.0.1", {port}), Handler).serve_forever()
"""
BASE_ROUTES: dict[str, object] = {"/users": {"users": []}}
HEAD_ROUTES: dict[str, object] = {"/users": {"users": [{"id": 1}]}, "/new": {"ok": True}}


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
    return port


def app(port: int, routes: Mapping[str, object], start: str = "") -> str:
    return APP.format(port=port, routes=dict(routes), start=start)


def preview_for(port: int, serve: list[str] | None = None) -> PreviewConfig:
    return PreviewConfig(
        serve_command=serve or [sys.executable, "app.py"],
        ready_url=f"http://127.0.0.1:{port}/users",
    )


def evidence_setup(
    tmp_path: Path,
    base_app: str,
    head_app: str,
    preview: PreviewConfig | None,
    reviewer: ChatModel | None = None,
    time_left: Callable[[], float] | None = None,
    tools: dict[str, str] | None = None,
    evidence: Sequence[EvidenceRequest] = EVIDENCE,
    pages: Sequence[EvidencePage] = (),
    install_browser: Installer = refuse_install,
    install_mise: MiseInstaller = refuse_mise,
) -> BuildSetup:
    book = ScriptBook({'id="a"': [[write("app.py", head_app), done("feat(a): list users")]]})
    return setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        reviewer or ScriptedModel([verdict("approve")]),
        build=BuildConfig(preview=preview, max_review_rounds=0, tools=tools or {}),
        files={"app.py": base_app},
        evidence=evidence,
        time_left=time_left,
        pages=pages,
        install_browser=install_browser,
        install_mise=install_mise,
    )


@LOCAL
def test_approved_build_collects_evidence(tmp_path: Path) -> None:
    port = free_port()
    s = evidence_setup(tmp_path, app(port, BASE_ROUTES), app(port, HEAD_ROUTES), preview_for(port))
    report = run_build(s)
    assert report.status == "approved"
    ev = report.evidence
    assert ev is not None and not ev.problems
    users, new = ev.items
    assert users.base is not None and users.base.status == 200
    assert users.changed and '"id": 1' in users.diff
    assert new.base is not None and new.base.status == 404
    assert new.head is not None and new.head.status == 200
    assert set(ev.logs) == {"base", "head"}
    assert not [p for p in (tmp_path / "scratch").iterdir() if p.name.startswith("evidence-")]


@LOCAL
def test_base_that_never_gets_ready_still_gives_head_evidence(tmp_path: Path) -> None:
    port = free_port()
    broken = app(port, BASE_ROUTES, start="sys.exit('no database')")
    s = evidence_setup(tmp_path, broken, app(port, HEAD_ROUTES), preview_for(port))
    report = run_build(s)
    assert report.status == "approved"
    ev = report.evidence
    assert ev is not None and [p.side for p in ev.problems] == ["base"]
    assert ev.problems[0].reason == "the server exited before it was ready"
    assert "no database" in ev.problems[0].log_tail
    head = ev.items[0].head
    assert ev.items[0].base is None and head is not None and head.status == 200


@LOCAL
def test_a_failing_seed_command_is_the_sides_problem_with_its_log(tmp_path: Path) -> None:
    port = free_port()
    seed = [
        sys.executable,
        "-c",
        "import os, sys; os.path.exists('app.py') and sys.exit('no seed')",
    ]
    preview = preview_for(port).model_copy(update={"seed_command": seed})
    s = evidence_setup(tmp_path, app(port, BASE_ROUTES), app(port, HEAD_ROUTES), preview)
    ev = run_build(s).evidence
    assert ev is not None
    assert [(p.side, p.reason) for p in ev.problems] == [
        ("base", "seed_command failed (exit 1)"),
        ("head", "seed_command failed (exit 1)"),
    ]
    assert "no seed" in ev.problems[0].log_tail and "no seed" in ev.logs["head"]
    assert all(i.base is None and i.head is None for i in ev.items)


@LOCAL
def test_a_server_that_forks_a_listener_frees_the_port_for_the_head(tmp_path: Path) -> None:
    port = free_port()
    # The listener is a child in the background; the serve command's own shell just waits.
    serve = ["/bin/sh", "-c", f"{sys.executable} app.py & wait"]
    s = evidence_setup(
        tmp_path, app(port, BASE_ROUTES), app(port, HEAD_ROUTES), preview_for(port, serve)
    )
    ev = run_build(s).evidence
    assert ev is not None and not ev.problems
    head = ev.items[1].head
    assert head is not None and head.status == 200


@LOCAL
def test_evidence_never_goes_through_a_proxy_in_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    port = free_port()
    s = evidence_setup(tmp_path, app(port, BASE_ROUTES), app(port, HEAD_ROUTES), preview_for(port))
    ev = run_build(s).evidence
    assert ev is not None and not ev.problems
    users = ev.items[0].base
    assert users is not None and users.status == 200


@LOCAL
def test_a_preview_alone_gets_the_toolchains_installed(tmp_path: Path) -> None:
    mise = fake_mise(tmp_path)
    calls = mise.with_name("calls")
    port = free_port()
    serve = ["/bin/sh", "-c", f"faketool && exec {sys.executable} app.py"]
    s = evidence_setup(
        tmp_path,
        app(port, BASE_ROUTES),
        app(port, HEAD_ROUTES),
        preview_for(port, serve),
        tools={"node": "22"},
        install_mise=provides(mise),
    )
    report = run_build(s)
    assert report.status == "approved" and calls.read_text() == "install\nbin-paths\n"
    assert report.evidence is not None and not report.evidence.problems


@LOCAL
def test_an_unexpected_evidence_error_is_a_warning_with_its_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    port = free_port()
    s = evidence_setup(tmp_path, app(port, BASE_ROUTES), app(port, HEAD_ROUTES), preview_for(port))
    (s.scratch / "evidence-base").mkdir()
    report = run_build(s)
    assert report.status == "approved" and report.evidence is None
    assert any(w.startswith("evidence: FileExistsError") for w in report.warnings)
    err = capsys.readouterr().err
    assert "Traceback (most recent call last)" in err and "FileExistsError" in err


def test_no_preview_means_no_evidence_run(tmp_path: Path) -> None:
    s = evidence_setup(tmp_path, "A = 0\n", "A = 1\n", None)
    report = run_build(s)
    assert report.status == "approved" and report.evidence is None
    assert any("build.preview" in w for w in report.warnings)


def test_not_approved_build_runs_no_evidence(tmp_path: Path) -> None:
    bad = {"task_id": "a", "file": "app.py", "severity": "critical", "description": "wrong"}
    port = free_port()
    s = evidence_setup(
        tmp_path,
        app(port, BASE_ROUTES),
        app(port, HEAD_ROUTES),
        preview_for(port),
        reviewer=ScriptedModel([verdict("changes", bad)]),
    )
    report = run_build(s)
    assert report.status == "not_approved" and report.evidence is None
    assert not any("evidence" in w for w in report.warnings)


class ApproveThenLate(ScriptedModel):
    """Approves, and the build's time runs out while it does."""

    def __init__(self, clock: Clock) -> None:
        super().__init__([verdict("approve")])
        self.clock = clock

    def send(self, results: Sequence[ToolResult] = (), user_text: str | None = None) -> Turn:
        turn = super().send(results, user_text)
        self.clock.left = 0.0
        return turn


def test_a_build_out_of_time_skips_the_evidence_and_says_so(tmp_path: Path) -> None:
    clock = Clock("never")
    port = free_port()
    s = evidence_setup(
        tmp_path,
        app(port, BASE_ROUTES),
        app(port, HEAD_ROUTES),
        preview_for(port),
        reviewer=ApproveThenLate(clock),
        time_left=clock.time_left,
    )
    report = run_build(s)
    assert report.status == "approved" and report.evidence is None
    assert "evidence skipped: the build is out of time" in report.warnings


PAGES = [
    EvidencePage(name="users-page", path="/users", why="w"),
    EvidencePage(name="about", path="/about", why="w"),
]
PAGE_ROUTES: dict[str, object] = {"/about": {"about": "same"}}
# Stands in for Playwright: each PNG carries what the app answered for the page.
FAKE_BROWSER = """\
#!{python}
import json, os, pathlib, sys, urllib.error, urllib.request
flag, script, origin, outdir, pages, max_height, timeout = sys.argv[1:]
with open({calls!r}, "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "env": dict(os.environ)}}) + "\\n")
out = pathlib.Path(outdir)
out.mkdir()
for page in json.loads(pages):
    try:
        body = urllib.request.urlopen(origin + page["path"], timeout=5).read()
    except urllib.error.HTTPError as e:
        body = e.read()
    for viewport in ("desktop", "mobile"):
        png = b"\\x89PNG\\r\\n\\x1a\\n" + viewport.encode() + body
        (out / f"{{page['name']}}.{{viewport}}.png").write_bytes(png)
    print(page["name"], "shot")
"""


class FakeInstaller:
    def __init__(self, tmp_path: Path, answer: str | None = None) -> None:
        root = tmp_path / "fake-browser"
        root.mkdir()
        self.calls = root / "calls"
        python = root / "python"
        python.write_text(FAKE_BROWSER.format(python=sys.executable, calls=str(self.calls)))
        python.chmod(0o755)
        self.env = BrowserEnv(python, root / "browsers")
        self.answer = answer
        self.timeouts: list[float] = []

    def __call__(self, timeout_s: float) -> BrowserEnv | str:
        self.timeouts.append(timeout_s)
        return self.answer if self.answer is not None else self.env

    def runs(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.calls.read_text().splitlines()]


def page_setup(
    tmp_path: Path,
    installer: Installer,
    base_start: str = "",
    time_left: Callable[[], float] | None = None,
    evidence: Sequence[EvidenceRequest] = EVIDENCE,
) -> BuildSetup:
    port = free_port()
    return evidence_setup(
        tmp_path,
        app(port, {**BASE_ROUTES, **PAGE_ROUTES}, start=base_start),
        app(port, {**HEAD_ROUTES, **PAGE_ROUTES}),
        preview_for(port),
        time_left=time_left,
        evidence=evidence,
        pages=PAGES,
        install_browser=installer,
    )


@LOCAL
def test_an_approved_build_shoots_each_page_on_both_sides(tmp_path: Path) -> None:
    installer = FakeInstaller(tmp_path)
    report = run_build(page_setup(tmp_path, installer))
    assert report.status == "approved" and not report.warnings
    ev = report.evidence
    assert ev is not None and not ev.problems and ev.items[0].changed
    users, about = ev.pages
    assert users.changed and not about.changed and users.page == PAGES[0]
    assert all(s.png is not None for item in ev.pages for s in (*item.base, *item.head))
    shots = sorted(name for name in files(ev) if name.endswith(".png"))
    assert len(shots) == 8 and "users-page.base.mobile.png" in shots
    assert files(ev)["browser-head.log"] == b"users-page shot\nabout shot\n"
    assert len(installer.timeouts) == 1 and installer.timeouts[0] == INSTALL_MAX_S
    base, head = installer.runs()
    assert base["argv"][:2] == ["-I", str(SCRIPT)] and base["argv"][-2:] == ["6000", "30"]
    assert json.loads(base["argv"][4]) == [{"name": p.name, "path": p.path} for p in PAGES]
    env = head["env"]
    assert env["PLAYWRIGHT_BROWSERS_PATH"] == str(installer.env.browsers)
    assert set(env) <= {"PATH", "HOME", "LANG", "TMPDIR", "LC_CTYPE", "PLAYWRIGHT_BROWSERS_PATH"}
    assert not [p for p in (tmp_path / "scratch").iterdir() if p.name.startswith("evidence-")]


@LOCAL
def test_pages_alone_are_shot_without_any_request(tmp_path: Path) -> None:
    installer = FakeInstaller(tmp_path)
    ev = run_build(page_setup(tmp_path, installer, evidence=())).evidence
    assert ev is not None and ev.items == () and len(ev.pages) == 2 and ev.pages[0].changed


@LOCAL
@pytest.mark.parametrize(
    "answer",
    [
        "the browser install failed at uv pip install (exit 1): no network",
        "the browser install timed out after 300 s, at playwright install",
    ],
)
def test_a_browser_that_cannot_be_installed_is_a_warning_and_the_json_stays(
    tmp_path: Path, answer: str
) -> None:
    report = run_build(page_setup(tmp_path, FakeInstaller(tmp_path, answer)))
    assert report.status == "approved" and report.warnings == [f"screenshots skipped: {answer}"]
    ev = report.evidence
    assert ev is not None and ev.pages == () and ev.items[0].changed
    assert not any(name.endswith(".png") for name in files(ev))


@LOCAL
def test_pages_alone_without_a_browser_start_no_server(tmp_path: Path) -> None:
    marker = tmp_path / "started"
    start = f"open({str(marker)!r}, 'w').close()"
    setup = page_setup(
        tmp_path, FakeInstaller(tmp_path, "no network"), base_start=start, evidence=()
    )
    report = run_build(setup)
    assert report.warnings == ["screenshots skipped: no network"]
    assert report.evidence is None and not marker.exists()


@LOCAL
def test_an_installer_that_raises_is_a_warning_too(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(timeout_s: float) -> BrowserEnv | str:
        raise OSError(f"disk full after {timeout_s:g} s")

    report = run_build(page_setup(tmp_path, broken))
    assert report.warnings == [
        "screenshots skipped: the browser install failed: OSError: disk full after 300 s"
    ]
    assert report.evidence is not None and report.evidence.items[0].head is not None
    assert "Traceback" in capsys.readouterr().err


@LOCAL
def test_the_install_gets_no_more_than_the_build_has_left(tmp_path: Path) -> None:
    installer = FakeInstaller(tmp_path)
    run_build(page_setup(tmp_path, installer, time_left=lambda: 42.0))
    assert installer.timeouts == [42.0]


@LOCAL
def test_a_base_that_never_gets_ready_has_no_shots_and_the_head_still_does(
    tmp_path: Path,
) -> None:
    installer = FakeInstaller(tmp_path)
    ev = run_build(page_setup(tmp_path, installer, "sys.exit('no database')")).evidence
    assert ev is not None
    users = ev.pages[0]
    assert [s.note for s in users.base] == ["the server exited before it was ready"] * 2
    assert all(s.png is not None for s in users.head) and not users.changed
    assert len(installer.runs()) == 1 and set(ev.browser_logs) == {"head"}


@LOCAL
def test_a_spec_without_pages_installs_no_browser(tmp_path: Path) -> None:
    port = free_port()
    s = evidence_setup(tmp_path, app(port, BASE_ROUTES), app(port, HEAD_ROUTES), preview_for(port))
    report = run_build(s)
    assert report.evidence is not None and report.evidence.pages == ()
    assert not report.warnings


MODEL = ModelConfig(model="claude-sonnet-5")
WORKFLOW = ".github/workflows/ci.yml"
BAD = {"task_id": "a", "file": "app.py", "severity": "important", "description": "A must be 3"}


def test_a_budget_marker_is_read_up_to_the_first_semicolon_of_the_first_marker() -> None:
    assert budget_cut("BudgetSpent: build budget spent: $1.00 of $1.00; 3 turns") == (
        "build budget spent: $1.00 of $1.00"
    )
    assert budget_cut("BudgetSpent: first; BudgetSpent: second") == "first"
    assert budget_cut("AgentError: something else") is None


def run_result(
    output: str = "",
    exit_code: int | None = 0,
    timed_out: bool = False,
    truncation: str | None = None,
) -> RunResult:
    return RunResult(("cmd",), exit_code, output, timed_out, truncation, 0.0)


@pytest.mark.parametrize(
    ("res", "setup_failed", "text"),
    [
        (None, False, "No tests were run: build.test_command is not set."),
        (run_result("out"), False, "exit 0\nout"),
        (run_result("out", 1, timed_out=True), False, "exit 1 (timed out)\nout"),
        (run_result("out", truncation="cut"), False, "exit 0\n[cut]\nout"),
        (
            run_result("out", 1),
            True,
            "The setup command failed, so the tests did not run.\nexit 1\nout",
        ),
    ],
)
def test_the_reviewer_is_told_exactly_how_the_tests_went(
    res: RunResult | None, setup_failed: bool, text: str
) -> None:
    assert _test_text(res, setup_failed) == text


@pytest.mark.parametrize(
    ("attached", "metered", "turns", "known"),
    [
        ((Usage(7, 0, 0, 0), 2), [Usage(100, 50, 0, 20)], 2, True),
        ((Usage(7, 0, 0, 0), 2), None, 2, True),
        (None, [Usage(100, 50, 0, 20), Usage(100, 50, 0, 20)], 2, True),
        (None, [], 0, False),
        (None, None, 0, False),
    ],
    ids=["reported over metered", "reported", "metered", "no turn done", "nothing"],
)
def test_a_loop_that_died_is_billed_for_what_it_reported_else_what_it_metered_else_unknown(
    attached: tuple[Usage, int] | None, metered: list[Usage] | None, turns: int, known: bool
) -> None:
    ledger = Ledger({})
    meter = ledger.meter(MODEL) if metered is not None else None
    for usage in metered or []:
        assert meter is not None
        meter.turn(usage)
    died = RuntimeError("died")
    if attached is not None:
        attach_usage(died, *attached)
    bill_fatal(ledger, "worker", MODEL, died, meter)
    billed = ledger.roles()["worker"]
    expected_in = attached[0].input_tokens if attached else 100 * len(metered or [])
    assert (billed.turns, billed.input_tokens) == (turns, expected_in)
    assert (billed.cost_usd is not None) is known


@pytest.mark.parametrize(
    ("path", "allow", "config_path", "why"),
    [
        (WORKFLOW, "allow_workflows", CONFIG_PATH, "a workflow file, and build.allow_workflow"),
        (".github/specster/config.yml", "allow_config", CONFIG_PATH, "Specster's own config"),
        ("conf/s.yml", "allow_config", "conf/s.yml", "Specster's own configuration"),
    ],
)
def test_workflow_and_config_files_are_applied_and_committed_only_when_allowed(
    tmp_path: Path, path: str, allow: str, config_path: str, why: str
) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "A = 0\n"})
    changes, originals = {path: "x\n"}, {path: None}
    with pytest.raises(BuildConflict) as refused:
        apply_changes(git.repo, changes, originals, config_path=config_path)
    assert str(refused.value).startswith(f"{path}: ") and why in str(refused.value)
    with pytest.raises(BuildConflict, match=re.escape(why)):
        commit_changes(git, git.repo, changes, originals, "feat: x", config_path=config_path)
    switches = {"allow_workflows": False, "allow_config": False, allow: True}
    sha = commit_changes(
        git, git.repo, changes, originals, "feat: x", config_path=config_path, **switches
    )
    assert sha is not None and git.files_in(sha) == {path}


def test_a_change_without_an_original_to_check_against_is_a_conflict(tmp_path: Path) -> None:
    with pytest.raises(BuildConflict) as missing:
        apply_changes(tmp_path, {"app.py": "A = 1\n"}, {})
    assert str(missing.value) == "app.py: changed without an original to check against"


def test_a_file_that_moved_is_reported_with_its_path_and_the_cause(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("changed\n")
    with pytest.raises(BuildConflict) as moved:
        apply_changes(tmp_path, {"app.py": "A = 1\n"}, {"app.py": b"A = 0\n"})
    assert str(moved.value) == "app.py: changed on the branch since the task's tree was made"


def test_a_write_that_is_refused_is_reported_as_the_conflict_itself(tmp_path: Path) -> None:
    huge = "x" * (FILE_MAX_BYTES + 1)
    with pytest.raises(BuildConflict) as refused:
        apply_changes(tmp_path, {"big.txt": huge}, {"big.txt": None})
    assert str(refused.value) == "big.txt: larger than 2 MB"


def test_a_symlink_in_the_tree_is_reported_as_the_conflict_itself(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "pkg").symlink_to(tmp_path)
    with pytest.raises(BuildConflict) as linked:
        apply_changes(tree, {"pkg/x.py": "X = 1\n"}, {"pkg/x.py": None})
    assert str(linked.value) == "pkg/x.py: pkg is a symlink"


def test_nothing_is_committed_when_nothing_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "A = 0\n"})

    def refuse(*_args: object) -> str:
        raise AssertionError("commit_paths was not expected to run")

    monkeypatch.setattr(git, "commit_paths", refuse)
    assert commit_changes(git, git.repo, {}, {}, "feat: nothing") is None


def test_the_commit_is_listed_from_the_tree_it_was_made_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "A = 0\n"})
    listed: list[tuple[str, Path | None]] = []
    real = git.files_in

    def files_in(sha: str, tree: Path | None = None) -> set[str]:
        listed.append((sha, tree))
        return real(sha, tree)

    monkeypatch.setattr(git, "files_in", files_in)
    sha = commit_changes(git, git.repo, {"app.py": "A = 1\n"}, {"app.py": b"A = 0\n"}, "feat: a")
    assert listed == [(sha, git.repo)]


class ToolsBox(Sandbox):
    """A slot with an identity that records what install_tools asks of it and never runs it."""

    def __init__(self, results: Sequence[RunResult] = (), vanish: bool = False) -> None:
        super().__init__(Identity(61001, 61002), 60, 20_000, {})
        self.results, self.vanish = list(results), vanish
        self.handed: list[Path] = []
        self.homes: list[tuple[Path, str]] = []
        self.ran: list[tuple[list[str], Path, Path, str, str, int]] = []
        self.bins: list[str] | None = None

    def hand_over(self, tree: Path, keep_root: Sequence[str] = ()) -> None:
        self.handed.append(tree)

    def new_home(self, parent: Path, name: str) -> Path:
        self.homes.append((parent, name))
        return parent / name

    def run(
        self, argv: Sequence[str], cwd: Path, home: Path, label: str, reap: bool = True
    ) -> RunResult:
        wanted = cwd.parent / "tools.toml"
        mode = stat.S_IMODE(wanted.stat().st_mode)
        self.ran.append((list(argv), cwd, home, label, wanted.read_text(), mode))
        res = self.results.pop(0)
        if self.vanish and not self.results:
            shutil.rmtree(cwd.parent)
        return res

    def use_tools(self, bin_dirs: Sequence[str]) -> None:
        self.bins = list(bin_dirs)


def install_in(
    tmp_path: Path,
    box: ToolsBox,
    others: Sequence[Sandbox] = (),
    tools: dict[str, str] | None = None,
) -> tuple[RunResult | None, list[str], Path]:
    git = make_repo(tmp_path / "repo", {"app.py": "A = 0\n"})
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    truncations: list[str] = []
    out = install_tools(
        git,
        BuildConfig(tools=tools or {"node": "22", "java": "21"}),
        git.head(),
        lambda: box,
        others,
        scratch,
        "Specster",
        truncations,
        [],
        provides(Path("/opt/mise")),
    )
    return out, truncations, scratch


def test_toolchains_are_installed_in_an_enclosure_of_their_own_and_put_on_every_path(
    tmp_path: Path, chowns: Chowns
) -> None:
    scratch = tmp_path / "scratch"
    tools, enclosure = scratch / "tools", scratch / "tools-install"
    listing = f"mise WARN old\n{tools}/installs/node/22/bin\n/etc\nrelative/bin\n"
    box = ToolsBox([run_result(truncation="cut"), run_result(listing, truncation="cut again")])
    other = ToolsBox()
    out, truncations, _ = install_in(tmp_path, box, [other])
    tree, home = enclosure / "tree", enclosure / "home"
    env = [
        f"MISE_DATA_DIR={tools}",
        f"MISE_CACHE_DIR={home}/.cache/mise",
        f"MISE_STATE_DIR={home}/.local/state/mise",
        f"MISE_GLOBAL_CONFIG_FILE={enclosure}/tools.toml",
        f"MISE_TRUSTED_CONFIG_PATHS={tree}",
        "MISE_IDIOMATIC_VERSION_FILE_ENABLE_TOOLS=node,ruby,java,go,bun,deno,erlang,elixir",
        "MISE_DISABLE_BACKENDS=asdf,vfox",
        "MISE_YES=1",
        "MISE_QUIET=1",
    ]
    wanted = '[tools]\nnode = "22"\njava = "21"\n'
    assert out is None and truncations == ["cut", "cut again"]
    assert box.ran == [
        (["/usr/bin/env", *env, "/opt/mise", step], tree, home, f"toolchains {step}", wanted, 0o644)
        for step in ("install", "bin-paths")
    ]
    assert box.handed == [tree] and box.homes == [(enclosure, "home")]
    assert box.bins == other.bins == [f"{tools}/installs/node/22/bin"]
    assert not enclosure.exists() and stat.S_IMODE(tools.stat().st_mode) == 0o755
    assert (tools, 61001, 61002, True) in chowns.calls and (tools, 0, 0, False) in chowns.calls


@pytest.mark.usefixtures("chowns")
def test_toolchains_that_fail_to_install_hand_back_the_failed_run(tmp_path: Path) -> None:
    failed = run_result("no such tool", 1)
    box, other = ToolsBox([failed]), ToolsBox()
    out, _, scratch = install_in(tmp_path, box, [other])
    assert out is failed and box.bins is None and other.bins is None
    assert not (scratch / "tools-install").exists()


@pytest.mark.usefixtures("chowns")
def test_an_enclosure_that_vanished_is_not_an_error_for_the_toolchains(tmp_path: Path) -> None:
    out, _, _ = install_in(tmp_path, ToolsBox([run_result(), run_result()], vanish=True))
    assert out is None


@pytest.mark.parametrize(("left", "asked"), [(0.5, [0.5]), (0.0, [])])
def test_mise_is_installed_while_any_build_time_is_left(
    tmp_path: Path, left: float, asked: list[float]
) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "A = 0\n"})
    requested: list[float] = []

    def install_mise(timeout_s: float) -> Path | str:
        requested.append(timeout_s)
        return "stop here"

    warnings: list[str] = []
    out = install_tools(
        git,
        BuildConfig(tools={"node": "22"}),
        git.head(),
        lambda: ToolsBox(),
        [],
        tmp_path,
        "Specster",
        [],
        warnings,
        install_mise,
        lambda: left,
    )
    assert out is None and requested == asked
    assert warnings == [
        "toolchains are declared, but mise could not be installed: "
        + ("stop here" if asked else "no build time is left")
    ]


def test_an_approved_build_reports_where_it_ran_and_what_it_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    s = setup(tmp_path, [task("a", "app.py")], book, ScriptedModel([verdict("approve")]))
    made: list[tuple[Path, str, str | None]] = []
    add = s.git.add_worktree

    def spy(path: Path, commit: str, branch: str | None = None) -> None:
        made.append((path, commit, branch))
        add(path, commit, branch)

    monkeypatch.setattr(s.git, "add_worktree", spy)
    build = _Build(s)
    report = build.run()
    assert made == [(s.scratch / "branch", s.base, "specster/issue-7")]
    assert report.status == "approved" and report.reason == "" and report.base == s.base
    assert report.review is not None and report.review.verdict == "approve"
    assert report.head == s.git.run("rev-parse", "specster/issue-7").strip()
    assert report.parallel_used == 1 and report.out_of_time is False and build._active == 0


def test_a_spent_budget_before_the_first_task_starts_nothing(tmp_path: Path) -> None:
    book = ScriptBook({'id="a"': [[done("feat(a): set A")]]})
    cap = 0.5 * TURN_USD
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        ScriptedModel([]),
        budget=BudgetConfig(max_usd_per_build=cap),
    )
    s.ledger.add("worker", WORKER, Usage(100, 50, 0, 20), 1)
    report = run_build(s)
    assert report.status == "budget_exhausted" and report.out_of_time is False
    assert report.reason == f"a: build budget spent: ${s.ledger.known_cost():.2f} of ${cap:.2f}"
    assert report.tasks[0].status == "not_started" and book.sessions == {}
    assert report.parallel_used == 0


def test_a_task_that_never_started_reports_an_empty_result(tmp_path: Path) -> None:
    s = setup(tmp_path, [task("a", "app.py")], ScriptBook({}), ScriptedModel([]))
    build = _Build(s)
    build._aborted.set()
    result = build._attempt(task("a", "app.py"), s.base, 0, (), False)
    assert result == WorkerResult(
        "a", "not_started", "the build was aborted", "", "", {}, {}, Usage(), 0, 0, None, []
    )


def test_one_sandbox_is_made_for_each_parallel_slot(tmp_path: Path) -> None:
    log = SlotLog()
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        ScriptedModel([verdict("approve")]),
        build=BuildConfig(max_parallel=3),
        sandboxes=log.sandboxes(tmp_path / "repo"),
    )
    assert run_build(s).status == "approved" and log.made == [1, 2, 3]


def test_a_build_with_a_fraction_of_a_second_left_is_not_out_of_time(tmp_path: Path) -> None:
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        ScriptedModel([verdict("approve")]),
        time_left=lambda: 0.5,
    )
    report = run_build(s)
    assert report.status == "approved" and report.out_of_time is False


@pytest.mark.parametrize(
    ("origin", "plan_text"),
    [("issue", "The approved spec"), ("pull_request", "The review comments on the pull request")],
)
def test_the_prompts_follow_the_skills_the_tests_and_the_origin_of_the_build(
    tmp_path: Path, origin: Literal["issue", "pull_request"], plan_text: str
) -> None:
    def skills(name: str) -> SkillBook:
        inline = Skill(f"{name}-rules", "d", frozenset(ALL_PHASES), f"{name} body", "repo", None)
        lazy = Skill(f"{name}-howto", f"{name} desc", frozenset(ALL_PHASES), "x", "repo", None)
        return SkillBook([inline, lazy], [inline], [lazy], [])

    built, reviewed = skills("build"), skills("review")
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    reviewer = ScriptedModel([verdict("approve")])
    s = setup(tmp_path, [task("a", "app.py")], book, reviewer, build=BuildConfig(test_command=PASS))
    s = replace(s, build_skills=built, review_skills=reviewed, origin=origin)
    assert run_build(s).status == "approved"
    worker = book.sessions['id="a"'][0]
    assert worker.system == worker_system_prompt(s.persona, built.on_demand, True, origin)
    assert worker.context == context_block(s.repo_map, built.inline)
    assert f"{plan_text} this task belongs to:" in worker.user_text
    assert reviewer.system == reviewer_system_prompt(s.persona, reviewed.on_demand, True, origin)
    assert reviewer.context == context_block(s.repo_map, reviewed.inline)
    assert reviewer.user_text.startswith(f"{plan_text}:\n")


def test_the_final_tests_of_each_round_run_in_an_enclosure_of_their_own(
    tmp_path: Path, spans: Callable[[], list[Any]]
) -> None:
    log = SlotLog()
    setup_cmd = [sys.executable, "-c", "print('s')"]
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        ScriptedModel([verdict("approve")]),
        build=BuildConfig(setup_command=setup_cmd, test_command=PASS),
        sandboxes=log.sandboxes(tmp_path / "repo"),
        gate_base=True,
    )
    spans()
    assert run_build(s).status == "approved"
    for tag in ("base", "0"):
        enclosure = s.scratch / f"final-{tag}"
        assert (enclosure, "home") in log.homes and enclosure / "tree" in log.handed
        assert (setup_cmd, enclosure / "tree", enclosure / "home", "setup final") in log.ran
        assert (PASS, enclosure / "tree", enclosure / "home", "tests final") in log.ran
    attributes = [dict(sp.attributes or {}) for sp in spans() if sp.name == "final_tests"]
    assert attributes == [{}, {"specster.round": 0}]


def test_a_tree_that_cannot_be_handed_over_never_bills_a_worker(tmp_path: Path) -> None:
    class RefusesHandOver(Sandbox):
        def hand_over(self, tree: Path, keep_root: Sequence[str] = ()) -> None:
            raise SandboxError("refusing to hand over a symlink")

    book = ScriptBook({'id="a"': [[done("feat(a): set A")]]})
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        ScriptedModel([]),
        sandboxes=lambda _slot: lock(RefusesHandOver(None, 60, 20_000, {}), tmp_path / "repo"),
    )
    with pytest.raises(SandboxError, match="refusing to hand over"):
        run_build(s)
    assert s.ledger.roles() == {} and s.ledger.cost() == 0.0


def boom_with_usage(*_args: object) -> object:
    died = RuntimeError("boom")
    attach_usage(died, Usage(300, 0, 0, 0), 4)
    raise died


@pytest.mark.parametrize(("target", "role"), [("run_worker", "worker"), ("run_review", "reviewer")])
def test_a_loop_that_dies_with_its_usage_is_billed_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, role: str
) -> None:
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    s = setup(tmp_path, [task("a", "app.py")], book, ScriptedModel([]))
    monkeypatch.setattr(f"specster.build.{target}", boom_with_usage)
    with pytest.raises(RuntimeError, match="boom"):
        run_build(s)
    billed = s.ledger.roles()[role]
    assert (billed.turns, billed.input_tokens) == (4, 300) and billed.cost_usd is not None


def escalating_build(tmp_path: Path, log: SlotLog) -> tuple[BuildSetup, ScriptBook, ScriptBook]:
    book = ScriptBook(
        {'id="a"': [never_submits(), [write("app.py", "A = 2\n"), done("fix(a): set A to 2")]]}
    )
    stronger = ScriptBook(
        {
            'id="a"': [
                [write("app.py", "A = 1\n"), done("feat(a): set A")],
                [write("app.py", "A = 3\n"), done("fix(a): set A to 3")],
            ]
        }
    )
    reviewer = ScriptedModel([verdict("changes", BAD), verdict("changes", BAD), verdict("approve")])
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        reviewer,
        escalation=stronger,
        sandboxes=log.sandboxes(tmp_path / "repo"),
    )
    return s, book, stronger


def test_a_blocked_task_goes_to_the_stronger_model_from_its_second_correction(
    tmp_path: Path,
) -> None:
    s, book, stronger = escalating_build(tmp_path, SlotLog())
    report = run_build(s)
    assert report.status == "approved" and report.reason == "" and report.review_rounds == 2
    assert len(book.sessions['id="a"']) == 2 and len(stronger.sessions['id="a"']) == 2
    assert subjects(s.git, s.base) == ["feat(a): set A", "fix(a): set A to 2", "fix(a): set A to 3"]
    assert report.tasks[0].escalated_to == "claude-opus-5-5"
    assert "A must be 3" in stronger.sessions['id="a"'][1].user_text


def test_each_attempt_of_a_task_works_in_an_enclosure_named_for_its_round_and_model(
    tmp_path: Path,
) -> None:
    log = SlotLog()
    s, _, _ = escalating_build(tmp_path, log)
    run_build(s)
    enclosures = [parent.name for parent, _ in log.homes if parent.name.startswith("w")]
    assert enclosures == ["w0-a", "w0-a-escalated", "w1-a", "w2-a-escalated"]
    trees = [path for path in log.handed if path.name == "tree"]
    assert [tree.parent.name for tree in trees] == enclosures
    assert [name for _, name in log.homes] == ["home"] * 4


def test_a_task_blocked_twice_without_an_escalation_model_stays_on_the_worker(
    tmp_path: Path,
) -> None:
    book = ScriptBook(
        {
            'id="a"': [
                [write("app.py", "A = 1\n"), done("feat(a): set A")],
                [write("app.py", "A = 2\n"), done("fix(a): set A to 2")],
                [write("app.py", "A = 3\n"), done("fix(a): set A to 3")],
            ]
        }
    )
    reviewer = ScriptedModel([verdict("changes", BAD), verdict("changes", BAD), verdict("approve")])
    report = run_build(setup(tmp_path, [task("a", "app.py")], book, reviewer))
    assert report.status == "approved" and report.tasks[0].escalated_to is None
    assert len(book.sessions['id="a"']) == 3


@pytest.mark.parametrize("missing", ["factory", "model"])
def test_a_failed_task_is_retried_only_with_both_an_escalation_model_and_its_factory(
    tmp_path: Path, missing: str
) -> None:
    stronger = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        ScriptBook({'id="a"': [never_submits()]}),
        ScriptedModel([]),
        escalation=stronger,
    )
    if missing == "factory":
        s = replace(s, make_escalation=None)
    else:
        models = s.cfg.models.model_copy(update={"escalation": None})
        s = replace(s, cfg=s.cfg.model_copy(update={"models": models}))
    report = run_build(s)
    assert report.status == "failed" and report.tasks[0].escalated_to is None
    assert stronger.sessions == {}


def test_a_correction_round_keeps_the_first_summary_and_falls_back_to_a_fix_subject(
    tmp_path: Path,
) -> None:
    unusable = [ToolCall("s", "submit_task", {"summary": "second", "commit_subject": "nope"})]
    book = ScriptBook(
        {
            'id="a"': [
                [write("app.py", "A = 1\n"), done("feat(a): set A", "first")],
                [write("app.py", "A = 2\n") + unusable],
            ]
        }
    )
    reviewer = ScriptedModel([verdict("changes", BAD), verdict("approve")])
    s = setup(tmp_path, [task("a", "app.py")], book, reviewer)
    report = run_build(s)
    assert report.tasks[0].summary == "first"
    assert subjects(s.git, s.base) == ["feat(a): set A", "fix(a): address review findings"]


def test_a_task_names_every_dependency_that_did_not_finish(tmp_path: Path) -> None:
    book = ScriptBook({'id="a"': [never_submits()], 'id="b"': [never_submits()]})
    tasks = [task("a", "app.py"), task("b", "util.py"), task("c", "other.py", ["a", "b"])]
    report = run_build(setup(tmp_path, tasks, book, ScriptedModel([])))
    assert report.tasks[2].status == "skipped"
    assert report.tasks[2].reason == "depends on a, b, which did not finish"


def test_a_build_that_ran_out_of_budget_unstarted_tasks_ends_budget_exhausted(
    tmp_path: Path,
) -> None:
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    tasks = [task("a", "app.py"), task("b", "util.py", ["a"])]
    cap = 1.5 * TURN_USD
    s = setup(tmp_path, tasks, book, ScriptedModel([]), budget=BudgetConfig(max_usd_per_build=cap))
    report = run_build(s)
    assert report.status == "budget_exhausted"
    assert report.reason == f"b: build budget spent: ${s.ledger.known_cost():.2f} of ${cap:.2f}"


def test_a_build_spent_by_its_last_task_never_starts_the_review(tmp_path: Path) -> None:
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    reviewer = ScriptedModel([verdict("approve")])
    cap = 1.5 * TURN_USD
    s = setup(
        tmp_path, [task("a", "app.py")], book, reviewer, budget=BudgetConfig(max_usd_per_build=cap)
    )
    report = run_build(s)
    assert report.status == "budget_exhausted" and report.commits == 1
    assert report.reason == f"build budget spent: ${s.ledger.known_cost():.2f} of ${cap:.2f}"
    assert reviewer.sessions_started == 0


def test_a_correction_round_that_fails_ends_the_build_without_another_review(
    tmp_path: Path,
) -> None:
    book = ScriptBook(
        {'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")], never_submits()]}
    )
    reviewer = ScriptedModel([verdict("changes", BAD)])
    report = run_build(setup(tmp_path, [task("a", "app.py")], book, reviewer))
    assert report.status == "failed" and report.reason.startswith("a: ")
    assert len(reviewer.received) == 1


def test_tasks_that_change_nothing_fail_the_build_with_no_final_tests(tmp_path: Path) -> None:
    book = ScriptBook({'id="a"': [[done("feat(a): nothing yet")]]})
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        ScriptedModel([]),
        build=BuildConfig(test_command=PASS),
        gate_base=True,
    )
    report = run_build(s)
    assert report.status == "failed" and report.reason == "the tasks changed no files"
    assert report.final_tests is None


@pytest.mark.parametrize("origin", ["issue", "pull_request"])
@pytest.mark.parametrize("setup_fails", [True, False])
def test_a_red_base_names_what_failed_and_whose_fix_it_is(
    tmp_path: Path, origin: Literal["issue", "pull_request"], setup_fails: bool
) -> None:
    fail = [sys.executable, "-c", "raise SystemExit(4)"]
    build = (
        BuildConfig(setup_command=fail, test_command=PASS)
        if setup_fails
        else BuildConfig(test_command=fail)
    )
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        ScriptBook({}),
        ScriptedModel([]),
        build,
        gate_base=True,
    )
    report = run_build(replace(s, origin=origin))
    what = "setup_command fails" if setup_fails else "tests fail"
    where, about = (
        ("the base commit", "this issue is")
        if origin == "issue"
        else ("the pull request's head", "the review is")
    )
    assert report.status == "failed" and report.reason == (
        f"the {what} on {where}, before any task ran: fix that first, or set "
        f"build.allow_failing_base: true if {about} about fixing it"
    )


def test_a_setup_that_fails_in_the_final_tree_is_told_to_the_reviewer_and_not_approved(
    tmp_path: Path,
) -> None:
    fails_in_the_final_tree = [
        sys.executable,
        "-c",
        "import os, sys; sys.exit('final-' in os.getcwd())",
    ]
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    reviewer = ScriptedModel([verdict("approve")])
    build = BuildConfig(setup_command=fails_in_the_final_tree, test_command=PASS)
    report = run_build(setup(tmp_path, [task("a", "app.py")], book, reviewer, build))
    assert "The setup command failed, so the tests did not run.\nexit 1" in reviewer.user_text
    assert report.status == "not_approved" and report.final_tests is not None
    assert report.final_tests.exit_code == 1
    assert report.reason == "tests fail on the branch and the reviewer named no task to fix"


@pytest.mark.parametrize(
    ("build", "evidence", "installs"),
    [
        (BuildConfig(setup_command=PASS, tools={"node": "22"}), (), True),
        (BuildConfig(preview=preview_for(1), tools={"node": "22"}), (), False),
        (BuildConfig(tools={"node": "22"}), EVIDENCE, False),
    ],
    ids=["setup command", "preview without requests", "requests without preview"],
)
def test_toolchains_are_installed_only_for_a_command_or_a_preview_with_requests(
    tmp_path: Path, build: BuildConfig, evidence: Sequence[EvidenceRequest], installs: bool
) -> None:
    asked: list[float] = []

    def install_mise(timeout_s: float) -> Path | str:
        asked.append(timeout_s)
        return "stop here"

    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        ScriptedModel([verdict("approve")]),
        build,
        evidence=evidence,
        install_mise=install_mise,
    )
    run_build(s)
    assert bool(asked) is installs


@LOCAL
def test_truncated_output_of_every_command_a_build_runs_is_reported(tmp_path: Path) -> None:
    def loud(letter: str) -> list[str]:
        return [sys.executable, "-c", f"print({letter!r} * 200)"]

    port = free_port()
    serve = [sys.executable, "-c", "raise SystemExit(3)"]
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        ScriptedModel([verdict("approve")]),
        build=BuildConfig(
            setup_command=loud("s"),
            test_command=loud("t"),
            tools={"node": "22"},
            preview=preview_for(port, serve),
            max_review_rounds=0,
        ),
        sandboxes=SlotLog().sandboxes(tmp_path / "repo", output_max=50),
        evidence=EVIDENCE,
        install_mise=provides(fake_mise(tmp_path)),
    )
    report = run_build(s)
    assert report.status == "approved"
    labels = sorted(str(t).split(":")[0] for t in report.truncations)
    ran = ["toolchains bin-paths", "setup a", "tests a", "setup final", "tests final"]
    assert labels == sorted([*ran, "setup base", "setup head"])


def test_every_enclosure_of_a_build_is_removed_tolerating_one_that_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    removed: list[tuple[str, object]] = []
    real = shutil.rmtree

    def rmtree(path: Path, ignore_errors: bool = False, **kwargs: Any) -> None:
        removed.append((Path(path).name, ignore_errors))
        real(path, ignore_errors=ignore_errors, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    s = setup(
        tmp_path,
        [task("a", "app.py")],
        book,
        ScriptedModel([verdict("approve")]),
        build=BuildConfig(test_command=PASS, tools={"node": "22"}),
        install_mise=provides(fake_mise(tmp_path)),
    )
    assert run_build(s).status == "approved"
    assert {"tools-install", "w0-a", "final-0"} <= {name for name, _ in removed}
    assert all(ignore is True for _, ignore in removed)


def test_workers_may_write_workflow_and_config_files_when_the_build_allows_it(
    tmp_path: Path,
) -> None:
    config = ".github/specster/config.yml"
    plan = PlanTask(id="a", title="A", description="d", files=[WORKFLOW, config], acceptance=["x"])
    calls = (
        write(WORKFLOW, "on: push\n", "w1") + write(config, "x: 1\n", "w2") + done("ci(a): add it")
    )
    s = setup(
        tmp_path,
        [plan],
        ScriptBook({'id="a"': [[calls]]}),
        ScriptedModel([verdict("approve")]),
        build=BuildConfig(allow_workflow_changes=True, allow_config_changes=True),
    )
    assert run_build(s).status == "approved"
    committed = s.git.run("show", "--name-only", "--format=", "specster/issue-7")
    assert set(committed.split()) == {WORKFLOW, config}


def test_a_worker_may_not_write_the_configured_config_path(tmp_path: Path) -> None:
    plan = PlanTask(
        id="a", title="A", description="d", files=["conf/s.yml", "app.py"], acceptance=["x"]
    )
    calls = write("conf/s.yml", "x\n", "w1") + write("app.py", "A = 1\n", "w2")
    calls += done("feat(a): go")
    s = setup(
        tmp_path, [plan], ScriptBook({'id="a"': [[calls]]}), ScriptedModel([verdict("approve")])
    )
    report = run_build(replace(s, config_path="conf/s.yml"))
    assert report.status == "approved"
    assert s.git.run("show", "--name-only", "--format=", "specster/issue-7") == "app.py\n"


def test_the_commit_refuses_the_configured_config_path_whoever_asks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = setup(tmp_path, [task("a", "app.py")], ScriptBook({}), ScriptedModel([]))
    originals: dict[str, bytes | None] = {"conf/s.yml": None}
    changes = {"conf/s.yml": "x\n"}
    finished = WorkerResult(
        "a", "done", "", "ok", "feat(a): x", changes, originals, Usage(), 1, 0, None, []
    )
    monkeypatch.setattr("specster.build.run_worker", lambda *_args: finished)
    with pytest.raises(BuildConflict, match="allow_config_changes is off"):
        run_build(replace(s, config_path="conf/s.yml"))


def test_the_reviewer_sees_short_shas_and_not_the_excluded_files(tmp_path: Path) -> None:
    read = [ToolCall("r", "read_file", {"path": "vendor/x.py"})]
    reviewer = ScriptedModel([read, verdict("approve")])
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    s = setup(tmp_path, [task("a", "app.py")], book, reviewer, files={"vendor/x.py": "V = 0\n"})
    assert run_build(s).status == "approved"
    sha = s.git.run("rev-parse", "specster/issue-7").strip()
    assert f"- a {sha[:7]}: feat(a): set A\n" in reviewer.user_text
    refused = reviewer.received[1][0]
    assert refused.is_error and "ignored path" in refused.content


def test_a_diff_exactly_at_the_cap_is_not_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    book = ScriptBook({'id="a"': [[write("app.py", "A = 1\n"), done("feat(a): set A")]]})
    s = setup(tmp_path, [task("a", "app.py")], book, ScriptedModel([verdict("approve")]))
    monkeypatch.setattr(s.git, "diff", lambda _base, _head: "d" * 150_000)
    assert run_build(s).truncations == []
