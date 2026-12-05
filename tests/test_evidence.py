import errno
import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import httpx
import pytest

from specster import evidence as evidence_module
from specster.config import PreviewConfig
from specster.evidence import (
    BODY_MAX_BYTES,
    COUNT_MAX_BYTES,
    JSON_MAX_DEPTH,
    OUT_OF_TIME,
    PNG_MAGIC,
    PNG_MAX_BYTES,
    STATUS_MAX_BYTES,
    VIEWPORTS,
    Capture,
    EvidenceItem,
    EvidenceRun,
    PageItem,
    Shot,
    Side,
    _exited,
    _read_regular,
    capture,
    collect,
    diff_text,
    files,
    normalize,
    read_shots,
    wait_ready,
)
from specster.render.evidence import evidence_section
from specster.render.labels import LABELS
from specster.sandbox import Server
from specster.schemas import EvidencePage, EvidenceRequest
from tests.test_sandbox import box

LOCAL = pytest.mark.block_network(allowed_hosts=["127.0.0.1"])
ROUTES: dict[str, tuple[str, bytes]] = {
    "/json": ("application/json", b'{"b":1,"a":[2]}'),
    "/text": ("text/plain; charset=utf-8", b"hola"),
    "/bin": ("application/octet-stream", b"\x00\xff"),
    "/badjson": ("application/json", b"{nope"),
    "/big": ("application/json", json.dumps({"x": "y" * 100_000}).encode()),
}
# Endless bodies: (chunk, pause between chunks).
ENDLESS = {"/forever": (b"x" * 4096, 0.005), "/drip": (b"x", 0.1)}
HANGUP = threading.Event()


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, kind: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path in ENDLESS:
            chunk, pause = ENDLESS[self.path]
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            # No Content-Length on HTTP/1.0: the body runs until the client hangs up.
            while not HANGUP.is_set():
                try:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                except OSError:
                    return
                time.sleep(pause)
        elif self.path in ROUTES:
            self._send(200, *ROUTES[self.path])
        else:
            self._send(404, "text/plain", b"missing")

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self._send(200, "application/json", body)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def app() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    HANGUP.clear()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    HANGUP.set()
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture
def refused() -> Iterator[str]:
    # Bound but never listening: Linux refuses at once, where a fixed port may just drop the SYN.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"


def test_json_is_normalized() -> None:
    text, cut = normalize("application/json; charset=utf-8", b'{"b":1,"a":[2]}')
    assert text == '{\n  "a": [\n    2\n  ],\n  "b": 1\n}\n' and not cut


def test_bad_json_and_binary_stay_text() -> None:
    assert normalize("application/json", b"{nope")[0] == "{nope"
    assert normalize("application/octet-stream", b"\x00\xff")[0] == "<2 bytes, binary>"


def test_big_body_is_cut_and_says_so() -> None:
    text, cut = normalize("text/plain", b"x" * (BODY_MAX_BYTES + 10))
    assert cut and text.endswith(f"\n[cut to the first 64 KB of {BODY_MAX_BYTES + 10:,} bytes]\n")


@LOCAL
def test_capture_normalizes_what_the_app_answers(app: str) -> None:
    with httpx.Client() as client:
        got = {
            name: capture(
                client, app, EvidenceRequest(name=name, method="GET", path=f"/{name}", why="w")
            )
            for name in ["json", "text", "bin", "badjson", "big", "nothing"]
        }
    assert got["json"] == Capture(
        200, "application/json", '{\n  "a": [\n    2\n  ],\n  "b": 1\n}\n', False
    )
    assert got["text"].text == "hola" and got["bin"].text == "<2 bytes, binary>"
    assert got["badjson"].text == "{nope"
    assert got["big"].truncated and "[cut to the first 64 KB of" in got["big"].text
    assert got["nothing"].status == 404 and got["nothing"].text == "missing"


@LOCAL
def test_capture_sends_method_and_json_body(app: str) -> None:
    req = EvidenceRequest(name="echo", method="POST", path="/echo", body={"x": 1}, why="w")
    with httpx.Client() as client:
        got = capture(client, app, req)
    assert got.status == 200 and '"x": 1' in got.text


@LOCAL
def test_capture_reports_a_refused_connection(refused: str) -> None:
    req = EvidenceRequest(name="a", method="GET", path="/", why="w")
    with httpx.Client() as client:
        got = capture(client, refused, req)
    assert got.status is None and got.error.startswith("ConnectError")


@LOCAL
def test_wait_ready_returns_once_the_app_answers(app: str) -> None:
    with httpx.Client() as client:
        assert wait_ready(client, f"{app}/nothing", 10, alive=lambda: True) is None


@LOCAL
def test_wait_ready_gives_up_when_the_server_dies(refused: str) -> None:
    with httpx.Client() as client:
        why = wait_ready(client, f"{refused}/", 30, alive=lambda: False)
    assert why == "the server exited before it was ready"


@LOCAL
def test_wait_ready_times_out(refused: str) -> None:
    now = iter([0.0, 0.0, 5.0, 11.0])
    with httpx.Client() as client:
        why = wait_ready(
            client, f"{refused}/", 10, alive=lambda: True, clock=lambda: next(now), pause=0
        )
    assert why == "not ready after 10 s"


