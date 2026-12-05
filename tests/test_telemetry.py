import io
import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from opentelemetry import metrics as otel_metrics
from opentelemetry import trace as otel_trace
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.common.v1.common_pb2 import KeyValue
from opentelemetry.sdk.metrics.export import ConsoleMetricExporter, PeriodicExportingMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from specster import telemetry
from specster.telemetry import Telemetry, configure, signals
from tests.test_sandbox import box, home

LOCAL = pytest.mark.block_network(allowed_hosts=["127.0.0.1"])


@dataclass
class Received:
    posts: list[tuple[str, dict[str, str], bytes]] = field(default_factory=list)


@pytest.fixture
def collector() -> Iterator[tuple[str, Received]]:
    got = Received()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            got.posts.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", got
    server.shutdown()
    server.server_close()


def attrs(pairs: list[KeyValue]) -> dict[str, str]:
    return {kv.key: kv.value.string_value for kv in pairs}


def test_without_an_endpoint_nothing_is_configured() -> None:
    assert configure({}, "1.2.3", "42-1") is None
    off = {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:1", "OTEL_SDK_DISABLED": "true"}
    assert configure(off, "1.2.3", "42-1") is None


@LOCAL
def test_a_run_pushes_metrics_and_traces_to_the_endpoint(
    collector: tuple[str, Received], monkeypatch: pytest.MonkeyPatch
) -> None:
    url, got = collector
    env = {"OTEL_EXPORTER_OTLP_ENDPOINT": url, "OTEL_EXPORTER_OTLP_HEADERS": "x-key=abc"}
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    t = configure(env, "1.2.3", "42-1")
    assert t is not None and t.tracer_provider is not None and t.meter_provider is not None
    with t.tracer_provider.get_tracer("specster").start_as_current_span("run"):
        pass
    t.meter_provider.get_meter("specster").create_gauge("specster.test").set(7)
    t.shutdown()

    assert [path for path, *_ in got.posts].count("/v1/metrics") == 1
    by_path = {path: (headers, body) for path, headers, body in got.posts}
    assert set(by_path) == {"/v1/traces", "/v1/metrics"}
    assert all(h["x-key"] == "abc" for h, _ in by_path.values())
    traces = ExportTraceServiceRequest.FromString(by_path["/v1/traces"][1])
    metrics = ExportMetricsServiceRequest.FromString(by_path["/v1/metrics"][1])
    expected = {
        "service.name": "specster",
        "service.version": "1.2.3",
        "service.instance.id": "42-1",
    }
    for resource in (
        traces.resource_spans[0].resource,
        metrics.resource_metrics[0].resource,
    ):
        assert expected.items() <= attrs(list(resource.attributes)).items()
    assert traces.resource_spans[0].scope_spans[0].spans[0].name == "run"
    assert metrics.resource_metrics[0].scope_metrics[0].metrics[0].name == "specster.test"


@LOCAL
def test_a_metrics_endpoint_alone_sends_no_traces(
    collector: tuple[str, Received], monkeypatch: pytest.MonkeyPatch
) -> None:
    url, got = collector
    env = {"OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": f"{url}/v1/metrics"}
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.setenv(
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", env["OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"]
    )
    t = configure(env, "1.2.3", "42-1")
    assert t is not None and t.meter_provider is not None
    assert t.tracer_provider is None
    t.meter_provider.get_meter("specster").create_gauge("specster.test").set(7)
    t.shutdown()

    assert [path for path, *_ in got.posts] == ["/v1/metrics"]


@LOCAL
def test_a_traces_endpoint_alone_sends_no_metrics(
    collector: tuple[str, Received], monkeypatch: pytest.MonkeyPatch
) -> None:
    url, got = collector
    env = {"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": f"{url}/v1/traces"}
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.setenv(
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", env["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"]
    )
    t = configure(env, "1.2.3", "42-1")
    assert t is not None and t.tracer_provider is not None
    assert t.meter_provider is None
    with t.tracer_provider.get_tracer("specster").start_as_current_span("run"):
        pass
    t.shutdown()

    assert [path for path, *_ in got.posts] == ["/v1/traces"]


class SilentServer:
    """Accepts connections and never answers, like an endpoint that hangs."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.sock.settimeout(0.05)
        self.port: int = self.sock.getsockname()[1]
        self._held: list[socket.socket] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                self._held.append(self.sock.accept()[0])
            except TimeoutError:
                continue
            except OSError:
                return

    def close(self) -> None:
        # Stop accepting first, so no connection lands after the held ones are closed.
        self._stop.set()
        self._thread.join()
        self.sock.close()
        for c in self._held:
            c.close()


def closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port: int = s.getsockname()[1]
    s.close()
    return port


@LOCAL
@pytest.mark.parametrize("kind", ["closed", "silent"])
def test_a_dead_endpoint_never_raises_and_flush_is_bounded(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = set(threading.enumerate())
    srv = SilentServer()
    port = closed_port() if kind == "closed" else srv.port
    try:
        env = {"OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{port}"}
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", env["OTEL_EXPORTER_OTLP_ENDPOINT"])
        t = configure(env, "1.2.3", "42-1")
        assert t is not None and t.tracer_provider is not None and t.meter_provider is not None
        tracer = t.tracer_provider.get_tracer("specster")
        for _ in range(1500):
            with tracer.start_as_current_span("call"):
                pass
        t.meter_provider.get_meter("specster").create_gauge("specster.test").set(7)
        started = time.monotonic()
        t.shutdown()
        took = time.monotonic() - started
        print(f"flush with a {kind} endpoint took {took:.2f}s")
        assert took < 15
    finally:
        srv.close()
        # Closing the server makes the exporters retry. Past this test that retry meets
        # --block-network, which leaks its socket into whichever test the collector runs in.
        for thread in set(threading.enumerate()) - before:
            thread.join(15)
    assert not set(threading.enumerate()) - before


def test_the_sandbox_sees_no_otel_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "x-key=abc")
    res = box(tmp_path).run(["env"], tmp_path, home(tmp_path), "tests")
    assert res.ok
    assert not [line for line in res.output.splitlines() if line.startswith("OTEL_")]


def test_the_sdk_disable_flag_is_read_case_insensitively_and_trimmed() -> None:
    shared = {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://x"}
    assert signals(shared) == (True, True)
    assert signals({**shared, "OTEL_SDK_DISABLED": " True "}) == (False, False)
    assert signals({**shared, "OTEL_SDK_DISABLED": "false"}) == (True, True)


def test_the_time_left_is_in_whole_milliseconds_and_never_negative(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time, "monotonic", lambda: 100.0)
    assert telemetry._left_ms(101.0) == 1000
    assert telemetry._left_ms(100.0) == 0
    assert telemetry._left_ms(99.0) == 0


class FakeTracerProvider:
    def __init__(self, flush_error: Exception | None = None, block: threading.Event | None = None):
        self.flush_error = flush_error
        self.block = block
        self.flushed: list[int] = []
        self.shut_down = 0

    def force_flush(self, timeout_millis: int) -> bool:
        self.flushed.append(timeout_millis)
        if self.block:
            self.block.wait(10)
        if self.flush_error:
            raise self.flush_error
        return True

    def shutdown(self) -> None:
        self.shut_down += 1


class FakeMeterProvider:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.shutdowns: list[int] = []

    def shutdown(self, timeout_millis: int) -> None:
        self.shutdowns.append(timeout_millis)
        if self.error:
            raise self.error


def telemetry_of(
    tracer: FakeTracerProvider | None,
    meter: FakeMeterProvider | None,
    stop: object = None,
) -> Telemetry:
    return Telemetry(tracer, meter, stop)  # type: ignore[arg-type]


@pytest.mark.parametrize("traces", [True, False])
@pytest.mark.parametrize("meters", [True, False])
def test_install_sets_only_the_providers_that_are_on(
    monkeypatch: pytest.MonkeyPatch, traces: bool, meters: bool
) -> None:
    tracer, meter = FakeTracerProvider(), FakeMeterProvider()
    set_traces: list[object] = []
    set_meters: list[object] = []
    monkeypatch.setattr(otel_trace, "set_tracer_provider", set_traces.append)
    monkeypatch.setattr(otel_metrics, "set_meter_provider", set_meters.append)
    telemetry_of(tracer if traces else None, meter if meters else None).install()
    assert set_traces == ([tracer] if traces else [])
    assert set_meters == ([meter] if meters else [])


def test_shutdown_gives_the_traces_sixty_percent_and_the_meters_what_is_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time, "monotonic", lambda: 100.0)
    tracer, meter = FakeTracerProvider(), FakeMeterProvider()
    t = telemetry_of(tracer, meter)
    stops: list[tuple[object, float]] = []
    monkeypatch.setattr(t, "_stop_traces", lambda p, deadline: stops.append((p, deadline)))
    t.shutdown()
    assert stops == [(tracer, 106.0)]
    assert meter.shutdowns == [10_000]
    t.shutdown(2.0)
    assert stops[1] == (tracer, 101.2) and meter.shutdowns[1] == 2000


def test_shutdown_without_traces_still_stops_the_meters() -> None:
    meter = FakeMeterProvider()
    telemetry_of(None, meter).shutdown()
    assert len(meter.shutdowns) == 1
    telemetry_of(None, None).shutdown()


def test_a_failing_meter_shutdown_is_reported_and_never_raised(
    capsys: pytest.CaptureFixture[str],
) -> None:
    telemetry_of(None, FakeMeterProvider(RuntimeError("down"))).shutdown()
    err = capsys.readouterr().err
    assert "RuntimeError: down" in err
    assert err.splitlines()[-1] == "specster: telemetry export failed"


def test_the_traces_are_flushed_for_the_time_left_and_then_shut_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(time, "monotonic", lambda: 100.0)
    spawned: list[dict[str, object]] = []
    real = threading.Thread

    def spy(**kwargs: object) -> threading.Thread:
        spawned.append(kwargs)
        return real(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(threading, "Thread", spy)
    tracer = FakeTracerProvider()
    telemetry_of(tracer, None)._stop_traces(tracer, 103.0)  # type: ignore[arg-type]
    assert tracer.flushed == [3000] and tracer.shut_down == 1
    assert spawned[0]["daemon"] is True


def test_a_failing_trace_flush_is_reported_and_never_raised(
    capsys: pytest.CaptureFixture[str],
) -> None:
    tracer = FakeTracerProvider(flush_error=RuntimeError("down"))
    telemetry_of(tracer, None)._stop_traces(tracer, time.monotonic() + 5)  # type: ignore[arg-type]
    err = capsys.readouterr().err
    assert "RuntimeError: down" in err
    assert err.splitlines()[-1] == "specster: telemetry export failed"
    assert tracer.shut_down == 0


@pytest.mark.parametrize("stop_error", [None, RuntimeError("already stopped")])
def test_a_trace_flush_past_its_deadline_is_abandoned_and_the_exporter_stopped(
    capsys: pytest.CaptureFixture[str], stop_error: Exception | None
) -> None:
    release = threading.Event()
    tracer = FakeTracerProvider(block=release)
    stopped: list[bool] = []

    def stop() -> None:
        stopped.append(True)
        if stop_error:
            raise stop_error

    started = time.monotonic()
    try:
        telemetry_of(tracer, None, stop)._stop_traces(tracer, started - 5)  # type: ignore[arg-type]
        assert time.monotonic() - started < 0.8
    finally:
        release.set()
    assert capsys.readouterr().err == "specster: telemetry export timed out\n"
    assert stopped == [True]


def test_an_abandoned_trace_flush_without_an_exporter_to_stop_is_only_reported(
    capsys: pytest.CaptureFixture[str],
) -> None:
    release = threading.Event()
    tracer = FakeTracerProvider(block=release)
    try:
        telemetry_of(tracer, None, None)._stop_traces(tracer, time.monotonic() - 5)  # type: ignore[arg-type]
    finally:
        release.set()
    assert capsys.readouterr().err == "specster: telemetry export timed out\n"


def test_configure_builds_the_exporters_with_a_short_timeout_and_one_reading_at_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timeouts: list[tuple[str, int]] = []
    readers: list[dict[str, object]] = []

    class SpanExporter(InMemorySpanExporter):
        def __init__(self, timeout: int) -> None:
            super().__init__()
            timeouts.append(("traces", timeout))

    class MetricExporter(ConsoleMetricExporter):
        def __init__(self, timeout: int) -> None:
            super().__init__(out=io.StringIO())
            timeouts.append(("metrics", timeout))

    def reader(exporter: MetricExporter, **kwargs: object) -> PeriodicExportingMetricReader:
        readers.append(kwargs)
        return PeriodicExportingMetricReader(exporter, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(telemetry, "OTLPSpanExporter", SpanExporter)
    monkeypatch.setattr(telemetry, "OTLPMetricExporter", MetricExporter)
    monkeypatch.setattr(telemetry, "PeriodicExportingMetricReader", reader)
    t = configure({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://x"}, "1.2.3", "42-1")
    assert t is not None and t.tracer_provider is not None and t.meter_provider is not None
    try:
        assert sorted(timeouts) == [("metrics", 5), ("traces", 5)]
        assert readers == [{"export_interval_millis": 3_600_000}]
        assert t.stop_span_exporter is not None
    finally:
        t.tracer_provider.shutdown()
        t.meter_provider.shutdown()


def test_configure_with_metrics_alone_has_no_trace_exporter_to_stop() -> None:
    t = configure({"OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "http://x"}, "1.2.3", "42-1")
    assert t is not None and t.meter_provider is not None
    try:
        assert t.tracer_provider is None and t.stop_span_exporter is None
    finally:
        t.meter_provider.shutdown(timeout_millis=100)


def test_the_stop_function_of_a_traced_run_is_its_exporters_shutdown() -> None:
    t = configure({"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://x"}, "1.2.3", "42-1")
    assert t is not None and t.tracer_provider is not None
    assert t.meter_provider is None
    assert getattr(t.stop_span_exporter, "__name__", "") == "shutdown"
    t.tracer_provider.shutdown()
