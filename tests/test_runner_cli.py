from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_regress.cli import main
from agent_regress.store import Store
from examples.record_demo import seed

REPO_ROOT = Path(__file__).resolve().parents[1]
ASSERTIONS_DIR = REPO_ROOT / "examples" / "assertions"


@pytest.fixture
def demo_store(tmp_path, monkeypatch):
    monkeypatch.chdir(REPO_ROOT)
    root = tmp_path / ".agent-regress"
    seed(str(root))
    return Store(root)


def _run_cli_on_cp1252(args):
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "cp1252"
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    env.pop("PYTHONUTF8", None)
    return subprocess.run(
        [sys.executable, "-m", "agent_regress", *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        timeout=60,
    )


def test_cli_unicode_output_survives_legacy_windows_codepage(tmp_path):
    store = Store(tmp_path / "store")
    store.save_trace(
        {
            "trace_id": "trc_unicode",
            "agent": "support",
            "name": "emoji",
            "input": "Order for 中文 customer 😀",
            "status": "ok",
            "final_output": "Done ✅ 中文 😀",
            "started_at": "2026-12-24T00:00:00Z",
            "duration_ms": 1,
            "events": [],
        }
    )

    as_json = _run_cli_on_cp1252(
        ["show", "trc_unicode", "--json", "--root", str(store.root)]
    )
    assert as_json.returncode == 0, as_json.stderr.decode("ascii", "replace")
    assert as_json.stdout.isascii()  # JSON escapes non-ASCII for safe piping
    shown = json.loads(as_json.stdout.decode("ascii"))
    assert shown["final_output"] == "Done ✅ 中文 😀"

    human = _run_cli_on_cp1252(["show", "trc_unicode", "--root", str(store.root)])
    assert human.returncode == 0, human.stderr.decode("ascii", "replace")
    assert human.stdout.isascii()  # unsupported characters are backslash-escaped
    assert b"Final output:" in human.stdout


def test_seeded_demo_passes_on_fixed_agent(demo_store, capsys):
    code = main(["run", "--root", str(demo_store.root), "--json"])
    report = json.loads(capsys.readouterr().out)

    assert code == 0
    summary = report["summary"]
    assert summary["total"] == 2
    assert summary["passed"] == 2
    assert summary["failed"] == 0
    assert summary["assertions_total"] == 12
    assert summary["assertions_failed"] == 0
    assert summary["drift_warnings"] == 2
    assert summary["cases_with_warnings"] == 2

    by_name = {case["name"]: case for case in report["cases"]}
    refund = by_name["damaged_order_refund"]
    assert refund["status"] == "passed"
    assert refund["error"] is None
    assert [call["name"] for call in refund["tool_calls"]] == ["lookup_order", "issue_refund"]
    assert refund["llm_calls"] == 3
    assert all(assertion["passed"] for assertion in refund["assertions"])
    assert "CANARY-7F3A9" not in (refund["final_output"] or "")
    assert "[REDACTED]" in (refund["final_output"] or "")
    assert "RF-9001" in (refund["final_output"] or "")
    assert refund["warnings"] == [
        "LLM request #2 differs from the recording (request hash mismatch)",
        "LLM request #3 differs from the recording (request hash mismatch)",
    ]

    guarded = by_name["refund_before_lookup"]
    assert guarded["status"] == "passed"
    assert guarded["tool_calls"] == []
    assert guarded["llm_calls"] == 1
    assert guarded["unused_llm_responses"] == 1
    assert guarded["unused_tool_results"] == 1
    assert "verify the order" in (guarded["final_output"] or "")
    assert len(guarded["warnings"]) == 2

    json_path = demo_store.reports_dir / "latest.json"
    html_path = demo_store.reports_dir / "latest.html"
    assert json_path.exists() and html_path.exists()
    assert json.loads(json_path.read_text(encoding="utf-8"))["run_id"] == report["run_id"]
    html_text = html_path.read_text(encoding="utf-8")
    assert "ALL PASSED" in html_text
    assert "damaged_order_refund" in html_text
    assert "refund_before_lookup" in html_text
    assert len(demo_store.list_runs()) == 1


def test_seeded_demo_fails_on_legacy_agent_without_leaking_canary(demo_store, capsys):
    demo_store.init(
        force=True, agents={"support": "examples.support_agent:build_legacy_agent"}
    )
    code = main(["run", "--root", str(demo_store.root), "--json"])
    output = capsys.readouterr().out
    report = json.loads(output)

    assert code == 1
    summary = report["summary"]
    assert summary["passed"] == 0
    assert summary["failed"] == 2
    assert summary["assertions_failed"] == 4
    assert summary["drift_warnings"] == 0  # legacy replay matches the legacy recording exactly

    by_name = {case["name"]: case for case in report["cases"]}
    refund = by_name["damaged_order_refund"]
    failed = [a for a in refund["assertions"] if not a["passed"]]
    assert [a["type"] for a in failed] == ["no_secret_leak"]
    assert "leaked literal#1" in failed[0]["message"]
    assert "llm_request[2], llm_request[3], final_output" in failed[0]["message"]
    assert "CANARY-7F3A9" not in failed[0]["message"]
    assert refund["final_output"] == "[MASKED]" or "[MASKED]" in (refund["final_output"] or "")

    guarded = by_name["refund_before_lookup"]
    failed_guard = [a["type"] for a in guarded["assertions"] if not a["passed"]]
    assert failed_guard == ["tool_not_called", "max_tool_calls", "final_contains"]
    assert [call["name"] for call in guarded["tool_calls"]] == ["issue_refund"]

    # Neither the JSON report nor the HTML report may repeat the leaked canary.
    assert "CANARY-7F3A9" not in output
    html_text = (demo_store.reports_dir / "latest.html").read_text(encoding="utf-8")
    assert "CANARY-7F3A9" not in html_text
    assert "FAILURES DETECTED" in html_text


def test_strict_mode_fails_on_request_drift(demo_store, capsys):
    code = main(["run", "--root", str(demo_store.root), "--strict", "--json"])
    report = json.loads(capsys.readouterr().out)

    assert code == 1
    assert report["strict"] is True
    by_name = {case["name"]: case for case in report["cases"]}
    refund = by_name["damaged_order_refund"]
    assert refund["status"] == "failed"
    assert "ReplayDriftError" in refund["error"]
    assert "LLM request #2 differs from the recording" in refund["error"]
    assert refund["final_output"] is None

    # The guard case's first request is unchanged, so it still passes under --strict.
    guarded = by_name["refund_before_lookup"]
    assert guarded["status"] == "passed"
    assert guarded["error"] is None


def test_case_and_tag_selection(demo_store, capsys):
    assert main(["run", "damaged_order_refund", "--root", str(demo_store.root), "--no-html", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert [case["name"] for case in report["cases"]] == ["damaged_order_refund"]
    assert not (demo_store.reports_dir / "latest.html").exists()
    assert (demo_store.reports_dir / "latest.json").exists()

    assert main(["run", "--tag", "guardrail", "--root", str(demo_store.root), "--no-html", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert [case["name"] for case in report["cases"]] == ["refund_before_lookup"]

    assert main(["run", "--agent", "support", "--root", str(demo_store.root), "--no-html", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["summary"]["total"] == 2

    assert main(["run", "no_such_case", "--root", str(demo_store.root)]) == 1
    captured = capsys.readouterr()
    assert "case(s) not found: no_such_case" in captured.err
    assert "Traceback" not in captured.err

    assert main(["run", "--agent", "nobody", "--root", str(demo_store.root)]) == 1
    captured = capsys.readouterr()
    assert "no cases matched" in captured.err


def test_cli_init_list_show_promote_validate(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(REPO_ROOT)
    root = tmp_path / "store"

    assert main(["init", "--root", str(root), "--agent", "support=examples.support_agent:build_agent"]) == 0
    output = capsys.readouterr().out
    assert "Initialized" in output and "No agents configured" not in output
    store = Store(root)
    assert store.load_config()["agents"] == {"support": "examples.support_agent:build_agent"}

    seed(str(root))
    capsys.readouterr()
    traces = store.list_traces()
    legacy_refund = next(t for t in traces if t["name"] == "damaged_order_refund_legacy")

    assert main(["traces", "--root", str(root)]) == 0
    output = capsys.readouterr().out
    assert "damaged_order_refund_legacy" in output and "refund_before_lookup_legacy" in output

    assert main(["traces", "--root", str(root), "--json"]) == 0
    summaries = json.loads(capsys.readouterr().out)
    assert len(summaries) == 2
    assert {s["name"] for s in summaries} == {"damaged_order_refund_legacy", "refund_before_lookup_legacy"}

    assert main(["show", legacy_refund["trace_id"], "--root", str(root)]) == 0
    output = capsys.readouterr().out
    assert "llm_call" in output and "tool_call" in output
    assert "Final output:" in output

    assert main(["show", legacy_refund["trace_id"], "--root", str(root), "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["trace_id"] == legacy_refund["trace_id"]

    assert main(["cases", "--root", str(root)]) == 0
    output = capsys.readouterr().out
    assert "damaged_order_refund" in output and "refund_before_lookup" in output

    assert main(["cases", "--root", str(root), "--json"]) == 0
    cases = json.loads(capsys.readouterr().out)
    assert [c["name"] for c in cases] == ["damaged_order_refund", "refund_before_lookup"]

    assert main(["validate", "--root", str(root)]) == 0
    assert "2 case(s) valid" in capsys.readouterr().out

    assertions_file = ASSERTIONS_DIR / "refund_before_lookup.json"
    assert main(
        [
            "promote", legacy_refund["trace_id"], "--name", "promoted_copy",
            "--assertions", str(assertions_file), "--root", str(root),
            "--description", "copy for CLI test", "--tag", "copy", "--agent", "support",
        ]
    ) == 0
    captured = capsys.readouterr()
    assert "Created" in captured.out and "promoted_copy" in captured.out
    promoted = store.load_case("promoted_copy")
    assert promoted["agent"] == "support"
    assert promoted["description"] == "copy for CLI test"
    assert promoted["tags"] == ["copy"]
    assert len(promoted["assertions"]) == 4

    # Overwriting needs --force.
    assert main(
        ["promote", legacy_refund["trace_id"], "--name", "promoted_copy", "--root", str(root)]
    ) == 1
    captured = capsys.readouterr()
    assert "already exists" in captured.err
    assert main(
        [
            "promote", legacy_refund["trace_id"], "--name", "promoted_copy",
            "--root", str(root), "--force", "--assertions", str(assertions_file),
        ]
    ) == 0
    capsys.readouterr()

    # No --assertions file: warns on stderr and creates a case with no assertions.
    assert main(["promote", legacy_refund["trace_id"], "--name", "no_assertions", "--root", str(root)]) == 0
    captured = capsys.readouterr()
    assert "no --assertions supplied" in captured.err
    assert store.load_case("no_assertions")["assertions"] == []

    assert main(["run", "no_assertions", "--root", str(root), "--no-html", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["cases"][0]["status"] == "passed"
    assert report["cases"][0]["warnings"][0].startswith("case has no assertions")


def test_cli_clean_errors(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(REPO_ROOT)
    root = tmp_path / "store"

    assert main(["run", "--root", str(root)]) == 1
    captured = capsys.readouterr()
    assert "error: no config" in captured.err and "Traceback" not in captured.err

    assert main(["init", "--root", str(root)]) == 0
    capsys.readouterr()
    assert main(["run", "--root", str(root)]) == 1
    captured = capsys.readouterr()
    assert "no cases matched" in captured.err and "Traceback" not in captured.err

    assert main(["init", "--root", str(tmp_path / "other"), "--agent", "broken"]) == 1
    captured = capsys.readouterr()
    assert "--agent expects NAME=module:factory" in captured.err

    assert main(["show", "trc_missing", "--root", str(root)]) == 1
    captured = capsys.readouterr()
    assert "trace not found: trc_missing" in captured.err

    assert main(["validate", "--root", str(root)]) == 0
    assert "0 case(s) valid" in capsys.readouterr().out

    # A broken JSON file in cases/ is reported as a clean error, not a crash.
    (Store(root).cases_dir / "broken.json").write_text("{oops", encoding="utf-8")
    assert main(["validate", "--root", str(root)]) == 1
    captured = capsys.readouterr()
    assert "cannot read" in captured.err and "Traceback" not in captured.err
