import contextlib
import math
import os
import stat
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from specster import evidence_run
from specster.browser import INSTALL_MAX_S, SCRIPT, BrowserEnv
from specster.config import BuildConfig, Config, PreviewConfig
from specster.evidence import EvidenceRun
from specster.evidence_run import CaptureSetup, EvidenceCapture, enclose
from specster.git import BOT_EMAIL, Author
from specster.sandbox import RunResult
from specster.schemas import EvidencePage, EvidenceRequest

PREVIEW = PreviewConfig(serve_command=["serve"], ready_url="http://127.0.0.1:8000/")
PAGES = [EvidencePage(name="home", path="/", why="w")]
REQUESTS = [EvidenceRequest(name="users", method="GET", path="/users", why="w")]
BROWSER = BrowserEnv(Path("/b/python"), Path("/b/browsers"))


def result(
    output: str = "",
    exit_code: int | None = 0,
    timed_out: bool = False,
    truncation: str | None = None,
) -> RunResult:
    return RunResult(("x",), exit_code, output, timed_out, truncation, 0.0)


class FakeSandbox:
    """Records what the capture asks of the sandbox; `results` are the answers to `run`."""

    def __init__(self, results: Sequence[RunResult] = (), gid: int | None = None) -> None:
        self.identity = None if gid is None else SimpleNamespace(gid=gid)
        self.results = list(results)
        self.events: list[tuple[Any, ...]] = []

    def run(
        self, argv: Sequence[str], cwd: Path, home: Path, label: str, reap: bool = True
    ) -> RunResult:
        self.events.append(("run", list(argv), cwd, home, label, reap))
        return self.results.pop(0) if self.results else result()

    def hand_over(self, tree: Path) -> None:
        self.events.append(("hand_over", tree))

    def new_home(self, parent: Path, name: str) -> Path:
        self.events.append(("new_home", parent, name))
        return parent / name

    def start(self, argv: Sequence[str], cwd: Path, home: Path, label: str) -> str:
        self.events.append(("start", list(argv), cwd, home, label))
        return "server"


def capture(
    tmp_path: Path,
    sandbox: FakeSandbox | None = None,
    preview: PreviewConfig | None = PREVIEW,
    time_left: Callable[[], float] | None = None,
    install_browser: Callable[[float], BrowserEnv | str] = lambda _: BROWSER,
    setup_command: list[str] | None = None,
) -> EvidenceCapture:
    cfg = Config(build=BuildConfig(preview=preview, setup_command=setup_command))
    setup = CaptureSetup(
        cfg,
        None,  # type: ignore[arg-type]
        tmp_path,
        "bot",
        time_left,
        install_browser,
        "the run",
    )
    return EvidenceCapture(setup, lambda: sandbox or FakeSandbox(), [], [])  # type: ignore[arg-type,return-value]


class FakeGit:
    def __init__(self) -> None:
        self.exports: list[tuple[str, Path, Path]] = []

    def export_tree(self, commit: str, into: Path, index: Path) -> None:
        self.exports.append((commit, into, index))


class Seeded:
    """Stands in for the `Git` of the exported tree."""

    made: list[tuple[Path, Author, Path]] = []
    seeds: list[str] = []

    def __init__(self, tree: Path, author: Author, home: Path) -> None:
        self.made.append((tree, author, home))

    def seed(self, message: str) -> None:
        self.seeds.append(message)


@pytest.fixture
def seeded(monkeypatch: pytest.MonkeyPatch) -> type[Seeded]:
    Seeded.made, Seeded.seeds = [], []
    monkeypatch.setattr(evidence_run, "Git", Seeded)
    return Seeded


def test_enclose_exports_the_commit_through_its_own_index_and_seeds_a_repo_of_its_own(
    tmp_path: Path, seeded: type[Seeded]
) -> None:
    git = FakeGit()
    enclosure = tmp_path / "evidence-head"
    tree = enclose(git, "bot", FakeSandbox(), enclosure, "abc123")  # type: ignore[arg-type]
    assert tree == enclosure / "tree" and tree.is_dir()
    assert git.exports == [("abc123", tree, enclosure / "index")]
    assert seeded.made == [(tree, Author("bot", BOT_EMAIL), enclosure / "git-home")]
    assert seeded.seeds == ["specster: abc123"]


@pytest.mark.usefixtures("seeded")
def test_enclose_is_never_open_to_others_not_even_before_it_is_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    modes: list[int] = []
    real = Path.chmod

    def spy(self: Path, mode: int, *, follow_symlinks: bool = True) -> None:
        modes.append(stat.S_IMODE(self.stat().st_mode))
        real(self, mode, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "chmod", spy)
    previous = os.umask(0)
    try:
        enclose(FakeGit(), "bot", FakeSandbox(), tmp_path / "e", "c")  # type: ignore[arg-type]
    finally:
        os.umask(previous)
    assert modes == [0o750]
    assert stat.S_IMODE((tmp_path / "e").stat().st_mode) == 0o750


