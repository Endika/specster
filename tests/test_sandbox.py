import io
import json
import os
import re
import resource
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from specster import sandbox, sandbox_exec
from specster.isolation import RESUMER, STOPPER, daemon_runs, subreaper
from specster.sandbox import (
    SANDBOX_BASE_UID,
    Identity,
    RunResult,
    Sandbox,
    SandboxError,
    lock_down,
    require_root,
    scratch_dir,
    slot_identity,
)
from tests.fakes import make_repo

PY = sys.executable
ROOT_ONLY = pytest.mark.skipif(
    os.geteuid() != 0,
    reason="drops to a sandbox uid; covered as root by --isolation-check in the docker job",
)


def ready(sb: Sandbox, root: Path) -> Sandbox:
    workspace = root / f"workspace-{len(list(root.glob('workspace-*')))}"
    sb.lock_down(workspace, make_repo(workspace, {"app.py": "x = 1\n"}), {})
    return sb


def box(
    root: Path, timeout: int = 20, max_bytes: int = 10_000, env: dict[str, str] | None = None
) -> Sandbox:
    return ready(Sandbox(None, timeout, max_bytes, env or {}), root)


def home(tmp_path: Path) -> Path:
    h = tmp_path / "home"
    h.mkdir(exist_ok=True)
    return h


@pytest.fixture
def sandbox_dir() -> Iterator[Path]:
    # pytest's basetemp is 0700, so a sandbox uid could never reach a tmp_path.
    scratch = scratch_dir()
    yield scratch
    shutil.rmtree(scratch)


def test_the_child_sees_only_the_minimal_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    code = "import json, os; print(json.dumps(dict(os.environ)))"
    res = box(tmp_path, env={"CI": "1"}).run([PY, "-c", code], tmp_path, home(tmp_path), "tests")
    seen = json.loads(res.output)
    assert res.ok and "ANTHROPIC_API_KEY" not in seen and seen["CI"] == "1"
    assert seen["HOME"] == str(home(tmp_path)) and seen["LANG"] == "C.UTF-8"
    assert seen["TMPDIR"] == str(home(tmp_path) / "tmp")
    assert set(seen) <= {"PATH", "HOME", "LANG", "TMPDIR", "CI", "LC_CTYPE"}


def test_a_new_home_is_private_and_carries_the_temporary_directory(tmp_path: Path) -> None:
    h = box(tmp_path).new_home(tmp_path, "h")
    assert stat.S_IMODE(h.stat().st_mode) == 0o700 and (h / "tmp").is_dir()


def test_a_hung_test_is_killed_at_the_timeout(tmp_path: Path) -> None:
    started = time.monotonic()
    res = box(tmp_path, timeout=1).run(
        [PY, "-c", "import time; time.sleep(60)"], tmp_path, home(tmp_path), "tests"
    )
    assert res.timed_out and res.exit_code is None and not res.ok
    assert time.monotonic() - started < 15


def test_a_background_child_does_not_outlive_the_run(tmp_path: Path) -> None:
    code = (
        "import subprocess, sys; p = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(60)']); print(p.pid)"
    )
    res = box(tmp_path).run([PY, "-c", code], tmp_path, home(tmp_path), "tests")
    pid = int(res.output.strip())
    for _ in range(40):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        pytest.fail("the background child survived the run")


def test_the_time_left_in_the_build_shortens_a_run(tmp_path: Path) -> None:
    started = time.monotonic()
    sb = ready(Sandbox(None, 60, 10_000, {}, time_left=lambda: 1.0), tmp_path)
    res = sb.run([PY, "-c", "import time; time.sleep(60)"], tmp_path, home(tmp_path), "tests")
    assert res.timed_out and time.monotonic() - started < 15


def test_long_output_keeps_the_tail_and_reports_the_cut(tmp_path: Path) -> None:
    res = box(tmp_path, max_bytes=2048).run(
        [PY, "-c", "print('a' * 9000 + 'END')"], tmp_path, home(tmp_path), "tests a"
    )
    assert res.output.rstrip().endswith("END") and len(res.output.encode()) <= 2048
    assert res.truncation is not None
    assert res.truncation.startswith("tests a: output cut to the last 2 KB")


def test_a_file_past_the_size_limit_fails_the_run_and_says_why(tmp_path: Path) -> None:
    sb = ready(Sandbox(None, 20, 10_000, {}, max_file_bytes=1024 * 1024), tmp_path)
    dd = ["dd", "if=/dev/zero", "of=big", "bs=65536", "count=64"]
    res = sb.run(dd, tmp_path, home(tmp_path), "tests")
    assert res.exit_code == -signal.SIGXFSZ and not res.ok
    assert "tests: killed by SIGXFSZ (a file reached the 1024 KB limit)" in res.output
    assert (tmp_path / "big").stat().st_size == 1024 * 1024


def test_a_python_writer_past_the_size_limit_gets_efbig(tmp_path: Path) -> None:
    sb = ready(Sandbox(None, 20, 10_000, {}, max_file_bytes=1024 * 1024), tmp_path)
    code = "open('big', 'wb').write(bytes(2 * 1024 * 1024))"
    res = sb.run([PY, "-c", code], tmp_path, home(tmp_path), "tests")
    assert res.exit_code == 1 and "File too large" in res.output


def test_the_process_and_core_limits_are_applied(tmp_path: Path) -> None:
    sb = ready(Sandbox(None, 20, 10_000, {}, max_file_bytes=5_000_000, max_procs=64), tmp_path)
    code = (
        "import json, resource as r, signal; print(json.dumps([r.getrlimit(r.RLIMIT_NPROC), "
        "r.getrlimit(r.RLIMIT_CORE), r.getrlimit(r.RLIMIT_FSIZE)]))"
    )
    res = sb.run([PY, "-c", code], tmp_path, home(tmp_path), "tests")
    assert json.loads(res.output) == [[64, 64], [0, 0], [5_000_000, 5_000_000]]
    assert res.argv == (PY, "-c", code)


def test_the_command_starts_with_sigpipe_and_sigxfsz_not_ignored(tmp_path: Path) -> None:
    res = box(tmp_path).run(
        ["grep", "^SigIgn:", "/proc/self/status"], tmp_path, home(tmp_path), "tests"
    )
    ignored = int(res.output.split()[1], 16)
    assert res.ok and not ignored & (1 << (signal.SIGPIPE - 1) | 1 << (signal.SIGXFSZ - 1))


MALFORMED = [["1024", "--", "true"], ["1", "2", "--"], ["1", "2", "x", "true"]]


