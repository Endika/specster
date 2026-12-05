from pathlib import Path

import pytest

from specster import workspace
from specster.workspace import (
    FILE_MAX_BYTES,
    GREP_MAX_MATCHES,
    LIST_MAX_ENTRIES,
    READ_MAX_LINES,
    ToolError,
    Workspace,
)


@pytest.fixture
def ws(tmp_path: Path) -> Workspace:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("def export():\n    return 1\n")
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "gen.py").write_text("x = 1\n")
    (tmp_path / "logo.png").write_bytes(b"\x89PNG\x00\x00")
    (tmp_path / ".gitignore").write_text("build/\n")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("secret")
    return Workspace(tmp_path)


def test_files_skip_gitignored_git_dir_and_binaries(ws: Workspace) -> None:
    assert ws.files() == [".gitignore", "src/app.py"]


def test_read_file_numbers_lines_and_records_the_read(ws: Workspace) -> None:
    assert ws.read_file("src/app.py", 2, 2) == "2: " + "    return 1"
    assert ws.files_read == {"src/app.py"}


def test_path_escape_is_refused(ws: Workspace) -> None:
    with pytest.raises(ToolError, match="outside"):
        ws.read_file("../etc/passwd")


def test_absolute_path_is_refused(ws: Workspace) -> None:
    with pytest.raises(ToolError, match="outside"):
        ws.read_file("/etc/passwd")


