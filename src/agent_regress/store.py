from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from .assertions import validate_assertions
from .models import ModelResponse, ToolResult
from .utils import json_clone, utc_now_iso

CASE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
TRACE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,120}$")
_AGENT_SPEC_RE = re.compile(r"^[A-Za-z_][\w.]*:[A-Za-z_][\w.]*$")

_CASE_KEYS = {
    "schema_version",
    "name",
    "description",
    "agent",
    "input",
    "source_trace_id",
    "created_at",
    "tags",
    "assertions",
    "llm_script",
    "tool_script",
    "metadata",
}

_TRACE_KEYS = {
    "schema_version",
    "trace_id",
    "agent",
    "name",
    "input",
    "status",
    "error",
    "final_output",
    "started_at",
    "duration_ms",
    "redacted",
    "metadata",
    "events",
}


class StoreError(Exception):
    """Base error for store operations."""


class NotFoundError(StoreError):
    pass


class CaseExistsError(StoreError):
    pass


class CaseValidationError(StoreError):
    def __init__(self, errors: list[str], path: Path | None = None):
        self.errors = errors
        self.path = path
        prefix = f"{path}: " if path is not None else ""
        super().__init__(prefix + "; ".join(errors))


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise StoreError(f"cannot read {path}: {exc}") from exc