@pytest.mark.parametrize("args", MALFORMED)
def test_the_limits_wrapper_refuses_a_malformed_call(
    args: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A wrapper that let it through would really exec and replace the test process.
    calls = Syscalls(monkeypatch, resource.RLIM_INFINITY, None)
    assert sandbox_exec.main(args) == 2
    assert capsys.readouterr().err == sandbox_exec.USAGE + "\n"
    assert calls.limits == [] and calls.execs == []


def test_the_limits_wrapper_refuses_a_non_numeric_limit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = Syscalls(monkeypatch, resource.RLIM_INFINITY, None)
    assert sandbox_exec.main(["x", "512", "--", "true"]) == 126
    assert capsys.readouterr().err == (
        "sandbox_exec: could not apply the limits: invalid literal for int() with base 10: 'x'\n"
    )
    assert calls.limits == [] and calls.execs == []


class Syscalls:
    """The process-wide calls the wrapper makes, recorded instead of made."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, hard: int, exec_error: OSError | None):
        self.hard_asked: list[int] = []
        self.limits: list[tuple[int, tuple[int, int]]] = []
        self.signals: list[tuple[int, Any]] = []
        self.execs: list[tuple[str, list[str]]] = []

        def getrlimit(which: int) -> tuple[int, int]:
            self.hard_asked.append(which)
            return 0, hard

        def execvp(file: str, argv: list[str]) -> None:
            self.execs.append((file, argv))
            if exec_error:
                raise exec_error

        monkeypatch.setattr(resource, "getrlimit", getrlimit)
        monkeypatch.setattr(resource, "setrlimit", lambda w, v: self.limits.append((w, v)))
        monkeypatch.setattr(signal, "signal", lambda s, h: self.signals.append((s, h)))
        monkeypatch.setattr(os, "execvp", execvp)


def test_the_limits_wrapper_applies_the_limits_resets_the_signals_and_execs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = Syscalls(monkeypatch, resource.RLIM_INFINITY, None)
    sandbox_exec.main(["1000", "20", "--", "echo", "hi"])
    rl = resource
    assert calls.hard_asked == [rl.RLIMIT_FSIZE, rl.RLIMIT_NPROC]
    assert calls.limits == [
        (rl.RLIMIT_FSIZE, (1000, 1000)),
        (rl.RLIMIT_NPROC, (20, 20)),
        (rl.RLIMIT_CORE, (0, 0)),
    ]
    assert calls.signals == [
        (signal.SIGPIPE, signal.SIG_DFL),
        (signal.SIGXFSZ, signal.SIG_DFL),
    ]
    assert calls.execs == [("echo", ["echo", "hi"])]


def test_the_limits_wrapper_reports_a_command_that_cannot_start(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    Syscalls(monkeypatch, resource.RLIM_INFINITY, FileNotFoundError("no such"))
    assert sandbox_exec.main(["1", "2", "--", "nope"]) == 127
    assert capsys.readouterr().err == "FileNotFoundError: no such\n"


@pytest.mark.parametrize(
    ("hard", "asked", "applied"),
    [(100, 500, 100), (100, 50, 50), (resource.RLIM_INFINITY, 500, 500)],
)
def test_a_limit_is_never_raised_above_the_hard_one(
    monkeypatch: pytest.MonkeyPatch, hard: int, asked: int, applied: int
) -> None:
    calls = Syscalls(monkeypatch, hard, None)
    sandbox_exec._cap(resource.RLIMIT_NPROC, asked)
    assert calls.hard_asked == [resource.RLIMIT_NPROC]
    assert calls.limits == [(resource.RLIMIT_NPROC, (applied, applied))]


def test_lock_down_locks_google_credentials_and_the_git_config(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "x = 1\n"})
    creds = tmp_path / "repo" / "gha-creds-1a2b.json"
    creds.write_text("{}")
    creds.chmod(0o644)
    google = tmp_path / "google.json"
    google.write_text("{}")
    google.chmod(0o644)
    done = lock_down(tmp_path / "repo", git, {"GOOGLE_APPLICATION_CREDENTIALS": str(google)})
    assert stat.S_IMODE(creds.stat().st_mode) == 0o600 and any("gha-creds" in d for d in done)
    assert stat.S_IMODE(google.stat().st_mode) == 0o600 and any(str(google) in d for d in done)
    assert stat.S_IMODE((tmp_path / "repo" / ".git" / "config").stat().st_mode) == 0o600


def test_lock_down_locks_the_actions_file_command_files(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "x = 1\n"})
    names = ["GITHUB_ENV", "GITHUB_OUTPUT", "GITHUB_PATH", "GITHUB_STEP_SUMMARY", "GITHUB_STATE"]
    environ = {}
    for name in names:
        path = tmp_path / name.lower()
        path.write_text("")
        path.chmod(0o666)
        environ[name] = str(path)
    done = lock_down(tmp_path / "repo", git, environ)
    for name in names:
        assert stat.S_IMODE((tmp_path / name.lower()).stat().st_mode) == 0o600
        assert f"locked {tmp_path / name.lower()}" in done


def test_lock_down_never_follows_a_symlinked_credential_file(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "x = 1\n"})
    target = tmp_path / "elsewhere.json"
    target.write_text("{}")
    target.chmod(0o644)
    (tmp_path / "repo" / "gha-creds-link.json").symlink_to(target)
    google = tmp_path / "google-link.json"
    google.symlink_to(target)
    done = lock_down(tmp_path / "repo", git, {"GOOGLE_APPLICATION_CREDENTIALS": str(google)})
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    skipped = [d for d in done if d.startswith("skipped") and "symlink" in d]
    assert sorted(skipped) == sorted(
        f"skipped {p}: a symlink, not followed"
        for p in (tmp_path / "repo" / "gha-creds-link.json", google)
    )
    assert not any(d.startswith("locked") for d in done)


def test_the_scratch_dir_can_be_traversed_but_not_listed() -> None:
    scratch = scratch_dir()
    try:
        assert stat.S_IMODE(scratch.stat().st_mode) == 0o711
        assert scratch.name.startswith("specster-build-")
    finally:
        scratch.rmdir()


def test_a_sandbox_refuses_to_run_before_the_workspace_is_locked_down(tmp_path: Path) -> None:
    with pytest.raises(SandboxError, match="lock_down"):
        Sandbox(None, 20, 10_000, {}).run([PY, "-c", "pass"], tmp_path, home(tmp_path), "tests")


def test_without_an_identity_hand_over_changes_nothing(tmp_path: Path) -> None:
    (tmp_path / "f").write_text("x")
    box(tmp_path).hand_over(tmp_path)
    assert (tmp_path / "f").stat().st_uid == os.geteuid()


@pytest.mark.parametrize(
    ("euid", "identity", "refused"),
    [
        (0, slot_identity(1), False),
        (1, slot_identity(1), True),
        (1000, slot_identity(1), True),
        (1000, None, False),
    ],
)
def test_the_build_refuses_to_start_unprivileged(
    monkeypatch: pytest.MonkeyPatch, euid: int, identity: Identity | None, refused: bool
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: euid)
    if not refused:
        require_root(identity)
        return
    with pytest.raises(SandboxError) as caught:
        require_root(identity)
    assert str(caught.value) == (
        "the build phase runs tests as unprivileged sandbox uids and must start as root,"
        " as the Docker action does"
    )


@ROOT_ONLY
def test_the_child_runs_as_its_slot_and_cannot_read_a_root_only_file(sandbox_dir: Path) -> None:
    secret = sandbox_dir / "secret"
    secret.write_text("s3cret")
    secret.chmod(0o600)
    tree = sandbox_dir / "tree"
    tree.mkdir()
    sb = ready(Sandbox(slot_identity(3), 20, 10_000, {}), sandbox_dir)
    sb.hand_over(tree)
    code = (
        "import os; print(os.getuid(), flush=True); open('ok', 'w').write('1'); "
        f"print(open({str(secret)!r}).read())"
    )
    res = sb.run([PY, "-c", code], tree, sb.new_home(sandbox_dir, "h"), "tests")
    assert res.output.startswith(str(SANDBOX_BASE_UID + 3)) and "PermissionError" in res.output
    assert (tree / "ok").read_text() == "1"


@ROOT_ONLY
def test_hand_over_gives_away_the_whole_tree_but_the_kept_names(sandbox_dir: Path) -> None:
    tree = sandbox_dir / "tree"
    (tree / ".git" / "objects").mkdir(parents=True)
    (tree / ".git" / "config").write_text("[core]\n")
    (tree / "keep").mkdir()
    (tree / "keep" / "f").write_text("x")
    (tree / "link").symlink_to("/etc/passwd")
    Sandbox(slot_identity(1), 20, 10_000, {}).hand_over(tree, keep_root=("keep",))
    owners = {p.name: p.lstat().st_uid for p in [tree, *tree.rglob("*")]}
    sb1 = SANDBOX_BASE_UID + 1
    assert owners == {
        "tree": sb1,
        ".git": sb1,
        "objects": sb1,
        "config": sb1,
        "keep": 0,
        "f": 0,
        "link": sb1,
    }
    assert stat.S_IMODE(tree.stat().st_mode) == 0o700
    assert Path("/etc/passwd").stat().st_uid == 0


def test_every_slot_has_its_own_uid_and_gid() -> None:
    ids = [slot_identity(n) for n in range(9)]
    assert ids == [Identity(SANDBOX_BASE_UID + n, SANDBOX_BASE_UID + n) for n in range(9)]
    with pytest.raises(ValueError, match="outside"):
        slot_identity(9)


@ROOT_ONLY
def test_one_slot_cannot_reach_another_slots_tree(sandbox_dir: Path) -> None:
    other = Sandbox(slot_identity(2), 20, 10_000, {})
    victim = sandbox_dir / "victim"
    victim.mkdir()
    (victim / "app.py").write_text("x = 1\n")
    other.hand_over(victim)
    sb = ready(Sandbox(slot_identity(1), 20, 10_000, {}), sandbox_dir)
    tree = sandbox_dir / "tree"
    tree.mkdir()
    sb.hand_over(tree)
    code = (
        "import sys\n"
        "for op in (lambda: open(sys.argv[1]).read(), lambda: open(sys.argv[2], 'x')):\n"
        "    try:\n        op()\n        print('reached')\n"
        "    except OSError as e:\n        print(type(e).__name__)\n"
    )
    argv = [PY, "-c", code, str(victim / "app.py"), str(victim / "planted.py")]
    res = sb.run(argv, tree, sb.new_home(sandbox_dir, "h"), "tests")
    assert res.output.split() == ["PermissionError", "PermissionError"]
    assert not (victim / "planted.py").exists()


DAEMON = (
    "import subprocess, sys; p = subprocess.Popen([sys.executable, '-c', "
    "'import time; time.sleep(60)'], start_new_session=True); print(p.pid)"
)


def _alive(pid: int) -> bool:
    try:
        return "\nState:\tZ" not in Path(f"/proc/{pid}/status").read_text()
    except FileNotFoundError:
        return False


@ROOT_ONLY
def test_a_detached_process_of_the_slot_is_killed_after_the_run(sandbox_dir: Path) -> None:
    sb = ready(Sandbox(slot_identity(4), 20, 10_000, {}), sandbox_dir)
    tree = sandbox_dir / "tree"
    tree.mkdir()
    sb.hand_over(tree)
    res = sb.run([PY, "-c", DAEMON], tree, sb.new_home(sandbox_dir, "h"), "tests")
    assert res.ok and not _alive(int(res.output.strip()))


# Gives the daemons time to take their baseline, so they race whatever starts after the run.
LAUNCH = (
    "import subprocess, sys, time\n"
    "for code in sys.argv[1:]:\n"
    "    print(subprocess.Popen([sys.executable, '-c', code], start_new_session=True).pid)\n"
    "time.sleep(0.5)\n"
)
# A ring of processes, each resuming (SIGCONT) every process of its uid.
RING_MEMBER = (
    "import os, signal, sys, time\n"
    "tag = chr(10) + 'Uid:' + chr(9) + str(os.getuid()) + chr(9)\n"
    "fork = len(sys.argv) > 1\n"
    "def mine():\n"
    "    for d in os.listdir('/proc'):\n"
    "        try:\n"
    "            if d.isdigit() and tag in open(f'/proc/{d}/status').read():\n"
    "                yield int(d)\n"
    "        except OSError:\n"
    "            pass\n"
    "while True:\n"
    "    for pid in mine():\n"
    "        try:\n"
    "            os.kill(pid, signal.SIGCONT)\n"
    "        except OSError:\n"
    "            pass\n"
    "    if fork:\n"
    "        try:\n"
    "            if os.fork() == 0:\n"
    "                time.sleep(30); os._exit(0)\n"
    "        except OSError:\n"
    "            pass\n"
)


def ring(count: int, fork: bool) -> str:
    extra = ", 'fork'" if fork else ""
    return (
        "import subprocess, sys, time\n"
        # Forking members can fill RLIMIT_NPROC before the last one starts; that is the point.
        f"for _ in range({count}):\n"
        "    try:\n"
        f"        subprocess.Popen([sys.executable, '-c', {RING_MEMBER!r}{extra}])\n"
        "    except OSError:\n"
        "        pass\n"
        "time.sleep(0.5)\n"
    )


FORK_BOMB = (
    "import os\nwhile True:\n    try:\n        os.fork()\n    except OSError:\n        pass\n"
)


def _slot_run(sandbox_dir: Path, slot: int, argv: list[str], **limits: Any) -> RunResult:
    sb = ready(Sandbox(slot_identity(slot), 20, 10_000, {}, **limits), sandbox_dir)
    tree = sandbox_dir / "tree"
    tree.mkdir()
    sb.hand_over(tree)
    return sb.run(argv, tree, sb.new_home(sandbox_dir, "h"), "tests")


@ROOT_ONLY
def test_daemons_that_stop_and_resume_their_siblings_are_still_killed(sandbox_dir: Path) -> None:
    res = _slot_run(sandbox_dir, 6, [PY, "-c", LAUNCH, STOPPER, RESUMER])
    pids = [int(p) for p in res.output.split()]
    assert res.ok and len(pids) == 2 and not any(_alive(p) for p in pids)
    assert not sandbox._live_pids(SANDBOX_BASE_UID + 6)


@ROOT_ONLY
def test_a_fork_bomb_is_bounded_and_killed(sandbox_dir: Path) -> None:
    res = _slot_run(sandbox_dir, 7, [PY, "-c", LAUNCH, FORK_BOMB], max_procs=64)
    assert res.ok and not sandbox._live_pids(SANDBOX_BASE_UID + 7)


# A vfork parent waits in D (TASK_KILLABLE) until its child execs or exits: SIGSTOP never takes.
VFORK_IN_D = (
    "import ctypes, subprocess, sys, time\n"
    "code = 'import ctypes' + chr(10) + 'libc = ctypes.CDLL(None)' + chr(10)"
    " + 'if libc.vfork() == 0:' + chr(10) + '    libc.sleep(60)' + chr(10) + '    libc._exit(0)'\n"
    "pid = subprocess.Popen([sys.executable, '-c', code], start_new_session=True).pid\n"
    # A starved runner can take seconds to reach the vfork, so wait for D rather than a while.
    "for _ in range(200):\n"
    "    state = open(f'/proc/{pid}/stat').read().rsplit(')', 1)[1].split()[0]\n"
    "    if state == 'D':\n"
    "        break\n"
    "    time.sleep(0.05)\n"
    "print(state)\n"
)


@ROOT_ONLY
def test_a_process_in_d_state_is_killed_without_waiting_for_it_to_stop(sandbox_dir: Path) -> None:
    started = time.monotonic()
    res = _slot_run(sandbox_dir, 2, [PY, "-c", VFORK_IN_D])
    assert res.ok and res.output.strip() == "D"
    assert not sandbox._live_pids(SANDBOX_BASE_UID + 2) and time.monotonic() - started < 10


def _reap_repeatedly(sandbox_dir: Path, slot: int, code: str, times: int, **limits: Any) -> None:
    sb = ready(Sandbox(slot_identity(slot), 20, 10_000, {}, **limits), sandbox_dir)
    tree = sandbox_dir / "tree"
    tree.mkdir()
    sb.hand_over(tree)
    home = sb.new_home(sandbox_dir, "h")
    for _ in range(times):
        res = sb.run([PY, "-c", code], tree, home, "tests")
        assert res.ok and not sandbox._live_pids(SANDBOX_BASE_UID + slot)


@ROOT_ONLY
def test_a_sigcont_ring_of_twenty_is_killed_every_time(sandbox_dir: Path) -> None:
    _reap_repeatedly(sandbox_dir, 6, LAUNCH + ring(20, fork=False), times=10)


@ROOT_ONLY
def test_a_forking_sigcont_ring_under_nproc_is_killed(sandbox_dir: Path) -> None:
    _reap_repeatedly(sandbox_dir, 7, LAUNCH + ring(10, fork=True), times=5, max_procs=64)


@ROOT_ONLY
def test_a_child_blocked_opening_a_fifo_does_not_stall_the_reap(sandbox_dir: Path) -> None:
    # The child blocks in open() on a FIFO with no writer (state S, not D); nothing may survive.
    code = (
        "import os, subprocess, sys, time\n"
        "fifo = os.path.join(os.environ['HOME'], 'f')\n"
        "os.mkfifo(fifo)\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import sys; open(sys.argv[1])', fifo], "
        "start_new_session=True)\n"
        "print(p.pid)\n"
        "time.sleep(0.5)\n"
    )
    res = _slot_run(sandbox_dir, 8, [PY, "-c", code])
    assert res.ok and not sandbox._live_pids(SANDBOX_BASE_UID + 8)


@ROOT_ONLY
def test_a_process_that_survives_the_kill_fails_the_run(
    sandbox_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "_KILL_SIGNAL", signal.SIGCONT)
    monkeypatch.setattr(sandbox, "_DYING_GRACE_S", 0.5)
    with pytest.raises(SandboxError, match="survived"):
        _slot_run(sandbox_dir, 5, [PY, "-c", DAEMON])
    monkeypatch.undo()
    sandbox._reap(slot_identity(5))
    assert not sandbox._live_pids(SANDBOX_BASE_UID + 5)


@ROOT_ONLY
def test_runs_that_leave_daemons_behind_never_exhaust_the_slot(sandbox_dir: Path) -> None:
    # Orphans reparent to PID 1 in the image; as a subreaper the test process stands in for it.
    sb = ready(Sandbox(slot_identity(3), 60, 10_000, {}), sandbox_dir)
    tree = sandbox_dir / "tree"
    tree.mkdir()
    sb.hand_over(tree)
    subreaper(True)
    try:
        assert daemon_runs(sb, tree, sb.new_home(sandbox_dir, "h")) == []
    finally:
        subreaper(False)
    assert not sandbox._scan(SANDBOX_BASE_UID + 3)


def test_lock_down_closes_the_workspace_and_the_runner_dirs_to_other_users(
    tmp_path: Path,
) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "x = 1\n"})
    home_dir, temp = tmp_path / "home", tmp_path / "temp"
    for d in (tmp_path / "repo", home_dir, temp):
        d.mkdir(exist_ok=True)
        d.chmod(0o755)
    target = tmp_path / "target"
    target.mkdir(mode=0o755)
    target.chmod(0o755)
    link = tmp_path / "link"
    link.symlink_to(target)
    dirs = [home_dir, temp, link, tmp_path / "missing"]
    done = lock_down(tmp_path / "repo", git, {}, dirs)
    for d in (tmp_path / "repo", home_dir, temp):
        assert stat.S_IMODE(d.stat().st_mode) == 0o750 and f"closed {d} to other users" in done
    assert stat.S_IMODE(target.stat().st_mode) == 0o755
    assert f"skipped {link}: a symlink, not followed" in done
    assert f"skipped {tmp_path / 'missing'}: no such directory" in done


class SocketStat:
    def __init__(self, mode: int, uid: int, gid: int) -> None:
        self._stat = os.stat_result((stat.S_IFSOCK | mode, 1, 1, 1, uid, gid, 0, 0, 0, 0))

    def stat(self) -> os.stat_result:
        return self._stat

    def __str__(self) -> str:
        return "/run/docker.sock"


@pytest.mark.parametrize(
    ("mode", "uid", "gid", "refused"),
    [
        (0o660, 0, 0, False),
        (0o661, 0, 0, False),
        (0o662, 0, 0, True),
        (0o664, 0, 0, True),
        (0o666, 0, 0, True),
        (0o660, SANDBOX_BASE_UID - 1, 0, False),
        (0o660, SANDBOX_BASE_UID, 0, True),
        (0o660, SANDBOX_BASE_UID + 8, 0, True),
        (0o660, SANDBOX_BASE_UID + 9, 0, False),
        (0o660, 0, SANDBOX_BASE_UID - 1, False),
        (0o660, 0, SANDBOX_BASE_UID, True),
        (0o660, 0, SANDBOX_BASE_UID + 8, True),
        (0o660, 0, SANDBOX_BASE_UID + 9, False),
    ],
)
def test_a_docker_socket_other_users_can_reach_stops_the_build(
    mode: int, uid: int, gid: int, refused: bool
) -> None:
    problem = sandbox.docker_socket_problem(cast(Path, SocketStat(mode, uid, gid)))
    assert problem == (
        "/run/docker.sock is readable or writable by a sandbox uid, so a test could drive Docker "
        "as root; do not mount the Docker socket into Specster's container, or make it 0660"
        if refused
        else None
    )


def owners(top: Path) -> set[tuple[int, int]]:
    return {(p.lstat().st_uid, p.lstat().st_gid) for p in [top, *top.rglob("*")]}


def test_restoring_the_owner_leaves_a_git_dir_that_is_already_theirs_alone(tmp_path: Path) -> None:
    make_repo(tmp_path / "repo", {"app.py": "x = 1\n"})
    git_dir = tmp_path / "repo" / ".git"
    assert sandbox.restore_owner(git_dir, os.getuid(), os.getgid()) == []
    assert owners(git_dir) == {(os.getuid(), os.getgid())}


@ROOT_ONLY
def test_restoring_the_owner_gives_back_what_root_wrote_never_through_a_symlink(
    tmp_path: Path,
) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "x = 1\n"})
    git_dir = tmp_path / "repo" / ".git"
    for p in [git_dir, *git_dir.rglob("*")]:
        os.chown(p, 4321, 4321, follow_symlinks=False)
    git.run("config", "user.name", "root was here")
    git.run("branch", "specster/issue-7")
    outside = tmp_path / "outside"
    outside.write_text("root's")
    (git_dir / "link").symlink_to(outside)
    moved = sandbox.restore_owner(git_dir, 4321, 4321)
    assert f"{git_dir}/config" in moved and f"{git_dir}/link" in moved
    assert owners(git_dir) == {(4321, 4321)} and outside.stat().st_uid == 0


def test_started_server_runs_until_stopped(sandbox_dir: Path) -> None:
    sb = box(sandbox_dir)
    home = sb.new_home(sandbox_dir, "home")
    marker = sandbox_dir / "alive"
    code = (
        f"import time,pathlib; pathlib.Path({str(marker)!r}).write_text('x');"
        " print('up', flush=True); time.sleep(60)"
    )
    server = sb.start([PY, "-c", code], sandbox_dir, home, "serve")
    deadline = time.monotonic() + 10
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.alive()
    result = server.stop()
    assert not server.alive()
    assert result.exit_code == -signal.SIGKILL and result.timed_out is False
    assert result.output.startswith("up\n") and result.output.endswith("serve: killed by SIGKILL\n")
    assert server.stop() == result


def test_stop_kills_a_server_that_forks(sandbox_dir: Path) -> None:
    sb = box(sandbox_dir)
    home = sb.new_home(sandbox_dir, "home")
    pidfile = sandbox_dir / "child.pid"
    code = (
        "import subprocess,sys,time;"
        "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']);"
        f"open({str(pidfile)!r},'w').write(str(p.pid)); time.sleep(60)"
    )
    server = sb.start([PY, "-c", code], sandbox_dir, home, "serve")
    deadline = time.monotonic() + 10
    while not pidfile.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    child = int(pidfile.read_text())
    server.stop()
    deadline = time.monotonic() + 10
    while not _dead(child) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _dead(child)


def _dead(pid: int) -> bool:
    """Gone, a zombie (Z), or being reaped (X): every way /proc shows a process that is over."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return True
    return state in ("Z", "X")


@ROOT_ONLY
def test_a_run_without_reap_leaves_the_slots_server_up_until_its_stop(sandbox_dir: Path) -> None:
    sb = ready(Sandbox(slot_identity(7), 20, 10_000, {}), sandbox_dir)
    home = sb.new_home(sandbox_dir, "home")
    server = sb.start([PY, "-c", "import time; time.sleep(60)"], home, home, "serve")
    left = sb.run([PY, "-c", DAEMON], home, home, "browser", reap=False)
    daemon = int(left.output.strip())
    assert left.ok and server.alive() and _alive(daemon)
    server.stop()
    assert not _alive(daemon) and not sandbox._live_pids(SANDBOX_BASE_UID + 7)


@ROOT_ONLY
def test_a_run_with_reap_kills_the_slots_server_too(sandbox_dir: Path) -> None:
    sb = ready(Sandbox(slot_identity(7), 20, 10_000, {}), sandbox_dir)
    home = sb.new_home(sandbox_dir, "home")
    server = sb.start([PY, "-c", "import time; time.sleep(60)"], home, home, "serve")
    assert sb.run([PY, "-c", "pass"], home, home, "browser").ok
    deadline = time.monotonic() + 10
    while server.alive() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not server.alive()
    server.stop()


def test_a_server_needs_the_lock_down_first(tmp_path: Path) -> None:
    with pytest.raises(SandboxError, match="lock_down"):
        Sandbox(None, 20, 10_000, {}).start([PY, "-c", "pass"], tmp_path, home(tmp_path), "s")


@ROOT_ONLY
def test_the_recheck_kills_what_is_left_and_reports_nothing_once_it_is_gone() -> None:
    uid = SANDBOX_BASE_UID + 9
    proc = subprocess.Popen([PY, "-c", "import time; time.sleep(60)"], user=uid, group=uid)
    try:
        deadline = time.monotonic() + 10
        while not sandbox._live_pids(uid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert sandbox._live_pids(uid) == [proc.pid]
        assert sandbox._recheck(uid, 2.0) == {}
        assert proc.wait(timeout=5) == -signal.SIGKILL
    finally:
        proc.kill()
        proc.wait()


def test_a_reap_that_never_converges_says_how_the_slot_kept_growing() -> None:
    trace = sandbox._ReapTrace(rounds=3, first_seen={2**22 + 1: 0, 2**22 + 2: 3})
    trace.scans = [(0, 64, 0, 0.5), (1, 60, 5, 2.0), (2, 62, 7, 3.0), (3, 61, 4, 8.0)]
    message = trace.report(61007, {2**22 + 1: "R", 2**22 + 2: "R"}, 37.5)
    assert "2 left after 3 rounds in 37.5 s; 16 born after the first scan" in message
    assert "scans 4, median 3000 ms, max 8000 ms" in message
    assert "last scans (live/born): 64/0 60/5 62/7 61/4" in message
    assert f"{2**22 + 1} (gone), {2**22 + 2} (gone)" in message


Call = tuple[tuple[Any, ...], dict[str, Any]]
# Not slot 1: the docker image check runs this suite as slot 1, which owns every file it makes.
SLOT = Identity(SANDBOX_BASE_UID + 3, SANDBOX_BASE_UID + 3)


def spy(
    monkeypatch: pytest.MonkeyPatch,
    target: Any,
    name: str,
    replace: Callable[..., Any] | None = None,
) -> list[Call]:
    calls: list[Call] = []
    real = getattr(target, name)

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        return (replace or real)(*args, **kwargs)

    monkeypatch.setattr(target, name, wrapper)
    return calls


class Clock:
    def __init__(self, now: float = 0.0, step: float = 0.0) -> None:
        self.now = now
        self.step = step
        self.sleeps: list[Any] = []

    def monotonic(self) -> float:
        now = self.now
        self.now += self.step
        return now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(sandbox, "time", fake)
    return fake


@pytest.fixture
def chowns(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int, int, bool, bool]]:
    calls: list[tuple[str, int, int, bool, bool]] = []

    def chown(
        path: Any, uid: int, gid: int, *, dir_fd: int | None = None, follow_symlinks: bool = True
    ) -> None:
        calls.append((str(path), uid, gid, dir_fd is not None, follow_symlinks))

    monkeypatch.setattr(os, "chown", chown)
    return calls


class ProcTree:
    def __init__(self, root: Path) -> None:
        self.root = root

    def put(self, pid: int, *lines: str) -> None:
        (self.root / str(pid)).mkdir()
        (self.root / str(pid) / "status").write_text("\n".join(lines) + "\n")


@pytest.fixture
def proc_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ProcTree:
    root = tmp_path / "proc"
    root.mkdir()
    real_path, real_glob = Path, Path.glob

    def redirect(arg: Any) -> Path:
        if isinstance(arg, str) and (arg == "/proc" or arg.startswith("/proc/")):
            return real_path(root, arg.removeprefix("/proc").lstrip("/"))
        return real_path(arg)

    # The scan order of a real /proc is the pid order; a directory listing has none.
    monkeypatch.setattr(Path, "glob", lambda self, pattern: iter(sorted(real_glob(self, pattern))))
    monkeypatch.setattr(sandbox, "Path", redirect)
    return ProcTree(root)


def script_pids(monkeypatch: pytest.MonkeyPatch, *scans: list[int]) -> list[int]:
    queue = list(scans)
    asked: list[int] = []

    def live(uid: int) -> list[int]:
        asked.append(uid)
        return list(queue.pop(0) if len(queue) > 1 else queue[0])

    monkeypatch.setattr(sandbox, "_live_pids", live)
    return asked


def record_signals(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[int], int]]:
    sent: list[tuple[list[int], int]] = []
    monkeypatch.setattr(sandbox, "_signal_all", lambda pids, sig: sent.append((list(pids), sig)))
    return sent


