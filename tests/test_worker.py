import shutil
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Literal

import pytest
from pydantic import ValidationError

from specster.config import PersonaConfig, SkillsConfig
from specster.llm.base import ToolCall, ToolSpec
from specster.prompts import task_block, worker_system_prompt
from specster.sandbox import RunResult, Sandbox, SandboxError, scratch_dir, slot_identity
from specster.schemas import Finding, PlanTask, TaskSubmission, json_schema
from specster.skills import load_skills
from specster.worker import (
    CHANGED_SINCE,
    NO_TESTS,
    ONE_RUN,
    TaskTools,
    WorkerResult,
    _tool_text,
    _TurnModel,
    _write_specs,
    fallback_subject,
    run_worker,
    valid_subject,
)
from specster.workspace import TaskWorkspace
from tests.fakes import ScriptBook, ScriptedModel, make_repo
from tests.test_sandbox import ROOT_ONLY

TASK = PlanTask(
    id="bump", title="Bump the value", description="d", files=["app.py"], acceptance=["x"]
)
CHECK = [sys.executable, "-c", "import app; assert app.VALUE == 2, app.VALUE"]


def locked(tmp_path: Path, sb: Sandbox) -> Sandbox:
    workspace = tmp_path / "workspace"
    sb.lock_down(workspace, make_repo(workspace, {"a.txt": "a\n"}), {})
    return sb


def worker(
    tmp_path: Path,
    script: list[list[ToolCall] | str],
    test: list[str] | None = CHECK,
    setup: list[str] | None = None,
    lock: bool = True,
    stopped: Callable[[], bool] | None = None,
    task: PlanTask = TASK,
    skills_load: Literal["always", "model_decides"] = "always",
) -> tuple[WorkerResult, ScriptedModel, TaskTools]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "app.py").write_text("VALUE = 1\n")
    (tree / "AGENTS.md").write_text("Use uv.")
    home = tmp_path / "home"
    home.mkdir()
    sb = Sandbox(None, 60, 20_000, {})
    if lock:
        locked(tmp_path, sb)
    ws = TaskWorkspace(tree, [], task.files)
    tools = TaskTools(ws, sb, home, setup, test, task.id, stopped=stopped)
    skills = load_skills(tree, SkillsConfig(load=skills_load), "build", lambda *_: b"", None)
    model = ScriptedModel(script)
    system = worker_system_prompt(PersonaConfig(), skills.on_demand, test is not None)
    return run_worker(model, system, "ctx", "task", tools, task, skills, 6, False), model, tools


def submit(subject: str = "feat(app): bump the value to 2") -> ToolCall:
    return ToolCall("s", "submit_task", {"summary": "Bumped.", "commit_subject": subject})


def test_a_worker_writes_its_file_and_submits_once_the_tests_pass(tmp_path: Path) -> None:
    out, model, tools = worker(
        tmp_path,
        [
            [ToolCall("1", "write_file", {"path": "other.py", "content": "x"})],
            [
                ToolCall(
                    "2", "edit_file", {"path": "app.py", "old": "VALUE = 1", "new": "VALUE = 2"}
                )
            ],
            [submit()],
        ],
    )
    assert "not a file of this task" in model.received[1][0].content
    assert out.status == "done" and out.changes == {"app.py": "VALUE = 2\n"}
    assert out.subject == "feat(app): bump the value to 2" and out.tests_passed is True
    assert out.originals == {"app.py": b"VALUE = 1\n"} and out.summary == "Bumped."
    assert tools.runs == 1
    names = [t.name for t in model.tools]
    assert names == ["list_dir", "read_file", "grep", "write_file", "edit_file", "run_tests",
                     "submit_task"]  # fmt: skip