def _validate_agent_specs(agents: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(agents, dict):
        return ["agents: must be an object mapping agent names to 'module:factory' strings"]
    for name, spec in agents.items():
        if not isinstance(name, str) or not name.strip():
            errors.append("agents: names must be non-empty strings")
        if not isinstance(spec, str) or not _AGENT_SPEC_RE.match(spec):
            errors.append(f"agents.{name}: expected 'module.path:factory', got {spec!r}")
    return errors


def validate_config(config: Any) -> list[str]:
    if not isinstance(config, dict):
        return ["config: must be an object"]
    errors: list[str] = []
    if config.get("schema_version") != 1:
        errors.append(f"config.schema_version: expected 1, got {config.get('schema_version')!r}")
    extra = sorted(set(config) - {"schema_version", "agents"})
    if extra:
        errors.append(f"config: unknown field(s): {', '.join(extra)}")
    errors.extend(_validate_agent_specs(config.get("agents", {})))
    return errors


def validate_case(case: Any) -> list[str]:
    """Validate a replay case. Returns a list of human-readable errors."""
    if not isinstance(case, dict):
        return ["case: must be a JSON object"]
    errors: list[str] = []
    extra = sorted(set(case) - _CASE_KEYS)
    if extra:
        errors.append(f"unknown field(s): {', '.join(extra)}")
    if case.get("schema_version") != 1:
        errors.append(f"schema_version: expected 1, got {case.get('schema_version')!r}")

    name = case.get("name")
    if not isinstance(name, str) or not CASE_NAME_RE.match(name):
        errors.append("name: must match ^[a-z0-9][a-z0-9_-]{0,63}$ (lowercase slug)")

    agent = case.get("agent")
    if not isinstance(agent, str) or not agent.strip():
        errors.append("agent: must be a non-empty string")
    if not isinstance(case.get("input"), str):
        errors.append("input: must be a string")
    for field in ("description", "source_trace_id", "created_at"):
        if field in case and case[field] is not None and not isinstance(case[field], str):
            errors.append(f"{field}: must be a string or null")
    if "tags" in case:
        tags = case["tags"]
        if not isinstance(tags, list) or any(not isinstance(tag, str) or not tag for tag in tags):
            errors.append("tags: must be a list of non-empty strings")
    if "metadata" in case and not isinstance(case["metadata"], dict):
        errors.append("metadata: must be an object")

    errors.extend(validate_assertions(case.get("assertions")))

    llm_script = case.get("llm_script")
    if not isinstance(llm_script, list):
        errors.append("llm_script: must be a list")
    else:
        for index, entry in enumerate(llm_script):
            where = f"llm_script[{index}]"
            if not isinstance(entry, dict):
                errors.append(f"{where}: must be an object")
                continue
            extra_keys = sorted(set(entry) - {"request_hash", "response"})
            if extra_keys:
                errors.append(f"{where}: unknown field(s): {', '.join(extra_keys)}")
            if not isinstance(entry.get("request_hash"), str) or not entry["request_hash"].startswith("sha256:"):
                errors.append(f"{where}.request_hash: must be a sha256:... string")
            try:
                ModelResponse.from_dict(entry.get("response"))
            except (ValueError, TypeError) as exc:
                errors.append(f"{where}.response: {exc}")

    tool_script = case.get("tool_script")
    if not isinstance(tool_script, list):
        errors.append("tool_script: must be a list")
    else:
        for index, entry in enumerate(tool_script):
            where = f"tool_script[{index}]"
            if not isinstance(entry, dict):
                errors.append(f"{where}: must be an object")
                continue
            extra_keys = sorted(set(entry) - {"name", "arguments", "result"})
            if extra_keys:
                errors.append(f"{where}: unknown field(s): {', '.join(extra_keys)}")
            if not isinstance(entry.get("name"), str) or not entry["name"]:
                errors.append(f"{where}.name: must be a non-empty string")
            if not isinstance(entry.get("arguments"), dict):
                errors.append(f"{where}.arguments: must be an object")
            try:
                ToolResult.from_dict(entry.get("result"))
            except (ValueError, TypeError) as exc:
                errors.append(f"{where}.result: {exc}")

    return errors


def validate_trace(trace: Any) -> list[str]:
    """Validate an externally supplied trace (for example, a dashboard upload).

    RecordingSession always emits this shape. Rejecting anything else before it
    reaches ``traces/`` keeps ``list_traces`` and the dashboard state readable.
    Error traces with a failed LLM call are valid uploads but cannot be promoted.
    """
    if not isinstance(trace, dict):
        return ["trace: must be a JSON object"]
    errors: list[str] = []
    extra = sorted(set(trace) - _TRACE_KEYS)
    if extra:
        errors.append(f"unknown field(s): {', '.join(extra)}")
    if trace.get("schema_version") != 1:
        errors.append(f"schema_version: expected 1, got {trace.get('schema_version')!r}")

    trace_id = trace.get("trace_id")
    if not isinstance(trace_id, str) or not TRACE_ID_RE.match(trace_id):
        errors.append("trace_id: must match ^[A-Za-z0-9][A-Za-z0-9_.-]{0,120}$")
    agent = trace.get("agent")
    if not isinstance(agent, str) or not agent.strip():
        errors.append("agent: must be a non-empty string")
    if not isinstance(trace.get("input"), str):
        errors.append("input: must be a string")
    if trace.get("status") not in ("ok", "error"):
        errors.append("status: must be 'ok' or 'error'")
    if trace.get("name") is not None and not isinstance(trace.get("name"), str):
        errors.append("name: must be a string or null")
    for field in ("error", "final_output", "started_at"):
        if trace.get(field) is not None and not isinstance(trace.get(field), str):
            errors.append(f"{field}: must be a string or null")
    duration = trace.get("duration_ms")
    if duration is not None and (
        not isinstance(duration, int) or isinstance(duration, bool) or duration < 0
    ):
        errors.append("duration_ms: must be a non-negative integer or null")
    if trace.get("redacted") is not None and not isinstance(trace.get("redacted"), bool):
        errors.append("redacted: must be a boolean")
    if "metadata" in trace and not isinstance(trace["metadata"], dict):
        errors.append("metadata: must be an object")

    events = trace.get("events")
    if not isinstance(events, list):
        errors.append("events: must be a list")
        return errors
    for index, event in enumerate(events):
        where = f"events[{index}]"
        if not isinstance(event, dict):
            errors.append(f"{where}: must be an object")
            continue
        kind = event.get("type")
        if kind == "llm_call":
            request_hash = event.get("request_hash")
            if not isinstance(request_hash, str) or not request_hash.startswith("sha256:"):
                errors.append(f"{where}.request_hash: must be a sha256:... string")
            response = event.get("response")
            if response is not None:
                try:
                    ModelResponse.from_dict(response)
                except (ValueError, TypeError) as exc:
                    errors.append(f"{where}.response: {exc}")
        elif kind == "tool_call":
            name = event.get("name")
            if not isinstance(name, str) or not name:
                errors.append(f"{where}.name: must be a non-empty string")
            if not isinstance(event.get("arguments"), dict):
                errors.append(f"{where}.arguments: must be an object")
            try:
                ToolResult.from_dict(event.get("result"))
            except (ValueError, TypeError) as exc:
                errors.append(f"{where}.result: {exc}")
        else:
            errors.append(f"{where}.type: expected 'llm_call' or 'tool_call', got {kind!r}")
    return errors


class Store:
    """File-backed cases and traces, with a SQLite index for traces and runs."""

    def __init__(self, root: str | Path = ".agent-regress"):
        self.root = Path(root).expanduser().resolve()
        self.traces_dir = self.root / "traces"
        self.cases_dir = self.root / "cases"
        self.reports_dir = self.root / "reports"
        self.config_path = self.root / "config.json"
        self.db_path = self.root / "index.sqlite3"

    # ------------------------------------------------------------------ setup
    def ensure_dirs(self) -> None:
        for path in (self.root, self.traces_dir, self.cases_dir, self.reports_dir):
            path.mkdir(parents=True, exist_ok=True)

    def init(self, *, force: bool = False, agents: dict[str, str] | None = None) -> Path:
        self.ensure_dirs()
        existing: dict[str, Any] = {}
        if self.config_path.exists() and not force:
            loaded = _read_json(self.config_path)
            if isinstance(loaded, dict) and isinstance(loaded.get("agents"), dict):
                existing = loaded
        merged_agents: dict[str, str] = {}
        if isinstance(existing.get("agents"), dict):
            merged_agents.update(existing["agents"])
        if agents:
            merged_agents.update(agents)
        config = {"schema_version": 1, "agents": merged_agents}
        errors = validate_config(config)
        if errors:
            raise StoreError("invalid config: " + "; ".join(errors))
        write_json(self.config_path, config)
        return self.config_path

    def load_config(self) -> dict[str, Any]:
        if not self.config_path.exists():
            raise StoreError(
                f"no config at {self.config_path}. Run 'agent-regress init' first."
            )
        config = _read_json(self.config_path)
        errors = validate_config(config)
        if errors:
            raise StoreError(f"invalid config {self.config_path}: " + "; ".join(errors))
        return config

    # ----------------------------------------------------------------- sqlite
    def _connect(self) -> sqlite3.Connection:
        self.ensure_dirs()
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS traces (
                trace_id TEXT PRIMARY KEY,
                agent TEXT NOT NULL,
                name TEXT,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                source_file TEXT NOT NULL,
                steps INTEGER NOT NULL DEFAULT 0,
                tool_calls INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY,
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL,
                total INTEGER NOT NULL,
                passed INTEGER NOT NULL,
                failed INTEGER NOT NULL,
                strict INTEGER NOT NULL DEFAULT 0,
                report_json TEXT NOT NULL
            );
            """
        )
        return conn

    def _upsert_trace(self, trace: dict[str, Any], source_file: Path) -> None:
        trace_id = trace["trace_id"]
        events = trace.get("events")
        if not isinstance(events, list):
            events = []

        def count(kind: str) -> int:
            return sum(
                1 for event in events if isinstance(event, dict) and event.get("type") == kind
            )

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO traces (trace_id, agent, name, status, created_at, source_file, steps, tool_calls)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(trace_id) DO UPDATE SET
                    agent = excluded.agent, name = excluded.name, status = excluded.status,
                    created_at = excluded.created_at, source_file = excluded.source_file,
                    steps = excluded.steps, tool_calls = excluded.tool_calls
                """,
                (
                    trace_id,
                    trace.get("agent", ""),
                    trace.get("name"),
                    trace.get("status", "ok"),
                    trace.get("started_at", ""),
                    source_file.relative_to(self.root).as_posix(),
                    count("llm_call"),
                    count("tool_call"),
                ),
            )

    def record_run(self, report: dict[str, Any]) -> None:
        summary = report.get("summary", {})
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO runs
                    (run_id, started_at, finished_at, total, passed, failed, strict, report_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    report.get("run_id", ""),
                    report.get("started_at", ""),
                    report.get("finished_at", ""),
                    int(summary.get("total", 0)),
                    int(summary.get("passed", 0)),
                    int(summary.get("failed", 0)),
                    1 if report.get("strict") else 0,
                    json.dumps(report, ensure_ascii=False),
                ),
            )

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        if not self.db_path.exists():
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT run_id, started_at, finished_at, total, passed, failed, strict "
                "FROM runs ORDER BY started_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    # ----------------------------------------------------------------- traces
    def trace_path(self, trace_id: str) -> Path:
        if not isinstance(trace_id, str) or not TRACE_ID_RE.match(trace_id):
            raise StoreError(f"invalid trace id: {trace_id!r}")
        return self.traces_dir / f"{trace_id}.json"

    def save_trace(self, trace: dict[str, Any]) -> Path:
        self.ensure_dirs()
        trace_id = trace.get("trace_id")
        if not isinstance(trace_id, str) or not TRACE_ID_RE.match(trace_id):
            raise StoreError(f"invalid trace id: {trace_id!r}")
        path = self.trace_path(trace_id)
        write_json(path, trace)
        self._upsert_trace(trace, path)
        return path

    def get_trace(self, trace_id: str) -> dict[str, Any]:
        path = self.trace_path(trace_id)
        if not path.exists():
            raise NotFoundError(f"trace not found: {trace_id}")
        trace = _read_json(path)
        if not isinstance(trace, dict) or trace.get("trace_id") != trace_id:
            raise StoreError(f"invalid trace file: {path}")
        return trace

    def list_traces(self) -> list[dict[str, Any]]:
        if not self.traces_dir.exists():
            return []
        traces: list[dict[str, Any]] = []
        for path in sorted(self.traces_dir.glob("*.json")):
            trace = _read_json(path)
            if not isinstance(trace, dict) or not isinstance(trace.get("trace_id"), str):
                raise StoreError(f"invalid trace file: {path}")
            traces.append(trace)
            self._upsert_trace(trace, path)
        traces.sort(key=lambda t: (t.get("started_at", ""), t["trace_id"]), reverse=True)
        return traces

    # ------------------------------------------------------------------ cases
    def case_path(self, name: str) -> Path:
        if not isinstance(name, str) or not CASE_NAME_RE.match(name):
            raise StoreError(f"invalid case name: {name!r} (use a lowercase slug)")
        return self.cases_dir / f"{name}.json"

    def save_case(self, case: dict[str, Any], *, overwrite: bool = False) -> Path:
        self.ensure_dirs()
        errors = validate_case(case)
        if errors:
            raise CaseValidationError(errors)
        path = self.case_path(case["name"])
        if path.exists() and not overwrite:
            raise CaseExistsError(f"case already exists: {case['name']} (use --force to overwrite)")
        write_json(path, case)
        return path

    def load_case(self, name: str) -> dict[str, Any]:
        path = self.case_path(name)
        if not path.exists():
            raise NotFoundError(f"case not found: {name}")
        case = _read_json(path)
        errors = validate_case(case)
        if errors:
            raise CaseValidationError(errors, path)
        return case

    def list_cases(self) -> list[dict[str, Any]]:
        if not self.cases_dir.exists():
            return []
        cases: list[dict[str, Any]] = []
        for path in sorted(self.cases_dir.glob("*.json")):
            case = _read_json(path)
            errors = validate_case(case)
            if errors:
                raise CaseValidationError(errors, path)
            if case["name"] != path.stem:
                raise CaseValidationError(
                    [f"case name {case['name']!r} does not match file name {path.name!r}"], path
                )
            cases.append(case)
        return cases

    def promote_trace(
        self,
        trace_id: str,
        *,
        name: str,
        assertions: list[dict[str, Any]] | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        agent: str | None = None,
        overwrite: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        trace = self.get_trace(trace_id)
        events = trace.get("events")
        if not isinstance(events, list):
            raise StoreError(f"invalid trace file for {trace_id}: 'events' must be a list")
        llm_script: list[dict[str, Any]] = []
        tool_script: list[dict[str, Any]] = []
        llm_index = 0
        for event in events:
            if not isinstance(event, dict):
                raise StoreError(f"invalid trace {trace_id}: every event must be an object")
            kind = event.get("type")
            if kind == "llm_call":
                llm_index += 1
                # A provider error has no frozen response to replay. Dropping
                # it would shift every later response index, so refuse instead.
                if not isinstance(event.get("response"), dict):
                    raise StoreError(
                        f"cannot promote trace {trace_id}: LLM call #{llm_index} has no "
                        "recorded response (it errored during recording); re-record it"
                    )
                if not isinstance(event.get("request_hash"), str):
                    raise StoreError(
                        f"invalid trace {trace_id}: LLM call #{llm_index} has no request_hash"
                    )
                llm_script.append(
                    {"request_hash": event["request_hash"], "response": event["response"]}
                )
            elif kind == "tool_call":
                missing = [key for key in ("name", "arguments", "result") if key not in event]
                if missing:
                    raise StoreError(
                        f"invalid trace {trace_id}: tool_call event is missing {', '.join(missing)}"
                    )
                tool_script.append(
                    {
                        "name": event["name"],
                        "arguments": event["arguments"],
                        "result": event["result"],
                    }
                )
        case: dict[str, Any] = {
            "schema_version": 1,
            "name": name,
            "description": description or "",
            "agent": agent or trace.get("agent", ""),
            "input": trace.get("input", ""),
            "source_trace_id": trace_id,
            "created_at": utc_now_iso(),
            "tags": list(tags or []),
            "assertions": json_clone(assertions or [], "assertions"),
            "llm_script": llm_script,
            "tool_script": tool_script,
        }
        if metadata is not None:
            case["metadata"] = metadata
        self.save_case(case, overwrite=overwrite)
        return case