def test_a_scan_lists_the_slots_processes_with_their_state_and_parent(proc_tree: ProcTree) -> None:
    uid = "61001\t61001\t61001\t61001"
    proc_tree.put(1, "State:\tS (sleeping)", "Uid:\t61001")
    (proc_tree.root / "1" / "status").unlink()
    (proc_tree.root / "1" / "status").mkdir()
    proc_tree.put(10, "Name:\ta:b", "State:\tS (sleeping)", "PPid:\t5", f"Uid:\t{uid}")
    proc_tree.put(11, "State:\tZ (zombie)", "PPid:\t7", f"Uid:\t{uid}")
    proc_tree.put(12, "State:\tS (sleeping)", "PPid:\t5", "Uid:\t61002\t61002\t61002\t61002")
    proc_tree.put(13, "PPid:\t5", f"Uid:\t{uid}")
    proc_tree.put(14, "State:\tR (running)", "PPid:\t0", "Uid:\t0\t61001\t0\t0")
    proc_tree.put(15, "State:\tS (sleeping)", f"Uid:\t{uid}")
    proc_tree.put(16, "State:\tS (sleeping)", "PPid:\t5")
    assert sandbox._scan(SANDBOX_BASE_UID + 1) == {
        10: ("S", "5"),
        11: ("Z", "7"),
        14: ("R", "0"),
        15: ("S", ""),
    }
    assert sandbox._scan(SANDBOX_BASE_UID + 9) == {}