def test_diff_of_a_missing_side() -> None:
    head = Capture(200, "application/json", '{\n  "a": 1\n}\n', False)
    assert '+  "a": 1' in diff_text("a", None, head)


def test_a_status_change_alone_shows_in_the_diff() -> None:
    base = Capture(200, "text/plain", "same\n", False)
    head = Capture(404, "text/plain", "same\n", False)
    diff = diff_text("a", base, head)
    assert "-status: 200" in diff and "+status: 404" in diff
    assert diff_text("a", base, base) == ""
    assert "+status: none (boom)" in diff_text("a", base, Capture(None, "", "", False, "boom"))


def test_a_failed_capture_puts_its_error_on_one_short_line_of_the_diff() -> None:
    error = "ReadError: " + "line\n" * 100
    diff = diff_text("a", None, Capture(None, "", "", False, error))
    (status,) = [line for line in diff.splitlines() if line.startswith("+status")]
    assert status.startswith("+status: none (ReadError: line line ") and len(status) < 230


def test_deeply_nested_json_falls_back_to_the_text(monkeypatch: pytest.MonkeyPatch) -> None:
    # Parsing it here, with the runner's unlimited stack, would take the whole runner down.
    def refuse(*_: object, **__: object) -> None:
        raise AssertionError("deeply nested JSON reached the parser")

    monkeypatch.setattr(json, "loads", refuse)
    raw = b"[" * 100_000 + b"]" * 100_000
    text, cut = normalize("application/json", raw)
    assert cut and text.startswith("[[[") and f"of {len(raw):,} bytes]" in text


def test_deep_json_never_reaches_the_parser_even_with_an_unlimited_stack() -> None:
    # With no stack limit, as on GitHub's runners, Python 3.14 recurses through any depth and
    # takes gigabytes before the kernel kills the whole run; the address-space cap keeps a
    # regression to a failed test.
    code = (
        "import resource\n"
        "inf = resource.RLIM_INFINITY\n"
        "resource.setrlimit(resource.RLIMIT_STACK, (inf, inf))\n"
        "resource.setrlimit(resource.RLIMIT_AS, (1 << 30, 1 << 30))\n"
        "from specster.evidence import normalize\n"
        "normalize('application/json', b'[' * 100_000 + b']' * 100_000)\n"
    )
    done = subprocess.run([sys.executable, "-c", code], timeout=30, check=False)
    assert done.returncode == 0


def test_json_at_the_depth_limit_is_still_indented() -> None:
    raw = b"[" * JSON_MAX_DEPTH + b"]" * JSON_MAX_DEPTH
    assert normalize("application/json", raw)[0].startswith("[\n  [")
    deeper = b"[" * (JSON_MAX_DEPTH + 1) + b"]" * (JSON_MAX_DEPTH + 1)
    assert normalize("application/json", deeper)[0] == deeper.decode()


def test_brackets_inside_strings_do_not_count_as_depth() -> None:
    raw = b'{"a": "' + b"[" * (JSON_MAX_DEPTH + 5) + b'\\"["}'
    assert normalize("application/json", raw)[0].startswith('{\n  "a": ')


def test_the_json_check_ignores_case() -> None:
    assert normalize("Application/JSON", b'{"b":1,"a":2}')[0] == '{\n  "a": 2,\n  "b": 1\n}\n'


def test_a_body_that_stopped_early_says_how_much_came() -> None:
    text, cut = normalize("application/json", b'{"a": 1}', total=8, more=True)
    assert cut and text == '{"a": 1}\n[cut after 8 bytes: the response did not end in time]\n'
    text, cut = normalize("text/plain", b"x" * (BODY_MAX_BYTES + 1), total=10**8, more=True)
    assert cut and text.endswith("[cut to the first 64 KB of more than 100,000,000 bytes]\n")


@LOCAL
@pytest.mark.parametrize(("path", "late"), [("/forever", False), ("/drip", True)])
def test_capture_of_an_endless_body_stops_at_the_deadline(app: str, path: str, late: bool) -> None:
    req = EvidenceRequest(name="a", method="GET", path=path, why="w")
    started = time.monotonic()
    with httpx.Client() as client:
        got = capture(client, app, req, deadline_s=1)
    assert time.monotonic() - started < 5
    assert got.status == 200 and got.truncated and "[cut " in got.text and got.late is late
    assert len(got.text.encode()) < BODY_MAX_BYTES + 200


@LOCAL
def test_wait_ready_never_reads_an_endless_body(app: str) -> None:
    started = time.monotonic()
    with httpx.Client() as client:
        assert wait_ready(client, f"{app}/forever", 10, alive=lambda: True) is None
    assert time.monotonic() - started < 2


TWO = [
    EvidenceRequest(name="root", method="GET", path="/", why="w"),
    EvidenceRequest(name="gone", method="GET", path="/gone", why="w"),
]


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
    return port


class Countdown:
    """Plenty of time for the first `calls` checks, none after."""

    def __init__(self, calls: int) -> None:
        self.calls = calls

    def __call__(self) -> float:
        self.calls -= 1
        return 3600.0 if self.calls >= 0 else 0.0


