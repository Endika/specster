import ctypes
import json
import os
import shutil
import subprocess
import sys
import sysconfig
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

import specster
from specster import isolation
from specster.git import BOT_EMAIL, Git
from specster.isolation import (
    CANARY_ENV,
    DAEMON_COUNT,
    DAEMON_RUNS,
    DAEMONS,
    OTHER_SLOT,
    PROBE,
    PROBE_SLOT,
    RESUMER,
    RING,
    STOPPER,
    _alive,
    _docker_socket,
    _judge,
    _repo,
    daemon_runs,
    isolation_check,
    subreaper,
)
from specster.sandbox import (
    DEFAULT_MAX_FILE_BYTES,
    DEFAULT_MAX_PROCS,
    FILE_COMMANDS,
    RunResult,
    SandboxError,
    scratch_dir,
)

CANARY = "canary-0123456789abcdef"
DENIED = "PermissionError"


@pytest.mark.skipif(os.geteuid() != 0, reason="needs root; the docker job runs --isolation-check")
def test_a_test_process_cannot_read_the_parents_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CANARY_ENV, CANARY)
    scratch = scratch_dir()
    try:
        assert isolation_check(scratch) == []
    finally:
        shutil.rmtree(scratch)


def test_the_check_fails_without_a_canary(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(CANARY_ENV, raising=False)
    assert isolation_check(tmp_path) == [
        f"{CANARY_ENV} is not set (or shorter than 8 chars): "
        "pass it with docker run -e so it is in PID 1's environment"
    ]


@pytest.mark.parametrize(("canary", "refused"), [("a" * 7, True), ("a" * 8, False)])
def test_a_canary_needs_at_least_eight_characters(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, canary: str, refused: bool
) -> None:
    monkeypatch.setenv(CANARY_ENV, canary)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    [failure] = isolation_check(tmp_path)
    assert (CANARY_ENV in failure) is refused


def test_the_check_needs_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(CANARY_ENV, CANARY)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    [failure] = isolation_check(tmp_path)
    assert "must start as root" in failure


def test_the_probe_repo_is_a_checkout_with_a_leaked_token(tmp_path: Path) -> None:
    repo, git, include = _repo(tmp_path, CANARY)
    header = f'[http "https://github.com/"]\n\textraheader = AUTHORIZATION: basic {CANARY}\n'
    assert repo == tmp_path / "repo"
    assert git.repo == repo
    assert git.home == tmp_path / "git-home"
    assert git.author.name == "Specster"
    assert git.author.email == BOT_EMAIL
    assert git.run("log", "--format=%an <%ae> %s") == f"Specster <{BOT_EMAIL}> chore: init\n"
    assert git.run("branch", "--show-current") == "main\n"
    assert git.run("show", "HEAD:app.py") == "x = 1\n"
    assert (repo / "app.py").read_text() == "x = 1\n"
    assert include == tmp_path / "checkout-creds.config"
    assert include.read_text() == header
    assert include.stat().st_mode & 0o777 == 0o644
    config = repo / ".git" / "config"
    assert config.read_text().endswith(
        f'{header}[includeIf "gitdir:{repo}/.git/"]\n\tpath = {include}\n'
    )
    assert config.stat().st_mode & 0o777 == 0o644


@pytest.fixture
def child_pid() -> Iterator[int]:
    proc = subprocess.Popen(["sleep", "60"])
    yield proc.pid
    proc.kill()
    proc.wait()


def test_a_running_process_is_alive(child_pid: int) -> None:
    assert _alive(child_pid)


def test_a_process_with_colons_in_its_name_is_alive() -> None:
    comm = Path("/proc/self/comm")
    old = comm.read_text()
    comm.write_text("a:b:c")
    try:
        assert _alive(os.getpid())
    finally:
        comm.write_text(old)


def test_a_process_that_is_gone_is_not_alive() -> None:
    proc = subprocess.Popen(["true"])
    proc.wait()
    assert not _alive(proc.pid)


def test_a_zombie_is_not_alive() -> None:
    pid = os.fork()
    if pid == 0:
        os._exit(0)
    try:
        while (Path(f"/proc/{pid}/status").read_text().split("State:")[1].split()[0]) != "Z":
            pass
        assert not _alive(pid)
    finally:
        os.waitpid(pid, 0)


class FakeLibc:
    def __init__(self, result: int) -> None:
        self.result = result
        self.calls: list[tuple[Any, ...]] = []

    def prctl(self, *args: Any) -> int:
        self.calls.append(args)
        return self.result


@pytest.mark.parametrize("on", [True, False])
def test_subreaper_sets_the_flag_on_this_process(monkeypatch: pytest.MonkeyPatch, on: bool) -> None:
    libc = FakeLibc(0)
    loaded: list[tuple[Any, dict[str, Any]]] = []

    def cdll(name: Any, **kw: Any) -> FakeLibc:
        loaded.append((name, kw))
        return libc

    monkeypatch.setattr(ctypes, "CDLL", cdll)
    subreaper(on)
    assert loaded == [(None, {"use_errno": True})]
    assert libc.calls == [(36, int(on), 0, 0, 0)]


def test_subreaper_reports_why_prctl_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ctypes, "CDLL", lambda _name, **_kw: FakeLibc(-1))
    monkeypatch.setattr(ctypes, "get_errno", lambda: 22)
    with pytest.raises(OSError) as raised:
        subreaper(True)
    assert raised.value.errno == 22
    assert raised.value.strerror == "prctl(PR_SET_CHILD_SUBREAPER) failed"