def test_a_status_is_the_parsed_file_or_none_for_a_process_that_is_gone(
    proc_tree: ProcTree,
) -> None:
    proc_tree.put(10, "Name:\ta:b", "State:\tS (sleeping)")
    expected = {"Name": "\ta:b", "State": "\tS (sleeping)"}
    assert sandbox._status(10) == expected == sandbox._status("10")
    assert sandbox._status(11) is None


@pytest.mark.parametrize(
    ("fields", "pending"),
    [
        ({"SigPnd": "0000000000000100"}, True),
        ({"ShdPnd": "0000000000000100"}, True),
        ({"SigPnd": "0000000000000100", "ShdPnd": "0000000000000001"}, True),
        ({"SigPnd": "1ff"}, True),
        ({"SigPnd": "ff"}, False),
        ({"ShdPnd": "1ff"}, True),
        ({"ShdPnd": "ff"}, False),
        ({"SigPnd": "0000000000000080", "ShdPnd": "0000000000000200"}, False),
        ({"SigPnd": "400"}, False),
        ({"SigPnd": "", "ShdPnd": " "}, False),
        ({}, False),
    ],
)
def test_a_pending_sigkill_is_read_from_either_signal_mask(
    fields: dict[str, str], pending: bool
) -> None:
    assert sandbox._kill_pending(fields) is pending


