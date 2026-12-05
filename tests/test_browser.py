import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from specster import browser
from specster.browser import INSTALL_MAX_S, PLAYWRIGHT_VERSION, SCRIPT, BrowserEnv, install
from specster.evidence import PAGE_MAX_HEIGHT, PNG_MAGIC, read_shots
from specster.sandbox import Sandbox, scratch_dir, slot_identity
from specster.schemas import EvidencePage
from tests.test_evidence import free_port
from tests.test_sandbox import ready


@pytest.fixture
def scratch() -> Iterator[Path]:
    # pytest's basetemp is 0700, so the slot could never reach a tmp_path.
    path = scratch_dir()
    yield path
    shutil.rmtree(path)


# Stands in for Playwright's installer: records its arguments and leaves a private file.
FAKE_PYTHON = """\
#!/bin/sh
echo "$*" >> {calls}
mkdir -p "$PLAYWRIGHT_BROWSERS_PATH"
touch "$PLAYWRIGHT_BROWSERS_PATH/chrome"
chmod 600 "$PLAYWRIGHT_BROWSERS_PATH/chrome"
"""
# Stands in for uv: `venv` makes a venv with that python.
FAKE_UV = """\
#!{python}
import json, os, pathlib, sys, time
here = pathlib.Path(__file__).parent
mode = (here / "mode").read_text()
with open(here / "calls", "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "env": sorted(os.environ), "cwd": os.getcwd()}}))
    f.write("\\n")
if mode == "hang":
    time.sleep(60)
if mode == "fail" and sys.argv[1] == "pip":
    sys.exit("error: no matching distribution found for playwright")
if sys.argv[1] == "venv":
    python = pathlib.Path(sys.argv[-1]) / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text({fake_python!r})
    python.chmod(0o755)
"""


def fake_uv(tmp_path: Path, mode: str) -> str:
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    fake_python = FAKE_PYTHON.format(calls=uv.with_name("calls"))
    uv.write_text(FAKE_UV.format(python=sys.executable, fake_python=fake_python))
    uv.chmod(0o755)
    (uv.parent / "mode").write_text(mode)
    return str(uv)


def calls(uv: str) -> list[str]:
    return Path(uv).with_name("calls").read_text().splitlines()


def test_install_makes_a_venv_with_playwright_and_its_shell_readable_by_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_secret")
    uv = fake_uv(tmp_path, "ok")
    root = tmp_path / "browser"
    got = install(60, root, uv)
    assert got == BrowserEnv(root / "venv" / "bin" / "python", root / "browsers")
    venv, pip, shell = calls(uv)
    first, second = json.loads(venv), json.loads(pip)
    assert first["argv"] == [
        "venv",
        "--clear",
        "--quiet",
        "--python",
        sys.executable,
        str(root / "venv"),
    ]
    assert second["argv"][:2] == ["pip", "install"]
    assert f"playwright=={PLAYWRIGHT_VERSION}" in second["argv"]
    assert "GITHUB_TOKEN" not in first["env"] and "UV_NO_CONFIG" in first["env"]
    # Away from the repository: a uv.toml there must not choose where Playwright comes from.
    assert first["cwd"] == str(root)
    assert shell == "-m playwright install --with-deps --only-shell chromium"
    mode = (root / "browsers" / "chrome").stat().st_mode
    assert stat.S_IMODE(mode) & 0o044 == 0o044


def test_a_failed_step_is_the_reason_with_the_end_of_its_output(tmp_path: Path) -> None:
    uv = fake_uv(tmp_path, "fail")
    got = install(60, tmp_path / "browser", uv)
    assert got == (
        "the browser install failed at uv pip install (exit 1): "
        "error: no matching distribution found for playwright"
    )


def test_the_install_is_cut_at_its_time_limit(tmp_path: Path) -> None:
    uv = fake_uv(tmp_path, "hang")
    started = time.monotonic()
    got = install(1, tmp_path / "browser", uv)
    assert got == "the browser install timed out after 1 s, at uv venv"
    assert time.monotonic() - started < 10


def test_a_missing_uv_is_the_reason(tmp_path: Path) -> None:
    got = install(60, tmp_path / "browser", str(tmp_path / "nowhere" / "uv"))
    assert isinstance(got, str) and got.startswith("the browser install could not start uv venv")


def test_no_time_left_installs_nothing(tmp_path: Path) -> None:
    uv = fake_uv(tmp_path, "ok")
    assert install(0, tmp_path / "browser", uv) == (
        "the browser install timed out after 0 s, at uv venv"
    )
    assert not Path(uv).with_name("calls").exists()