def test_failing_tests_send_the_submission_back_with_the_output(tmp_path: Path) -> None:
    out, model, tools = worker(
        tmp_path,
        [
            [submit()],
            [ToolCall("2", "write_file", {"path": "app.py", "content": "VALUE = 2\n"})],
            [submit("not conventional")],
        ],
    )
    assert "Tests fail" in model.received[1][0].content
    assert "AssertionError: 1" in model.received[1][0].content
    assert out.status == "done" and out.subject == "feat(bump): Bump the value"
    assert tools.runs == 2


def test_a_task_whose_tests_never_pass_fails_with_the_reason(tmp_path: Path) -> None:
    out, _, _ = worker(tmp_path, [[submit()] for _ in range(6)])
    assert out.status == "failed" and "tests still fail" in out.reason
    assert out.turns == 6 and out.tests_passed is False
    assert out.last_tests is not None and out.last_tests.exit_code == 1


def test_setup_runs_once_per_worktree_and_no_test_command_is_said_plainly(tmp_path: Path) -> None:
    setup = [sys.executable, "-c", "open('setup.log', 'a').write('x')"]
    run_tests = ToolCall("1", "run_tests", {})
    worker(
        tmp_path,
        [[run_tests], [run_tests], [submit()]],
        setup=setup,
        test=[sys.executable, "-c", "pass"],
    )
    assert (tmp_path / "tree" / "setup.log").read_text() == "x"
    out2, model, _ = worker(tmp_path / "b", [[run_tests], [submit()]], test=None)
    assert "No test command is configured" in model.received[1][0].content
    assert out2.status == "done" and out2.tests_passed is None


def test_a_failed_setup_is_the_tool_text_and_runs_again_next_time(tmp_path: Path) -> None:
    setup = [sys.executable, "-c", "open('setup.log', 'a').write('x'); raise SystemExit(3)"]
    run_tests = ToolCall("1", "run_tests", {})
    out, model, tools = worker(
        tmp_path, [[run_tests], [run_tests], "done", "done"], setup=setup, test=CHECK
    )
    assert "exit 3" in model.received[1][0].content and "setup" in model.received[1][0].content
    assert (tmp_path / "tree" / "setup.log").read_text() == "xx"
    assert tools.runs == 0 and out.status == "failed" and "tests still fail" not in out.reason


def test_at_most_one_test_run_happens_per_turn(tmp_path: Path) -> None:
    run_tests = ToolCall("1", "run_tests", {})
    out, model, tools = worker(tmp_path, [[run_tests, run_tests], "stop", "stop"])
    assert model.received[1][1].is_error and ONE_RUN in model.received[1][1].content
    assert tools.runs == 1 and out.status == "failed"


def test_a_submit_after_a_passing_run_in_the_same_turn_reuses_it(tmp_path: Path) -> None:
    run_tests = ToolCall("1", "run_tests", {})
    edit = ToolCall("2", "write_file", {"path": "app.py", "content": "VALUE = 2\n"})
    out, _, tools = worker(tmp_path, [[edit, run_tests, submit()]])
    assert out.status == "done" and out.tests_passed is True and tools.runs == 1


def test_a_submit_after_a_failing_run_in_the_same_turn_is_sent_back(tmp_path: Path) -> None:
    run_tests = ToolCall("1", "run_tests", {})
    out, model, tools = worker(tmp_path, [[run_tests, submit()], "stop", "stop"])
    refused = model.received[1][1]
    assert refused.is_error and "Tests fail" in refused.content
    assert "AssertionError: 1" in refused.content and tools.runs == 1
    assert out.status == "failed" and "tests still fail" in out.reason


def test_a_submit_after_a_write_that_followed_the_run_waits_a_turn(tmp_path: Path) -> None:
    run_tests = ToolCall("1", "run_tests", {})
    edit = ToolCall("2", "write_file", {"path": "app.py", "content": "VALUE = 2\n"})
    out, model, tools = worker(tmp_path, [[run_tests, edit, submit()], [submit()]])
    assert model.received[1][2].is_error and CHANGED_SINCE in model.received[1][2].content
    assert out.status == "done" and tools.runs == 2


