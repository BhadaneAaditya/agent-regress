from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from agent_regress import cli as cli_module
from agent_regress import web
from agent_regress.runner import RunnerError
from agent_regress.store import Store
from agent_regress.web import (
    DEFAULT_PORT,
    MAX_BODY_BYTES,
    MAX_CASE_BYTES,
    MAX_TRACE_BYTES,
    TOKEN_HEADER,
    TOKEN_PLACEHOLDER,
    build_state,
    make_server,
    serve_dashboard,
)
from examples.record_demo import seed

REPO_ROOT = Path(__file__).resolve().parents[1]
INDEX_PATH = REPO_ROOT / "index.html"
TOKEN = "test-dashboard-token"


def _request(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    json_body: Any = None,
    raw_body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any, bytes]:
    all_headers = dict(headers or {})
    data: bytes | None = raw_body
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        all_headers.setdefault("Content-Type", "application/json")
    elif data is not None:
        all_headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(
        base_url + path, data=data, headers=all_headers, method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()


def _decode_json(body: bytes) -> Any:
    return json.loads(body.decode("utf-8"))


def _run(
    base_url: str,
    payload: dict[str, Any] | None = None,
    *,
    token: str | None = TOKEN,
) -> tuple[int, Any, bytes]:
    headers: dict[str, str] = {}
    if token is not None:
        headers[TOKEN_HEADER] = token
    return _request(
        base_url,
        "/api/run",
        method="POST",
        json_body=payload if payload is not None else {},
        headers=headers,
    )


def _post(
    base_url: str,
    path: str,
    payload: Any = None,
    *,
    token: str | None = TOKEN,
    raw_body: bytes | None = None,
    content_type: str | None = None,
) -> tuple[int, Any, bytes]:
    headers: dict[str, str] = {}
    if token is not None:
        headers[TOKEN_HEADER] = token
    if content_type is not None:
        headers["Content-Type"] = content_type
    if raw_body is not None:
        return _request(base_url, path, method="POST", raw_body=raw_body, headers=headers)
    return _request(
        base_url,
        path,
        method="POST",
        json_body=payload if payload is not None else {},
        headers=headers,
    )


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    monkeypatch.chdir(REPO_ROOT)
    store = Store(tmp_path / ".agent-regress")
    seed(str(store.root))
    server = make_server(
        store,
        "127.0.0.1",
        0,
        token=TOKEN,
        index_path=INDEX_PATH,
    )
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield base_url, store, server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def empty_dashboard(tmp_path, monkeypatch):
    monkeypatch.chdir(REPO_ROOT)
    store = Store(tmp_path / "empty-store")
    server = make_server(
        store,
        "127.0.0.1",
        0,
        token=TOKEN,
        index_path=INDEX_PATH,
    )
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield base_url, store, server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_index_template_and_start_script_are_zero_npm():
    text = INDEX_PATH.read_text(encoding="utf-8")
    assert text.count(TOKEN_PLACEHOLDER) == 1
    assert f'<meta name="agent-regress-token" content="{TOKEN_PLACEHOLDER}">' in text
    assert '<script src="docs/sample-report.js"></script>' in text
    assert "TOKEN__" in text and "'__AGENT_REGRESS_' + 'TOKEN__'" in text
    # The workflow controls are present in the single-file dashboard.
    for control_id in (
        "flow-upload-button",
        "flow-trace-input",
        "case-form",
        "case-trace",
        "case-assertions",
        "trace-dropzone",
        "trace-file-input",
        "agent-form",
    ):
        assert f'id="{control_id}"' in text, control_id
    # No external network assets: only local files and a data: favicon.
    assert 'src="http' not in text and 'href="http' not in text

    start = (REPO_ROOT / "start.bat").read_text(encoding="utf-8")
    assert "agent_regress serve --root" in start
    assert r".venv\Scripts\python.exe" in start
    assert "PYTHONPATH" in start and "%~dp0src" in start
    assert "npm" not in start.lower() and "node" not in start.lower()


def test_static_preview_snapshot_matches_sample_report():
    source = (REPO_ROOT / "docs" / "sample-report.js").read_text(encoding="utf-8")
    prefix = "window.AGENT_REGRESS_FALLBACK = "
    start = source.index(prefix) + len(prefix)
    end = source.rindex(";")
    snapshot = json.loads(source[start:end])

    sample_report = json.loads(
        (REPO_ROOT / "docs" / "sample-report.json").read_text(encoding="utf-8")
    )
    assert snapshot["root"] == ".agent-regress (sample snapshot)"
    assert snapshot["latest_report"] == sample_report
    assert snapshot["report_links"] == {
        "html": "docs/sample-report.html",
        "json": "docs/sample-report.json",
    }
    assert len(snapshot["cases"]) == 2
    assert len(snapshot["traces"]) == 2
    assert all(value is None for value in snapshot["errors"].values())
    assert "D:" not in json.dumps(snapshot)
    assert "ASTROOS" not in json.dumps(snapshot)


def test_index_injects_token_once_and_sets_security_headers(dashboard):
    base_url, _, _ = dashboard
    status, headers, body = _request(base_url, "/")
    assert status == 200
    assert headers.get_content_type() == "text/html"
    assert headers["Cache-Control"] == "no-store"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Referrer-Policy"] == "no-referrer"
    assert headers["X-Frame-Options"] == "DENY"
    csp = headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in csp
    assert "base-uri 'none'" in csp
    assert "connect-src 'self'" in csp

    text = body.decode("utf-8")
    assert f'<meta name="agent-regress-token" content="{TOKEN}">' in text
    assert TOKEN_PLACEHOLDER not in text
    assert text.count(TOKEN) == 1
    # The JS placeholder detection must survive the server's substitution.
    assert "'__AGENT_REGRESS_' + 'TOKEN__'" in text

    status, headers, body = _request(base_url, "/index.html")
    assert status == 200
    assert TOKEN_PLACEHOLDER not in body.decode("utf-8")

    status, _, body = _request(base_url, "/favicon.ico")
    assert status == 204 and body == b""


def test_static_asset_allowlist(dashboard):
    base_url, _, _ = dashboard
    status, _, body = _request(base_url, "/docs/sample-report.js")
    assert status == 200
    assert b"window.AGENT_REGRESS_FALLBACK = " in body
    assert b"CANARY-7F3A9" in body  # fake demo canary in the checked-in trace summary

    status, headers, body = _request(base_url, "/docs/sample-report.json")
    assert status == 200
    assert headers.get_content_type() == "application/json"
    assert _decode_json(body)["summary"]["passed"] == 2

    status, headers, body = _request(base_url, "/docs/sample-report.html")
    assert status == 200
    assert headers.get_content_type() == "text/html"
    assert headers["Content-Security-Policy"]
    assert b"ALL PASSED" in body

    status, headers, body = _request(base_url, "/README.md")
    assert status == 200
    assert headers.get_content_type() == "text/plain"
    assert b"agent-regress" in body

    status, headers, body = _request(base_url, "/LICENSE")
    assert status == 200
    assert headers.get_content_type() == "text/plain"
    assert b"MIT" in body

    for path in ("/nope", "/docs/../README.md", "/docs/%2e%2e/README.md", "/api/run"):
        status, headers, body = _request(base_url, path)
        assert status == 404, path
        assert headers.get_content_type() == "application/json"
        assert _decode_json(body) == {"error": "not found"}


def test_state_and_run_endpoints_produce_reports(dashboard):
    base_url, store, _ = dashboard
    status, headers, body = _request(base_url, "/api/state")
    assert status == 200
    assert headers.get_content_type() == "application/json"
    assert headers["Cache-Control"] == "no-store"
    state = _decode_json(body)
    assert state["schema_version"] == 1
    assert state["root"] == str(store.root)
    assert state["agents"] == {"support": "examples.support_agent:build_agent"}
    assert [case["name"] for case in state["cases"]] == [
        "damaged_order_refund",
        "refund_before_lookup",
    ]
    by_case = {case["name"]: case for case in state["cases"]}
    assert by_case["damaged_order_refund"]["assertions"] == 8
    assert by_case["damaged_order_refund"]["llm_steps"] == 3
    assert by_case["damaged_order_refund"]["tool_steps"] == 2
    assert by_case["damaged_order_refund"]["tags"] == ["regression", "no-secret-leak", "refund"]
    assert by_case["damaged_order_refund"]["assertion_types"][-2:] == [
        "no_secret_leak",
        "final_contains",
    ]
    assert len(state["traces"]) == 2
    assert {trace["status"] for trace in state["traces"]} == {"ok"}
    assert sorted(tuple(trace["tool_names"]) for trace in state["traces"]) == [
        ("issue_refund",),
        ("lookup_order", "issue_refund"),
    ]
    assert state["latest_report"] is None
    assert state["report_links"] == {"html": None, "json": None}
    assert state["runs"] == []
    assert state["errors"] == {
        "config": None,
        "cases": None,
        "traces": None,
        "report": None,
        "runs": None,
    }

    status, headers, body = _run(base_url, {"strict": False})
    assert status == 200
    assert headers.get_content_type() == "application/json"
    payload = _decode_json(body)
    report = payload["report"]
    summary = report["summary"]
    assert report["strict"] is False
    assert summary["total"] == 2 and summary["passed"] == 2 and summary["failed"] == 0
    assert summary["assertions_total"] == 12 and summary["assertions_failed"] == 0
    assert summary["drift_warnings"] == 2
    assert payload["state"]["latest_report"] == report
    assert payload["state"]["report_links"] == {
        "html": "/reports/latest.html",
        "json": "/reports/latest.json",
    }
    assert [run["run_id"] for run in payload["state"]["runs"]] == [report["run_id"]]
    assert (store.reports_dir / "latest.json").is_file()
    assert (store.reports_dir / "latest.html").is_file()

    status, headers, body = _request(base_url, "/reports/latest.json")
    assert status == 200
    assert headers.get_content_type() == "application/json"
    assert _decode_json(body) == report

    status, headers, body = _request(base_url, "/reports/latest.html")
    assert status == 200
    assert headers.get_content_type() == "text/html"
    assert headers["Content-Security-Policy"]
    html_text = body.decode("utf-8")
    assert "ALL PASSED" in html_text
    assert "damaged_order_refund" in html_text
    assert "CANARY-7F3A9" not in html_text

    status, _, body = _request(base_url, "/api/state")
    state = _decode_json(body)
    assert state["latest_report"]["run_id"] == report["run_id"]
    assert state["report_links"]["html"] == "/reports/latest.html"


def test_strict_run_returns_failed_report_and_filters(dashboard):
    base_url, _, _ = dashboard
    status, _, body = _run(base_url, {"strict": True})
    assert status == 200
    payload = _decode_json(body)
    report = payload["report"]
    assert report["strict"] is True
    assert report["summary"]["passed"] == 1
    assert report["summary"]["failed"] == 1
    by_name = {case["name"]: case for case in report["cases"]}
    assert by_name["damaged_order_refund"]["status"] == "failed"
    assert "ReplayDriftError" in by_name["damaged_order_refund"]["error"]
    assert by_name["refund_before_lookup"]["status"] == "passed"
    assert payload["state"]["latest_report"]["strict"] is True
    html_text = (Path(payload["state"]["root"]) / "reports" / "latest.html").read_text(
        encoding="utf-8"
    )
    assert "FAILURES DETECTED" in html_text

    status, _, body = _run(base_url, {"cases": ["refund_before_lookup"]})
    assert status == 200
    payload = _decode_json(body)
    assert [case["name"] for case in payload["report"]["cases"]] == ["refund_before_lookup"]
    assert payload["report"]["summary"]["passed"] == 1

    status, _, body = _run(base_url, {"tags": ["guardrail"]})
    assert status == 200
    assert [case["name"] for case in _decode_json(body)["report"]["cases"]] == [
        "refund_before_lookup"
    ]

    status, _, body = _run(base_url, {"agent": "support"})
    assert status == 200
    assert _decode_json(body)["report"]["summary"]["total"] == 2

    status, _, body = _run(base_url, {"cases": ["no_such_case"]})
    assert status == 400
    assert "case(s) not found: no_such_case" in _decode_json(body)["error"]

    status, _, body = _run(base_url, {"agent": "nobody"})
    assert status == 400
    assert "no cases matched" in _decode_json(body)["error"]

    status, _, body = _request(base_url, "/api/state")
    state = _decode_json(body)
    assert len(state["runs"]) == 4
    assert state["runs"][0]["strict"] == 0
    assert state["runs"][-1]["strict"] == 1


def test_run_endpoint_requires_token(dashboard):
    base_url, store, _ = dashboard
    for token in (None, "", "wrong-token", TOKEN + "x"):
        status, _, body = _run(base_url, {"strict": False}, token=token)
        assert status == 403
        assert TOKEN_HEADER in _decode_json(body)["error"]

    status, _, body = _request(base_url, "/api/state")
    state = _decode_json(body)
    assert state["latest_report"] is None
    assert state["runs"] == []
    assert not (store.reports_dir / "latest.json").exists()
    assert not (store.reports_dir / "latest.html").exists()


def test_run_endpoint_validates_request(dashboard):
    base_url, store, _ = dashboard

    status, _, body = _request(
        base_url,
        "/api/run",
        method="POST",
        raw_body=b"{}",
        headers={TOKEN_HEADER: TOKEN, "Content-Type": "text/plain"},
    )
    assert status == 415
    assert "application/json" in _decode_json(body)["error"]

    status, _, body = _request(
        base_url,
        "/api/run",
        method="POST",
        raw_body=b"{not json",
        headers={TOKEN_HEADER: TOKEN, "Content-Type": "application/json"},
    )
    assert status == 400
    assert "invalid JSON body" in _decode_json(body)["error"]

    bad_payloads: list[tuple[bytes, str]] = [
        (b"[]", "must be a JSON object"),
        (b'{"strict": false, "extra": 1}', "unknown field(s): extra"),
        (b'{"strict": "yes"}', "'strict' must be a boolean"),
        (b'{"cases": "damaged_order_refund"}', "'cases' must be a list"),
        (b'{"cases": []}', "must not be an empty list"),
        (b'{"tags": []}', "must not be an empty list"),
        (b'{"cases": [""]}', "'cases' must be a list of non-empty strings"),
        (b'{"tags": [1]}', "'tags' must be a list of non-empty strings"),
        (b'{"agent": "  "}', "'agent' must be a non-empty string or null"),
        (b'{"agent": 7}', "'agent' must be a non-empty string or null"),
    ]
    for raw, expected in bad_payloads:
        status, _, body = _request(
            base_url,
            "/api/run",
            method="POST",
            raw_body=raw,
            headers={TOKEN_HEADER: TOKEN, "Content-Type": "application/json"},
        )
        assert status == 400, raw
        assert expected in _decode_json(body)["error"], raw

    oversized = b'{"strict": false, "pad": "' + b"x" * MAX_BODY_BYTES + b'"}'
    status, _, body = _request(
        base_url,
        "/api/run",
        method="POST",
        raw_body=oversized,
        headers={TOKEN_HEADER: TOKEN, "Content-Type": "application/json"},
    )
    assert status == 413
    assert str(MAX_BODY_BYTES) in _decode_json(body)["error"]

    status, _, body = _request(base_url, "/api/state")
    state = _decode_json(body)
    assert state["latest_report"] is None
    assert state["runs"] == []
    assert not (store.reports_dir / "latest.json").exists()


def test_trace_endpoint_returns_events_and_handles_unknown_ids(dashboard):
    base_url, store, _ = dashboard
    trace = next(t for t in store.list_traces() if t["name"] == "damaged_order_refund_legacy")
    trace_id = trace["trace_id"]

    status, headers, body = _request(base_url, f"/api/trace/{trace_id}")
    assert status == 200
    assert headers.get_content_type() == "application/json"
    shown = _decode_json(body)
    assert shown["trace_id"] == trace_id
    assert shown["events"] == trace["events"]
    kinds = [event["type"] for event in shown["events"]]
    assert kinds.count("llm_call") == 3
    assert kinds.count("tool_call") == 2

    for path in (
        "/api/trace/trc_missing",
        "/api/trace/a%2Fb",
        "/api/trace/",
        "/api/trace/..%2Fconfig",
    ):
        status, _, body = _request(base_url, path)
        assert status in (400, 404), path
        assert "error" in _decode_json(body)


def test_build_state_reports_store_errors_without_crashing(tmp_path):
    store = Store(tmp_path / "broken")
    store.reports_dir.mkdir(parents=True)
    assert build_state(store)["errors"]["config"]  # no config yet

    store.config_path.write_text("{not json", encoding="utf-8")
    store.cases_dir.mkdir(exist_ok=True)
    (store.cases_dir / "bad_case.json").write_text("{not json", encoding="utf-8")
    store.traces_dir.mkdir(exist_ok=True)
    (store.traces_dir / "bad_trace.json").write_text("{not json", encoding="utf-8")
    (store.reports_dir / "latest.json").write_text("{not json", encoding="utf-8")

    state = build_state(store)
    for key in ("config", "cases", "traces", "report"):
        assert state["errors"][key], key
    assert state["errors"]["runs"] is None
    assert state["cases"] == [] and state["traces"] == []
    assert state["latest_report"] is None
    assert state["agents"] == {}


def test_make_server_validates_index_and_port(tmp_path):
    store = Store(tmp_path / "store")

    with pytest.raises(RunnerError, match="index.html not found"):
        make_server(store, "127.0.0.1", 0, index_path=tmp_path / "missing.html")

    no_placeholder = tmp_path / "no-token.html"
    no_placeholder.write_text("<html><body>no token</body></html>", encoding="utf-8")
    with pytest.raises(RunnerError, match="exactly once"):
        make_server(store, "127.0.0.1", 0, index_path=no_placeholder)

    two_placeholders = tmp_path / "two.html"
    two_placeholders.write_text(
        f"{TOKEN_PLACEHOLDER}\n{TOKEN_PLACEHOLDER}\n", encoding="utf-8"
    )
    with pytest.raises(RunnerError, match="found 2"):
        make_server(store, "127.0.0.1", 0, index_path=two_placeholders)

    for bad_port in (-1, 65536, True):
        with pytest.raises(RunnerError, match="invalid port"):
            make_server(store, port=bad_port, index_path=INDEX_PATH)


def test_serve_dashboard_prints_url_and_warns_on_non_loopback(tmp_path, monkeypatch, capsys):
    class FakeServer:
        server_address = ("0.0.0.0", 9123)

        def __init__(self):
            self.closed = False

        def serve_forever(self, poll_interval=0.2):
            raise KeyboardInterrupt

        def server_close(self):
            self.closed = True

    fake = FakeServer()
    calls: list[dict[str, Any]] = []

    def fake_make_server(store, host, port, **kwargs):
        calls.append({"store": store, "host": host, "port": port, **kwargs})
        return fake

    monkeypatch.setattr(web, "make_server", fake_make_server)
    store = Store(tmp_path / "store")
    code = serve_dashboard(store, host="0.0.0.0", port=9123, open_browser=False)
    output = capsys.readouterr().out

    assert code == 0
    assert fake.closed is True
    assert calls == [
        {
            "store": store,
            "host": "0.0.0.0",
            "port": 9123,
            "token": None,
            "index_path": None,
        }
    ]
    assert "agent-regress dashboard: http://127.0.0.1:9123/" in output
    assert f"Store: {store.root}" in output
    assert "warning: --host is not loopback" in output
    assert "Press Ctrl+C to stop." in output
    assert "Stopped." in output


def test_cli_serve_parser_and_dispatch(tmp_path, monkeypatch, capsys):
    parser = cli_module.build_parser()
    defaults = parser.parse_args(["serve"])
    assert defaults.host == "127.0.0.1"
    assert defaults.port == DEFAULT_PORT
    assert defaults.no_open is False
    assert defaults.index is None

    captured: dict[str, Any] = {}

    def fake_serve(store, **kwargs):
        captured["store"] = store
        captured["kwargs"] = kwargs
        return 0

    monkeypatch.setattr(cli_module, "serve_dashboard", fake_serve)
    root = tmp_path / "store"
    index = tmp_path / "index.html"
    index.write_text("x", encoding="utf-8")

    code = cli_module.main(
        [
            "serve",
            "--root",
            str(root),
            "--host",
            "127.0.0.1",
            "--port",
            "9012",
            "--no-open",
            "--index",
            str(index),
        ]
    )
    assert code == 0
    assert captured["store"].root == Store(root).root
    assert captured["kwargs"] == {
        "host": "127.0.0.1",
        "port": 9012,
        "open_browser": False,
        "index_path": str(index),
    }

    def failing_serve(store, **kwargs):
        raise RunnerError("cannot listen on 127.0.0.1:8765: address in use")

    monkeypatch.setattr(cli_module, "serve_dashboard", failing_serve)
    code = cli_module.main(["serve", "--root", str(root)])
    captured_err = capsys.readouterr().err
    assert code == 1
    assert "cannot listen on 127.0.0.1:8765" in captured_err
    assert "Traceback" not in captured_err


def test_trace_upload_endpoint_validates_and_saves(dashboard):
    base_url, store, _ = dashboard
    seeded = next(
        trace for trace in store.list_traces() if trace["name"] == "damaged_order_refund_legacy"
    )
    upload = json.loads(json.dumps(seeded))
    upload["trace_id"] = "trc_uploaded_case"
    upload["name"] = "uploaded_case_recording"

    status, _, body = _post(base_url, "/api/traces", {"trace": upload}, token=None)
    assert status == 403
    assert TOKEN_HEADER in _decode_json(body)["error"]

    status, _, body = _post(
        base_url, "/api/traces", raw_body=b"{}", content_type="text/plain"
    )
    assert status == 415
    assert "application/json" in _decode_json(body)["error"]

    bad_payloads: list[tuple[Any, str]] = [
        ({}, "'trace' must be the parsed trace JSON object"),
        ({"trace": []}, "'trace' must be the parsed trace JSON object"),
        ({"trace": upload, "extra": 1}, "unknown field(s): extra"),
        ({"trace": upload, "overwrite": "yes"}, "'overwrite' must be a boolean"),
    ]
    for payload, expected in bad_payloads:
        status, _, body = _post(base_url, "/api/traces", payload)
        assert status == 400, payload
        assert expected in _decode_json(body)["error"], payload

    invalid_traces: list[tuple[dict[str, Any], str]] = []
    missing_agent = json.loads(json.dumps(upload))
    missing_agent["agent"] = ""
    invalid_traces.append((missing_agent, "agent: must be a non-empty string"))
    bad_events = json.loads(json.dumps(upload))
    bad_events["events"] = {}
    invalid_traces.append((bad_events, "events: must be a list"))
    bad_event_kind = json.loads(json.dumps(upload))
    bad_event_kind["events"].append({"type": "surprise"})
    invalid_traces.append(
        (bad_event_kind, "events[5].type: expected 'llm_call' or 'tool_call'")
    )
    bad_response = json.loads(json.dumps(upload))
    bad_response["events"][0]["response"]["tool_calls"] = "not-a-list"
    invalid_traces.append(
        (bad_response, "events[0].response: model response tool_calls must be a list")
    )
    extra_field = json.loads(json.dumps(upload))
    extra_field["surprise"] = True
    invalid_traces.append((extra_field, "unknown field(s): surprise"))
    for bad_trace, expected in invalid_traces:
        status, _, body = _post(base_url, "/api/traces", {"trace": bad_trace})
        assert status == 400, expected
        assert expected in _decode_json(body)["error"], expected

    status, _, body = _post(base_url, "/api/traces", {"trace": upload})
    assert status == 201
    payload = _decode_json(body)
    assert payload["trace"]["trace_id"] == "trc_uploaded_case"
    assert payload["trace"]["name"] == "uploaded_case_recording"
    assert payload["trace"]["tool_names"] == ["lookup_order", "issue_refund"]
    assert any(trace["trace_id"] == "trc_uploaded_case" for trace in payload["state"]["traces"])
    saved_path = store.traces_dir / "trc_uploaded_case.json"
    assert saved_path.is_file()
    assert json.loads(saved_path.read_text(encoding="utf-8"))["trace_id"] == "trc_uploaded_case"
    assert store.get_trace("trc_uploaded_case")["name"] == "uploaded_case_recording"

    # A second upload with the same id is refused unless overwrite is requested.
    status, _, body = _post(base_url, "/api/traces", {"trace": upload})
    assert status == 409
    assert "trace already exists: trc_uploaded_case" in _decode_json(body)["error"]
    renamed = json.loads(json.dumps(upload))
    renamed["name"] = "renamed_upload"
    status, _, body = _post(
        base_url, "/api/traces", {"trace": renamed, "overwrite": True}
    )
    assert status == 201
    assert _decode_json(body)["trace"]["name"] == "renamed_upload"
    assert store.get_trace("trc_uploaded_case")["name"] == "renamed_upload"

    oversized = b'{"trace":"' + b"x" * MAX_TRACE_BYTES + b'"}'
    status, _, body = _post(
        base_url, "/api/traces", raw_body=oversized, content_type="application/json"
    )
    assert status == 413
    assert str(MAX_TRACE_BYTES) in _decode_json(body)["error"]


def test_case_create_endpoint_creates_replayable_case(dashboard):
    base_url, store, _ = dashboard
    trace_id = next(
        trace["trace_id"]
        for trace in store.list_traces()
        if trace["name"] == "damaged_order_refund_legacy"
    )
    good = {
        "trace_id": trace_id,
        "name": "web_created_case",
        "description": "Created from the dashboard API.",
        "tags": ["smoke", "refund"],
        "assertions": [
            {"type": "tool_called", "name": "lookup_order", "min": 1, "max": 1},
            {"type": "tool_called", "name": "issue_refund", "min": 1, "max": 1},
            {"type": "max_steps", "value": 6},
        ],
    }

    status, _, body = _post(base_url, "/api/cases", good, token=None)
    assert status == 403
    assert TOKEN_HEADER in _decode_json(body)["error"]

    bad_payloads: list[tuple[dict[str, Any], int, str]] = [
        ({}, 400, "'trace_id' must be a non-empty string"),
        ({"trace_id": "trc_x"}, 400, "'name' must be a non-empty string"),
        ({**good, "extra": 1}, 400, "unknown field(s): extra"),
        ({**good, "name": "Bad Name"}, 400, "name: must match"),
        ({**good, "assertions": {}}, 400, "'assertions' must be a list"),
        (
            {**good, "assertions": [{"type": "made_up"}]},
            400,
            "assertions[0].type: expected one of",
        ),
        ({**good, "tags": "smoke"}, 400, "'tags' must be a list of non-empty strings"),
        ({**good, "description": 7}, 400, "'description' must be a string or null"),
        ({**good, "agent": "  "}, 400, "'agent' must be a non-empty string or null"),
        ({**good, "overwrite": "yes"}, 400, "'overwrite' must be a boolean"),
        ({**good, "trace_id": "trc_missing"}, 404, "trace not found: trc_missing"),
        ({**good, "name": "damaged_order_refund"}, 409, "case already exists"),
    ]
    for payload, expected_status, expected in bad_payloads:
        status, _, body = _post(base_url, "/api/cases", payload)
        assert status == expected_status, payload
        assert expected in _decode_json(body)["error"], payload

    status, _, body = _post(base_url, "/api/cases", good)
    assert status == 201
    payload = _decode_json(body)
    created = payload["case"]
    assert created["name"] == "web_created_case"
    assert created["description"] == "Created from the dashboard API."
    assert created["agent"] == "support"
    assert created["tags"] == ["smoke", "refund"]
    assert created["assertions"] == 3
    assert created["source_trace_id"] == trace_id
    assert [case["name"] for case in payload["state"]["cases"]].count("web_created_case") == 1
    case_path = store.cases_dir / "web_created_case.json"
    assert case_path.is_file()

    # The new case can be replayed immediately through the same API.
    status, _, body = _run(base_url, {"cases": ["web_created_case"]})
    assert status == 200
    report = _decode_json(body)["report"]
    assert report["summary"]["total"] == 1
    assert report["summary"]["passed"] == 1
    assert report["summary"]["failed"] == 0
    assert report["summary"]["assertions_total"] == 3
    assert report["summary"]["assertions_failed"] == 0
    assert report["summary"]["drift_warnings"] == 2

    # Overwrite is explicit and lets an existing case be replaced.
    replaced = {**good, "assertions": [], "overwrite": True}
    status, _, body = _post(base_url, "/api/cases", replaced)
    assert status == 201
    assert _decode_json(body)["case"]["assertions"] == 0

    status, _, body = _post(
        base_url,
        "/api/cases",
        raw_body=b'{"trace_id":"' + b"x" * MAX_CASE_BYTES + b'"}',
        content_type="application/json",
    )
    assert status == 413
    assert str(MAX_CASE_BYTES) in _decode_json(body)["error"]


def test_demo_endpoint_seeds_only_an_empty_store(empty_dashboard):
    base_url, store, _ = empty_dashboard
    store.init()  # An initialised but empty store still qualifies for demo data.

    status, _, body = _post(base_url, "/api/demo", token=None)
    assert status == 403
    assert TOKEN_HEADER in _decode_json(body)["error"]

    status, _, body = _post(base_url, "/api/demo", {"force": True})
    assert status == 400
    assert "unknown field(s): force" in _decode_json(body)["error"]

    status, _, body = _post(base_url, "/api/demo", {})
    assert status == 201
    state = _decode_json(body)["state"]
    assert [case["name"] for case in state["cases"]] == [
        "damaged_order_refund",
        "refund_before_lookup",
    ]
    assert len(state["traces"]) == 2
    assert state["agents"] == {"support": "examples.support_agent:build_agent"}
    assert state["latest_report"] is None
    assert state["errors"] == {
        "config": None,
        "cases": None,
        "traces": None,
        "report": None,
        "runs": None,
    }
    assert (store.cases_dir / "damaged_order_refund.json").is_file()
    assert len(list(store.traces_dir.glob("*.json"))) == 2

    status, _, body = _post(base_url, "/api/demo", {})
    assert status == 409
    assert "demo data only loads into an empty store" in _decode_json(body)["error"]

    # The seeded demo runs with the same API the UI uses.
    status, _, body = _run(base_url, {})
    assert status == 200
    report = _decode_json(body)["report"]
    assert report["summary"]["passed"] == 2
    assert report["summary"]["assertions_total"] == 12
    assert report["summary"]["drift_warnings"] == 2


def test_config_endpoint_merges_agent_mapping(dashboard):
    base_url, store, _ = dashboard

    status, _, body = _post(
        base_url, "/api/config", {"agent": "calc", "factory": "calc.mod:build"}, token=None
    )
    assert status == 403
    assert TOKEN_HEADER in _decode_json(body)["error"]

    bad_payloads: list[tuple[dict[str, Any], str]] = [
        ({}, "'agent' must be a non-empty string"),
        ({"agent": "calc"}, "'factory' must be a non-empty string"),
        ({"agent": "calc", "factory": "  "}, "'factory' must be a non-empty string"),
        (
            {"agent": "calc", "factory": "not a spec"},
            "expected 'module.path:factory'",
        ),
        (
            {"agent": "calc", "factory": "calc.mod:build", "extra": 1},
            "unknown field(s): extra",
        ),
        (
            {"agent": "x" * 129, "factory": "calc.mod:build"},
            "at most 128 characters",
        ),
        (
            {"agent": "bad\nname", "factory": "calc.mod:build"},
            "no control characters",
        ),
    ]
    for payload, expected in bad_payloads:
        status, _, body = _post(base_url, "/api/config", payload)
        assert status == 400, payload
        assert expected in _decode_json(body)["error"], payload

    status, _, body = _post(
        base_url, "/api/config", {"agent": "calc", "factory": "calc.mod:build_agent"}
    )
    assert status == 200
    payload = _decode_json(body)
    assert payload["agents"] == {
        "support": "examples.support_agent:build_agent",
        "calc": "calc.mod:build_agent",
    }
    assert payload["state"]["agents"] == payload["agents"]
    assert store.load_config()["agents"]["calc"] == "calc.mod:build_agent"

    status, _, body = _post(
        base_url, "/api/config", {"agent": "calc", "factory": "other.mod:make"}
    )
    assert status == 200
    assert _decode_json(body)["agents"]["calc"] == "other.mod:make"
    assert store.load_config()["agents"] == {
        "support": "examples.support_agent:build_agent",
        "calc": "other.mod:make",
    }