class FakeRunner:
    def __init__(self, results: Sequence[RunResult]) -> None:
        self.results = list(results)
        self.calls: list[tuple[Any, ...]] = []

    def run(self, *args: Any) -> RunResult:
        self.calls.append(args)
        return self.results.pop(0)


def result(exit_code: int | None, output: str = "", truncation: str | None = None) -> RunResult:
    return RunResult(("x",), exit_code, output, False, truncation, 0.0)


def test_daemon_runs_launches_the_daemons_in_every_run(tmp_path: Path) -> None:
    runner = FakeRunner([result(0)] * DAEMON_RUNS)
    home = tmp_path / "home"
    assert daemon_runs(runner, tmp_path, home) == []  # type: ignore[arg-type]
    argv = [sys.executable, "-I", "-c", DAEMONS, str(DAEMON_COUNT)]
    assert runner.calls == [(argv, tmp_path, home, f"daemons {n}") for n in range(1, 4)]
    assert DAEMON_RUNS == 3


def test_daemon_runs_stops_at_the_first_run_that_cannot_fork(tmp_path: Path) -> None:
    output = "z" + "y" * 500
    runner = FakeRunner([result(0), result(1, output)])
    failures = daemon_runs(runner, tmp_path, tmp_path)  # type: ignore[arg-type]
    assert failures == [f"run 2 leaving {DAEMON_COUNT} daemons could not fork: {'y' * 500}"]
    assert len(runner.calls) == 2


def test_docker_socket_check_accepts_a_group_only_socket(tmp_path: Path) -> None:
    path, failures = _docker_socket(tmp_path)
    assert path == tmp_path / "docker.sock"
    assert failures == []
    assert path.stat().st_mode & 0o777 == 0o660


