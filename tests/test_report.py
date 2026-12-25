from __future__ import annotations

import json

from agent_regress.report import render_html, write_report
from agent_regress.store import Store


def make_report(status="passed", **overrides):
    passed = status == "passed"
    report = {
        "schema_version": 1,
        "run_id": "run_test",
        "started_at": "2026-12-24T00:00:00Z",
        "finished_at": "2026-12-24T00:00:01Z",
        "duration_ms": 12,
        "strict": False,
        "summary": {
            "total": 1,
            "passed": 1 if passed else 0,
            "failed": 0 if passed else 1,
            "assertions_total": 1,
            "assertions_failed": 0 if passed else 1,
            "drift_warnings": 0,
            "cases_with_warnings": 0,
        },
        "cases": [
            {
                "name": "case_one",
                "description": "A description",
                "agent": "support",
                "status": status,
                "error": None,
                "assertions": [
                    {
                        "type": "max_steps",
                        "passed": passed,
                        "message": "agent made 2 LLM call(s); maximum is 3" if passed else "too many steps",
                        "assertion": {"type": "max_steps", "value": 3 if passed else 1},
                    }
                ],
                "llm_calls": 2,
                "tool_calls": [{"name": "lookup_order", "arguments": {"order_id": "A1001"}}],
                "drift": [],
                "unused_llm_responses": 0,
                "unused_tool_results": 0,
                "warnings": [],
                "final_output": "Refund RF-9001 issued.",
                "duration_ms": 3,
            }
        ],
    }
    report.update(overrides)
    return report


def test_render_html_passed_report():
    html = render_html(make_report("passed"))
    assert "<!doctype html>" in html
    assert "ALL PASSED" in html
    assert "1/1" in html
    assert "case_one" in html
    assert "PASS" in html
    assert "max_steps" in html
    assert "lookup_order" in html
    assert "Refund RF-9001 issued." in html
    assert "strict mode: off" in html
    assert "https://" not in html  # self-contained, no external assets


def test_render_html_failed_report_shows_error_and_warnings():
    report = make_report("failed")
    report["cases"][0]["error"] = "RuntimeError: boom"
    report["cases"][0]["warnings"] = ["LLM request #2 differs from the recording (request hash mismatch)"]
    report["cases"][0]["assertions"] = []
    report["cases"][0]["tool_calls"] = []
    html = render_html(report)
    assert "FAILURES DETECTED" in html
    assert "RuntimeError: boom" in html
    assert "LLM request #2 differs from the recording" in html
    assert "No assertions were defined for this case." in html
    assert "None" in html  # no executed tool calls


def test_render_html_escapes_untrusted_content():
    report = make_report("failed")
    report["cases"][0]["description"] = "<script>alert('x')</script>"
    report["cases"][0]["error"] = "<img src=x onerror=alert(1)>"
    report["cases"][0]["final_output"] = "<b>bold</b> & stuff"
    report["cases"][0]["warnings"] = ["<svg onload=alert(1)>"]
    report["cases"][0]["assertions"][0]["message"] = "<script>bad()</script>"
    html = render_html(report)
    assert "<script>" not in html
    assert "<img src=x" not in html
    assert "<svg onload" not in html
    assert "&lt;script&gt;alert(&#x27;x&#x27;)&lt;/script&gt;" in html
    assert "&lt;b&gt;bold&lt;/b&gt; &amp; stuff" in html


def test_write_report_writes_latest_files_and_can_skip_html(tmp_path):
    store = Store(tmp_path / "store")
    report = make_report("passed")
    paths = write_report(report, store)
    assert set(paths) == {"json", "html"}
    assert json.loads((store.reports_dir / "latest.json").read_text(encoding="utf-8")) == report
    assert "ALL PASSED" in (store.reports_dir / "latest.html").read_text(encoding="utf-8")

    paths = write_report(make_report("failed"), store, html=False)
    assert set(paths) == {"json"}
    assert json.loads((store.reports_dir / "latest.json").read_text(encoding="utf-8"))["summary"]["failed"] == 1