def test_a_survivor_is_described_with_its_state_parent_and_pending_kill(
    proc_tree: ProcTree,
) -> None:
    proc_tree.put(50, "State:\tS (sleeping)", "PPid:\t1")
    proc_tree.put(51, "Name:\tx")
    proc_tree.put(52, "State:\tR (running)", "PPid:\t0")
    proc_tree.put(53, "State:\tR (running)", "PPid:\t")
    proc_tree.put(54, "State:\tR (running)", "PPid:\t99", "SigPnd:\t0000000000000100")
    proc_tree.put(55, "State:\tS (sleeping)", "PPid:\t98")
    proc_tree.put(98, "State:\tD (disk sleep)", "ShdPnd:\t0000000000000100")
    proc_tree.put(56, "State:\tS (sleeping)", "PPid:\t97")
    proc_tree.put(97, "Name:\tparent")
    described = [sandbox._survivor(pid, 4) for pid in (50, 51, 52, 53, 54, 55, 56, 404)]
    assert described == [
        "50 S ppid 1 first seen round 4 SIGKILL not pending",
        "51 ? ppid ? first seen round 4 SIGKILL not pending",
        "52 R ppid 0 first seen round 4 SIGKILL not pending",
        "53 R ppid  first seen round 4 SIGKILL not pending",
        "54 R ppid 99 parent gone first seen round 4 SIGKILL pending",
        "55 S ppid 98 parent D SIGKILL pending first seen round 4 SIGKILL not pending",
        "56 S ppid 97 parent ? SIGKILL not pending first seen round 4 SIGKILL not pending",
        "404 (gone)",
    ]