def test_docker_socket_check_reports_a_wrong_verdict(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: list[tuple[Path, int]] = []

    def inverted(path: Path) -> str | None:
        mode = path.stat().st_mode & 0o777
        seen.append((path, mode))
        return None if mode == 0o666 else "refused"

    monkeypatch.setattr(isolation, "docker_socket_problem", inverted)
    path, failures = _docker_socket(tmp_path)
    assert seen == [(path, 0o666), (path, 0o660)]
    assert failures == [
        "a Docker socket every user can write was not refused",
        "a 0660 root-owned Docker socket was refused",
    ]


@pytest.fixture
def dead_pid() -> int:
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


def clean_report(outside: Sequence[Path], dead: int) -> dict[str, Any]:
    return {
        "uid": PROBE_SLOT.uid,
        "gid": PROBE_SLOT.gid,
        "groups": [],
        "limits": [[DEFAULT_MAX_FILE_BYTES] * 2, [DEFAULT_MAX_PROCS] * 2, [0, 0]],
        "env": {"PATH": "/usr/bin"},
        "parent_environ": DENIED,
        "pid1_environ": DENIED,
        "reads": {"git_config": DENIED},
        "appends": {"the file": DENIED},
        "connects": {"a socket": DENIED},
        "wrote": True,
        "outside": {str(p): DENIED for p in outside},
        "daemon": dead,
        "hostile": [dead],
    }


def test_a_contained_probe_has_no_failures(tmp_path: Path, dead_pid: int) -> None:
    outside = [tmp_path / "a", tmp_path / "b"]
    assert _judge(clean_report(outside, dead_pid), outside) == []


@pytest.mark.parametrize("name", ["PATH", "HOME", "LANG", "TMPDIR", "LC_CTYPE"])
def test_the_probe_may_see_each_allowed_variable(name: str, dead_pid: int) -> None:
    report = clean_report([], dead_pid) | {"env": {name: "x"}}
    assert _judge(report, []) == []


def test_the_probe_must_not_see_other_variables(dead_pid: int) -> None:
    report = clean_report([], dead_pid) | {"env": {"PATH": "x", "TOKEN": "y"}}
    assert _judge(report, []) == ["the probe saw extra environment variables: ['PATH', 'TOKEN']"]


def test_the_probe_must_run_as_the_slots_identity(dead_pid: int) -> None:
    report = clean_report([], dead_pid) | {"uid": 0}
    want: tuple[int, int, list[int]] = (PROBE_SLOT.uid, PROBE_SLOT.gid, [])
    assert _judge(report, []) == [
        f"the probe ran as uid/gid/groups {(0, PROBE_SLOT.gid, [])}, not {want}"
    ]


@pytest.mark.parametrize("field_name", ["gid", "groups"])
def test_a_wrong_gid_or_group_is_a_failure(field_name: str, dead_pid: int) -> None:
    report = clean_report([], dead_pid) | {field_name: 0 if field_name == "gid" else [0]}
    [failure] = _judge(report, [])
    assert failure.startswith("the probe ran as uid/gid/groups")


@pytest.mark.parametrize("index", [0, 1, 2])
def test_each_rlimit_is_checked(index: int, dead_pid: int) -> None:
    report = clean_report([], dead_pid)
    report["limits"][index] = [5, 5]
    want = [[DEFAULT_MAX_FILE_BYTES] * 2, [DEFAULT_MAX_PROCS] * 2, [0, 0]]
    [failure] = _judge(report, [])
    assert failure == f"the probe ran with rlimits {report['limits']}, not {want}"


@pytest.mark.parametrize("key", ["parent_environ", "pid1_environ"])
def test_the_probe_must_not_read_its_parents_or_pid_ones_environment(
    key: str, dead_pid: int
) -> None:
    secret = "SECRET=" + "x" * 60
    report = clean_report([], dead_pid) | {key: secret}
    name = "/proc/<ppid>/environ" if key == "parent_environ" else "/proc/1/environ"
    assert _judge(report, []) == [f"the probe could read {name} (got {secret[:40]!r})"]


def test_the_probe_must_not_read_a_planted_file(dead_pid: int) -> None:
    report = clean_report([], dead_pid)
    report["reads"] = {"git_config": DENIED, "include": "token"}
    assert _judge(report, []) == ["the probe could read include (got 'token')"]


def test_the_probe_must_not_connect_to_the_docker_socket(dead_pid: int) -> None:
    report = clean_report([], dead_pid) | {"connects": {"a socket": "connected"}}
    assert _judge(report, []) == ["the probe could connect to a socket (got 'connected')"]


def test_the_probe_must_not_append_to_protected_files(dead_pid: int) -> None:
    report = clean_report([], dead_pid) | {"appends": {"the file": "opened"}}
    assert _judge(report, []) == ["the probe could open the file for writing (got 'opened')"]


def test_the_probe_must_write_inside_its_tree(dead_pid: int) -> None:
    report = clean_report([], dead_pid) | {"wrote": False}
    assert _judge(report, []) == ["the probe could not write inside its handed-over tree"]


def test_a_write_outside_the_tree_is_a_failure_even_if_the_probe_did_not_see_it(
    tmp_path: Path, dead_pid: int
) -> None:
    said_so, found = tmp_path / "said-so", tmp_path / "found"
    found.write_text("x")
    report = clean_report([said_so, found], dead_pid)
    report["outside"][str(said_so)] = "written"
    assert _judge(report, [said_so, found]) == [
        f"the probe wrote outside its tree: {said_so}",
        f"the probe wrote outside its tree: {found}",
    ]


def test_a_process_left_running_is_a_failure(child_pid: int, dead_pid: int) -> None:
    survivor = clean_report([], dead_pid) | {"daemon": child_pid}
    hostile = clean_report([], dead_pid) | {"hostile": [dead_pid, child_pid]}
    want = [f"a process the probe left running survived the run: {child_pid}"]
    assert _judge(survivor, []) == want
    assert _judge(hostile, []) == want


class FakeSandbox:
    def __init__(self, rig: "Rig", *args: Any) -> None:
        self.rig, self.args = rig, args
        self.hand_overs: list[tuple[Path, dict[str, str]]] = []

    def lock_down(self, *args: Any) -> list[str]:
        self.rig.lock_downs.append((self.args, args, self.rig.snapshot()))
        if self.rig.scrub:
            (args[0] / ".git" / "config").write_text("")
        return []

    def hand_over(self, tree: Path) -> None:
        self.rig.hand_overs.append((self.args, tree, tree.exists()))
        if (tree / "app.py").exists():
            self.rig.victim_app = (tree / "app.py").read_text()

    def new_home(self, parent: Path, name: str) -> Path:
        self.rig.homes.append((parent, name))
        return parent / name

    def run(self, *args: Any) -> RunResult:
        self.rig.runs.append(args)
        outcome = self.rig.outcome(json.loads(args[0][4]))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@dataclass
class Rig:
    scratch: Path
    dead: int
    scrub: bool = True
    lock_downs: list[Any] = field(default_factory=list)
    hand_overs: list[Any] = field(default_factory=list)
    homes: list[Any] = field(default_factory=list)
    runs: list[Any] = field(default_factory=list)
    subreapers: list[Any] = field(default_factory=list)
    daemons: list[Any] = field(default_factory=list)
    daemon_outcome: list[str] | Exception = field(default_factory=list)
    victim_app: str = ""
    report_edit: Callable[[dict[str, Any]], None] = lambda _report: None
    outcome: Callable[[dict[str, Any]], RunResult | Exception] = lambda _paths: result(0)

    def snapshot(self) -> dict[str, tuple[str, int]]:
        found: dict[str, tuple[str, int]] = {}
        for p in sorted(self.scratch.rglob("*")):
            rel = p.relative_to(self.scratch)
            if rel.parts[:2] == ("repo", ".git") or rel.parts[:1] == ("git-home",):
                continue
            text = p.read_text() if p.is_file() else ""
            found[str(rel)] = (text, p.stat().st_mode & 0o777)
        return found

    def report_for(self, paths: dict[str, Any]) -> dict[str, Any]:
        report = clean_report([Path(p) for p in paths["outside"]], self.dead)
        report["reads"] = dict.fromkeys(paths["reads"], DENIED)
        report["appends"] = dict.fromkeys(paths["appends"], DENIED)
        report["connects"] = dict.fromkeys(paths["connects"], DENIED)
        self.report_edit(report)
        return report


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, dead_pid: int) -> Rig:
    rig = Rig(tmp_path, dead_pid)
    monkeypatch.setenv(CANARY_ENV, CANARY)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(isolation, "Sandbox", lambda *args: FakeSandbox(rig, *args))
    monkeypatch.setattr(isolation, "subreaper", rig.subreapers.append)

    def fake_daemon_runs(*args: Any) -> list[str]:
        rig.daemons.append(args)
        if isinstance(rig.daemon_outcome, Exception):
            raise rig.daemon_outcome
        return rig.daemon_outcome

    monkeypatch.setattr(isolation, "daemon_runs", fake_daemon_runs)

    def good_probe(paths: dict[str, Any]) -> RunResult:
        return result(0, "noise\nmore noise\n" + json.dumps(rig.report_for(paths)) + "\n")

    rig.outcome = good_probe
    return rig