def test_a_sandbox_error_is_fatal_not_a_failed_task(tmp_path: Path) -> None:
    with pytest.raises(SandboxError, match="lock_down"):
        worker(tmp_path, [[ToolCall("1", "run_tests", {})], [submit()]], lock=False)
    with pytest.raises(SandboxError, match="lock_down"):
        worker(tmp_path / "b", [[submit()]], lock=False)


def test_output_cut_by_the_sandbox_is_reported(tmp_path: Path) -> None:
    noisy = [sys.executable, "-c", "print('x' * 50_000)"]
    out, _, _ = worker(tmp_path, [[submit()]], test=noisy)
    assert out.truncations == ["tests bump: output cut to the last 19.5 KB of 48.8 KB"]


@ROOT_ONLY
def test_as_root_the_tree_is_handed_to_the_slot_before_the_tests_run(tmp_path: Path) -> None:
    scratch = scratch_dir()
    try:
        tree = scratch / "tree"
        tree.mkdir()
        (tree / "app.py").write_text("VALUE = 1\n")
        sb = locked(tmp_path, Sandbox(slot_identity(1), 60, 20_000, {}))
        tools = TaskTools(
            TaskWorkspace(tree, [], TASK.files),
            sb,
            sb.new_home(scratch, "h"),
            None,
            [*CHECK[:2], "import app, os; assert app.VALUE == 2; open('w', 'w')"],
            TASK.id,
        )
        skills = load_skills(tree, SkillsConfig(), "build", lambda *_: b"", None)
        edit = ToolCall("1", "write_file", {"path": "app.py", "content": "VALUE = 2\n"})
        model = ScriptedModel([[edit], [submit()]])
        out = run_worker(model, "sys", "ctx", "task", tools, TASK, skills, 6, False)
        assert out.status == "done" and (tree / "w").stat().st_uid == slot_identity(1).uid
        assert (tree / "app.py").stat().st_uid == slot_identity(1).uid
    finally:
        shutil.rmtree(scratch)


def test_subject_rules() -> None:
    assert valid_subject("fix(api): handle empty bodies")
    assert valid_subject("feat!: drop python 3.11")
    for bad in (
        "Fix things",
        "feat: " + "x" * 70,
        "feat(a): two\nlines",
        "feat(a):missing space",
        "feat(A): upper scope",
        "feat(a): tab\there",
        "fix(a): fix #3",
        "feat(a): closes o/r#3",
        "feat(a): resolves https://github.com/o/r/issues/3",
        "feat(a): resolves github.com/o/r/issues/3",
        "feat(a): fixes GH-3",
    ):
        assert not valid_subject(bad)
    assert valid_subject("fix(a): see #3")


def test_the_fallback_subject_never_names_an_issue_to_close() -> None:
    titled = TASK.model_copy(update={"title": "Fixes #12 in the export"})
    assert fallback_subject(titled, False) == ("feat(bump): Fixes issue 12 in the export", None)
    url = TASK.model_copy(update={"title": "Fixes https://github.com/o/r/issues/1, fixes GH-2"})
    assert fallback_subject(url, False) == ("feat(bump): Fixes o/r issue 1, fixes issue 2", None)


def test_the_fallback_subject_is_valid_and_reports_a_cut() -> None:
    assert fallback_subject(TASK, False) == ("feat(bump): Bump the value", None)
    assert fallback_subject(TASK, True) == ("fix(bump): address review findings", None)
    long = TASK.model_copy(update={"title": "Make\n the   value " + "much " * 20})
    subject, note = fallback_subject(long, False)
    assert len(subject) <= 72 and valid_subject(subject)
    assert subject.startswith("feat(bump): Make the value much")
    assert note == "commit subject for bump cut to 72 characters"