def test_the_report_names_when_a_survivor_was_first_seen_and_caps_the_lists(
    proc_tree: ProcTree,
) -> None:
    proc_tree.put(50, "State:\tR (running)", "PPid:\t1")
    proc_tree.put(51, "State:\tR (running)", "PPid:\t1")
    trace = sandbox._ReapTrace(rounds=9, first_seen={50: 2})
    trace.scans = [(n, n, 0, 0.001) for n in range(12)]
    message = trace.report(61001, {50: "R", 51: "R"}, 1.0)
    assert "50 R ppid 1 first seen round 2 SIGKILL not pending" in message
    assert "51 R ppid 1 first seen round 9 SIGKILL not pending" in message
    assert "last scans (live/born): 4/0 5/0 6/0 7/0 8/0 9/0 10/0 11/0;" in message
    capped = trace.report(61001, dict.fromkeys(range(1000, 1020), "R"), 1.0)
    assert capped.count("(gone)") == 12 and "1011 (gone)" in capped and "1012" not in capped


def test_a_scan_of_the_trace_records_the_round_the_count_and_what_is_new(
    monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    clock.step = 0.25
    asked = script_pids(monkeypatch, [5, 6], [5, 7])
    trace = sandbox._ReapTrace()
    assert trace.scan(61001) == [5, 6]
    trace.rounds = 2
    assert trace.scan(61001) == [5, 7]
    assert asked == [61001, 61001]
    assert trace.first_seen == {5: 0, 6: 0, 7: 2}
    assert trace.scans == [(0, 2, 0, 0.25), (2, 2, 1, 0.25)]


def test_the_slots_live_processes_leave_out_the_dead(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[int] = []
    table = {30: ("S", "1"), 10: ("R", "1"), 20: ("Z", "1"), 25: ("X", "1"), 5: ("D", "1")}

    def scan(uid: int) -> dict[int, tuple[str, str]]:
        asked.append(uid)
        return table

    monkeypatch.setattr(sandbox, "_scan", scan)
    assert sandbox._slot_states(61001) == {30: "S", 10: "R", 5: "D"}
    assert sandbox._live_pids(61002) == [5, 10, 30]
    assert asked == [61001, 61002]


def test_collecting_waits_only_for_the_slots_zombie_children(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[int] = []
    me = str(os.getpid())
    table = {10: ("Z", me), 11: ("Z", "1"), 12: ("S", me), 13: ("X", me), 14: ("Z", me)}

    def scan(uid: int) -> dict[int, tuple[str, str]]:
        asked.append(uid)
        return table

    monkeypatch.setattr(sandbox, "_scan", scan)
    waited: list[tuple[int, int]] = []

    def waitpid(pid: int, options: int) -> tuple[int, int]:
        waited.append((pid, options))
        raise ChildProcessError

    monkeypatch.setattr(os, "waitpid", waitpid)
    sandbox._collect(61001)
    assert asked == [61001] and waited == [(10, os.WNOHANG), (14, os.WNOHANG)]


def test_signalling_goes_on_past_a_process_that_is_already_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[int, int]] = []

    def kill(pid: int, sig: int) -> None:
        sent.append((pid, sig))
        if pid == 2:
            raise ProcessLookupError

    monkeypatch.setattr(os, "kill", kill)
    sandbox._signal_all(iter([1, 2, 3]), signal.SIGCONT)
    assert sent == [(1, signal.SIGCONT), (2, signal.SIGCONT), (3, signal.SIGCONT)]


@pytest.mark.parametrize("kill_fails", [False, True])
def test_a_reap_collects_the_zombies_even_when_the_kill_fails(
    monkeypatch: pytest.MonkeyPatch, kill_fails: bool
) -> None:
    calls: list[tuple[str, Any]] = []

    def kill_all(identity: Identity) -> None:
        calls.append(("kill", identity))
        if kill_fails:
            raise SandboxError("left")

    monkeypatch.setattr(sandbox, "_kill_all", kill_all)
    monkeypatch.setattr(sandbox, "_collect", lambda uid: calls.append(("collect", uid)))
    if kill_fails:
        with pytest.raises(SandboxError, match="left"):
            sandbox._reap(SLOT)
    else:
        sandbox._reap(SLOT)
    assert calls == [("kill", SLOT), ("collect", SLOT.uid)]


@pytest.mark.parametrize(
    ("scans", "rounds"), [([[]], 0), ([[10], []], 1)], ids=["nothing alive", "dies at once"]
)
def test_a_kill_round_stops_the_slot_and_ends_as_soon_as_it_is_empty(
    monkeypatch: pytest.MonkeyPatch, clock: Clock, scans: list[list[int]], rounds: int
) -> None:
    asked = script_pids(monkeypatch, *scans)
    sent = record_signals(monkeypatch)
    sandbox._kill_all(SLOT)
    assert sent == [([10], signal.SIGSTOP), ([10], signal.SIGKILL)] * rounds
    assert clock.sleeps == [sandbox._REAP_PAUSE_S] * rounds
    assert asked == [SLOT.uid] * (rounds + 1)


@pytest.fixture
def short_reap(monkeypatch: pytest.MonkeyPatch, clock: Clock) -> Clock:
    clock.now = 100.0
    monkeypatch.setattr(sandbox, "_REAP_ROUNDS", 3)
    monkeypatch.setattr(sandbox, "_REAP_PAUSE_S", 1.0)
    monkeypatch.setattr(sandbox, "_DYING_GRACE_S", 5.0)
    monkeypatch.setattr(sandbox, "_RECHECK_S", 7.0)
    return clock


@pytest.mark.parametrize(
    ("budget", "rounds"), [(2.0, 7), (100.0, 8)], ids=["time budget spent", "round limit hit"]
)
def test_a_slot_that_never_empties_is_rechecked_and_reported(
    monkeypatch: pytest.MonkeyPatch, short_reap: Clock, budget: float, rounds: int
) -> None:
    monkeypatch.setattr(sandbox, "_REAP_BUDGET_S", budget)
    asked = script_pids(monkeypatch, [10])
    sent = record_signals(monkeypatch)
    rechecks: list[tuple[int, float, Any]] = []

    def recheck(uid: int, settle_s: float, trace: Any) -> dict[int, str]:
        rechecks.append((uid, settle_s, trace))
        return {10: "R"}

    monkeypatch.setattr(sandbox, "_recheck", recheck)
    with pytest.raises(SandboxError) as caught:
        sandbox._kill_all(SLOT)
    stop_and_kill = [([10], signal.SIGSTOP), ([10], signal.SIGKILL)]
    assert sent == [*stop_and_kill * 3, *[([10], signal.SIGKILL)] * 5]
    assert short_reap.sleeps == [1.0] * rounds
    assert set(asked) == {SLOT.uid}
    assert [(uid, settle) for uid, settle, _ in rechecks] == [(SLOT.uid, 7.0)]
    assert isinstance(rechecks[0][2], sandbox._ReapTrace)
    assert str(caught.value).startswith(
        f"processes of sandbox uid {SLOT.uid} survived the kill: 1 left after {rounds} rounds "
        f"in {rounds}.0 s; 0 born after the first scan; scans "
    )


@pytest.mark.parametrize("traced", [True, False])
def test_the_recheck_keeps_killing_until_the_settle_time_and_returns_what_is_left(
    monkeypatch: pytest.MonkeyPatch, clock: Clock, traced: bool
) -> None:
    monkeypatch.setattr(sandbox, "_REAP_PAUSE_S", 1.0)
    asked = script_pids(monkeypatch, [5])
    sent = record_signals(monkeypatch)
    states: list[int] = []

    def slot_states(uid: int) -> dict[int, str]:
        states.append(uid)
        return {5: "R"}

    monkeypatch.setattr(sandbox, "_slot_states", slot_states)
    trace = sandbox._ReapTrace() if traced else None
    assert sandbox._recheck(61001, 3.0, trace) == {5: "R"}
    assert sent == [([5], signal.SIGKILL)] * 3 and clock.sleeps == [1.0] * 3
    assert asked == [61001] * 3 and states == [61001]
    assert len(trace.scans) == 3 if trace else True


@pytest.mark.parametrize("identity", [SLOT, None])
def test_only_a_sandbox_with_an_identity_reaps_its_slot(
    monkeypatch: pytest.MonkeyPatch, identity: Identity | None
) -> None:
    reaped: list[Identity] = []
    monkeypatch.setattr(sandbox, "_reap", reaped.append)
    Sandbox(identity, 20, 100, {})._reap_slot()
    assert reaped == ([identity] if identity else [])


def test_the_sandbox_lock_down_closes_the_runner_dirs_it_is_given(tmp_path: Path) -> None:
    git = make_repo(tmp_path / "repo", {"app.py": "x = 1\n"})
    extra = tmp_path / "extra"
    extra.mkdir()
    extra.chmod(0o755)
    done = Sandbox(None, 20, 100, {}).lock_down(tmp_path / "repo", git, {}, [extra])
    assert f"closed {extra} to other users" in done
    assert stat.S_IMODE(extra.stat().st_mode) == 0o750


def test_a_new_home_is_born_private_and_handed_over(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chowns: list[tuple[str, int, int, bool, bool]],
) -> None:
    mkdirs = spy(monkeypatch, Path, "mkdir")
    path = Sandbox(SLOT, 20, 100, {}).new_home(tmp_path, "h")
    assert [kwargs["mode"] for _, kwargs in mkdirs] == [0o700, 0o700]
    assert stat.S_IMODE((path / "tmp").stat().st_mode) == 0o700
    assert chowns[0] == (str(path), SLOT.uid, SLOT.gid, False, False)


def test_hand_over_gives_the_tree_to_the_slot_except_the_kept_top_level_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chowns: list[tuple[str, int, int, bool, bool]],
) -> None:
    tree = tmp_path / "tree"
    (tree / "sub").mkdir(parents=True)
    (tree / "keepdir").mkdir()
    for name in ("a.txt", "keep.txt", "keepdir/inner.txt", "sub/deep.txt", "sub/keepdir"):
        (tree / name).write_text("x")
    tree.chmod(0o755)
    walks = spy(monkeypatch, os, "fwalk")
    stats = spy(monkeypatch, os, "stat")
    Sandbox(SLOT, 20, 100, {}).hand_over(tree, keep_root=("keepdir", "keep.txt"))
    handed = [(name, SLOT.uid, SLOT.gid, True, False) for name in ("a.txt", "sub", "deep.txt")]
    handed.append(("keepdir", SLOT.uid, SLOT.gid, True, False))
    assert sorted(chowns) == sorted([(str(tree), SLOT.uid, SLOT.gid, False, False), *handed])
    assert walks == [((tree,), {"follow_symlinks": False})]
    names = {"a.txt", "sub", "deep.txt", "keepdir"}
    looked_at = [kw["follow_symlinks"] for a, kw in stats if "dir_fd" in kw and a[0] in names]
    assert looked_at and set(looked_at) == {False}
    assert stat.S_IMODE(tree.stat().st_mode) == 0o700


def test_hand_over_skips_what_the_slot_already_owns_and_goes_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chowns: list[tuple[str, int, int, bool, bool]],
) -> None:
    tree = tmp_path / "tree"
    (tree / "owned").mkdir(parents=True)
    (tree / "later").write_text("x")
    real_stat = os.stat

    def stat_owned(path: Any, **kwargs: Any) -> os.stat_result:
        result = real_stat(path, **kwargs)
        if path == "owned" and "dir_fd" in kwargs:
            return os.stat_result((*tuple(result)[:4], SLOT.uid, SLOT.gid, *tuple(result)[6:]))
        return result

    monkeypatch.setattr(os, "stat", stat_owned)
    Sandbox(SLOT, 20, 100, {}).hand_over(tree)
    assert [name for name, *_ in chowns] == [str(tree), "later"]


