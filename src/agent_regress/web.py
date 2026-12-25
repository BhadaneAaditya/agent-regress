"""Local, dependency-free dashboard server for the ``index.html`` entry point.

The server is intentionally small: it serves the repository's ``index.html``,
exposes read-only state, triggers the same deterministic replay runner as the
CLI, and serves the generated reports. It binds to loopback by default.

``POST /api/run`` requires the per-process token injected into the served HTML
so another website open in the same browser cannot trigger replays against
``http://127.0.0.1:<port>`` with a cross-origin form or fetch.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import sqlite3
import sys
import threading
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from . import __version__
from .report import write_report
from .runner import RunnerError, run_suite
from .store import (
    CaseExistsError,
    NotFoundError,
    Store,
    StoreError,
    validate_trace,
)

TOKEN_PLACEHOLDER = "__AGENT_REGRESS_TOKEN__"
TOKEN_HEADER = "X-Agent-Regress-Token"
MAX_BODY_BYTES = 64 * 1024
MAX_TRACE_BYTES = 1024 * 1024
MAX_CASE_BYTES = 256 * 1024
# Refused request bodies up to this size are drained before the error response
# is sent. Leaving unread bytes on a keep-alive socket makes Windows reset the
# connection, which hides the 403/413/415 message from the client.
MAX_DRAIN_BYTES = 8 * 1024 * 1024
DEFAULT_PORT = 8765

_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)
_HTML_HEADERS = {
    "Content-Security-Policy": _CSP,
    "X-Frame-Options": "DENY",
}
# Explicit allowlist of repo files the dashboard may link to or load. Paths are
# resolved relative to index.html's directory, so no request path touches disk.
_STATIC_FILES: dict[str, tuple[tuple[str, ...], str]] = {
    "/README.md": (("README.md",), "text/plain; charset=utf-8"),
    "/LICENSE": (("LICENSE",), "text/plain; charset=utf-8"),
    "/docs/sample-report.js": (
        ("docs", "sample-report.js"),
        "application/javascript; charset=utf-8",
    ),
    "/docs/sample-report.html": (("docs", "sample-report.html"), "text/html; charset=utf-8"),
    "/docs/sample-report.json": (("docs", "sample-report.json"), "application/json; charset=utf-8"),
}


def static_file_for(index_path: Path, url_path: str) -> tuple[Path, str] | None:
    entry = _STATIC_FILES.get(url_path)
    if entry is None:
        return None
    parts, content_type = entry
    return index_path.parent.joinpath(*parts), content_type


def default_index_path() -> Path | None:
    """Find the root ``index.html`` from the cwd or the source checkout."""
    candidates = [
        Path.cwd() / "index.html",
        Path(__file__).resolve().parents[2] / "index.html",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _case_summary(case: dict[str, Any]) -> dict[str, Any]:
    assertions = case.get("assertions", [])
    return {
        "name": case.get("name"),
        "description": case.get("description", ""),
        "agent": case.get("agent", ""),
        "input": case.get("input", ""),
        "tags": list(case.get("tags", [])),
        "assertions": len(assertions),
        "assertion_types": [
            assertion.get("type")
            for assertion in assertions
            if isinstance(assertion, dict)
        ],
        "llm_steps": len(case.get("llm_script", [])),
        "tool_steps": len(case.get("tool_script", [])),
        "source_trace_id": case.get("source_trace_id"),
        "created_at": case.get("created_at"),
    }


def _trace_summary(trace: dict[str, Any]) -> dict[str, Any]:
    events = trace.get("events", [])
    if not isinstance(events, list):
        events = []
    tool_names = [
        event.get("name")
        for event in events
        if isinstance(event, dict)
        and event.get("type") == "tool_call"
        and isinstance(event.get("name"), str)
    ]
    return {
        "trace_id": trace.get("trace_id"),
        "agent": trace.get("agent", ""),
        "name": trace.get("name"),
        "status": trace.get("status", "unknown"),
        "input": trace.get("input", ""),
        "started_at": trace.get("started_at"),
        "duration_ms": trace.get("duration_ms"),
        "steps": sum(
            1 for event in events if isinstance(event, dict) and event.get("type") == "llm_call"
        ),
        "tool_calls": len(tool_names),
        "tool_names": tool_names,
        "final_output": trace.get("final_output"),
        "error": trace.get("error"),
    }


def build_state(store: Store) -> dict[str, Any]:
    """Return the serializable dashboard state for one store."""
    errors: dict[str, str | None] = {
        "config": None,
        "cases": None,
        "traces": None,
        "report": None,
        "runs": None,
    }
    agents: dict[str, str] = {}
    try:
        config = store.load_config()
    except StoreError as exc:
        errors["config"] = str(exc)
    else:
        agents = dict(config.get("agents", {}))

    cases: list[dict[str, Any]] = []
    try:
        cases = [_case_summary(case) for case in store.list_cases()]
    except StoreError as exc:
        errors["cases"] = str(exc)

    traces: list[dict[str, Any]] = []
    try:
        traces = [_trace_summary(trace) for trace in store.list_traces()]
    except (StoreError, sqlite3.Error) as exc:
        errors["traces"] = str(exc)

    report: dict[str, Any] | None = None
    report_path = store.reports_dir / "latest.json"
    if report_path.exists():
        try:
            loaded = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors["report"] = f"cannot read {report_path}: {exc}"
        else:
            if (
                isinstance(loaded, dict)
                and isinstance(loaded.get("summary"), dict)
                and isinstance(loaded.get("cases"), list)
            ):
                report = loaded
            else:
                errors["report"] = f"invalid report file: {report_path}"

    runs: list[dict[str, Any]] = []
    try:
        runs = store.list_runs(limit=10)
    except (StoreError, sqlite3.Error) as exc:
        errors["runs"] = f"cannot read run history: {exc}"

    html_path = store.reports_dir / "latest.html"
    return {
        "schema_version": 1,
        "version": __version__,
        "root": str(store.root),
        "agents": agents,
        "cases": cases,
        "traces": traces,
        "latest_report": report,
        "report_links": {
            "html": "/reports/latest.html" if html_path.is_file() else None,
            "json": "/reports/latest.json" if report_path.is_file() else None,
        },
        "runs": runs,
        "errors": errors,
    }


def _optional_bool(payload: dict[str, Any], key: str, default: bool) -> bool:
    if key not in payload or payload[key] is None:
        return default
    value = payload[key]
    if not isinstance(value, bool):
        raise RunnerError(f"{key!r} must be a boolean")
    return value


def _optional_str_list(payload: dict[str, Any], key: str) -> list[str] | None:
    if key not in payload or payload[key] is None:
        return None
    value = payload[key]
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise RunnerError(f"{key!r} must be a list of non-empty strings")
    if not value:
        raise RunnerError(f"{key!r} must not be an empty list")
    return [item.strip() for item in value]


def _optional_str_list_allow_empty(payload: dict[str, Any], key: str) -> list[str] | None:
    if key not in payload or payload[key] is None:
        return None
    value = payload[key]
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise RunnerError(f"{key!r} must be a list of non-empty strings")
    return [item.strip() for item in value]


class DashboardServer(ThreadingHTTPServer):
    """Threaded HTTP server carrying its store, CSRF token, and path config."""

    daemon_threads = True
    # On Windows SO_REUSEADDR can let two processes bind one port; fail loudly.
    allow_reuse_address = os.name != "nt"

    def __init__(
        self,
        server_address: tuple[str, int],
        store: Store,
        *,
        token: str,
        index_path: Path,
    ):
        self.store = store
        self.token = token
        self.index_path = index_path
        self.run_lock = threading.Lock()
        super().__init__(server_address, _DashboardHandler)


class _DashboardHandler(BaseHTTPRequestHandler):
    server: DashboardServer
    protocol_version = "HTTP/1.1"
    server_version = f"agent-regress/{__version__}"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Keep the terminal quiet; startup info and Python tracebacks still print.
        return

    # ------------------------------------------------------------- responses
    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for name, value in extra_headers.items():
                self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _send_html(self, status: int, html_text: str) -> None:
        self._send(
            status,
            html_text.encode("utf-8"),
            "text/html; charset=utf-8",
            _HTML_HEADERS,
        )

    def _send_no_content(self) -> None:
        self.send_response(204)
        self.send_header("Cache-Control", "max-age=3600")
        self.end_headers()

    # ------------------------------------------------------------------- GET
    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._serve_index()
            return
        if path == "/api/state":
            self._send_json(200, build_state(self.server.store))
            return
        if path.startswith("/api/trace/"):
            self._serve_trace(path[len("/api/trace/"):])
            return
        if path == "/reports/latest.html":
            self._serve_report("latest.html", html=True)
            return
        if path == "/reports/latest.json":
            self._serve_report("latest.json", html=False)
            return
        static = static_file_for(self.server.index_path, path)
        if static is not None:
            self._serve_static(*static)
            return
        if path == "/favicon.ico":
            self._send_no_content()
            return
        self._send_json(404, {"error": "not found"})

    def _serve_index(self) -> None:
        try:
            template = self.server.index_path.read_text(encoding="utf-8")
        except OSError as exc:
            self._send_json(500, {"error": f"cannot read index.html: {exc}"})
            return
        if template.count(TOKEN_PLACEHOLDER) != 1:
            self._send_json(
                500,
                {
                    "error": (
                        f"index.html must contain the {TOKEN_PLACEHOLDER} placeholder "
                        f"exactly once (found {template.count(TOKEN_PLACEHOLDER)})"
                    )
                },
            )
            return
        self._send_html(200, template.replace(TOKEN_PLACEHOLDER, self.server.token, 1))

    def _serve_report(self, name: str, *, html: bool) -> None:
        path = self.server.store.reports_dir / name
        if not path.is_file():
            self._send_json(404, {"error": "no replay report yet; run replays first"})
            return
        try:
            body = path.read_bytes()
        except OSError as exc:
            self._send_json(500, {"error": f"cannot read report: {exc}"})
            return
        if html:
            self._send_html(200, body.decode("utf-8", "replace"))
        else:
            self._send(200, body, "application/json; charset=utf-8")

    def _serve_static(self, path: Path, content_type: str) -> None:
        if not path.is_file():
            self._send_json(404, {"error": "not found"})
            return
        try:
            body = path.read_bytes()
        except OSError as exc:
            self._send_json(500, {"error": f"cannot read file: {exc}"})
            return
        if content_type.startswith("text/html"):
            self._send_html(200, body.decode("utf-8", "replace"))
        else:
            self._send(200, body, content_type)

    def _serve_trace(self, encoded_id: str) -> None:
        trace_id = unquote(encoded_id)
        if not trace_id or "/" in trace_id:
            self._send_json(404, {"error": "not found"})
            return
        try:
            trace = self.server.store.get_trace(trace_id)
        except NotFoundError as exc:
            self._send_json(404, {"error": str(exc)})
        except StoreError as exc:
            self._send_json(400, {"error": str(exc)})
        else:
            self._send_json(200, trace)

    # ------------------------------------------------------------------ POST
    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/api/run":
            self._handle_run()
        elif path == "/api/traces":
            self._handle_upload_trace()
        elif path == "/api/cases":
            self._handle_create_case()
        elif path == "/api/demo":
            self._handle_load_demo()
        elif path == "/api/config":
            self._handle_config()
        else:
            self._discard_request_body()
            self._send_json(404, {"error": "not found"})

    def _content_length(self) -> int | None:
        header = self.headers.get("Content-Length")
        if header is None:
            return 0
        try:
            length = int(header)
        except ValueError:
            return None
        return length if length >= 0 else None

    def _discard_request_body(self) -> None:
        """Consume an unread request body so the next response is delivered."""
        length = self._content_length()
        if not length:
            return
        if length > MAX_DRAIN_BYTES:
            self.close_connection = True
            return
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(min(64 * 1024, remaining))
            if not chunk:
                break
            remaining -= len(chunk)

    def _authorize_mutation(self) -> bool:
        supplied = self.headers.get(TOKEN_HEADER, "")
        if not supplied or not hmac.compare_digest(
            supplied.encode("utf-8", "replace"), self.server.token.encode("utf-8")
        ):
            self._discard_request_body()
            self._send_json(
                403, {"error": f"forbidden: missing or invalid {TOKEN_HEADER}"}
            )
            return False
        return True

    def _read_json_body(self, max_bytes: int) -> dict[str, Any] | None:
        if self.headers.get_content_type() not in ("application/json", "text/json"):
            self._discard_request_body()
            self._send_json(415, {"error": "Content-Type must be application/json"})
            return None
        length = self._content_length()
        if length is None:
            self._send_json(400, {"error": "invalid Content-Length"})
            return None
        if length > max_bytes:
            self._discard_request_body()
            self._send_json(
                413, {"error": f"request body must be at most {max_bytes} bytes"}
            )
            return None
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(400, {"error": f"invalid JSON body: {exc}"})
            return None
        if not isinstance(payload, dict):
            self._send_json(400, {"error": "request body must be a JSON object"})
            return None
        return payload

    def _reject_unknown(self, payload: dict[str, Any], allowed: set[str]) -> bool:
        unknown = sorted(set(payload) - allowed)
        if unknown:
            self._send_json(400, {"error": f"unknown field(s): {', '.join(unknown)}"})
            return True
        return False

    def _internal_error(self, exc: Exception) -> None:
        traceback.print_exc()
        self._send_json(
            500, {"error": f"internal server error: {type(exc).__name__}"}
        )

    def _handle_run(self) -> None:
        if not self._authorize_mutation():
            return
        payload = self._read_json_body(MAX_BODY_BYTES)
        if payload is None:
            return
        if self._reject_unknown(payload, {"strict", "cases", "tags", "agent"}):
            return
        try:
            strict = _optional_bool(payload, "strict", False)
            case_names = _optional_str_list(payload, "cases")
            tags = _optional_str_list(payload, "tags")
            agent_name = payload.get("agent")
            if agent_name is not None:
                if not isinstance(agent_name, str) or not agent_name.strip():
                    raise RunnerError("'agent' must be a non-empty string or null")
                agent_name = agent_name.strip()
        except RunnerError as exc:
            self._send_json(400, {"error": str(exc)})
            return

        store = self.server.store
        with self.server.run_lock:
            try:
                report = run_suite(
                    store,
                    case_names=case_names,
                    tags=tags,
                    agent_name=agent_name,
                    strict=strict,
                )
                write_report(report, store, html=True)
            except (StoreError, RunnerError) as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except Exception as exc:  # pragma: no cover - defensive boundary
                self._internal_error(exc)
                return
            state = build_state(store)
        self._send_json(200, {"report": report, "state": state})

    def _handle_upload_trace(self) -> None:
        if not self._authorize_mutation():
            return
        payload = self._read_json_body(MAX_TRACE_BYTES)
        if payload is None:
            return
        if self._reject_unknown(payload, {"trace", "overwrite"}):
            return
        trace = payload.get("trace")
        if not isinstance(trace, dict):
            self._send_json(
                400, {"error": "'trace' must be the parsed trace JSON object"}
            )
            return
        try:
            overwrite = _optional_bool(payload, "overwrite", False)
        except RunnerError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        errors = validate_trace(trace)
        if errors:
            self._send_json(400, {"error": "invalid trace: " + "; ".join(errors)})
            return

        store = self.server.store
        with self.server.run_lock:
            try:
                trace_id = trace["trace_id"]
                path = store.trace_path(trace_id)
                if path.exists() and not overwrite:
                    self._send_json(
                        409,
                        {
                            "error": (
                                f"trace already exists: {trace_id} "
                                "(enable overwrite to replace it)"
                            )
                        },
                    )
                    return
                store.save_trace(trace)
                saved = store.get_trace(trace_id)
                state = build_state(store)
            except StoreError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except Exception as exc:  # pragma: no cover - defensive boundary
                self._internal_error(exc)
                return
        self._send_json(201, {"trace": _trace_summary(saved), "state": state})

    def _handle_create_case(self) -> None:
        if not self._authorize_mutation():
            return
        payload = self._read_json_body(MAX_CASE_BYTES)
        if payload is None:
            return
        if self._reject_unknown(
            payload,
            {"trace_id", "name", "description", "tags", "agent", "assertions", "overwrite"},
        ):
            return
        try:
            trace_id = payload.get("trace_id")
            if not isinstance(trace_id, str) or not trace_id.strip():
                raise RunnerError("'trace_id' must be a non-empty string")
            name = payload.get("name")
            if not isinstance(name, str) or not name.strip():
                raise RunnerError("'name' must be a non-empty string")
            description = payload.get("description")
            if description is not None and not isinstance(description, str):
                raise RunnerError("'description' must be a string or null")
            agent = payload.get("agent")
            if agent is not None:
                if not isinstance(agent, str) or not agent.strip():
                    raise RunnerError("'agent' must be a non-empty string or null")
                agent = agent.strip()
            tags = _optional_str_list_allow_empty(payload, "tags")
            assertions = payload.get("assertions")
            if assertions is not None and not isinstance(assertions, list):
                raise RunnerError("'assertions' must be a list of assertion objects")
            overwrite = _optional_bool(payload, "overwrite", False)
        except RunnerError as exc:
            self._send_json(400, {"error": str(exc)})
            return

        store = self.server.store
        with self.server.run_lock:
            try:
                case = store.promote_trace(
                    trace_id.strip(),
                    name=name.strip(),
                    assertions=assertions or [],
                    description=description,
                    tags=tags or [],
                    agent=agent,
                    overwrite=overwrite,
                )
                state = build_state(store)
            except CaseExistsError as exc:
                self._send_json(409, {"error": str(exc)})
                return
            except NotFoundError as exc:
                self._send_json(404, {"error": str(exc)})
                return
            except StoreError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except Exception as exc:  # pragma: no cover - defensive boundary
                self._internal_error(exc)
                return
        self._send_json(201, {"case": _case_summary(case), "state": state})

    def _handle_load_demo(self) -> None:
        if not self._authorize_mutation():
            return
        payload = self._read_json_body(MAX_BODY_BYTES)
        if payload is None:
            return
        if self._reject_unknown(payload, set()):
            return
        store = self.server.store
        with self.server.run_lock:
            has_traces = store.traces_dir.is_dir() and any(
                store.traces_dir.glob("*.json")
            )
            has_cases = store.cases_dir.is_dir() and any(store.cases_dir.glob("*.json"))
            if has_traces or has_cases:
                self._send_json(
                    409,
                    {
                        "error": (
                            "store already has traces or cases; demo data only "
                            "loads into an empty store"
                        )
                    },
                )
                return
            try:
                from examples.record_demo import seed as seed_demo
            except Exception as exc:
                self._send_json(
                    400,
                    {
                        "error": (
                            "demo data is only available from a repository checkout "
                            f"(cannot import examples.record_demo: {type(exc).__name__}: {exc})"
                        )
                    },
                )
                return
            try:
                seed_demo(str(store.root))
            except StoreError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except Exception as exc:  # pragma: no cover - defensive boundary
                self._internal_error(exc)
                return
            state = build_state(store)
        self._send_json(201, {"state": state})

    def _handle_config(self) -> None:
        if not self._authorize_mutation():
            return
        payload = self._read_json_body(MAX_BODY_BYTES)
        if payload is None:
            return
        if self._reject_unknown(payload, {"agent", "factory"}):
            return
        agent = payload.get("agent")
        if not isinstance(agent, str) or not agent.strip():
            self._send_json(400, {"error": "'agent' must be a non-empty string"})
            return
        agent = agent.strip()
        if len(agent) > 128 or any(ord(char) < 32 for char in agent):
            self._send_json(
                400,
                {"error": "'agent' must be at most 128 characters with no control characters"},
            )
            return
        factory = payload.get("factory")
        if not isinstance(factory, str) or not factory.strip():
            self._send_json(400, {"error": "'factory' must be a non-empty string"})
            return
        factory = factory.strip()

        store = self.server.store
        with self.server.run_lock:
            try:
                store.init(agents={agent: factory})
                config = store.load_config()
                state = build_state(store)
            except StoreError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except Exception as exc:  # pragma: no cover - defensive boundary
                self._internal_error(exc)
                return
        self._send_json(
            200, {"agents": dict(config.get("agents", {})), "state": state}
        )


def make_server(
    store: Store,
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    *,
    token: str | None = None,
    index_path: str | Path | None = None,
) -> DashboardServer:
    """Create (but do not start) a dashboard server bound to ``host:port``."""
    if not isinstance(port, int) or isinstance(port, bool) or not 0 <= port <= 65535:
        raise RunnerError(f"invalid port {port!r}; expected an integer from 0 to 65535")
    resolved = default_index_path() if index_path is None else Path(index_path).expanduser().resolve()
    if resolved is None or not resolved.is_file():
        raise RunnerError(
            "index.html not found; run from the repository root or pass --index PATH"
        )
    try:
        template = resolved.read_text(encoding="utf-8")
    except OSError as exc:
        raise RunnerError(f"cannot read index.html {resolved}: {exc}") from exc
    if template.count(TOKEN_PLACEHOLDER) != 1:
        raise RunnerError(
            f"{resolved} must contain the {TOKEN_PLACEHOLDER} placeholder exactly once "
            f"(found {template.count(TOKEN_PLACEHOLDER)})"
        )
    try:
        return DashboardServer(
            (host, port),
            store,
            token=token or secrets.token_urlsafe(24),
            index_path=resolved,
        )
    except OSError as exc:
        hint = "" if port == 0 else f" Try --port {port + 1} if the port is in use."
        raise RunnerError(f"cannot listen on {host}:{port}: {exc}.{hint}") from exc


def serve_dashboard(
    store: Store,
    *,
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    open_browser: bool = True,
    index_path: str | Path | None = None,
    token: str | None = None,
) -> int:
    """Run the dashboard server until Ctrl+C. Returns a process exit code."""
    server = make_server(store, host, port, token=token, index_path=index_path)
    actual_port = server.server_address[1]
    display_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    if ":" in display_host and not display_host.startswith("["):
        display_host = f"[{display_host}]"
    url = f"http://{display_host}:{actual_port}/"
    print(f"agent-regress dashboard: {url}")
    print(f"Store: {store.root}")
    if host not in ("127.0.0.1", "localhost", "::1"):
        print(
            "warning: --host is not loopback; anyone who can reach this page can "
            "view traces and trigger replays of configured agents."
        )
    print("Press Ctrl+C to stop.")
    sys.stdout.flush()
    if open_browser:
        timer = threading.Timer(0.4, webbrowser.open, args=(url,))
        timer.daemon = True
        timer.start()
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
    return 0