class Steps:
    """Stands in for `_step`: records each call and fails the one numbered `fail_at`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, fail_at: int | None = None) -> None:
        self.calls: list[tuple[list[str], Path, dict[str, str], float]] = []
        self.fail_at = fail_at
        monkeypatch.setattr(browser, "_step", self)

    def __call__(
        self, argv: list[str], cwd: Path, env: dict[str, str], timeout_s: float
    ) -> tuple[int | None, str]:
        self.calls.append((argv, cwd, env, timeout_s))
        return (3, "boom") if len(self.calls) - 1 == self.fail_at else (0, "")


def test_install_runs_the_four_steps_in_the_root_with_a_minimal_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("HTTPS_PROXY", "no_proxy", "SSL_CERT_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("HOME", "/home/runner")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy:3128")
    monkeypatch.setenv("SSL_CERT_FILE", "/etc/ca.pem")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_secret")
    steps = Steps(monkeypatch)
    root = tmp_path / "browser"
    python = str(root / "venv" / "bin" / "python")
    got = install(60, root)
    assert got == BrowserEnv(root / "venv" / "bin" / "python", root / "browsers")
    assert [c[0] for c in steps.calls] == [
        ["uv", "venv", "--clear", "--quiet", "--python", sys.executable, str(root / "venv")],
        [
            *("uv", "pip", "install", "--quiet", "--python", python),
            f"playwright=={PLAYWRIGHT_VERSION}",
        ],
        [python, "-m", "playwright", "install", "--with-deps", "--only-shell", "chromium"],
        ["chmod", "-R", "a+rX", str(root)],
    ]
    assert {c[1] for c in steps.calls} == {root}
    assert all(0 < c[3] <= 60 for c in steps.calls)
    assert steps.calls[0][2] == {
        "PATH": "/usr/bin:/bin",
        "HOME": "/home/runner",
        "LANG": "C.UTF-8",
        "PLAYWRIGHT_BROWSERS_PATH": str(root / "browsers"),
        "DEBIAN_FRONTEND": "noninteractive",
        "UV_PYTHON_DOWNLOADS": "never",
        "UV_NO_CONFIG": "1",
        "HTTP_PROXY": "http://proxy:3128",
        "SSL_CERT_FILE": "/etc/ca.pem",
    }
    assert all(c[2] is steps.calls[0][2] for c in steps.calls)


def test_install_falls_back_to_the_default_path_and_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PATH")
    monkeypatch.delenv("HOME")
    steps = Steps(monkeypatch)
    install(60, tmp_path / "browser")
    env = steps.calls[0][2]
    assert env["PATH"] == os.defpath and env["HOME"] == "/root"


@pytest.mark.parametrize(
    ("index", "name"),
    [(0, "uv venv"), (1, "uv pip install"), (2, "playwright install"), (3, "chmod")],
)
def test_a_failing_step_is_named_in_the_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, index: int, name: str
) -> None:
    Steps(monkeypatch, fail_at=index)
    assert install(60, tmp_path / "browser") == (
        f"the browser install failed at {name} (exit 3): boom"
    )


def test_install_creates_the_root_and_its_parents_for_everyone_to_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    Steps(monkeypatch)
    root = tmp_path / "opt" / "browser"
    previous = os.umask(0)
    try:
        install(60, root)
        install(60, root)
    finally:
        os.umask(previous)
    assert stat.S_IMODE(root.stat().st_mode) == 0o755


@pytest.mark.parametrize("timeout_s", [0, 1])
def test_a_step_gets_exactly_the_time_left_and_none_when_the_clock_has_run_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timeout_s: int
) -> None:
    monkeypatch.setattr(time, "monotonic", lambda: 1000.0)
    steps = Steps(monkeypatch)
    got = install(timeout_s, tmp_path / "browser")
    if timeout_s:
        assert isinstance(got, BrowserEnv)
        assert [c[3] for c in steps.calls] == [1.0] * 4
    else:
        assert got == "the browser install timed out after 0 s, at uv venv"
        assert steps.calls == []


def test_a_step_that_cannot_start_is_reported_with_the_error_type(
    tmp_path: Path,
) -> None:
    got = install(60, tmp_path / "browser", str(tmp_path / "nowhere" / "uv"))
    assert isinstance(got, str)
    assert got.startswith("the browser install could not start uv venv: FileNotFoundError: ")


def test_a_step_that_cannot_start_returns_the_error_and_no_output(tmp_path: Path) -> None:
    code, tail = browser._step([str(tmp_path / "nowhere")], tmp_path, {}, 5)
    assert isinstance(code, FileNotFoundError) and tail == ""


def run_step(tmp_path: Path, script: str, timeout_s: float = 20) -> tuple[object, str]:
    return browser._step([sys.executable, "-c", script], tmp_path, {}, timeout_s)


def test_a_step_returns_its_exit_code_and_output_on_one_line(tmp_path: Path) -> None:
    script = "import sys; print('a  b', flush=True); print('c', file=sys.stderr); sys.exit(4)"
    assert run_step(tmp_path, script) == (4, "a b c")


def test_a_step_keeps_the_last_characters_of_a_long_output(tmp_path: Path) -> None:
    code, tail = run_step(tmp_path, "print('a' * 100 + 'b' * 400)")
    assert code == 0 and tail == "b" * 300


def test_a_step_reads_only_the_last_1200_bytes_of_its_output(tmp_path: Path) -> None:
    script = "print('P' * 50 + 'Q' + ' ' * 1099 + 'z' * 100, end='')"
    assert run_step(tmp_path, script) == (0, "Q " + "z" * 100)


def test_a_step_replaces_undecodable_output(tmp_path: Path) -> None:
    script = "import sys; sys.stdout.buffer.write(b'ok \\xff end')"
    assert run_step(tmp_path, script) == (0, "ok \ufffd end")


def test_a_step_that_outlives_its_time_returns_none_and_is_killed(tmp_path: Path) -> None:
    started = time.monotonic()
    code, _ = run_step(tmp_path, "import time; time.sleep(60)", timeout_s=0.5)
    assert code is None
    assert time.monotonic() - started < 10


@pytest.mark.parametrize("error", [ProcessLookupError, PermissionError])
def test_a_step_ignores_a_process_group_it_cannot_signal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[OSError]
) -> None:
    def refuse(*_: int) -> None:
        raise error

    monkeypatch.setattr(os, "killpg", refuse)
    assert run_step(tmp_path, "print('done')") == (0, "done")


def test_a_step_runs_detached_with_no_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, object]] = []
    real = subprocess.Popen

    def spy(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        seen.append(kwargs)
        return real(*args, **kwargs)  # type: ignore[call-overload,no-any-return]

    monkeypatch.setattr(subprocess, "Popen", spy)
    run_step(tmp_path, "pass")
    assert seen[0]["stdin"] == subprocess.DEVNULL
    assert seen[0]["start_new_session"] is True
    assert seen[0]["stderr"] == subprocess.STDOUT
    assert seen[0]["cwd"] == tmp_path


def test_a_step_kills_what_the_command_left_running(tmp_path: Path) -> None:
    pidfile = tmp_path / "child.pid"
    script = (
        "import subprocess, sys; "
        "p = subprocess.Popen(['sleep', '30']); "
        f"open({str(pidfile)!r}, 'w').write(str(p.pid))"
    )
    assert run_step(tmp_path, script)[0] == 0
    pid = int(pidfile.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    os.kill(pid, signal.SIGKILL)
    pytest.fail("the left-over child survived")


@pytest.mark.browser
@pytest.mark.skipif(os.geteuid() != 0, reason="installs the browser's system packages as root")
def test_real_chromium_shoots_a_page_as_the_slot_while_the_server_runs(scratch: Path) -> None:
    got = install(INSTALL_MAX_S, scratch / "browser")
    assert isinstance(got, BrowserEnv), got
    sb = ready(Sandbox(slot_identity(0), 120, 100_000, {}), scratch)
    home = sb.new_home(scratch, "home")
    (home / "index.html").write_text("<h1>Hola</h1>" + "<p>line</p>" * 2000)
    sb.hand_over(home)
    port = free_port()
    serve = [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"]
    server = sb.start(serve, home, home, "serve")
    try:
        time.sleep(1)
        pages = [EvidencePage(name="home", path="/", why="w")]
        argv = [
            "/usr/bin/env",
            f"PLAYWRIGHT_BROWSERS_PATH={got.browsers}",
            str(got.python),
            "-I",
            str(SCRIPT),
            f"http://127.0.0.1:{port}",
            str(home / "shots"),
            json.dumps([{"name": "home", "path": "/"}]),
            str(PAGE_MAX_HEIGHT),
            "30",
        ]
        res = sb.run(argv, home, home, "browser", reap=False)
        assert res.ok, res.output
        assert server.alive()
    finally:
        server.stop()
    desktop, mobile = read_shots(home / "shots", pages, "head")["home"]
    assert desktop.png is not None and desktop.png.startswith(PNG_MAGIC), desktop.note
    assert mobile.png is not None and mobile.png != desktop.png