@pytest.mark.usefixtures("chowns")
def test_hand_over_refuses_a_hard_link(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "one").write_text("x")
    os.link(tree / "one", tree / "two")
    with pytest.raises(SandboxError) as caught:
        Sandbox(SLOT, 20, 100, {}).hand_over(tree)
    assert re.fullmatch(
        f"refusing to hand over a hard link: {re.escape(str(tree))}/(one|two)", str(caught.value)
    )


def test_hand_over_refuses_a_symlinked_tree_and_leaves_its_target_alone(
    tmp_path: Path, chowns: list[tuple[str, int, int, bool, bool]]
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    target.chmod(0o755)
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(SandboxError) as caught:
        Sandbox(SLOT, 20, 100, {}).hand_over(link)
    assert str(caught.value) == f"refusing to hand over a symlink: {link}"
    assert stat.S_IMODE(target.stat().st_mode) == 0o755 and not chowns


def test_hand_over_judges_a_symlink_by_itself_not_by_its_target(
    tmp_path: Path, chowns: list[tuple[str, int, int, bool, bool]]
) -> None:
    outside = tmp_path / "outside"
    outside.write_text("x")
    os.link(outside, tmp_path / "outside-twin")
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "link").symlink_to(outside)
    Sandbox(SLOT, 20, 100, {}).hand_over(tree)
    assert chowns[-1] == ("link", SLOT.uid, SLOT.gid, True, False)


def test_restoring_the_owner_moves_every_entry_that_is_not_theirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chowns: list[tuple[str, int, int, bool, bool]],
) -> None:
    top = tmp_path / "top"
    (top / "sub").mkdir(parents=True)
    (top / "a").write_text("x")
    (top / "sub" / "b").write_text("x")
    (top / "link").symlink_to("/etc/passwd")
    walks = spy(monkeypatch, os, "fwalk")
    stats = spy(monkeypatch, os, "stat")
    moved = sandbox.restore_owner(top, SLOT.uid, SLOT.gid)
    assert sorted(moved) == sorted(
        [str(top), f"{top}/a", f"{top}/sub", f"{top}/link", f"{top}/sub/b"]
    )
    assert sorted(chowns) == sorted(
        [(str(top), SLOT.uid, SLOT.gid, False, False)]
        + [(name, SLOT.uid, SLOT.gid, True, False) for name in ("a", "sub", "link", "b")]
    )
    assert walks == [((top,), {"follow_symlinks": False})]
    looked_at = [kw["follow_symlinks"] for a, kw in stats if "dir_fd" in kw and a[0] in {"a", "b"}]
    assert looked_at and set(looked_at) == {False}


def test_restoring_the_owner_judges_a_symlink_by_itself_not_by_its_target(
    tmp_path: Path, chowns: list[tuple[str, int, int, bool, bool]]
) -> None:
    top = tmp_path / "top"
    top.mkdir()
    (top / "link").symlink_to("/etc/passwd")
    assert sandbox.restore_owner(top, os.getuid(), os.getgid()) == [] and not chowns