def test_collect_out_of_time_starts_no_side() -> None:
    started: list[Side] = []

    def start_side(side: Side) -> tuple[Server | None, str | None]:
        started.append(side)
        return None, "unreachable"

    preview = PreviewConfig(serve_command=["x"], ready_url="http://127.0.0.1:1/")
    with httpx.Client() as client:
        run = collect(start_side, preview, TWO, client, lambda: 0.0)
    assert started == [] and [(p.side, p.reason) for p in run.problems] == [
        ("base", OUT_OF_TIME),
        ("head", OUT_OF_TIME),
    ]
    assert all(i.base is None and i.head is None and not i.changed for i in run.items)


@LOCAL
def test_collect_keeps_what_it_got_before_the_time_ran_out(tmp_path: Path) -> None:
    port = free_port()
    sb = box(tmp_path)
    home = sb.new_home(tmp_path, "home")
    serve = [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"]

    def start_side(side: Side) -> tuple[Server | None, str | None]:
        return sb.start(serve, tmp_path, home, f"serve {side}"), None

    preview = PreviewConfig(serve_command=serve, ready_url=f"http://127.0.0.1:{port}/")
    # collect, the ready wait and the first request see time left; the second request does not.
    with httpx.Client() as client:
        run = collect(start_side, preview, TWO, client, Countdown(3))
    assert [(p.side, p.reason) for p in run.problems] == [
        ("base", f"{OUT_OF_TIME}: 1 of 2 requests made"),
        ("head", OUT_OF_TIME),
    ]
    root, gone = run.items
    assert root.base is not None and root.base.status == 200 and root.head is None
    assert gone.base is None and set(run.logs) == {"base"}


# Answers one request, then dies the way a crashing app does.
ONE_SHOT = """\
import sys
from http.server import HTTPServer, SimpleHTTPRequestHandler
server = HTTPServer(("127.0.0.1", int(sys.argv[1])), SimpleHTTPRequestHandler)
server.handle_request()
server.handle_request()
sys.exit("crashed: out of memory")
"""


@LOCAL
def test_a_server_that_exits_mid_run_stops_the_side_with_its_log(tmp_path: Path) -> None:
    port = free_port()
    sb = box(tmp_path)
    home = sb.new_home(tmp_path, "home")
    (tmp_path / "one_shot.py").write_text(ONE_SHOT)
    serve = [sys.executable, "one_shot.py", str(port)]

    def start_side(side: Side) -> tuple[Server | None, str | None]:
        return sb.start(serve, tmp_path, home, f"serve {side}"), None

    preview = PreviewConfig(serve_command=serve, ready_url=f"http://127.0.0.1:{port}/")
    with httpx.Client() as client:
        run = collect(start_side, preview, TWO, client)
    assert [(p.side, p.reason) for p in run.problems] == [
        ("base", "the server exited after 1 of 2 requests"),
        ("head", "the server exited after 1 of 2 requests"),
    ]
    assert all("crashed: out of memory" in p.log_tail for p in run.problems)
    root, gone = run.items
    assert root.base is not None and root.base.status == 200
    assert gone.base is not None and gone.base.status is None and gone.base.error
    body = "\n".join(evidence_section(run, LABELS["en"], None, None, []))
    assert f"`gone` base request failed: `{gone.base.error}`" in body
    assert "crashed: out of memory" in body


def test_files_name_each_side_by_its_content_type_and_skip_a_missing_side() -> None:
    def item(name: str, base: Capture | None, head: Capture | None) -> EvidenceItem:
        request = EvidenceRequest(name=name, method="GET", path="/", why="w")
        return EvidenceItem(request, base, head, diff_text(name, base, head))

    users = item(
        "users",
        Capture(404, "text/plain", "missing", False),
        Capture(200, "Application/JSON; charset=utf-8", "{}\n", False),
    )
    lone = item("lone", None, Capture(None, "", "", False, "ReadTimeout: timed out"))
    out = files(EvidenceRun((users, lone), (), {"head": "listening\n"}))
    assert sorted(out) == [
        "lone.diff",
        "lone.head.txt",
        "server-head.log",
        "users.base.txt",
        "users.diff",
        "users.head.json",
    ]
    assert out["users.head.json"] == b"{}\n" and out["users.base.txt"] == b"missing"
    assert out["lone.head.txt"] == b"ReadTimeout: timed out\n"
    assert out["users.diff"] == users.diff.encode() and out["server-head.log"] == b"listening\n"


PAGES = [
    EvidencePage(name="home", path="/", why="w"),
    EvidencePage(name="about", path="/about?tab=1", why="w"),
]


def png(tag: str) -> bytes:
    return PNG_MAGIC + tag.encode()


def test_read_shots_takes_each_page_and_viewport_and_notes_what_is_missing(tmp_path: Path) -> None:
    (tmp_path / "home.desktop.png").write_bytes(png("d"))
    (tmp_path / "home.mobile.png").write_bytes(png("m"))
    (tmp_path / "about.desktop.png").write_bytes(b"GIF89a")
    got = read_shots(tmp_path, PAGES, "head")
    assert got["home"] == (Shot("desktop", png("d")), Shot("mobile", png("m")))
    assert got["about"] == (
        Shot("desktop", None, "not a PNG"),
        Shot("mobile", None, "not captured: see browser-head.log"),
    )


def test_read_shots_refuses_a_png_over_the_limit_without_reading_it_all(tmp_path: Path) -> None:
    (tmp_path / "home.desktop.png").write_bytes(PNG_MAGIC + b"x" * PNG_MAX_BYTES)
    (tmp_path / "home.mobile.png").write_bytes(PNG_MAGIC + b"x" * (PNG_MAX_BYTES - 8))
    desktop, mobile = read_shots(tmp_path, PAGES[:1], "base")["home"]
    assert desktop == Shot("desktop", None, "over the 5 MB limit")
    assert mobile.png is not None and len(mobile.png) == PNG_MAX_BYTES


def test_read_shots_never_follows_a_link_nor_waits_on_a_fifo(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_bytes(png("token"))
    out = tmp_path / "out"
    out.mkdir()
    (out / "home.desktop.png").symlink_to(secret)
    os.mkfifo(out / "home.mobile.png")
    (out / "about.desktop.png").hardlink_to(secret)
    got = read_shots(out, PAGES, "base")
    assert [s.png for shots in got.values() for s in shots] == [None] * 4
    assert got["home"][0].note.startswith("unreadable")
    assert got["home"][1].note == "not a regular file"
    assert got["about"][0].note == "not a regular file"
    linked = tmp_path / "linked"
    linked.symlink_to(tmp_path)
    assert all(s.note.startswith("unreadable") for s in read_shots(linked, PAGES, "base")["home"])


def test_read_shots_skips_a_directory_in_place_of_a_png_and_keeps_the_rest(tmp_path: Path) -> None:
    (tmp_path / "home.desktop.png").mkdir()
    (tmp_path / "home.mobile.png").write_bytes(png("ok"))
    desktop, mobile = read_shots(tmp_path, PAGES[:1], "base")["home"]
    assert desktop == Shot("desktop", None, "not a regular file")
    assert mobile.png == png("ok")


def test_read_shots_of_a_missing_folder_notes_every_shot(tmp_path: Path) -> None:
    got = read_shots(tmp_path / "none", PAGES, "base")
    assert {s.note for shots in got.values() for s in shots} == {
        "not captured: see browser-base.log"
    }


def test_read_shots_takes_the_status_each_page_answered_with(tmp_path: Path) -> None:
    for name in ("home.desktop", "home.mobile", "about.desktop"):
        (tmp_path / f"{name}.png").write_bytes(png(name))
    (tmp_path / "home.desktop.status").write_text("404")
    (tmp_path / "home.mobile.status").write_text("none")
    (tmp_path / "about.mobile.status").write_text("500")
    got = read_shots(tmp_path, PAGES, "base")
    assert got["home"] == (
        Shot("desktop", png("home.desktop"), http_status=404),
        Shot("mobile", png("home.mobile"), no_response=True),
    )
    assert got["about"][0] == Shot("desktop", png("about.desktop"))
    assert got["about"][1] == Shot(
        "mobile", None, "not captured: see browser-base.log", http_status=500
    )
    assert [s.http_error for s in (*got["home"], *got["about"])] == [True, True, False, True]


@pytest.mark.parametrize(
    "raw", [b"abc", b"99", b"600", b"0200", b" 200", b"200\n", b"2e2", b"NONE", b"\xd9\xa2" * 3]
)
def test_read_shots_ignores_a_status_that_is_not_one(tmp_path: Path, raw: bytes) -> None:
    (tmp_path / "home.desktop.png").write_bytes(png("d"))
    (tmp_path / "home.desktop.status").write_bytes(raw)
    desktop, _ = read_shots(tmp_path, PAGES[:1], "base")["home"]
    assert desktop == Shot("desktop", png("d"))


def test_read_shots_reads_a_status_only_from_a_small_regular_file(tmp_path: Path) -> None:
    linked, shared = tmp_path / "linked", tmp_path / "shared"
    linked.write_text("404")
    shared.write_text("404")
    out = tmp_path / "out"
    out.mkdir()
    (out / "home.desktop.status").symlink_to(linked)
    os.mkfifo(out / "home.mobile.status")
    (out / "about.desktop.status").hardlink_to(shared)
    (out / "about.mobile.status").write_bytes(b"404" + b" " * 64)
    got = read_shots(out, PAGES, "base")
    assert all(s.http_status is None and not s.no_response for v in got.values() for s in v)


def test_a_page_changed_only_when_both_sides_have_a_different_png() -> None:
    page = PAGES[0]
    same = (Shot("desktop", png("a")), Shot("mobile", png("b")))
    other = (Shot("desktop", png("a")), Shot("mobile", png("c")))
    lost = (Shot("desktop", None, "x"), Shot("mobile", None, "x"))
    assert not PageItem(page, same, same).changed
    assert PageItem(page, same, other).changed
    assert not PageItem(page, same, lost).changed


@LOCAL
def test_collect_shoots_each_side_while_its_server_is_up(tmp_path: Path) -> None:
    port = free_port()
    sb = box(tmp_path)
    home = sb.new_home(tmp_path, "home")
    serve = [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"]
    servers: list[Server] = []
    up: list[bool] = []

    def start_side(side: Side) -> tuple[Server | None, str | None]:
        servers.append(sb.start(serve, tmp_path, home, f"serve {side}"))
        return servers[-1], None

    def shoot(side: Side) -> tuple[dict[str, tuple[Shot, ...]], str]:
        up.append(servers[-1].alive())
        # The about page is the same on both sides; home changes on mobile only.
        mobile = png(f"home {side}")
        return {
            "home": (Shot("desktop", png("home")), Shot("mobile", mobile)),
            "about": (Shot("desktop", png("about")), Shot("mobile", png("about"))),
        }, f"shot {side}\n"

    preview = PreviewConfig(serve_command=serve, ready_url=f"http://127.0.0.1:{port}/")
    with httpx.Client() as client:
        run = collect(start_side, preview, TWO, client, pages=PAGES, shoot=shoot)
    assert up == [True, True] and not run.problems
    home_item, about = run.pages
    assert home_item.changed and not about.changed and home_item.page == PAGES[0]
    assert run.browser_logs == {"base": "shot base\n", "head": "shot head\n"}
    assert run.items[0].base is not None and run.items[0].base.status == 200


def test_collect_says_why_a_side_has_no_shots() -> None:
    shot: list[Side] = []

    def start_side(side: Side) -> tuple[Server | None, str | None]:
        return None, f"setup_command failed on {side}"

    def shoot(side: Side) -> tuple[dict[str, tuple[Shot, ...]], str]:
        shot.append(side)
        return {}, ""

    preview = PreviewConfig(serve_command=["x"], ready_url="http://127.0.0.1:1/")
    with httpx.Client() as client:
        run = collect(start_side, preview, (), client, pages=PAGES, shoot=shoot)
    assert shot == [] and run.browser_logs == {}
    assert [s.note for s in run.pages[0].base] == ["setup_command failed on base"] * 2
    assert [s.viewport for s in run.pages[0].head] == list(VIEWPORTS)


def test_collect_without_a_shooter_has_no_pages() -> None:
    preview = PreviewConfig(serve_command=["x"], ready_url="http://127.0.0.1:1/")
    with httpx.Client() as client:
        run = collect(lambda _side: (None, "no"), preview, (), client, pages=PAGES)
    assert run.pages == ()


@LOCAL
def test_a_shooter_that_raises_leaves_the_requests_and_logs_its_error(tmp_path: Path) -> None:
    port = free_port()
    sb = box(tmp_path)
    home = sb.new_home(tmp_path, "home")
    serve = [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"]

    def start_side(side: Side) -> tuple[Server | None, str | None]:
        return sb.start(serve, tmp_path, home, f"serve {side}"), None

    def shoot(side: Side) -> tuple[dict[str, tuple[Shot, ...]], str]:
        raise RuntimeError(f"no browser on {side}")

    preview = PreviewConfig(serve_command=serve, ready_url=f"http://127.0.0.1:{port}/")
    with httpx.Client() as client:
        run = collect(start_side, preview, TWO, client, pages=PAGES[:1], shoot=shoot)
    assert not run.problems and run.items[0].head is not None
    assert "RuntimeError: no browser on head" in run.browser_logs["head"]
    assert run.pages[0].head[0] == Shot("desktop", None, "not captured: see browser-head.log")


@LOCAL
def test_no_time_left_for_the_shots_is_a_page_note_not_the_sides_problem(tmp_path: Path) -> None:
    port = free_port()
    sb = box(tmp_path)
    home = sb.new_home(tmp_path, "home")
    serve = [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"]

    def start_side(side: Side) -> tuple[Server | None, str | None]:
        return sb.start(serve, tmp_path, home, f"serve {side}"), None

    def shoot(side: Side) -> tuple[dict[str, tuple[Shot, ...]], str]:
        raise AssertionError(f"no time was left to shoot {side}")

    preview = PreviewConfig(serve_command=serve, ready_url=f"http://127.0.0.1:{port}/")
    # collect, the ready wait and the one request see time left; the shots do not.
    with httpx.Client() as client:
        run = collect(
            start_side, preview, TWO[:1], client, Countdown(3), pages=PAGES[:1], shoot=shoot
        )
    assert [(p.side, p.reason) for p in run.problems] == [("head", OUT_OF_TIME)]
    assert run.items[0].base is not None and run.items[0].base.status == 200
    assert [s.note for s in run.pages[0].base] == [OUT_OF_TIME] * 2


def test_files_add_each_png_and_each_browser_log() -> None:
    page = PageItem(
        PAGES[0],
        (Shot("desktop", png("bd")), Shot("mobile", None, "not a PNG")),
        (Shot("desktop", png("hd")), Shot("mobile", png("hm"))),
    )
    out = files(EvidenceRun((), (), {}, (page,), {"base": "b\n", "head": "h\n"}))
    assert out == {
        "home.base.desktop.png": png("bd"),
        "home.head.desktop.png": png("hd"),
        "home.head.mobile.png": png("hm"),
        "browser-base.log": b"b\n",
        "browser-head.log": b"h\n",
    }


def nest(opener: bytes, closer: bytes, depth: int, core: bytes = b"1") -> bytes:
    return opener * depth + core + closer * depth


def keyed(depth: int) -> bytes:
    return b'{"a":' * depth + b"1" + b"}" * depth


EXTRA = JSON_MAX_DEPTH + 5
DEEP_OR_NOT = [
    pytest.param(b'["a",' + nest(b"[", b"]", EXTRA) + b"]", True, id="after-a-string"),
    pytest.param(b'["\\"",' + nest(b"[", b"]", EXTRA) + b"]", True, id="after-an-escaped-quote"),
    pytest.param(keyed(EXTRA), True, id="objects"),
    pytest.param(b"[[[]," + nest(b"[", b"]", JSON_MAX_DEPTH - 1) + b"]]", True, id="after-a-close"),
    pytest.param(b"[" + b"[]," * 10 + nest(b"[", b"]", EXTRA) + b"]", True, id="after-many-closes"),
    pytest.param(b"[" + b",".join([b"[]"] * 300) + b"]", False, id="sibling-lists"),
    pytest.param(b"[" + b",".join([b"{}"] * 300) + b"]", False, id="sibling-objects"),
    pytest.param(b"[" + b",".join([b"1"] * 300) + b"]", False, id="a-long-flat-list"),
]


@pytest.mark.parametrize(("raw", "deep"), DEEP_OR_NOT)
def test_only_real_nesting_counts_as_depth(raw: bytes, deep: bool) -> None:
    text = normalize("application/json", raw)[0]
    assert (text == raw.decode()) is deep
    if not deep:
        assert json.loads(text) == json.loads(raw) and text.startswith("[\n  ")


def test_json_keeps_its_characters_unescaped() -> None:
    assert normalize("application/json", '{"é": "ñ"}'.encode())[0] == '{\n  "é": "ñ"\n}\n'


def test_a_body_of_exactly_the_limit_is_not_cut() -> None:
    assert normalize("text/plain", b"x" * BODY_MAX_BYTES) == ("x" * BODY_MAX_BYTES, False)


def test_a_cut_through_a_character_drops_only_that_character() -> None:
    raw = b"x" * (BODY_MAX_BYTES - 1) + "é".encode() + b"tail"
    text, cut = normalize("text/plain", raw)
    assert (
        cut
        and text
        == "x" * (BODY_MAX_BYTES - 1) + f"\n[cut to the first 64 KB of {len(raw):,} bytes]\n"
    )


@pytest.mark.parametrize("raw", [b"abc\xc3", b"\xff" + b"x" * BODY_MAX_BYTES])
def test_bytes_that_are_not_text_stay_binary_even_when_cut(raw: bytes) -> None:
    text, cut = normalize("text/plain", raw)
    assert text == f"<{len(raw):,} bytes, binary>" and cut is (len(raw) > BODY_MAX_BYTES)


def answering(*chunks: bytes, kind: str | None = "application/json") -> httpx.Client:
    headers = {} if kind is None else {"content-type": kind}
    return httpx.Client(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, headers=headers, content=iter(chunks))
        )
    )


GET = EvidenceRequest(name="a", method="GET", path="/a", why="w")
ORIGIN = "http://127.0.0.1:9"


def ticking(*readings: float) -> SimpleNamespace:
    clock = iter(readings)
    return SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda _seconds: None)


def json_of(size: int) -> bytes:
    body = b'{"a":"' + b"x" * (size - 8) + b'"}'
    assert len(body) == size
    return body


def test_capture_keeps_a_response_that_has_no_content_type() -> None:
    with answering(b"hi", kind=None) as client:
        assert capture(client, ORIGIN, GET) == Capture(200, "", "hi", False)


def test_capture_joins_the_chunks_of_a_body() -> None:
    with answering(b'{"a":', b" 1}") as client:
        got = capture(client, ORIGIN, GET)
    assert got == Capture(200, "application/json", '{\n  "a": 1\n}\n', False)


@pytest.mark.parametrize(
    "chunks",
    [
        pytest.param((json_of(40_000), json_of(40_000)), id="two-chunks-past-the-limit"),
        pytest.param((json_of(BODY_MAX_BYTES + 2),), id="one-chunk-one-byte-past-the-read"),
    ],
)
def test_a_json_body_past_the_limit_is_never_indented(chunks: tuple[bytes, ...]) -> None:
    total = sum(len(c) for c in chunks)
    with answering(*chunks) as client:
        got = capture(client, ORIGIN, GET)
    assert got.truncated and got.text.startswith('{"a":"xxx')
    assert got.text.endswith(f"\n[cut to the first 64 KB of {total:,} bytes]\n")


def test_capture_stops_counting_at_the_count_limit() -> None:
    with answering(b"x" * COUNT_MAX_BYTES, kind="text/plain") as client:
        got = capture(client, ORIGIN, GET)
    assert got.truncated and not got.late
    assert got.text.endswith(f"\n[cut to the first 64 KB of more than {COUNT_MAX_BYTES:,} bytes]\n")


def test_capture_keeps_no_more_than_one_byte_past_the_body_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kept: list[int] = []

    def measure(_kind: str, raw: bytes, *_: object) -> tuple[str, bool]:
        kept.append(len(raw))
        return "", True

    monkeypatch.setattr(evidence_module, "normalize", measure)
    with answering(b"x" * BODY_MAX_BYTES, b"y" * 100, b"z" * 100, kind="text/plain") as client:
        capture(client, ORIGIN, GET)
    assert kept == [BODY_MAX_BYTES + 1]


def test_a_clock_that_reaches_the_deadline_stops_the_body(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(evidence_module, "time", ticking(100.0, 105.0, 106.0))
    with answering(b"abc", b"def") as client:
        got = capture(client, ORIGIN, GET, deadline_s=5)
    assert got.late and got.text == "abc\n[cut after 3 bytes: the response did not end in time]\n"


def test_a_body_that_fills_the_limit_before_the_deadline_is_late(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(evidence_module, "time", ticking(0.0, 99.0))
    with answering(b"x" * BODY_MAX_BYTES, kind="text/plain") as client:
        got = capture(client, ORIGIN, GET, deadline_s=5)
    assert got.late and got.truncated


def timeouts_seen() -> tuple[list[dict[str, float | None]], httpx.Client]:
    seen: list[dict[str, float | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        return httpx.Response(200, text="ok")

    return seen, httpx.Client(transport=httpx.MockTransport(handler))


def every(seconds: float) -> dict[str, float | None]:
    return dict.fromkeys(("connect", "read", "write", "pool"), seconds)


def test_capture_waits_at_most_the_deadline_it_is_given() -> None:
    seen, client = timeouts_seen()
    with client:
        capture(client, ORIGIN, GET)
        capture(client, ORIGIN, GET, deadline_s=7)
    assert seen == [every(30.0), every(7.0)]


@pytest.mark.parametrize("follows", [False, True])
def test_capture_shows_a_redirect_instead_of_following_it(follows: bool) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/a":
            return httpx.Response(302, headers={"location": "/b"})
        return httpx.Response(200, text="elsewhere")

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport, follow_redirects=follows) as client:
        got = capture(client, ORIGIN, GET)
    assert got.status == 302 and got.text == ""


def test_capture_of_a_failed_request_keeps_only_the_error() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    with httpx.Client(transport=httpx.MockTransport(refuse)) as client:
        assert capture(client, ORIGIN, GET) == Capture(None, "", "", False, "ConnectError: boom")


def test_wait_ready_polls_each_second_try_and_a_500_is_not_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers = iter([500, 499])
    seen: list[dict[str, float | None]] = []
    pauses: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        return httpx.Response(next(answers))

    monkeypatch.setattr(
        evidence_module, "time", SimpleNamespace(monotonic=time.monotonic, sleep=pauses.append)
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert wait_ready(client, f"{ORIGIN}/", 10, alive=lambda: True) is None
    assert seen == [every(2.0), every(2.0)] and pauses == [0.25]


def test_wait_ready_gives_up_when_the_clock_reaches_the_timeout() -> None:
    clock = iter([0.0, 10.0])

    def never() -> bool:
        raise AssertionError("no try fits in the time")

    with httpx.Client() as client:
        why = wait_ready(client, f"{ORIGIN}/", 10, alive=never, clock=lambda: next(clock))
    assert why == "not ready after 10 s"


def test_a_diff_is_exact_down_to_its_newlines() -> None:
    base = Capture(200, "text/plain", "a", False)
    head = Capture(200, "text/plain", "a\n", False)
    assert diff_text("n", base, head) == (
        "--- n (base)\n+++ n (head)\n@@ -1,2 +1,2 @@\n status: 200\n-a\n+a\n"
    )


class Listening:
    """A server that is up until `alive` says otherwise, with a fixed log."""

    def __init__(self, alive: bool = True) -> None:
        self.up = alive

    def alive(self) -> bool:
        return self.up

    def stop(self) -> SimpleNamespace:
        return SimpleNamespace(output="log\n")


def fake_server(alive: bool = True) -> Server:
    return cast(Server, Listening(alive))


def answering_text(seen: list[str]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, text=f"{request.url.path} answered")

    return httpx.Client(transport=httpx.MockTransport(handler))


PREVIEW = PreviewConfig(serve_command=["x"], ready_url="http://127.0.0.1:8000/")


def test_collect_with_a_sliver_of_time_left_still_runs_everything() -> None:
    timeouts, client = timeouts_seen()
    shot: list[Side] = []

    def shoot(side: Side) -> tuple[dict[str, tuple[Shot, ...]], str]:
        shot.append(side)
        return {}, ""

    with client:
        run = collect(
            lambda _side: (fake_server(), None),
            PREVIEW,
            TWO,
            client,
            lambda: 0.5,
            pages=PAGES[:1],
            shoot=shoot,
        )
    assert not run.problems and shot == ["base", "head"]
    assert [i.base.status for i in run.items if i.base] == [200, 200]
    assert timeouts == [every(2.0), every(0.5), every(0.5)] * 2


def test_collect_with_no_time_left_when_the_server_is_up_runs_no_request() -> None:
    with answering() as client:
        run = collect(lambda _side: (fake_server(), None), PREVIEW, TWO, client, Countdown(1))
    assert [(p.side, p.reason, p.log_tail) for p in run.problems] == [
        ("base", OUT_OF_TIME, "log\n"),
        ("head", OUT_OF_TIME, ""),
    ]
    assert run.logs == {"base": "log\n"}


@pytest.mark.parametrize(
    ("ready_timeout_s", "reason"),
    [
        (10, f"the server exited before it was ready: {OUT_OF_TIME}"),
        (5, "the server exited before it was ready"),
        (1, "the server exited before it was ready"),
    ],
)
def test_a_server_that_never_got_ready_blames_the_time_only_when_the_wait_was_cut(
    ready_timeout_s: int, reason: str
) -> None:
    preview = PreviewConfig(
        serve_command=["x"], ready_url="http://127.0.0.1:8000/", ready_timeout_s=ready_timeout_s
    )
    with answering() as client:
        run = collect(lambda _side: (fake_server(False), None), preview, (), client, lambda: 5.0)
    assert [p.reason for p in run.problems] == [reason, reason]


def test_a_side_that_never_started_has_no_log_tail() -> None:
    with answering() as client:
        run = collect(lambda _side: (None, "no"), PREVIEW, TWO, client)
    assert [(p.reason, p.log_tail) for p in run.problems] == [("no", ""), ("no", "")]


def test_collect_diffs_each_request_under_its_name_from_base_to_head() -> None:
    now: list[Side] = []

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=f"{now[0]}:{request.url.path}")

    def start_side(side: Side) -> tuple[Server | None, str | None]:
        now[:] = [side]
        return fake_server(), None

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        run = collect(start_side, PREVIEW, TWO[:1], client)
    assert run.items[0].diff == (
        "--- root (base)\n+++ root (head)\n@@ -1,2 +1,2 @@\n status: 200\n-base:/\n+head:/\n"
    )


def test_a_server_that_outlives_the_grace_period_has_not_exited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pauses: list[float] = []
    fake = ticking(0.0, 0.1, 0.5, 0.6)
    fake.sleep = pauses.append
    monkeypatch.setattr(evidence_module, "time", fake)
    assert _exited(fake_server()) is False
    assert pauses == [0.05]


def test_a_server_that_dies_within_the_grace_period_has_exited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pauses: list[float] = []
    server = Listening()
    fake = ticking(0.0, 0.1)

    def sleep(seconds: float) -> None:
        pauses.append(seconds)
        server.up = False

    fake.sleep = sleep
    monkeypatch.setattr(evidence_module, "time", fake)
    assert _exited(cast(Server, server)) is True
    assert pauses == [0.05]


@pytest.fixture
def folder(tmp_path: Path) -> Iterator[int]:
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    yield fd
    os.close(fd)


def open_descriptors() -> set[Path]:
    return set(Path("/proc/self/fd").iterdir())


def test_read_regular_reads_no_more_than_the_limit(tmp_path: Path, folder: int) -> None:
    (tmp_path / "f").write_bytes(b"0123456789")
    assert _read_regular(folder, "f", 4) == b"0123"


def test_read_shots_leaves_no_file_open_when_it_cannot_stat_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "home.desktop.png").write_bytes(png("d"))

    def failing_fstat(_fd: int) -> os.stat_result:
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    before = open_descriptors()
    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", failing_fstat)
        desktop, _ = read_shots(tmp_path, PAGES[:1], "base")["home"]
    assert desktop == Shot("desktop", None, f"unreadable: {os.strerror(errno.EIO)}")
    assert open_descriptors() == before


def test_read_shots_reads_one_byte_past_each_limit_to_know_it_was_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "home.desktop.png").write_bytes(png("d"))
    (tmp_path / "home.desktop.status").write_text("200")
    limits: list[int] = []

    def spy(dir_fd: int, name: str, limit: int) -> bytes | None:
        limits.append(limit)
        return _read_regular(dir_fd, name, limit)

    monkeypatch.setattr(evidence_module, "_read_regular", spy)
    read_shots(tmp_path, PAGES[:1], "base")
    assert limits[:1] == [PNG_MAX_BYTES + 1] and PNG_MAX_BYTES + 1 in limits
    assert STATUS_MAX_BYTES + 1 in limits


@pytest.mark.parametrize("raw", [b"100", b"599", b"404"])
def test_read_shots_takes_the_edges_of_the_status_range(tmp_path: Path, raw: bytes) -> None:
    (tmp_path / "home.desktop.png").write_bytes(png("d"))
    (tmp_path / "home.desktop.status").write_bytes(raw)
    desktop, _ = read_shots(tmp_path, PAGES[:1], "base")["home"]
    assert desktop == Shot("desktop", png("d"), http_status=int(raw))


def test_read_shots_names_what_it_could_not_open_for_every_shot(tmp_path: Path) -> None:
    linked = tmp_path / "linked"
    linked.symlink_to(tmp_path)
    folder = f"unreadable: {os.strerror(errno.ENOTDIR)}"
    got = read_shots(linked, PAGES[:1], "base")
    assert got == {"home": tuple(Shot(v, None, folder) for v in VIEWPORTS)}
    out = tmp_path / "out"
    out.mkdir()
    (out / "home.desktop.png").symlink_to(tmp_path)
    link = f"unreadable: {os.strerror(errno.ELOOP)}"
    assert read_shots(out, PAGES[:1], "base")["home"][0] == Shot("desktop", None, link)


def test_read_shots_of_a_missing_folder_is_exactly_a_note_per_shot(tmp_path: Path) -> None:
    note = "not captured: see browser-base.log"
    got = read_shots(tmp_path / "none", PAGES, "base")
    assert got == {p.name: tuple(Shot(v, None, note) for v in VIEWPORTS) for p in PAGES}


def test_read_shots_never_waits_on_a_fifo_in_place_of_the_folder(tmp_path: Path) -> None:
    fifo = tmp_path / "out"
    os.mkfifo(fifo)
    got: list[object] = []
    reader = threading.Thread(
        target=lambda: got.append(read_shots(fifo, PAGES[:1], "base")), daemon=True
    )
    reader.start()
    reader.join(2)
    stuck = reader.is_alive()
    if stuck:
        os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
        reader.join(2)
    assert not stuck
