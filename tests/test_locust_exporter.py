import json
import re
import socket
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

# One exposition sample — metric{label="value",...} number — per the Prometheus
# text format: label values may contain anything as long as \ " and newline
# are escaped, which is exactly what an endpoint name can test.
LABEL = r'[a-zA-Z_][a-zA-Z0-9_]*="(?:[^"\\\n]|\\.)*"'
SAMPLE = re.compile(
    rf'^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{{{LABEL}(?:,{LABEL})*\}})? (-?[0-9.]+(?:e[+-]?\d+)?)$'
)


def samples(text):
    """{(metric, labels): value} for every non-comment line, asserting format."""
    out = {}
    for line in text.strip().splitlines():
        if line.startswith("#"):
            continue
        m = SAMPLE.match(line)
        assert m, f"not valid exposition format: {line!r}"
        out[(m.group(1), m.group(2) or "")] = float(m.group(3))
    return out


def row(name, method="GET", **values):
    base = {
        "name": name, "method": method, "num_requests": 100, "num_failures": 0,
        "current_rps": 5.0, "current_fail_per_sec": 0.0, "avg_response_time": 50.0,
        "min_response_time": 10.0, "max_response_time": 900.0, "median_response_time": 40,
        "response_time_percentile_0.95": 300, "response_time_percentile_0.99": 800,
    }
    return {**base, **values}


def payload(rows, **top):
    return {
        "state": "running", "user_count": 25, "worker_count": 2,
        "current_response_time_percentiles": {
            "response_time_percentile_0.5": 42,
            "response_time_percentile_0.95": 610,
        },
        "stats": rows, **top,
    }


# --- render(): the parsing contract ----------------------------------------


def test_real_locust_payload_contract(locust_exporter, locust_stats_payload):
    """The bug that retired the off-the-shelf exporter was a JSON-shape
    mismatch: it read keys Locust no longer publishes and reported 0. This
    renders an actual 2.47.0 response and checks every percentile is the value
    Locust sent — so a future shape change fails here, not silently in Grafana."""
    got = samples(locust_exporter.render(locust_stats_payload))

    for r in locust_stats_payload["stats"]:
        labels = f'{{name="{r["name"]}",method="{r["method"]}"}}'
        assert got[("locust_requests_p95_response_time", labels)] == r["response_time_percentile_0.95"]
        assert got[("locust_requests_p99_response_time", labels)] == r["response_time_percentile_0.99"]
        assert got[("locust_requests_num_requests", labels)] == r["num_requests"]

    window = locust_stats_payload["current_response_time_percentiles"]
    assert got[("locust_requests_current_p95_response_time", "")] == window["response_time_percentile_0.95"]
    assert got[("locust_requests_current_p50_response_time", "")] == window["response_time_percentile_0.5"]
    assert got[("locust_workers_count", "")] == locust_stats_payload["worker_count"]


def test_cumulative_and_window_percentiles_are_kept_apart(locust_exporter):
    """Per-endpoint p95 is cumulative (SLA-grade); current_p95 is the 10s
    window (for ramps). Conflating them is the classic flat-latency-graph bug."""
    got = samples(locust_exporter.render(payload([row("/search", **{"response_time_percentile_0.95": 740})])))
    assert got[("locust_requests_p95_response_time", '{name="/search",method="GET"}')] == 740
    assert got[("locust_requests_current_p95_response_time", "")] == 610


def test_running_state_and_user_gauges(locust_exporter):
    running = samples(locust_exporter.render(payload([])))
    stopped = samples(locust_exporter.render(payload([], state="stopped", user_count=0)))
    assert running[("locust_up", "")] == 1 and running[("locust_running", "")] == 1
    assert running[("locust_users", "")] == 25
    assert stopped[("locust_running", "")] == 0 and stopped[("locust_users", "")] == 0


def test_missing_percentiles_are_skipped_not_zeroed(locust_exporter):
    """A row without a percentile (or with null) must produce no sample — a
    fabricated 0 is precisely the failure mode this exporter exists to avoid."""
    bare = row("/new")
    del bare["response_time_percentile_0.95"]
    bare["response_time_percentile_0.99"] = None
    got = samples(locust_exporter.render(payload([bare], current_response_time_percentiles={})))
    metrics = {m for m, _ in got}
    assert "locust_requests_p95_response_time" not in metrics
    assert "locust_requests_p99_response_time" not in metrics
    assert "locust_requests_current_p95_response_time" not in metrics
    assert ("locust_requests_num_requests", '{name="/new",method="GET"}') in got


@pytest.mark.parametrize("raw,escaped", [
    ('/q?term="x"', '/q?term=\\"x\\"'),
    ("C:\\path", "C:\\\\path"),
    ("two\nlines", "two\\nlines"),
])
def test_label_values_are_escaped(locust_exporter, raw, escaped):
    assert locust_exporter.escape(raw) == escaped
    text = locust_exporter.render(payload([row(raw)]))
    assert f'name="{escaped}"' in text
    samples(text)  # still parses line by line


def test_every_metric_has_help_and_type(locust_exporter):
    text = locust_exporter.render(payload([row("/a")]))
    declared = set(re.findall(r"^# TYPE (\S+) gauge$", text, re.M))
    helped = set(re.findall(r"^# HELP (\S+) ", text, re.M))
    used = {m for m, _ in samples(text)}
    assert used <= declared and used <= helped


# --- the HTTP handler --------------------------------------------------------


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def serve():
    """Start an HTTP server on a free port in a thread; stop it afterwards."""
    servers = []

    def _serve(handler):
        server = HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}"

    yield _serve
    for server in servers:
        server.shutdown()
        server.server_close()


def get(url):
    with urllib.request.urlopen(url, timeout=5) as resp:
        return resp.status, resp.headers.get("Content-Type"), resp.read().decode()


def test_scrape_end_to_end_against_a_fake_master(locust_exporter, serve, monkeypatch, locust_stats_payload):
    body = json.dumps(locust_stats_payload).encode()

    class FakeMaster(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            assert self.path == "/stats/requests"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    monkeypatch.setattr(locust_exporter, "LOCUST_URI", serve(FakeMaster))
    status, ctype, text = get(serve(locust_exporter.Handler) + "/metrics")

    assert status == 200
    # Prometheus 3 rejects a scrape with a missing or unknown Content-Type
    assert ctype.startswith("text/plain") and "version=0.0.4" in ctype
    assert samples(text)[("locust_up", "")] == 1


def test_unreachable_master_reports_down_instead_of_failing_the_scrape(locust_exporter, serve, monkeypatch):
    """A master restarting between tests is normal; the scrape should say so
    with locust_up 0 rather than erroring and leaving a gap."""
    monkeypatch.setattr(locust_exporter, "LOCUST_URI", f"http://127.0.0.1:{free_port()}")
    monkeypatch.setattr(locust_exporter, "SCRAPE_TIMEOUT", 1)
    status, _, text = get(serve(locust_exporter.Handler) + "/metrics")
    assert status == 200
    assert samples(text) == {("locust_up", ""): 0}


def test_unknown_path_is_404(locust_exporter, serve):
    with pytest.raises(urllib.error.HTTPError) as exc:
        get(serve(locust_exporter.Handler) + "/nope")
    assert exc.value.code == 404