@pytest.mark.usefixtures("seeded")
def test_enclose_gives_the_group_of_the_slot_the_directory_without_following_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chowns: list[tuple[Path, int, int, bool]] = []

    def chown(path: Path, uid: int, gid: int, *, follow_symlinks: bool) -> None:
        chowns.append((path, uid, gid, follow_symlinks))

    monkeypatch.setattr(os, "chown", chown)
    enclosure = tmp_path / "e"
    enclose(FakeGit(), "bot", FakeSandbox(gid=4321), enclosure, "c")  # type: ignore[arg-type]
    assert chowns == [(enclosure, -1, 4321, False)]


@pytest.mark.parametrize(("left", "out"), [(None, False), (2.0, False), (1.0, False)])
def test_time_left_above_zero_is_not_out_of_time(
    tmp_path: Path, left: float | None, out: bool
) -> None:
    time_left = None if left is None else (lambda: left)
    assert capture(tmp_path, time_left=time_left)._out_of_time() is out


@pytest.mark.parametrize("left", [0.0, -3.0])
def test_no_time_left_is_out_of_time(tmp_path: Path, left: float) -> None:
    assert capture(tmp_path, time_left=lambda: left)._out_of_time() is True


def test_evidence_without_a_preview_is_a_warning_and_nothing_runs(tmp_path: Path) -> None:
    cap = capture(tmp_path, preview=None)
    assert cap.collect("a", "b", REQUESTS, []) is None
    assert cap.warnings == ["the spec lists evidence, but build.preview is not set: none collected"]