def test_closing_a_directory_opens_it_without_following_and_names_why_it_could_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opens = spy(monkeypatch, os, "open")
    folder = tmp_path / "folder"
    folder.mkdir()
    folder.chmod(0o755)
    assert sandbox._close_dir(folder) == f"closed {folder} to other users"
    flags = next(args[1] for args, _ in opens if args[0] == folder)
    assert flags == os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    plain = tmp_path / "plain"
    plain.write_text("x")
    plain.chmod(0o644)
    assert sandbox._close_dir(plain) == f"skipped {plain}: NotADirectoryError"
    assert stat.S_IMODE(plain.stat().st_mode) == 0o644


def test_locking_a_file_opens_it_without_following_or_blocking_and_names_why_it_could_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opens = spy(monkeypatch, os, "open")
    plain = tmp_path / "plain"
    plain.write_text("x")
    assert sandbox._lock_file(plain) == f"locked {plain}"
    flags = next(args[1] for args, _ in opens if args[0] == plain)
    assert flags == os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    inside = plain / "inside"
    assert sandbox._lock_file(inside) == f"skipped {inside}: NotADirectoryError"


def collect(data: bytes, max_bytes: int, code: int | None = 0, max_file: int = 2048) -> RunResult:
    sb = Sandbox(None, 20, max_bytes, {}, max_file_bytes=max_file)
    return sb._collect(["a", "b"], code, False, io.BytesIO(data), "lbl", 100.0)


@pytest.mark.parametrize(
    ("data", "max_bytes", "text", "cut"),
    [
        (b"hello world", 5, "world", "lbl: output cut to the last 5 bytes of 11 bytes"),
        ("éé".encode(), 3, "é", "lbl: output cut to the last 3 bytes of 4 bytes"),
        ("€€€".encode(), 7, "€€", "lbl: output cut to the last 7 bytes of 9 bytes"),
        (
            b"zz" + b"\x80" * 4 + b"abc",
            7,
            "\ufffd" * 4 + "abc",
            "lbl: output cut to the last 7 bytes of 9 bytes",
        ),
        ("x😀".encode(), 3, "\ufffd" * 3, "lbl: output cut to the last 3 bytes of 5 bytes"),
    ],
)
def test_collected_output_is_cut_at_a_character_boundary_and_says_so(
    data: bytes, max_bytes: int, text: str, cut: str | None
) -> None:
    result = collect(data, max_bytes)
    assert (result.output, result.truncation) == (text, cut)


def test_a_collected_result_carries_the_command_and_the_rounded_duration(clock: Clock) -> None:
    clock.now = 102.3456
    assert collect(b"out", 100, 7) == RunResult(("a", "b"), 7, "out", False, None, 2.346)


def test_a_command_that_cannot_be_spawned_is_a_127_result_without_a_duration(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "missing"
    res = box(tmp_path).run(["echo", "hi"], missing, home(tmp_path), "setup")
    message = f"FileNotFoundError: [Errno 2] No such file or directory: {missing!r}"
    assert res == RunResult(("echo", "hi"), 127, message, False, None, 0.0)


@pytest.mark.parametrize(
    ("identity", "ids"),
    [(Identity(61003, 61004), {"user": 61003, "group": 61004, "extra_groups": []}), (None, {})],
)
def test_a_command_is_spawned_with_exactly_the_sandbox_arguments(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    identity: Identity | None,
    ids: dict[str, Any],
) -> None:
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    sb = ready(Sandbox(identity, 20, 100, {"CI": "1"}, max_file_bytes=7, max_procs=3), tmp_path)
    sb.use_tools(["/opt/a", "/opt/b"])
    out = io.BytesIO()
    spawned = object()
    popens = spy(monkeypatch, subprocess, "Popen", replace=lambda *_, **__: spawned)
    assert sb._spawn(["echo", "hi"], tmp_path, tmp_path / "h", out) is spawned
    env = {
        "PATH": "/opt/a:/opt/b:/usr/bin:/bin",
        "HOME": str(tmp_path / "h"),
        "LANG": "C.UTF-8",
        "TMPDIR": str(tmp_path / "h" / "tmp"),
        "CI": "1",
    }
    argv = [PY, "-I", "-m", "specster.sandbox_exec", "7", "3", "--", "echo", "hi"]
    assert popens == [
        (
            (argv,),
            {
                "cwd": tmp_path,
                "env": env,
                "stdin": subprocess.DEVNULL,
                "stdout": out,
                "stderr": subprocess.STDOUT,
                "start_new_session": True,
                "close_fds": True,
                **ids,
            },
        )
    ]


def test_a_command_without_a_path_in_the_environment_gets_the_default_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sb = box(tmp_path)
    monkeypatch.delenv("PATH")
    popens = spy(monkeypatch, subprocess, "Popen", replace=lambda *_, **__: None)
    sb._spawn(["echo"], tmp_path, tmp_path, io.BytesIO())
    assert popens[0][1]["env"]["PATH"] == os.defpath


def test_the_unlocked_sandbox_refuses_with_the_reason(tmp_path: Path) -> None:
    with pytest.raises(SandboxError) as caught:
        Sandbox(None, 20, 100, {})._spawn(["x"], tmp_path, tmp_path, io.BytesIO())
    assert str(caught.value) == "refusing to run a test command before lock_down of the workspace"


@pytest.mark.parametrize(
    ("timeout_s", "left", "waited"), [(60, 0.0, 1.0), (60, 7.5, 7.5), (5, 100.0, 5)]
)
def test_the_build_clock_shortens_a_run_to_at_least_a_second(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timeout_s: int, left: float, waited: float
) -> None:
    timeouts: list[float | None] = []
    real_wait = subprocess.Popen.wait

    def wait(self: subprocess.Popen[bytes], timeout: float | None = None) -> int:
        timeouts.append(timeout)
        return real_wait(self, timeout)

    sb = ready(Sandbox(None, timeout_s, 100, {}, time_left=lambda: left), tmp_path)
    monkeypatch.setattr(subprocess.Popen, "wait", wait)
    res = sb.run([PY, "-c", "pass"], tmp_path, home(tmp_path), "tests")
    assert timeouts[0] == waited and res.timed_out is False and res.exit_code == 0


@pytest.mark.parametrize("reap", [None, True, False])
def test_a_run_reaps_the_slot_unless_told_not_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reap: bool | None
) -> None:
    reaped: list[Sandbox] = []
    monkeypatch.setattr(Sandbox, "_reap_slot", lambda self: reaped.append(self))
    extra = {} if reap is None else {"reap": reap}
    box(tmp_path).run([PY, "-c", "pass"], tmp_path, home(tmp_path), "tests", **extra)
    assert len(reaped) == (0 if reap is False else 1)


@pytest.mark.parametrize("error", [ProcessLookupError, PermissionError])
def test_a_run_and_a_server_stop_survive_a_group_that_cannot_be_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[OSError]
) -> None:
    def killpg(*_: object) -> None:
        raise error

    monkeypatch.setattr(os, "killpg", killpg)
    sb = box(tmp_path)
    assert sb.run([PY, "-c", "pass"], tmp_path, home(tmp_path), "tests").ok
    assert sb.start([PY, "-c", "pass"], tmp_path, home(tmp_path), "serve").stop().ok


def test_a_missing_command_is_a_failed_run(tmp_path: Path) -> None:
    res = box(tmp_path).run(["/nonexistent/tool"], tmp_path, home(tmp_path), "setup")
    assert res.exit_code == 127 and not res.ok


def test_stop_of_a_server_that_already_exited_gives_its_own_code(sandbox_dir: Path) -> None:
    sb = box(sandbox_dir)
    home = sb.new_home(sandbox_dir, "home")
    server = sb.start([PY, "-c", "print('bye'); raise SystemExit(3)"], sandbox_dir, home, "serve")
    deadline = time.monotonic() + 10
    while server.alive() and time.monotonic() < deadline:
        time.sleep(0.05)
    result = server.stop()
    assert result.exit_code == 3 and "bye" in result.output and not result.timed_out