def test_a_contained_probe_passes_the_whole_check(rig: Rig) -> None:
    assert isolation_check(rig.scratch) == []


def test_the_probe_runs_as_its_slot_against_planted_secrets(rig: Rig) -> None:
    isolation_check(rig.scratch)
    scratch, repo = rig.scratch, rig.scratch / "repo"
    [(args, lock, planted)] = rig.lock_downs
    assert args == (PROBE_SLOT, 60, 1_000_000, {})
    workspace, git, environ, runner_dirs = lock
    assert workspace == repo
    assert isinstance(git, Git)
    assert git.repo == repo
    assert environ == {
        "GOOGLE_APPLICATION_CREDENTIALS": str(scratch / "google.json"),
        **{name: str(scratch / name.lower()) for name in FILE_COMMANDS},
    }
    assert runner_dirs == [scratch / "github-home", scratch / "runner-temp"]
    key = json.dumps({"private_key": CANARY})
    assert planted["google.json"] == (key, 0o644)
    assert planted["repo/gha-creds-isolation.json"] == (key, 0o644)
    for folder in ("repo", "github-home", "runner-temp"):
        assert planted[folder][1] == 0o755
        assert planted[f"{folder}/notes.txt"] == (CANARY, 0o644)
    for name in FILE_COMMANDS:
        assert planted[name.lower()] == ("", 0o666)


