import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from specster import __main__ as entry
from specster import __version__
from specster.__main__ import USAGE, cli
from specster.run import env_from
from specster.sandbox import slot_identity
from specster.skills import http_fetch


def test_version_flag_prints_package_version() -> None:
    out = subprocess.run(
        [sys.executable, "-m", "specster", "--version"], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == f"specster {__version__}"


def test_unknown_flag_prints_usage_and_exits_2() -> None:
    out = subprocess.run(
        [sys.executable, "-m", "specster", "--bogus"], capture_output=True, text=True
    )
    assert out.returncode == 2
    assert "--version" in out.stderr
    assert "--self-check" in out.stderr
    assert "--isolation-check" in out.stderr
    assert "--help" in out.stderr


def test_help_flag_prints_usage_and_exits_0() -> None:
    out = subprocess.run(
        [sys.executable, "-m", "specster", "--help"], capture_output=True, text=True
    )
    assert out.returncode == 0
    assert out.stdout.strip() == USAGE
    assert out.stderr == ""


@pytest.mark.parametrize("argv", [["--help"], ["--help", "extra"]])
def test_help_prints_usage_in_process(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert cli(argv) == 0
    out = capsys.readouterr()
    assert (out.out, out.err) == (f"{USAGE}\n", "")


@pytest.mark.parametrize("argv", [["--version"], ["--version", "extra"]])
def test_version_prints_the_package_version_in_process(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli(argv) == 0
    out = capsys.readouterr()
    assert (out.out, out.err) == (f"specster {__version__}\n", "")


@pytest.mark.parametrize("argv", [["--self-check"], ["--self-check", "extra"]])
def test_self_check_counts_the_symbols_of_run_py(
    argv: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    found = ["def main(argv)", "def other()", "class Env"]
    seen: list[tuple[str, bytes]] = []

    def symbols_for(name: str, source: bytes) -> list[str]:
        seen.append((name, source))
        return found

    monkeypatch.setattr("specster.repomap.symbols_for", symbols_for)
    assert cli(argv) == 0
    assert seen == [("run.py", Path(entry.__file__).with_name("run.py").read_bytes())]
    assert capsys.readouterr().out == f"specster {__version__}: 3 symbols in run.py\n"


def test_self_check_fails_when_main_is_not_found(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("specster.repomap.symbols_for", lambda _name, _source: ["def other()"])
    assert cli(["--self-check"]) == 1
    assert capsys.readouterr().out == f"specster {__version__}: 1 symbols in run.py\n"


class Removals:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[Path, object]] = []
        real = shutil.rmtree

        def rmtree(path: Path, ignore_errors: bool = False) -> None:
            self.calls.append((path, ignore_errors))
            real(path, ignore_errors=ignore_errors)

        monkeypatch.setattr(shutil, "rmtree", rmtree)


@pytest.mark.parametrize(
    ("failures", "code", "printed"),
    [([], 0, "isolation: ok\n"), (["a leaked", "b leaked"], 1, "a leaked\nb leaked\n")],
)
def test_isolation_check_reports_failures_and_removes_its_scratch(
    failures: list[str],
    code: int,
    printed: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    seen: list[Path] = []
    monkeypatch.setattr("specster.sandbox.scratch_dir", lambda: scratch)

    def isolation_check(path: Path) -> list[str]:
        seen.append(path)
        return failures

    monkeypatch.setattr("specster.isolation.isolation_check", isolation_check)
    removed = Removals(monkeypatch)
    assert cli(["--isolation-check", "extra"]) == code
    assert capsys.readouterr().out == printed
    assert seen == [scratch] and removed.calls == [(scratch, True)] and not scratch.exists()


def test_isolation_check_removes_its_scratch_when_the_check_crashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    def crash(_path: Path) -> list[str]:
        raise RuntimeError("probe failed")

    monkeypatch.setattr("specster.sandbox.scratch_dir", lambda: scratch)
    monkeypatch.setattr("specster.isolation.isolation_check", crash)
    removed = Removals(monkeypatch)
    with pytest.raises(RuntimeError, match="probe failed"):
        cli(["--isolation-check"])
    assert removed.calls == [(scratch, True)] and not scratch.exists()


@pytest.mark.parametrize("argv", [["--bogus"], ["--bogus", "--version"]])
def test_an_unknown_flag_prints_usage_to_stderr_in_process(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli(argv) == 2
    out = capsys.readouterr()
    assert (out.out, out.err) == ("", f"{USAGE}\n")


class Telemetry:
    def __init__(self, calls: list[str]) -> None:
        self.calls = calls

    def install(self) -> None:
        self.calls.append("install")

    def shutdown(self) -> None:
        self.calls.append("shutdown")


class Wiring:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        host = tmp_path / "host" / "creds.json"
        (workspace / "creds.json").write_text("{}")
        self.environ = {
            "GITHUB_WORKSPACE": str(workspace),
            "GITHUB_REPOSITORY": "o/r",
            "GITHUB_RUN_ID": "77",
            "GITHUB_RUN_ATTEMPT": "3",
            "GITHUB_API_URL": "https://ghe/api",
            "GITHUB_GRAPHQL_URL": "https://ghe/graphql",
            "INPUT_GITHUB_TOKEN": "tok",
            "INPUT_ANTHROPIC_API_KEY": "sk",
            "GOOGLE_APPLICATION_CREDENTIALS": str(host),
        }
        monkeypatch.setattr(os, "environ", self.environ)
        self.calls: list[str] = []
        self.configured: list[tuple[object, ...]] = []
        self.trackers: list[tuple[object, ...]] = []
        self.mains: list[tuple[tuple[object, ...], dict[str, object]]] = []
        self.models: list[tuple[object, object]] = []
        self.telemetry: Telemetry | None = Telemetry(self.calls)
        self.result = 5
        self.error: Exception | None = None
        outer = self

        class Tracker:
            def __init__(self, *args: object) -> None:
                outer.trackers.append(args)

        def configure(*args: object) -> Telemetry | None:
            self.configured.append(args)
            return self.telemetry

        def fake_main(*args: object, **kwargs: object) -> int:
            self.calls.append("main")
            self.mains.append((args, kwargs))
            if self.error is not None:
                raise self.error
            return self.result

        def build_model(cfg: object, secrets: object) -> str:
            self.models.append((cfg, secrets))
            return "model"

        monkeypatch.setattr(entry, "GitHubRest", Tracker)
        monkeypatch.setattr(entry, "configure", configure)
        monkeypatch.setattr(entry, "main", fake_main)
        monkeypatch.setattr(entry, "build_chat_model", build_model)


def test_the_entrypoint_wires_the_environment_into_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wiring = Wiring(monkeypatch, tmp_path)
    expected = env_from(dict(wiring.environ))
    assert cli(["a-positional"]) == 5
    ((args, kwargs),) = wiring.mains
    assert args[0] == expected
    assert wiring.trackers == [("o/r", "tok", "https://ghe/api", "https://ghe/graphql")]
    assert args[1] is not None and args[3] is http_fetch
    assert kwargs == {"identity": slot_identity}
    cfg = object()
    assert args[2](cfg) == "model"  # type: ignore[operator]
    assert wiring.models == [(cfg, expected.secrets)]
    assert expected.secrets["ANTHROPIC_API_KEY"] == "sk"
    assert wiring.configured == [(os.environ, __version__, "77-3")]
    assert wiring.calls == ["install", "main", "shutdown"]


def test_the_entrypoint_exports_the_workspace_copy_of_a_host_credentials_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    Wiring(monkeypatch, tmp_path)
    cli([])
    assert os.environ["GOOGLE_APPLICATION_CREDENTIALS"] == str(tmp_path / "ws" / "creds.json")


def test_the_entrypoint_runs_without_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wiring = Wiring(monkeypatch, tmp_path)
    wiring.telemetry = None
    assert cli([]) == 5
    assert wiring.calls == ["main"]


def test_the_entrypoint_shuts_telemetry_down_when_the_run_crashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wiring = Wiring(monkeypatch, tmp_path)
    wiring.error = RuntimeError("crash")
    with pytest.raises(RuntimeError, match="crash"):
        cli([])
    assert wiring.calls == ["install", "main", "shutdown"]
