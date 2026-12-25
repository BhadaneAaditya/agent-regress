from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Sequence

from . import __version__
from .report import write_report
from .runner import RunnerError, run_suite, summarize_report
from .store import NotFoundError, Store, StoreError
from .utils import truncate
from .web import DEFAULT_PORT as DEFAULT_DASHBOARD_PORT
from .web import serve_dashboard

DEFAULT_ROOT = os.environ.get("AGENT_REGRESS_DIR", ".agent-regress")


def _print_json(data: Any) -> None:
    """Machine-readable output stays ASCII so redirected Windows pipes never fail."""
    print(json.dumps(data, indent=2, ensure_ascii=True))


def _safe_stdio() -> None:
    # Human-readable output can contain emoji or non-Latin text. On a Windows
    # pipe with a legacy code page, escape characters instead of crashing.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(errors="backslashreplace")
            except Exception:
                pass


def _root_parent() -> argparse.ArgumentParser:
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument(
        "--root",
        default=None,
        metavar="DIR",
        help=f"agent-regress directory (default: $AGENT_REGRESS_DIR or {DEFAULT_ROOT})",
    )
    return parent


def _store(args: argparse.Namespace) -> Store:
    return Store(args.root or DEFAULT_ROOT)


def _parse_agent_assignments(items: list[str]) -> dict[str, str]:
    agents: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise StoreError(f"--agent expects NAME=module:factory, got {item!r}")
        name, spec = item.split("=", 1)
        name, spec = name.strip(), spec.strip()
        if not name or not spec:
            raise StoreError(f"--agent expects NAME=module:factory, got {item!r}")
        agents[name] = spec
    return agents


def _table(headers: list[str], rows: list[list[Any]]) -> str:
    rendered = [[("" if cell is None else str(cell)) for cell in row] for row in rows]
    widths = [len(header) for header in headers]
    for row in rendered:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))
    lines = ["  ".join(header.ljust(widths[i]) for i, header in enumerate(headers)).rstrip()]
    lines.append("  ".join("-" * widths[i] for i in range(len(headers))))
    for row in rendered:
        lines.append("  ".join(row[i].ljust(widths[i]) for i in range(len(headers))).rstrip())
    return "\n".join(lines)


def _trace_summary(trace: dict[str, Any]) -> dict[str, Any]:
    events = trace.get("events", [])
    return {
        "trace_id": trace.get("trace_id"),
        "agent": trace.get("agent"),
        "name": trace.get("name"),
        "status": trace.get("status"),
        "started_at": trace.get("started_at"),
        "steps": sum(1 for event in events if event.get("type") == "llm_call"),
        "tool_calls": sum(1 for event in events if event.get("type") == "tool_call"),
        "final_output": trace.get("final_output"),
    }


def _cmd_init(args: argparse.Namespace) -> int:
    store = _store(args)
    agents = _parse_agent_assignments(args.agent or [])
    config_path = store.init(force=args.force, agents=agents or None)
    print(f"Initialized {store.root}")
    print(f"Config: {config_path}")
    if not agents:
        print("No agents configured. Add one with:")
        print("  agent-regress init --agent my-agent=my_agent:build_agent")
    print("Next steps:")
    print("  1. Record a run with RecordingSession(agent=..., model=..., input_text=...).")
    print("  2. Promote a trace: agent-regress promote <trace-id> --name my_case --assertions assertions.json")
    print("  3. Replay in CI: agent-regress run")
    return 0