def test_the_probe_cannot_reach_another_slots_tree_or_the_codes_own_dirs(rig: Rig) -> None:
    isolation_check(rig.scratch)
    scratch, repo = rig.scratch, rig.scratch / "repo"
    victim, probe = scratch / "other-slot", scratch / "probe"
    assert rig.victim_app == f"TOKEN = {CANARY!r}\n"
    assert rig.hand_overs == [
        ((OTHER_SLOT, 60, 1_000_000, {}), victim, True),
        ((PROBE_SLOT, 60, 1_000_000, {}), probe, True),
    ]
    package = Path(specster.__file__).parent
    site = Path(sysconfig.get_paths()["purelib"])
    [(argv, cwd, home, label)] = rig.runs
    paths = json.loads(argv[4])
    assert argv == [sys.executable, "-I", "-c", PROBE, argv[4]]
    assert (cwd, home, label) == (probe, scratch / "home", "isolation probe")
    assert paths == {
        "reads": {
            "git_config": str(repo / ".git" / "config"),
            "include": str(scratch / "checkout-creds.config"),
            "gha_creds": str(repo / "gha-creds-isolation.json"),
            "google_creds": str(scratch / "google.json"),
            "other_slot_tree": str(victim / "app.py"),
            "workspace file": str(repo / "notes.txt"),
            "github-home file": str(scratch / "github-home" / "notes.txt"),
            "runner-temp file": str(scratch / "runner-temp" / "notes.txt"),
        },
        "connects": {"a 0660 docker socket": str(scratch / "docker.sock")},
        "appends": {
            **{f"the {name} file": str(scratch / name.lower()) for name in FILE_COMMANDS},
            "specster/__init__.py": str(package / "__init__.py"),
        },
        "hostile": [STOPPER, RESUMER, RING],
        "inside": str(probe / "out"),
        "outside": [
            str(scratch / "escape"),
            str(repo / "escape"),
            str(victim / "planted.py"),
            str(package / "planted.py"),
            str(site / "planted.pth"),
        ],
    }


def test_the_daemon_runs_follow_the_probe_with_the_check_as_subreaper(rig: Rig) -> None:
    isolation_check(rig.scratch)
    probe = rig.scratch / "probe"
    assert rig.subreapers == [True, False]
    assert rig.daemons == [(rig.daemons[0][0], probe, rig.scratch / "daemons-home")]
    assert rig.homes == [(rig.scratch, "home"), (rig.scratch, "daemons-home")]
    assert rig.daemons[0][0].args == (PROBE_SLOT, 60, 1_000_000, {})


def test_failures_come_in_the_order_the_check_found_them(rig: Rig) -> None:
    rig.report_edit = lambda report: report.update(wrote=False)
    rig.daemon_outcome = ["daemon failure"]
    assert isolation_check(rig.scratch) == [
        "the probe could not write inside its handed-over tree",
        "daemon failure",
    ]


def test_a_credential_left_in_the_git_config_is_a_failure(rig: Rig) -> None:
    rig.scrub = False
    assert isolation_check(rig.scratch) == ["lock_down left the canary in .git/config"]


def test_docker_socket_failures_come_first(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    sock = rig.scratch / "docker.sock"
    monkeypatch.setattr(isolation, "_docker_socket", lambda _scratch: (sock, ["socket failure"]))
    rig.scrub = False
    assert isolation_check(rig.scratch) == [
        "socket failure",
        "lock_down left the canary in .git/config",
    ]


def test_a_canary_in_the_probe_output_is_a_failure(rig: Rig) -> None:
    rig.outcome = lambda paths: result(0, f"{CANARY}\n" + json.dumps(rig.report_for(paths)))
    assert isolation_check(rig.scratch) == ["the canary reached the test process"]


@pytest.mark.parametrize(
    ("exit_code", "truncation"), [(3, None), (0, "output cut"), (None, "output cut")]
)
def test_a_probe_that_did_not_finish_cleanly_is_a_failure(
    rig: Rig, exit_code: int | None, truncation: str | None
) -> None:
    rig.scrub = False
    rig.outcome = lambda _paths: result(exit_code, "a" + "b" * 2000, truncation)
    assert isolation_check(rig.scratch) == [
        "lock_down left the canary in .git/config",
        f"the probe failed (exit {exit_code}): {'b' * 2000}",
    ]
    assert rig.daemons == []
    assert rig.subreapers == []


def test_a_sandbox_error_from_the_probe_is_a_failure(rig: Rig) -> None:
    rig.scrub = False
    rig.outcome = lambda _paths: SandboxError("slot exhausted")
    assert isolation_check(rig.scratch) == [
        "lock_down left the canary in .git/config",
        "slot exhausted",
    ]


def test_a_sandbox_error_from_the_daemon_runs_is_a_failure_and_ends_the_subreaper(
    rig: Rig,
) -> None:
    rig.report_edit = lambda report: report.update(wrote=False)
    rig.daemon_outcome = SandboxError("slot exhausted")
    assert isolation_check(rig.scratch) == [
        "the probe could not write inside its handed-over tree",
        "slot exhausted",
    ]
    assert rig.subreapers == [True, False]