def test_symlink_escape_is_refused(ws: Workspace, tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("nope")
    (tmp_path / "link.txt").symlink_to(outside)
    with pytest.raises(ToolError, match="outside"):
        ws.read_file("link.txt")


def test_ignored_file_cannot_be_read(ws: Workspace) -> None:
    with pytest.raises(ToolError, match="ignored"):
        ws.read_file(".git/config")


def test_grep_finds_matches_with_location(ws: Workspace) -> None:
    assert ws.grep(r"def \w+") == "src/app.py:1: def export():"


def test_grep_reports_when_it_truncates(ws: Workspace, tmp_path: Path) -> None:
    (tmp_path / "many.txt").write_text("hit\n" * 250)
    out = ws.grep("hit", "many.txt")
    assert out.endswith("[truncated: 200 of 250 matches shown]")
    assert ws.truncations == ["grep 'hit': 200 of 250 matches shown"]


def test_invalid_regex_is_a_tool_error(ws: Workspace) -> None:
    with pytest.raises(ToolError, match="invalid pattern"):
        ws.grep("(")


def test_read_file_reports_and_marks_cut_lines(ws: Workspace, tmp_path: Path) -> None:
    long_line = "x" * 310
    (tmp_path / "long.txt").write_text(f"short\n{long_line}\n{'y' * 300}\n{long_line}\n")
    out = ws.read_file("long.txt")
    assert out == f"1: short\n2: {'x' * 300} [cut]\n3: {'y' * 300}\n4: {'x' * 300} [cut]"
    assert ws.truncations == ["read long.txt: 2 lines cut to 300 chars"]


def test_grep_reports_and_marks_cut_lines(ws: Workspace, tmp_path: Path) -> None:
    long_line = "hit " + "x" * 310
    exact = "hit " + "y" * 296
    (tmp_path / "long.txt").write_text(f"{long_line}\n{exact}\n{long_line}\n")
    out = ws.grep("hit", "long.txt")
    cut = f"{long_line[:300]} [cut]"
    assert out == f"long.txt:1: {cut}\nlong.txt:2: {exact}\nlong.txt:3: {cut}"
    assert ws.truncations == ["grep 'hit': 2 matched lines cut to 300 chars"]


def test_files_skips_oversized_files_and_reports(ws: Workspace, tmp_path: Path) -> None:
    (tmp_path / "big.txt").write_text("a" * (FILE_MAX_BYTES + 1))
    assert "big.txt" not in ws.files()
    assert ws.truncations == ["1 files over 2 MB skipped: big.txt"]


def test_read_file_refuses_oversized_file(ws: Workspace, tmp_path: Path) -> None:
    (tmp_path / "big.txt").write_text("a" * (FILE_MAX_BYTES + 1))
    with pytest.raises(ToolError, match="larger than 2 MB"):
        ws.read_file("big.txt")


def test_symlinked_dir_escape_is_refused(ws: Workspace, tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside_dir"
    outside.mkdir()
    (outside / "secret.txt").write_text("nope")
    (tmp_path / "linked_dir").symlink_to(outside)
    assert not any(f.startswith("linked_dir/") for f in ws.files())
    with pytest.raises(ToolError, match="outside"):
        ws.read_file("linked_dir/secret.txt")
    with pytest.raises(ToolError, match="outside"):
        ws.list_dir("linked_dir")


def test_cloud_credentials_and_git_stay_hidden_even_when_gitignore_negates_them(
    tmp_path: Path,
) -> None:
    creds = '{"type": "external_account"}\n'
    (tmp_path / "gha-creds-1a2b.json").write_text(creds)
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "gha-creds-3c4d.json").write_text(creds)
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("secret")
    (tmp_path / ".gitignore").write_text("!gha-creds-*.json\n!.git/\n")
    ws = Workspace(tmp_path)
    assert ws.files() == [".gitignore"]
    for path in ("gha-creds-1a2b.json", "sub/gha-creds-3c4d.json", ".git/config"):
        with pytest.raises(ToolError, match="ignored"):
            ws.read_file(path)
    assert "gha-creds" not in ws.list_dir() and "gha-creds" not in ws.grep("external_account")


def test_list_dir_is_capped_and_says_so(tmp_path: Path) -> None:
    (tmp_path / "many").mkdir()
    for i in range(LIST_MAX_ENTRIES + 20):
        (tmp_path / "many" / f"f{i:04d}.txt").write_text("x")
    ws = Workspace(tmp_path)
    lines = ws.list_dir("many").splitlines()
    assert len(lines) == LIST_MAX_ENTRIES + 1 and lines[0] == "f0000.txt"
    note = f"list many: {LIST_MAX_ENTRIES} of {LIST_MAX_ENTRIES + 20} entries shown"
    assert lines[-1] == f"[truncated: {note}]" and ws.truncations == [note]


def test_gitignore_and_explicit_excludes_both_apply(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("a.txt\n")
    for name in ("a.txt", "b.txt", "c.txt"):
        (tmp_path / name).write_text("x")
    assert Workspace(tmp_path, ["b.txt"]).files() == [".gitignore", "c.txt"]


def test_a_gitignore_that_is_not_utf8_still_applies(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_bytes(b"caf\xe9.txt\nbuild.txt\n")
    (tmp_path / "build.txt").write_text("x")
    (tmp_path / "src.txt").write_text("x")
    assert Workspace(tmp_path).files() == [".gitignore", "src.txt"]


def test_files_that_are_not_utf8_are_read_with_replacement_characters(
    ws: Workspace, tmp_path: Path
) -> None:
    (tmp_path / "latin.txt").write_bytes(b"caf\xe9 hit\n")
    assert ws.read_file("latin.txt") == "1: caf\ufffd hit"
    assert ws.grep("hit", "latin.txt") == "latin.txt:1: caf\ufffd hit"


def test_read_file_names_what_is_not_readable(ws: Workspace) -> None:
    with pytest.raises(ToolError) as directory:
        ws.read_file("src")
    with pytest.raises(ToolError) as binary:
        ws.read_file("logo.png")
    assert str(directory.value) == "src: not a file"
    assert str(binary.value) == "logo.png: binary file"


def test_list_dir_names_what_is_not_a_directory(ws: Workspace) -> None:
    with pytest.raises(ToolError) as e:
        ws.list_dir("src/app.py")
    assert str(e.value) == "src/app.py: not a directory"


def test_a_file_of_exactly_the_size_limit_is_still_read_and_listed(tmp_path: Path) -> None:
    (tmp_path / "edge.txt").write_text("a" * FILE_MAX_BYTES)
    ws = Workspace(tmp_path)
    assert ws.files() == ["edge.txt"] and ws.truncations == []
    assert ws.read_file("edge.txt").startswith("1: aaa")


def test_the_binary_check_looks_at_the_first_8192_bytes_only(tmp_path: Path) -> None:
    (tmp_path / "late_nul.txt").write_bytes(b"a" * 8192 + b"\0")
    (tmp_path / "early_nul.txt").write_bytes(b"a" * 8191 + b"\0")
    assert Workspace(tmp_path).files() == ["late_nul.txt"]


def test_read_file_stops_at_the_end_line_asked_for(ws: Workspace, tmp_path: Path) -> None:
    (tmp_path / "ten.txt").write_text("".join(f"l{i}\n" for i in range(1, 11)))
    assert ws.read_file("ten.txt", 2, 4) == "2: l2\n3: l3\n4: l4"
    assert ws.read_file("ten.txt", 9, 100) == "9: l9\n10: l10"
    assert ws.truncations == []


def test_read_file_shows_at_most_one_window_and_says_what_is_left(
    ws: Workspace, tmp_path: Path
) -> None:
    (tmp_path / "long.txt").write_text("".join(f"l{i}\n" for i in range(1, 451)))
    out = ws.read_file("long.txt", 11).splitlines()
    note = f"read long.txt: lines 11-{10 + READ_MAX_LINES} of 11-450 shown"
    assert out[0] == "11: l11" and out[-2] == f"{10 + READ_MAX_LINES}: l{10 + READ_MAX_LINES}"
    assert len(out) == READ_MAX_LINES + 1
    assert out[-1] == f"[truncated: {note}; ask for the next range]"
    assert ws.truncations == [note]


def test_grep_lists_every_hit_one_per_line_and_names_an_empty_result(
    ws: Workspace, tmp_path: Path
) -> None:
    (tmp_path / "two.txt").write_text("hit a\nmiss\nhit b\n")
    assert ws.grep("hit", "two.txt") == "two.txt:1: hit a\ntwo.txt:3: hit b"
    assert ws.grep("nothing-here") == "(no matches)"


def test_grep_shows_exactly_the_cap_without_a_truncation_note(
    ws: Workspace, tmp_path: Path
) -> None:
    (tmp_path / "many.txt").write_text("hit\n" * GREP_MAX_MATCHES)
    out = ws.grep("hit", "many.txt")
    assert out.splitlines() == [f"many.txt:{n}: hit" for n in range(1, GREP_MAX_MATCHES + 1)]
    assert ws.truncations == []


def test_a_truncated_grep_joins_its_matches_one_per_line(ws: Workspace, tmp_path: Path) -> None:
    (tmp_path / "many.txt").write_text("hit\n" * (GREP_MAX_MATCHES + 1))
    lines = ws.grep("hit", "many.txt").splitlines()
    assert lines[:-1] == [f"many.txt:{n}: hit" for n in range(1, GREP_MAX_MATCHES + 1)]
    assert lines[-1] == f"[truncated: {GREP_MAX_MATCHES} of {GREP_MAX_MATCHES + 1} matches shown]"


def test_list_dir_marks_directories_and_keeps_only_the_first_level(tmp_path: Path) -> None:
    for name in ("a/b/c.py", "a/d.py", "top.py", "z/y.py"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x")
    ws = Workspace(tmp_path)
    assert ws.list_dir() == "a/\ntop.py\nz/"
    assert ws.list_dir("a") == "b/\nd.py"
    assert ws.list_dir("a/b") == "c.py"


def test_list_dir_says_so_when_there_is_nothing_to_list(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()
    (tmp_path / "hidden").mkdir()
    (tmp_path / "hidden" / "bin.dat").write_bytes(b"\0")
    ws = Workspace(tmp_path)
    assert ws.list_dir("empty") == "(empty)" and ws.list_dir("hidden") == "(empty)"


def test_list_dir_shows_exactly_the_cap_without_a_note(tmp_path: Path) -> None:
    for i in range(LIST_MAX_ENTRIES):
        (tmp_path / f"f{i:04d}.txt").write_text("x")
    ws = Workspace(tmp_path)
    assert len(ws.list_dir().splitlines()) == LIST_MAX_ENTRIES and ws.truncations == []


@pytest.mark.parametrize(("directory", "where"), [(".", "."), ("dirX", "dirX")])
def test_the_list_note_names_the_directory_that_was_cut(
    tmp_path: Path, directory: str, where: str
) -> None:
    base = tmp_path / directory
    base.mkdir(exist_ok=True)
    for i in range(LIST_MAX_ENTRIES + 1):
        (base / f"f{i:04d}.txt").write_text("x")
    ws = Workspace(tmp_path)
    ws.list_dir(directory)
    assert ws.truncations == [
        f"list {where}: {LIST_MAX_ENTRIES} of {LIST_MAX_ENTRIES + 1} entries shown"
    ]


def test_the_root_can_be_listed_even_when_everything_inside_is_excluded(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("x")
    assert Workspace(tmp_path, ["*"]).list_dir(".") == "(empty)"


def test_an_ignored_directory_is_refused_but_a_file_named_like_it_is_not(tmp_path: Path) -> None:
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "gen.py").write_text("x")
    (tmp_path / "cache").write_text("a file, not a directory")
    (tmp_path / ".gitignore").write_text("build/\ncache/\n")
    ws = Workspace(tmp_path)
    with pytest.raises(ToolError, match="build: ignored path"):
        ws.list_dir("build")
    assert ws.read_file("cache") == "1: a file, not a directory"


def test_oversized_files_are_skipped_without_hiding_the_files_after_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(workspace, "FILE_MAX_BYTES", 3)
    real = Path.rglob
    monkeypatch.setattr(Path, "rglob", lambda p, pat: iter(sorted(real(p, pat))))
    (tmp_path / "a_big.txt").write_text("long")
    (tmp_path / "b_small.txt").write_text("ok")
    assert Workspace(tmp_path).files() == ["b_small.txt"]


@pytest.mark.parametrize(
    ("count", "listed"),
    [
        (2, "big0.txt, big1.txt"),
        (5, "big0.txt, big1.txt, big2.txt, big3.txt, big4.txt"),
        (6, "big0.txt, big1.txt, big2.txt, big3.txt, big4.txt, ..."),
    ],
)
def test_the_skipped_file_note_names_at_most_five(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int, listed: str
) -> None:
    monkeypatch.setattr(workspace, "FILE_MAX_BYTES", 3)
    for i in range(count):
        (tmp_path / f"big{i}.txt").write_text("long")
    ws = Workspace(tmp_path)
    ws.files()
    assert ws.truncations == [f"{count} files over 2 MB skipped: {listed}"]
