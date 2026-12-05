from pathlib import Path

import pytest

from specster.repomap import RepoMap, build_repo_map, estimate_tokens, symbols_for
from specster.workspace import Workspace


def test_python_symbols_include_classes_methods_and_functions() -> None:
    src = (
        b"class Report:\n"
        b"    def to_csv(self, sep: str) -> str:\n"
        b"        return ''\n"
        b"\n"
        b"def load(path):\n"
        b"    pass\n"
    )
    assert symbols_for("a.py", src) == [
        "class Report:",
        "  def to_csv(self, sep: str) -> str:",
        "def load(path):",
    ]


def test_typescript_exported_function_is_found() -> None:
    src = b"export function exportCsv(rows: Row[]): string {\n  return '';\n}\n"
    assert symbols_for("a.ts", src) == ["export function exportCsv(rows: Row[]): string {"]


def test_unknown_language_has_no_symbols() -> None:
    assert symbols_for("notes.txt", b"hello") == []


def test_small_repo_fits_with_symbols(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("def main():\n    pass\n")
    m = build_repo_map(Workspace(tmp_path), max_tokens=1000)
    assert m.text == "app.py\n  def main():"
    assert m.truncation is None


def test_over_budget_drops_symbols_and_says_so(tmp_path: Path) -> None:
    for i in range(30):
        (tmp_path / f"m{i}.py").write_text("".join(f"def f{j}():\n    pass\n" for j in range(20)))
    m = build_repo_map(Workspace(tmp_path), max_tokens=150)
    assert "def f0" not in m.text
    assert m.truncation is not None and "symbols omitted" in m.truncation


def test_far_over_budget_cuts_deep_paths_and_counts_them(tmp_path: Path) -> None:
    deep = tmp_path / "pkg" / "deep" / "deeper"
    deep.mkdir(parents=True)
    for i in range(200):
        (deep / f"file_{i:03}.py").write_text("x = 1\n")
    m = build_repo_map(Workspace(tmp_path), max_tokens=40)
    assert "more files under" in m.text
    assert m.truncation is not None and "depth" in m.truncation


@pytest.mark.parametrize(("text", "tokens"), [("", 1), ("abc", 1), ("abcd", 2), ("a" * 7, 2)])
def test_estimate_tokens_is_a_quarter_of_the_length_rounded_down_plus_one(
    text: str, tokens: int
) -> None:
    assert estimate_tokens(text) == tokens


def test_a_signature_with_invalid_utf8_is_decoded_with_replacement() -> None:
    assert symbols_for("a.py", b"def f\xff():\n    pass\n") == ["def f\ufffd():"]


def test_an_export_without_a_symbol_does_not_hide_the_next_one() -> None:
    src = b"export const a = 1;\nexport function f(): void {}\n"
    assert symbols_for("a.ts", src) == ["export function f(): void {}"]


def _tree(root: Path, names: list[str]) -> Workspace:
    for name in names:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("def f():\n    pass\n")
    return Workspace(root)


_NESTED = [
    "a.py",
    "d1/x.py",
    "d1/y.py",
    "d1/s/p.py",
    "d1/s/q.py",
    "d1/s/t/u1.py",
    "d1/s/t/u2.py",
    "d1/s/t/u3.py",
    "d2/z.py",
]
_NESTED_PATHS = "\n".join(sorted(_NESTED))


@pytest.mark.parametrize(
    ("budget", "text", "truncation"),
    [
        (
            47,
            "\n".join(
                f"{p}\n  def f():"
                for p in [
                    "a.py",
                    "d1/s/p.py",
                    "d1/s/q.py",
                    "d1/s/t/u1.py",
                    "d1/s/t/u2.py",
                    "d1/s/t/u3.py",
                    "d1/x.py",
                    "d1/y.py",
                    "d2/z.py",
                ]
            ),
            None,
        ),
        (46, _NESTED_PATHS, "symbols omitted for all 9 files"),
        (22, _NESTED_PATHS, "symbols omitted for all 9 files"),
        (
            21,
            "a.py\nd1/s/p.py\nd1/s/q.py\nd1/x.py\nd1/y.py\nd2/z.py\n"
            "\u2026 3 more files under d1/s/t/",
            "symbols omitted; paths deeper than depth 3 summarized",
        ),
        (
            20,
            "a.py\nd1/s/p.py\nd1/s/q.py\nd1/x.py\nd1/y.py\nd2/z.py\n"
            "\u2026 3 more files under d1/s/t/",
            "symbols omitted; paths deeper than depth 3 summarized",
        ),
        (
            19,
            "a.py\nd1/x.py\nd1/y.py\nd2/z.py\n\u2026 5 more files under d1/s/",
            "symbols omitted; paths deeper than depth 2 summarized",
        ),
        (
            14,
            "a.py\nd1/x.py\nd1/y.py\nd2/z.py\n\u2026 5 more files under d1/s/",
            "symbols omitted; paths deeper than depth 2 summarized",
        ),
        (
            13,
            "\u2026 1 files under a.py\n\u2026 7 files under d1\n\u2026 1 files under d2",
            "only top-level directory counts fit (depth 0)",
        ),
        (
            1,
            "\u2026 1 files under a.py\n\u2026 7 files under d1\n\u2026 1 files under d2",
            "only top-level directory counts fit (depth 0)",
        ),
    ],
)
def test_repo_map_degrades_one_step_at_each_budget(
    tmp_path: Path, budget: int, text: str, truncation: str | None
) -> None:
    got = build_repo_map(_tree(tmp_path, _NESTED), max_tokens=budget)
    assert got == RepoMap(text, truncation, 9)


_WIDE = [f"a/f{i:02}.py" for i in range(8)] + [f"b/g{i:02}.py" for i in range(8)] + ["c/x/y.py"]


_WIDE_DEPTH_ONE = (
    "\u2026 8 more files under a/\n\u2026 8 more files under b/\n\u2026 1 more files under c/"
)
_WIDE_DEPTH_ZERO = "\u2026 8 files under a\n\u2026 8 files under b\n\u2026 1 files under c"


@pytest.mark.parametrize(
    ("budget", "text", "truncation"),
    [
        (38, _WIDE_DEPTH_ONE, "symbols omitted; paths deeper than depth 1 summarized"),
        (18, _WIDE_DEPTH_ONE, "symbols omitted; paths deeper than depth 1 summarized"),
        (17, _WIDE_DEPTH_ZERO, "only top-level directory counts fit (depth 0)"),
    ],
)
def test_repo_map_reaches_depth_one_before_giving_up(
    tmp_path: Path, budget: int, text: str, truncation: str
) -> None:
    got = build_repo_map(_tree(tmp_path, _WIDE), max_tokens=budget)
    assert got == RepoMap(text, truncation, 17)