def _cmd_traces(args: argparse.Namespace) -> int:
    store = _store(args)
    traces = store.list_traces()
    if args.json:
        _print_json([_trace_summary(trace) for trace in traces])
        return 0
    if not traces:
        print("No traces recorded.")
        return 0
    rows = []
    for trace in traces:
        summary = _trace_summary(trace)
        rows.append(
            [
                summary["trace_id"],
                summary["status"],
                summary["agent"],
                summary["name"] or "-",
                summary["steps"],
                summary["tool_calls"],
                summary["started_at"],
            ]
        )
    print(_table(["TRACE ID", "STATUS", "AGENT", "NAME", "STEPS", "TOOLS", "STARTED"], rows))
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    store = _store(args)
    trace = store.get_trace(args.trace_id)
    if args.json:
        _print_json(trace)
        return 0

    print(f"Trace:    {trace.get('trace_id')}")
    print(f"Agent:    {trace.get('agent')}")
    print(f"Scenario: {trace.get('name') or '-'}")
    print(f"Status:   {trace.get('status')}" + (f" ({trace['error']})" if trace.get("error") else ""))
    print(f"Started:  {trace.get('started_at')}  ({trace.get('duration_ms')} ms)")
    if trace.get("redacted"):
        print("Redacted: yes (best effort; review before committing)")
    print(f"Input:    {trace.get('input')!r}")
    print("Final output:")
    print("  " + json.dumps(trace.get("final_output"), ensure_ascii=False))
    print("Events:")
    for event in trace.get("events", []):
        kind = event.get("type")
        if kind == "llm_call":
            step = int(event.get("step", 0)) + 1
            print(
                f"  #{event.get('seq')} llm_call step={step} latency={event.get('latency_ms')}ms "
                f"request={str(event.get('request_hash'))[:19]}..."
            )
            if event.get("error"):
                print(f"      error: {event['error']}")
            response = event.get("response")
            if isinstance(response, dict):
                if response.get("content"):
                    print(f"      content: {response['content']!r}")
                for call in response.get("tool_calls", []):
                    print(
                        f"      -> call {call.get('name')} "
                        f"{json.dumps(call.get('arguments'), ensure_ascii=False)}"
                    )
                usage = response.get("usage") or {}
                if usage:
                    print(f"      usage: {json.dumps(usage, ensure_ascii=False)}")
        elif kind == "tool_call":
            step = int(event.get("step", 0)) + 1
            print(
                f"  #{event.get('seq')} tool_call step={step} latency={event.get('latency_ms')}ms "
                f"{event.get('name')}({json.dumps(event.get('arguments'), ensure_ascii=False)})"
            )
            result = event.get("result") or {}
            if result.get("ok"):
                print(f"      result: {json.dumps(result.get('content'), ensure_ascii=False)}")
            else:
                print(f"      error: {result.get('error')}")
        else:
            print(f"  #{event.get('seq')} {kind}")
    return 0


