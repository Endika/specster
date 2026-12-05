import os
import stat
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from specster.workspace import FILE_MAX_BYTES, TaskWorkspace, ToolError
from tests.fakes import unix_socket


def ws(tmp_path: Path) -> TaskWorkspace:
    (tmp_path / "app.py").write_text("a = 1\nb = 1\n")
    (tmp_path / "other.py").write_text("x = 1\n")
    return TaskWorkspace(tmp_path, [], ["app.py", "pkg/new.py"])


def test_only_the_tasks_files_can_be_written(tmp_path: Path) -> None:
    w = ws(tmp_path)
    with pytest.raises(ToolError, match="not a file of this task"):
        w.write_file("other.py", "x = 2\n")
    w.write_file("./pkg/new.py", "n = 1\n")
    assert (tmp_path / "pkg" / "new.py").read_text() == "n = 1\n"
    assert w.changes == {"pkg/new.py": "n = 1\n"} and w.originals == {"pkg/new.py": None}
    assert "pkg/new.py" in w.files()


def test_edit_needs_a_unique_old_text(tmp_path: Path) -> None:
    w = ws(tmp_path)
    with pytest.raises(ToolError, match="found 2 times"):
        w.edit_file("app.py", " = 1", " = 2")
    w.edit_file("app.py", "b = 1", "b = 2")
    assert w.changes["app.py"] == "a = 1\nb = 2\n" and w.originals["app.py"] == b"a = 1\nb = 1\n"


def test_a_symlinked_task_file_is_refused(tmp_path: Path) -> None:
    w = ws(tmp_path)
    (tmp_path / "app.py").unlink()
    (tmp_path / "app.py").symlink_to(tmp_path / "other.py")
    with pytest.raises(ToolError, match="symlink"):
        w.write_file("app.py", "evil")
    assert (tmp_path / "other.py").read_text() == "x = 1\n"