class FakeCollect:
    """Stands in for `evidence.collect`; calls the side callbacks it is told to."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, sides: Sequence[str] = ()) -> None:
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.clients: list[httpx.Client] = []
        self.sides = sides
        monkeypatch.setattr(evidence_run, "collect", self)

    def __call__(self, start_side: Callable[[str], Any], *args: Any, **kwargs: Any) -> EvidenceRun:
        self.calls.append((args, kwargs))
        self.clients.append(args[2])
        for side in self.sides:
            start_side(side)
            kwargs["shoot"](side)
        return EvidenceRun((), (), {})


def test_the_requests_run_through_a_client_that_ignores_the_proxy_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeCollect(monkeypatch)
    cap = capture(tmp_path)
    assert cap.collect("a", "b", REQUESTS, []) == EvidenceRun((), (), {})
    assert fake.clients[0].trust_env is False


def test_the_run_gets_the_build_clock_or_an_endless_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeCollect(monkeypatch)
    clock = lambda: 5.0  # noqa: E731
    capture(tmp_path, time_left=clock).collect("a", "b", REQUESTS, [])
    capture(tmp_path).collect("a", "b", REQUESTS, [])
    assert fake.calls[0][0][3] is clock
    assert fake.calls[1][0][3]() == math.inf


def test_each_side_is_shot_with_its_own_name_and_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    FakeCollect(monkeypatch, sides=["base", "head"])
    seen: list[tuple[Any, ...]] = []

    def start(_self: Any, _sandbox: Any, _preview: Any, side: str, commit: str, *rest: Any) -> Any:
        rest[-1][side] = tmp_path / side
        seen.append(("start", side, commit))
        return None, None

    def shoot(_self: Any, _sandbox: Any, *args: Any) -> Any:
        seen.append(("shoot", *args[:2], *args[3:]))
        return {}, ""

    monkeypatch.setattr(EvidenceCapture, "_start_side", start)
    monkeypatch.setattr(EvidenceCapture, "_shoot", shoot)
    capture(tmp_path).collect("BASE", "HEAD", [], PAGES)
    assert seen == [
        ("start", "base", "BASE"),
        ("shoot", BROWSER, PREVIEW, "base", tmp_path / "base"),
        ("start", "head", "HEAD"),
        ("shoot", BROWSER, PREVIEW, "head", tmp_path / "head"),
    ]


def test_a_side_directory_that_is_already_gone_is_no_error_when_cleaning_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    FakeCollect(monkeypatch, sides=["base"])

    def start(_self: Any, _sandbox: Any, _preview: Any, side: str, _commit: str, *rest: Any) -> Any:
        enclosures, _failed, homes = rest
        enclosures.append(tmp_path / "never-made")
        homes[side] = tmp_path
        return None, "why"

    def shoot(*_: Any) -> Any:
        return {}, ""

    monkeypatch.setattr(EvidenceCapture, "_start_side", start)
    monkeypatch.setattr(EvidenceCapture, "_shoot", shoot)
    cap = capture(tmp_path)
    assert cap.collect("a", "b", [], PAGES) == EvidenceRun((), (), {})
    assert cap.warnings == []


@pytest.fixture
def spans(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    names: list[str] = []

    @contextlib.contextmanager
    def fake(name: str) -> Iterator[None]:
        names.append(name)
        yield

    monkeypatch.setattr(evidence_run, "span", fake)
    return names


def test_the_browser_install_has_a_span_of_its_own(tmp_path: Path, spans: list[str]) -> None:
    assert capture(tmp_path)._install_browser() == BROWSER
    assert spans == ["browser install"]


def test_the_install_gets_the_cap_when_the_run_has_no_clock(tmp_path: Path) -> None:
    given: list[float] = []

    def install(timeout_s: float) -> BrowserEnv:
        given.append(timeout_s)
        return BROWSER

    capture(tmp_path, install_browser=install)._install_browser()
    capture(tmp_path, install_browser=install, time_left=lambda: 7.0)._install_browser()
    assert given == [INSTALL_MAX_S, 7.0]


def test_shoot_runs_the_script_as_the_slot_in_its_home_and_keeps_its_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = FakeSandbox([result("log\n")])
    read: list[tuple[Path, Sequence[EvidencePage], str]] = []

    def read_shots(out: Path, pages: Sequence[EvidencePage], side: str) -> dict[str, Any]:
        read.append((out, pages, side))
        return {}

    monkeypatch.setattr(evidence_run, "read_shots", read_shots)
    shots, log = capture(tmp_path)._shoot(sandbox, BROWSER, PREVIEW, PAGES, "head", tmp_path)  # type: ignore[arg-type]
    assert shots == {} and log == "log\n"
    [(kind, argv, cwd, home, label, reap)] = sandbox.events
    assert kind == "run" and (cwd, home, label, reap) == (tmp_path, tmp_path, "browser head", False)
    assert argv == [
        "/usr/bin/env",
        "PLAYWRIGHT_BROWSERS_PATH=/b/browsers",
        "/b/python",
        "-I",
        str(SCRIPT),
        "http://127.0.0.1:8000",
        str(tmp_path / "shots"),
        '[{"name": "home", "path": "/"}]',
        "6000",
        "30",
    ]
    assert read == [(tmp_path / "shots", PAGES, "head")]


def test_shoot_reports_a_cut_output_and_a_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(evidence_run, "read_shots", lambda *_: {})
    cap = capture(tmp_path)
    sandbox = FakeSandbox([result("out", timed_out=True, truncation="output cut at 5 KB")])
    _, log = cap._shoot(sandbox, BROWSER, PREVIEW, PAGES, "base", tmp_path)  # type: ignore[arg-type]
    assert log == "out\nbrowser base: timed out\n"
    assert cap.truncations == ["output cut at 5 KB"]
    cap._shoot(FakeSandbox([result("fine")]), BROWSER, PREVIEW, PAGES, "base", tmp_path)  # type: ignore[arg-type]
    assert cap.truncations == ["output cut at 5 KB"]


def test_start_side_hands_over_the_tree_and_starts_the_server_in_a_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = tmp_path / "evidence-head" / "tree"
    monkeypatch.setattr(evidence_run, "enclose", lambda *_: tree)
    sandbox = FakeSandbox()
    cap = capture(tmp_path)
    enclosures: list[Path] = []
    homes: dict[str, Path] = {}
    got: Any = cap._start_side(sandbox, PREVIEW, "head", "c", enclosures, {}, homes)  # type: ignore[arg-type]
    home = tmp_path / "evidence-head" / "home"
    assert got == ("server", None) and homes == {"head": home}
    assert enclosures == [tmp_path / "evidence-head"]
    assert sandbox.events == [
        ("hand_over", tree),
        ("new_home", tmp_path / "evidence-head", "home"),
        ("start", ["serve"], tree, home, "serve head"),
    ]


@pytest.mark.parametrize(
    ("timed_out", "why"),
    [(False, "setup_command failed (exit 2)"), (True, "setup_command failed (exit 2, timed out)")],
)
def test_a_failing_setup_names_the_step_and_whether_it_timed_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timed_out: bool, why: str
) -> None:
    monkeypatch.setattr(evidence_run, "enclose", lambda *_: tmp_path / "tree")
    sandbox = FakeSandbox([result("no db", exit_code=2, timed_out=timed_out, truncation="cut")])
    cap = capture(tmp_path, setup_command=["make", "setup"])
    failed: dict[str, str] = {}
    got = cap._start_side(sandbox, PREVIEW, "base", "c", [], failed, {})  # type: ignore[arg-type]
    assert got == (None, why) and failed == {"base": "no db"}
    assert cap.truncations == ["cut"]
    assert [e[4] for e in sandbox.events if e[0] == "run"] == ["setup base"]