def _load_assertions_file(path: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise StoreError(f"cannot read assertions file {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise StoreError(f"assertions file {path} is not valid JSON: {exc}") from exc
    if isinstance(data, dict) and set(data) == {"assertions"}:
        data = data["assertions"]
    if not isinstance(data, list):
        raise StoreError("assertions file must contain a JSON list, or an object with an 'assertions' list")
    return data


def _cmd_promote(args: argparse.Namespace) -> int:
    store = _store(args)
    assertions: list[dict[str, Any]] = []
    if args.assertions:
        assertions = _load_assertions_file(args.assertions)
    else:
        print(
            "Note: no --assertions supplied. The case will only check that replay completes; "
            "add assertions to the case file before relying on it.",
            file=sys.stderr,
        )
    case = store.promote_trace(
        args.trace_id,
        name=args.name,
        assertions=assertions,
        description=args.description,
        tags=args.tag or [],
        agent=args.agent,
        overwrite=args.force,
    )
    path = store.case_path(case["name"])
    print(f"Created {path}")
    print(f"  agent: {case['agent']}, steps: {len(case['llm_script'])}, tool calls: {len(case['tool_script'])}, "
          f"assertions: {len(case['assertions'])}")
    print(f"Next: agent-regress run {case['name']}")
    return 0


def _cmd_cases(args: argparse.Namespace) -> int:
    store = _store(args)
    cases = store.list_cases()
    if args.json:
        _print_json(cases)
        return 0
    if not cases:
        print("No cases yet. Record a trace, then promote it with 'agent-regress promote'.")
        return 0
    rows = []
    for case in cases:
        rows.append(
            [
                case["name"],
                case["agent"],
                len(case["llm_script"]),
                len(case["tool_script"]),
                len(case["assertions"]),
                ",".join(case.get("tags", [])) or "-",
                truncate(case["input"], 48),
            ]
        )
    print(_table(["CASE", "AGENT", "LLM", "TOOLS", "ASSERTS", "TAGS", "INPUT"], rows))
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    store = _store(args)
    report = run_suite(
        store,
        case_names=args.cases or None,
        tags=args.tag or None,
        agent_name=args.agent,
        strict=args.strict,
    )
    paths = write_report(report, store, html=not args.no_html)
    if args.json:
        _print_json(report)
    else:
        print(summarize_report(report))
        print()
        print(f"JSON report: {paths['json']}")
        if "html" in paths:
            print(f"HTML report: {paths['html']}")
    return 0 if report["summary"]["failed"] == 0 else 1


def _cmd_validate(args: argparse.Namespace) -> int:
    store = _store(args)
    config = store.load_config()
    cases = store.list_cases()
    print(f"OK: config is valid; {len(cases)} case(s) valid; {len(config.get('agents', {}))} agent(s) configured.")
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    store = _store(args)
    return serve_dashboard(
        store,
        host=args.host,
        port=args.port,
        open_browser=not args.no_open,
        index_path=args.index,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-regress",
        description="Deterministic regression tests for tool-using agents.",
    )
    parser.add_argument("--version", action="version", version=f"agent-regress {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    common = _root_parent()

    p_init = sub.add_parser("init", parents=[common], help="create config and directories")
    p_init.add_argument("--force", action="store_true", help="reset config.json to the given agents")
    p_init.add_argument(
        "--agent", action="append", metavar="NAME=MODULE:FACTORY",
        help="configure an agent entrypoint (repeatable)",
    )
    p_init.set_defaults(func=_cmd_init)

    p_traces = sub.add_parser("traces", parents=[common], help="list recorded traces")
    p_traces.add_argument("--json", action="store_true", help="print JSON")
    p_traces.set_defaults(func=_cmd_traces)

    p_show = sub.add_parser("show", parents=[common], help="show one recorded trace")
    p_show.add_argument("trace_id")
    p_show.add_argument("--json", action="store_true", help="print JSON")
    p_show.set_defaults(func=_cmd_show)

    p_promote = sub.add_parser("promote", parents=[common], help="turn a trace into a replay case")
    p_promote.add_argument("trace_id")
    p_promote.add_argument("--name", required=True, help="case slug (lowercase letters, digits, _ and -)")
    p_promote.add_argument("--assertions", metavar="FILE", help="JSON file containing a list of assertions")
    p_promote.add_argument("--description", default="", help="what this case protects")
    p_promote.add_argument("--tag", action="append", help="tag for filtering with run --tag (repeatable)")
    p_promote.add_argument("--force", action="store_true", help="overwrite an existing case")
    p_promote.add_argument(
        "--agent", default=None,
        help="agent name to attach to the case (default: the agent recorded in the trace)",
    )
    p_promote.set_defaults(func=_cmd_promote)

    p_cases = sub.add_parser("cases", parents=[common], help="list replay cases")
    p_cases.add_argument("--json", action="store_true", help="print JSON")
    p_cases.set_defaults(func=_cmd_cases)

    p_run = sub.add_parser("run", parents=[common], help="replay cases and write reports")
    p_run.add_argument("cases", nargs="*", metavar="CASE", help="case names (default: all cases)")
    p_run.add_argument("--tag", action="append", help="only cases with this tag (repeatable)")
    p_run.add_argument("--agent", help="only cases for this agent")
    p_run.add_argument("--strict", action="store_true", help="fail on request or tool-call drift")
    p_run.add_argument("--no-html", action="store_true", help="skip the HTML report")
    p_run.add_argument("--json", action="store_true", help="print the JSON report to stdout")
    p_run.set_defaults(func=_cmd_run)

    p_validate = sub.add_parser("validate", parents=[common], help="validate config and cases")
    p_validate.set_defaults(func=_cmd_validate)

    p_serve = sub.add_parser(
        "serve", parents=[common], help="serve the local dashboard (index.html)"
    )
    p_serve.add_argument(
        "--host", default="127.0.0.1", help="bind address (default: 127.0.0.1, local only)"
    )
    p_serve.add_argument(
        "--port", type=int, default=DEFAULT_DASHBOARD_PORT,
        help=f"port (default: {DEFAULT_DASHBOARD_PORT})",
    )
    p_serve.add_argument(
        "--no-open", action="store_true", help="do not open the browser automatically"
    )
    p_serve.add_argument(
        "--index", metavar="FILE", default=None,
        help="path to index.html (default: ./index.html or the repository root)",
    )
    p_serve.set_defaults(func=_cmd_serve)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _safe_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (StoreError, RunnerError, NotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