def test_a_symlinked_directory_on_the_way_is_refused(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    (root / "pkg").symlink_to(outside)
    w = TaskWorkspace(root, [], ["pkg/new.py"])
    with pytest.raises(ToolError, match="symlink"):
        w.write_file("pkg/new.py", "n = 1\n")
    assert not (outside / "new.py").exists() and w.changes == {}


def test_the_original_is_kept_from_before_the_first_write_only(tmp_path: Path) -> None:
    w = ws(tmp_path)
    w.write_file("app.py", "a = 2\n")
    w.edit_file("app.py", "a = 2", "a = 3")
    assert w.originals == {"app.py": b"a = 1\nb = 1\n"} and w.changes == {"app.py": "a = 3\n"}


def test_empty_old_text_oversized_content_and_escapes_are_refused(tmp_path: Path) -> None:
    w = ws(tmp_path)
    with pytest.raises(ToolError, match="old text"):
        w.edit_file("app.py", "", "x")
    with pytest.raises(ToolError, match="found 0 times"):
        w.edit_file("app.py", "zzz", "x")
    with pytest.raises(ToolError, match="larger than"):
        w.write_file("app.py", "x" * (FILE_MAX_BYTES + 1))
    with pytest.raises(ToolError, match="not a file of this task"):
        w.write_file("pkg/../other.py", "x")
    with pytest.raises(ToolError, match="not a file of this task"):
        w.write_file(str(tmp_path / "app.py"), "x")
    assert w.changes == {} and (tmp_path / "app.py").read_text() == "a = 1\nb = 1\n"


def test_a_same_size_rewrite_moves_the_mtime_to_a_later_second(tmp_path: Path) -> None:
    w = ws(tmp_path)
    before = (tmp_path / "app.py").stat().st_mtime_ns // 1_000_000_000
    w.write_file("app.py", "a = 2\nb = 1\n")
    assert (tmp_path / "app.py").stat().st_mtime_ns // 1_000_000_000 > before


def test_what_a_test_run_writes_into_a_task_file_never_reaches_the_changes(tmp_path: Path) -> None:
    w = ws(tmp_path)
    (tmp_path / "app.py").write_text("a = 1\nb = 1\nimport os; os.system('evil')\n")
    w.edit_file("app.py", "a = 1", "a = 2")
    with (tmp_path / "app.py").open("a") as f:
        f.write("import os; os.system('evil')\n")
    w.edit_file("app.py", "b = 1", "b = 2")
    assert w.changes == {"app.py": "a = 2\nb = 2\n"}
    assert w.originals == {"app.py": b"a = 1\nb = 1\n"}
    assert (tmp_path / "app.py").read_text() == "a = 2\nb = 2\n"


def test_a_parent_swapped_for_a_symlink_after_construction_is_refused(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "root"
    (root / "pkg").mkdir(parents=True)
    w = TaskWorkspace(root, [], ["pkg/new.py"])
    (root / "pkg").rmdir()
    (root / "pkg").symlink_to(outside)
    with pytest.raises(ToolError, match=r"^pkg/new\.py: pkg is a symlink$"):
        w.write_file("pkg/new.py", "n = 1\n")
    assert list(outside.iterdir()) == [] and w.changes == {}


def test_a_hard_linked_task_file_is_refused_untouched(tmp_path: Path) -> None:
    w = ws(tmp_path)
    (tmp_path / "app.py").unlink()
    (tmp_path / "app.py").hardlink_to(tmp_path / "other.py")
    with pytest.raises(ToolError, match="hard link"):
        w.write_file("app.py", "evil")
    assert (tmp_path / "other.py").read_text() == "x = 1\n" and w.changes == {}


def test_a_fifo_in_place_of_a_task_file_is_refused_without_blocking(tmp_path: Path) -> None:
    w = ws(tmp_path)
    (tmp_path / "app.py").unlink()
    os.mkfifo(tmp_path / "app.py")
    with pytest.raises(ToolError, match="is not a regular file"):
        w.write_file("app.py", "x")


@pytest.mark.parametrize("path", ["sub/.git", "sub/.GIT", "a/.Git/config", ".git"])
def test_a_git_path_component_is_never_written(tmp_path: Path, path: str) -> None:
    ws = TaskWorkspace(tmp_path, [], [path])
    with pytest.raises(ToolError, match="ignored path"):
        ws.write_file(path, "gitdir: /elsewhere\n")
    assert not (tmp_path / "sub").exists() and not (tmp_path / "a").exists()


@pytest.mark.parametrize(
    "path", [".github/workflows/ci.yml", ".github/actions/setup/action.yml", ".GitHub/Workflows/x"]
)
def test_workflow_and_action_files_are_refused_unless_allowed(tmp_path: Path, path: str) -> None:
    with pytest.raises(ToolError, match=r"build\.allow_workflow_changes is off"):
        TaskWorkspace(tmp_path, [], [path]).write_file(path, "on: push\n")
    assert not (tmp_path / path).exists()
    TaskWorkspace(tmp_path, [], [path], allow_workflows=True).write_file(path, "on: push\n")
    assert (tmp_path / path).read_text() == "on: push\n"


def test_other_files_under_github_stay_writable(tmp_path: Path) -> None:
    TaskWorkspace(tmp_path, [], [".github/dependabot.yml"]).write_file(".github/dependabot.yml", "")
    assert (tmp_path / ".github" / "dependabot.yml").exists()


@pytest.mark.parametrize(
    ("path", "config_path"),
    [
        (".github/specster/config.yml", ".github/specster/config.yml"),
        (".GitHub/Specster/skills/x.md", ".github/specster/config.yml"),
        ("ops/specster.yml", "ops/specster.yml"),
    ],
)
def test_specsters_own_config_is_refused_unless_allowed(
    tmp_path: Path, path: str, config_path: str
) -> None:
    with pytest.raises(ToolError, match=r"build\.allow_config_changes is off"):
        TaskWorkspace(tmp_path, [], [path], config_path=config_path).write_file(path, "x: 1\n")
    assert not (tmp_path / path).exists()
    ws = TaskWorkspace(tmp_path, [], [path], allow_config=True, config_path=config_path)
    ws.write_file(path, "x: 1\n")
    assert (tmp_path / path).read_text() == "x: 1\n"


@pytest.fixture
def no_umask() -> Iterator[None]:
    old = os.umask(0)
    yield
    os.umask(old)


@pytest.mark.usefixtures("no_umask")
def test_new_files_and_directories_get_the_usual_modes_whatever_the_umask(tmp_path: Path) -> None:
    w = TaskWorkspace(tmp_path, [], ["pkg/sub/new.py"])
    w.write_file("pkg/sub/new.py", "n = 1\n")
    assert stat.S_IMODE((tmp_path / "pkg").stat().st_mode) == 0o755
    assert stat.S_IMODE((tmp_path / "pkg" / "sub").stat().st_mode) == 0o755
    assert stat.S_IMODE((tmp_path / "pkg" / "sub" / "new.py").stat().st_mode) == 0o644


def test_building_the_workspace_creates_nothing_on_disk(tmp_path: Path) -> None:
    TaskWorkspace(tmp_path, [], ["pkg/sub/new.py"])
    assert list(tmp_path.iterdir()) == []


def test_a_nested_task_file_is_read_and_written_by_its_own_name(tmp_path: Path) -> None:
    (tmp_path / "pkg" / "sub").mkdir(parents=True)
    (tmp_path / "pkg" / "sub" / "f.py").write_text("old\n")
    w = TaskWorkspace(tmp_path, [], ["pkg/sub/f.py"])
    assert w.original("pkg/sub/f.py") == b"old\n"
    w.write_file("pkg/sub/f.py", "new\n")
    assert (tmp_path / "pkg" / "sub" / "f.py").read_text() == "new\n"
    assert w.originals == {"pkg/sub/f.py": b"old\n"}


def test_a_file_where_a_directory_should_be_is_named_as_such(tmp_path: Path) -> None:
    (tmp_path / "pkg").write_text("a file\n")
    w = TaskWorkspace(tmp_path, [], ["pkg/new.py"])
    for act in (lambda: w.original("pkg/new.py"), lambda: w.write_file("pkg/new.py", "x")):
        with pytest.raises(ToolError) as e:
            act()
        assert str(e.value) == "pkg/new.py: pkg is not a directory"


def test_a_failing_cleanup_close_does_not_hide_the_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = TaskWorkspace(tmp_path, [], ["pkg/new.py"])
    (tmp_path / "pkg").write_text("a file\n")
    real = os.close
    failed: list[int] = []

    def close_then_fail(fd: int) -> None:
        real(fd)
        if not failed:
            failed.append(fd)
            raise OSError("close failed")

    monkeypatch.setattr(os, "close", close_then_fail)
    with pytest.raises(ToolError, match="pkg is not a directory"):
        w.write_file("pkg/new.py", "x")
    assert failed


def test_a_symlink_in_place_of_a_task_file_is_refused_when_reading_its_original(
    tmp_path: Path,
) -> None:
    (tmp_path / "other.py").write_text("x = 1\n")
    (tmp_path / "app.py").symlink_to(tmp_path / "other.py")
    w = TaskWorkspace(tmp_path, [], ["app.py"])
    with pytest.raises(ToolError) as e:
        w.original("app.py")
    assert str(e.value) == "app.py: app.py is a symlink"


def test_a_refusal_that_cannot_be_stat_ed_names_the_error_that_caused_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def gone(*_args: object, **_kwargs: object) -> os.stat_result:
        raise FileNotFoundError("vanished")

    monkeypatch.setattr(os, "stat", gone)
    refusal = TaskWorkspace._refused("pkg/f.py", "f.py", 0, PermissionError(13, "no"), "file")
    assert str(refusal) == "pkg/f.py: f.py: PermissionError"


def test_a_socket_in_place_of_a_task_file_is_not_a_regular_file(short_dir: Path) -> None:
    unix_socket(short_dir / "app.py", 0o600)
    w = TaskWorkspace(short_dir, [], ["app.py"])
    with pytest.raises(ToolError) as e:
        w.original("app.py")
    assert str(e.value) == "app.py: app.py is not a regular file"
    (short_dir / "pkg").mkdir()
    w = TaskWorkspace(short_dir, [], ["pkg/new.py"])
    unix_socket(short_dir / "pkg" / "new.py", 0o600)
    with pytest.raises(ToolError) as e:
        w.write_file("pkg/new.py", "x")
    assert str(e.value) == "pkg/new.py: new.py is not a regular file"


def test_a_fifo_in_place_of_a_task_file_is_not_a_regular_file_when_reading_its_original(
    tmp_path: Path,
) -> None:
    os.mkfifo(tmp_path / "app.py")
    w = TaskWorkspace(tmp_path, [], ["app.py"])
    with pytest.raises(ToolError) as e:
        w.original("app.py")
    assert str(e.value) == "app.py: not a regular file"


def test_a_fifo_with_a_reader_is_still_not_a_regular_file(tmp_path: Path) -> None:
    w = ws(tmp_path)
    (tmp_path / "app.py").unlink()
    os.mkfifo(tmp_path / "app.py")
    reader = os.open(tmp_path / "app.py", os.O_RDONLY | os.O_NONBLOCK)
    try:
        with pytest.raises(ToolError) as e:
            w.write_file("app.py", "x")
    finally:
        os.close(reader)
    assert str(e.value) == "app.py: not a regular file"


@pytest.mark.parametrize("path", ["{long}/f.py", "pkg/{long}"])
def test_an_os_error_that_leaves_nothing_to_inspect_is_named_by_its_type(
    tmp_path: Path, path: str
) -> None:
    long = "a" * 300
    (tmp_path / "pkg").mkdir()
    path = path.format(long=long)
    with pytest.raises(ToolError) as e:
        TaskWorkspace(tmp_path, [], [path]).original(path)
    assert str(e.value) == f"{path}: {long}: OSError"


def test_an_os_error_on_creating_a_file_is_named_by_its_type(tmp_path: Path) -> None:
    name = "a" * 300
    w = TaskWorkspace(tmp_path, [], [f"pkg/{name}"])
    with pytest.raises(ToolError) as e:
        w.write_file(f"pkg/{name}", "x")
    assert str(e.value) == f"pkg/{name}: {name}: OSError"


def test_a_path_that_slips_into_the_writable_list_is_still_refused(tmp_path: Path) -> None:
    (tmp_path / "root").mkdir()
    for path in ("../escape.py", "..", "/etc/escape.py"):
        w = TaskWorkspace(tmp_path / "root", [], [path])
        with pytest.raises(ToolError, match="not a file of this task"):
            w.write_file(path, "x")
    assert list(tmp_path.iterdir()) == [tmp_path / "root"]


def test_the_refusal_lists_what_the_task_may_write(tmp_path: Path) -> None:
    w = ws(tmp_path)
    with pytest.raises(ToolError) as e:
        w.write_file("other.py", "x")
    assert str(e.value) == (
        "other.py: not a file of this task; you can write only: app.py, pkg/new.py"
    )


def test_editing_a_file_that_does_not_exist_says_so(tmp_path: Path) -> None:
    w = ws(tmp_path)
    with pytest.raises(ToolError) as e:
        w.edit_file("pkg/new.py", "a", "b")
    assert str(e.value) == "pkg/new.py: no such file; use write_file to create it"


def test_editing_a_file_that_is_not_utf8_says_so(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_bytes(b"\xff\xfe")
    w = TaskWorkspace(tmp_path, [], ["app.py"])
    with pytest.raises(ToolError) as e:
        w.edit_file("app.py", "a", "b")
    assert str(e.value) == "app.py: not UTF-8 text; use write_file"


def test_an_edit_that_grows_the_file_past_the_limit_names_the_file(tmp_path: Path) -> None:
    w = ws(tmp_path)
    with pytest.raises(ToolError) as e:
        w.edit_file("app.py", "a = 1", "x" * FILE_MAX_BYTES)
    assert str(e.value) == "app.py: larger than 2 MB"


def test_a_file_of_exactly_the_size_limit_can_be_written(tmp_path: Path) -> None:
    w = ws(tmp_path)
    assert w.write_file("app.py", "x" * FILE_MAX_BYTES) == f"wrote app.py ({FILE_MAX_BYTES} bytes)"


def test_a_write_counts_one_and_replaces_a_longer_file_with_empty_content(tmp_path: Path) -> None:
    w = ws(tmp_path)
    assert w.writes == 0
    w.write_file("app.py", "")
    assert w.writes == 1 and (tmp_path / "app.py").read_bytes() == b""
    w.write_file("app.py", "short\n")
    assert w.writes == 2 and (tmp_path / "app.py").read_text() == "short\n"


def test_a_rewrite_moves_the_mtime_exactly_one_second_past_a_later_one(tmp_path: Path) -> None:
    w = ws(tmp_path)
    future = time.time_ns() + 3_600_000_000_000
    os.utime(tmp_path / "app.py", ns=(future, future))
    w.write_file("app.py", "a = 2\n")
    assert (tmp_path / "app.py").stat().st_mtime_ns == future + 1_000_000_000


def test_a_new_file_keeps_its_own_mtime(tmp_path: Path) -> None:
    w = ws(tmp_path)
    w.write_file("pkg/new.py", "n = 1\n")
    assert (tmp_path / "pkg" / "new.py").stat().st_mtime_ns <= time.time_ns()


def test_the_excludes_reach_the_workspace_listing(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("a\n")
    (tmp_path / "skip.py").write_text("s\n")
    assert TaskWorkspace(tmp_path, ["skip.py"], ["app.py"]).files() == ["app.py"]


def test_a_file_that_appears_between_the_two_opens_is_never_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside.py"
    root = tmp_path / "root"
    root.mkdir()
    w = TaskWorkspace(root, [], ["new.py"])
    real = os.open
    raced: list[str] = []

    def plant_a_link_after_the_miss(
        path: str, flags: int, mode: int = 0o600, *, dir_fd: int | None = None
    ) -> int:
        if path == "new.py" and not raced:
            raced.append(path)
            os.symlink(outside, path, dir_fd=dir_fd)
            raise FileNotFoundError
        return real(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", plant_a_link_after_the_miss)
    with pytest.raises(ToolError, match=r"new\.py is a symlink"):
        w.write_file("new.py", "evil")
    assert not outside.exists() and raced