@pytest.mark.parametrize("bad", ["\x1b[31m", "\x00", chr(0x202E)])
def test_the_fallback_subject_drops_control_characters(bad: str) -> None:
    subject, _ = fallback_subject(TASK.model_copy(update={"title": f"Bump{bad}it"}), False)
    assert valid_subject(subject) and subject.isprintable() and bad not in subject
    assert subject.startswith("feat(bump): Bump")


def test_a_title_with_nothing_printable_falls_back_to_a_plain_subject() -> None:
    bare = TASK.model_copy(update={"title": "\x00\x07 \x1b"})
    assert fallback_subject(bare, False) == ("feat(bump): implement the task", None)


def test_a_long_title_is_cut_but_the_longest_id_and_its_scope_never_are() -> None:
    task_id = "a" * 40
    long = TASK.model_copy(update={"id": task_id, "title": "Make it " + "much " * 20})
    subject, note = fallback_subject(long, False)
    assert subject.startswith(f"feat({task_id}): Make it much") and len(subject) <= 72
    assert valid_subject(subject) and note == f"commit subject for {task_id} cut to 72 characters"
    assert valid_subject(fallback_subject(long, True)[0])
    with pytest.raises(ValidationError):
        PlanTask(id="a" * 41, title="t", description="d", files=["f"], acceptance=["x"])


def test_the_worker_prompt_switches_on_tests_and_the_task_block_carries_the_findings() -> None:
    with_tests = worker_system_prompt(PersonaConfig(language="es"), [], True)
    without = worker_system_prompt(PersonaConfig(), [], False)
    assert "submit_task runs it again" in with_tests and "Write summary in es." in with_tests
    assert "no test command configured" in without and "run_tests runs" not in without
    finding = Finding(task_id="bump", file="app.py", severity="important", description="Off.")
    block = task_block("The spec.", TASK, [finding], "n0nce")
    assert block.startswith('<task-n0nce id="bump">') and block.endswith("</task-n0nce>")
    assert "The spec." in block and "app.py" in block and "[important] app.py: Off." in block


def test_a_script_book_hands_each_session_the_script_named_in_its_user_text() -> None:
    book = ScriptBook({"alpha": [["one"], ["two"]], "beta": [["three"]]}, threading.Barrier(1))
    first = book.start("sys", "ctx", "task alpha", [])
    second = book.start("sys", "ctx", "task alpha again", [])
    third = book.start("sys", "ctx", "beta", [])
    assert [first.send().text, second.send().text, third.send().text] == ["one", "two", "three"]
    assert [len(v) for v in book.sessions.values()] == [2, 1]


def test_a_submit_after_a_passing_run_with_no_write_since_reuses_that_run(tmp_path: Path) -> None:
    write = ToolCall("1", "write_file", {"path": "app.py", "content": "VALUE = 2\n"})
    out, _, tools = worker(tmp_path, [[write], [ToolCall("2", "run_tests", {})], [submit()]])
    assert out.status == "done" and tools.runs == 1


def test_a_submit_after_a_failing_run_runs_the_tests_again(tmp_path: Path) -> None:
    out, model, tools = worker(tmp_path, [[ToolCall("1", "run_tests", {})], [submit()], [submit()]])
    assert out.status == "failed" and tools.runs == 3
    assert "Tests fail" in model.received[2][0].content


def test_a_submit_after_a_write_since_the_passing_run_runs_the_tests_again(
    tmp_path: Path,
) -> None:
    good = ToolCall("1", "write_file", {"path": "app.py", "content": "VALUE = 2\n"})
    bad = ToolCall("3", "write_file", {"path": "app.py", "content": "VALUE = 3\n"})
    out, model, tools = worker(
        tmp_path, [[good], [ToolCall("2", "run_tests", {})], [bad], [submit()], [good], [submit()]]
    )
    assert "Tests fail" in model.received[4][0].content
    assert out.status == "done" and tools.runs == 3


def test_a_subject_whose_closing_reference_hides_behind_backticks_is_invalid() -> None:
    assert not valid_subject("feat(app): fixes `#3`")
    assert not valid_subject("feat(app): `closes` #3")


def test_a_stopped_build_ends_the_worker_before_its_next_paid_turn(tmp_path: Path) -> None:
    answers = iter([False])
    read = ToolCall("r", "read_file", {"path": "app.py"})
    script: list[list[ToolCall] | str] = [[read], [read], [submit()]]
    out, model, _ = worker(tmp_path, script, stopped=lambda: next(answers, True))
    assert out.status == "failed" and "another worker hit a fatal error" in out.reason
    assert out.turns == 1 and len(model.received) == 1


def test_the_tool_text_says_the_exit_code_a_timeout_and_a_cut() -> None:
    plain = RunResult(("t",), 1, "boom\n", False, None, 0.1)
    assert _tool_text(plain) == "exit 1\nboom\n"
    cut = RunResult(("t",), None, "tail", True, "output cut to 5 KB", 0.1)
    assert _tool_text(cut) == "exit None (timed out)\n[output cut to 5 KB]\ntail"


def test_the_write_tools_are_described_to_the_model_exactly() -> None:
    path = {"type": "string", "description": "Repo-relative path of a file of this task."}

    def obj(props: dict[str, object]) -> dict[str, object]:
        return {
            "type": "object",
            "properties": props,
            "required": list(props),
            "additionalProperties": False,
        }

    assert _write_specs() == [
        ToolSpec(
            "write_file",
            "Write the whole content of a file of this task, creating it if needed.",
            obj({"path": path, "content": {"type": "string"}}),
        ),
        ToolSpec(
            "edit_file",
            "Replace old with new in a file of this task; old must appear exactly once.",
            obj({"path": path, "old": {"type": "string"}, "new": {"type": "string"}}),
        ),
        ToolSpec("run_tests", "Run the repository's test command in a sandbox.", obj({})),
        ToolSpec(
            "submit_task",
            "Submit the finished task. Refused while the tests fail.",
            json_schema(TaskSubmission),
        ),
    ]


def test_a_turn_model_passes_on_the_provider_and_the_model(tmp_path: Path) -> None:
    ws = TaskWorkspace(tmp_path, [], TASK.files)
    tools = TaskTools(ws, Sandbox(None, 60, 20_000, {}), tmp_path, None, None, TASK.id)
    counted = _TurnModel(ScriptedModel([]), tools)
    assert (counted.provider, counted.model) == ("fake", "fake-1")


def test_a_fresh_task_tools_has_no_stop_and_no_run_in_the_turn(tmp_path: Path) -> None:
    ws = TaskWorkspace(tmp_path, [], TASK.files)
    tools = TaskTools(ws, Sandbox(None, 60, 20_000, {}), tmp_path, None, None, TASK.id)
    assert tools.stopped() is False
    assert tools.run_tests() == NO_TESTS


class HandOverFails:
    def hand_over(self, root: Path) -> None:
        raise OSError("not permitted")


def test_a_hand_over_that_fails_is_a_sandbox_error_naming_the_tree(tmp_path: Path) -> None:
    ws = TaskWorkspace(tmp_path, [], TASK.files)
    tools = TaskTools(ws, HandOverFails(), tmp_path, None, ["t"], TASK.id)  # type: ignore[arg-type]
    with pytest.raises(SandboxError) as err:
        tools.run_tests()
    assert str(err.value) == f"could not hand {tmp_path} over: not permitted"


class Recorder:
    def __init__(self) -> None:
        self.handed: list[Path] = []
        self.ran: list[tuple[Path, Path]] = []

    def hand_over(self, root: Path) -> None:
        self.handed.append(root)

    def run(self, argv: object, cwd: Path, home: Path, label: str) -> RunResult:
        self.ran.append((cwd, home))
        return RunResult(("t",), 0, "ok", False, None, 0.0)


def test_the_tree_handed_over_is_the_tree_the_tests_run_in(tmp_path: Path) -> None:
    sandbox = Recorder()
    ws = TaskWorkspace(tmp_path, [], TASK.files)
    tools = TaskTools(ws, sandbox, tmp_path / "h", None, ["t"], TASK.id)  # type: ignore[arg-type]
    assert tools.run_tests() == "exit 0\nok"
    assert sandbox.handed == [tmp_path] and sandbox.ran == [(tmp_path, tmp_path / "h")]


def test_a_submit_in_the_turn_of_a_failed_setup_is_sent_back(tmp_path: Path) -> None:
    setup = [sys.executable, "-c", "raise SystemExit(3)"]
    run_tests = ToolCall("1", "run_tests", {})
    out, model, _ = worker(tmp_path, [[run_tests, submit()], "stop", "stop"], setup=setup)
    refused = model.received[1][1]
    assert refused.is_error and "The setup command failed" in refused.content
    assert out.status == "failed"


def test_a_passing_run_is_reused_by_a_later_submit_after_two_writes(tmp_path: Path) -> None:
    write = ToolCall("1", "write_file", {"path": "app.py", "content": "VALUE = 2\n"})
    out, _, tools = worker(tmp_path, [[write, write], [ToolCall("2", "run_tests", {})], [submit()]])
    assert out.status == "done" and tools.runs == 1


def test_a_title_that_fills_the_subject_exactly_is_not_reported_as_cut() -> None:
    room = 72 - len("feat(bump): ")
    exact = TASK.model_copy(update={"title": "a" * room})
    assert fallback_subject(exact, False) == (f"feat(bump): {'a' * room}", None)


def test_a_title_cut_at_a_space_loses_the_trailing_space() -> None:
    room = 72 - len("feat(bump): ")
    spaced = TASK.model_copy(update={"title": "a" * (room - 1) + " bbbb"})
    assert fallback_subject(spaced, False) == (
        f"feat(bump): {'a' * (room - 1)}",
        "commit subject for bump cut to 72 characters",
    )


def test_a_worker_gets_read_skill_only_when_skills_are_on_demand(tmp_path: Path) -> None:
    _, model, _ = worker(tmp_path / "inline", [[submit()]])
    assert "read_skill" not in [t.name for t in model.tools]
    read = ToolCall("1", "read_skill", {"name": "AGENTS"})
    write = ToolCall("2", "write_file", {"path": "app.py", "content": "VALUE = 2\n"})
    out, model, _ = worker(
        tmp_path / "lazy", [[read, write], [submit()]], skills_load="model_decides"
    )
    assert [t.name for t in model.tools][3] == "read_skill"
    assert model.received[1][0].content == "Use uv." and out.status == "done"


def test_a_done_task_has_no_reason_and_carries_the_subject_cut_note(tmp_path: Path) -> None:
    long = TASK.model_copy(update={"title": "Make the value " + "much " * 20})
    out, _, _ = worker(
        tmp_path, [[ToolCall("1", "write_file", {"path": "app.py", "content": "VALUE = 2\n"})],
                   [submit("not conventional")]], task=long
    )  # fmt: skip
    assert out.status == "done" and out.reason == ""
    assert out.truncations == ["commit subject for bump cut to 72 characters"]


def test_a_text_only_worker_is_nudged_with_the_worker_text_and_fails_with_empty_fields(
    tmp_path: Path,
) -> None:
    out, model, _ = worker(tmp_path, ["thinking", "thinking again"])
    assert model.nudges == ["Call submit_task now."]
    assert (out.reason, out.summary, out.subject) == ("model stopped without submitting", "", "")


def test_a_task_that_runs_out_of_turns_with_failing_tests_says_both(tmp_path: Path) -> None:
    out, _, _ = worker(tmp_path, [[submit()] for _ in range(6)])
    assert out.reason == "no submission after 6 turns; tests still fail"
