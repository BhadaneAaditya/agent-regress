from __future__ import annotations

import json

import pytest

from agent_regress.store import (
    CaseExistsError,
    CaseValidationError,
    NotFoundError,
    Store,
    StoreError,
    validate_case,
    validate_config,
)

HASH_A = "sha256:" + "a" * 64
HASH_B = "sha256:" + "b" * 64


def sample_trace(trace_id="trc_sample"):
    return {
        "schema_version": 1,
        "trace_id": trace_id,
        "agent": "support",
        "name": "sample",
        "input": "Where is my order?",
        "status": "ok",
        "error": None,
        "final_output": "done",
        "started_at": "2026-12-24T00:00:00Z",
        "duration_ms": 12,
        "redacted": True,
        "metadata": {},
        "events": [
            {
                "seq": 0,
                "type": "llm_call",
                "step": 0,
                "request_hash": HASH_A,
                "messages": [],
                "tools": [],
                "response": {
                    "content": None,
                    "tool_calls": [{"id": "c1", "name": "lookup", "arguments": {"order_id": "A1"}}],
                    "usage": {},
                    "finish_reason": "tool_calls",
                },
                "error": None,
                "latency_ms": 3,
            },
            {
                "seq": 1,
                "type": "tool_call",
                "step": 0,
                "tool_call_index": 0,
                "name": "lookup",
                "arguments": {"order_id": "A1"},
                "result": {"ok": True, "content": {"x": 1}, "error": None},
                "latency_ms": 1,
            },
            {
                "seq": 2,
                "type": "llm_call",
                "step": 1,
                "request_hash": HASH_B,
                "messages": [],
                "tools": [],
                "response": {
                    "content": "done",
                    "tool_calls": [],
                    "usage": {},
                    "finish_reason": "stop",
                },
                "error": None,
                "latency_ms": 2,
            },
        ],
    }


def test_init_creates_config_and_merges_agents(tmp_path):
    store = Store(tmp_path / "store")
    path = store.init(agents={"calc": "my_agent:build"})
    assert path == store.config_path
    assert store.load_config() == {"schema_version": 1, "agents": {"calc": "my_agent:build"}}
    for directory in (store.traces_dir, store.cases_dir, store.reports_dir):
        assert directory.is_dir()

    store.init(agents={"other": "pkg.mod:make"})
    assert store.load_config()["agents"] == {"calc": "my_agent:build", "other": "pkg.mod:make"}

    store.init(force=True)
    assert store.load_config()["agents"] == {}
    with pytest.raises(StoreError):
        store.init(force=True, agents={"bad": "not-a-valid-spec"})


def test_load_config_missing_or_invalid(tmp_path):
    store = Store(tmp_path / "store")
    with pytest.raises(StoreError, match="no config"):
        store.load_config()
    store.ensure_dirs()
    store.config_path.write_text('{"schema_version": 2, "agents": {}}', encoding="utf-8")
    with pytest.raises(StoreError, match="invalid config"):
        store.load_config()


def test_validate_config_and_agent_specs():
    assert validate_config({"schema_version": 1, "agents": {"a": "pkg.mod:build"}}) == []
    errors = validate_config({"schema_version": 1, "agents": {"a": "bad spec"}, "extra": True})
    assert any("unknown field" in e for e in errors)
    assert any("expected 'module.path:factory'" in e for e in errors)
    assert validate_config({"schema_version": 1, "agents": []})[0].startswith("agents:")


def test_save_get_list_trace_and_reject_bad_ids(tmp_path):
    store = Store(tmp_path / "store")
    store.save_trace(sample_trace())
    store.save_trace(sample_trace("trc_second"))
    assert store.get_trace("trc_sample")["trace_id"] == "trc_sample"
    listed = store.list_traces()
    assert {t["trace_id"] for t in listed} == {"trc_sample", "trc_second"}
    assert store.db_path.exists()
    with pytest.raises(NotFoundError):
        store.get_trace("trc_missing")
    with pytest.raises(StoreError):
        store.get_trace("../escape")


def test_promote_trace_builds_case_from_events(tmp_path):
    store = Store(tmp_path / "store")
    store.save_trace(sample_trace())
    case = store.promote_trace(
        "trc_sample",
        name="lookup_order_case",
        assertions=[{"type": "tool_called", "name": "lookup"}],
        description="keeps lookup working",
        tags=["smoke"],
    )
    assert case["input"] == "Where is my order?"
    assert case["agent"] == "support"
    assert case["source_trace_id"] == "trc_sample"
    assert case["assertions"] == [{"type": "tool_called", "name": "lookup"}]
    assert [entry["request_hash"] for entry in case["llm_script"]] == [HASH_A, HASH_B]
    assert case["llm_script"][0]["response"]["tool_calls"][0]["name"] == "lookup"
    assert case["tool_script"] == [
        {"name": "lookup", "arguments": {"order_id": "A1"}, "result": {"ok": True, "content": {"x": 1}, "error": None}}
    ]
    assert store.case_path("lookup_order_case").exists()

    loaded = store.load_case("lookup_order_case")
    assert loaded == case
    assert [c["name"] for c in store.list_cases()] == ["lookup_order_case"]

    with pytest.raises(CaseExistsError):
        store.promote_trace("trc_sample", name="lookup_order_case", assertions=[])
    replaced = store.promote_trace(
        "trc_sample", name="lookup_order_case", assertions=[], overwrite=True
    )
    assert replaced["assertions"] == []


def test_promote_trace_rejects_failed_llm_call_without_reordering(tmp_path):
    store = Store(tmp_path / "store")
    trace = sample_trace()
    trace["status"] = "error"
    trace["events"][0]["response"] = None
    trace["events"][0]["error"] = "RuntimeError: provider down"
    store.save_trace(trace)
    with pytest.raises(StoreError, match="LLM call #1 has no recorded response"):
        store.promote_trace("trc_sample", name="broken_trace_case", assertions=[])


def test_promote_trace_rejects_malformed_events(tmp_path):
    store = Store(tmp_path / "store")
    trace = sample_trace()
    trace["events"] = "not-a-list"
    store.save_trace(trace)
    with pytest.raises(StoreError, match="'events' must be a list"):
        store.promote_trace("trc_sample", name="bad_shape", assertions=[])

    trace = sample_trace()
    del trace["events"][1]["arguments"]
    store.save_trace(trace)
    with pytest.raises(StoreError, match="tool_call event is missing arguments"):
        store.promote_trace("trc_sample", name="bad_tool_shape", assertions=[])


def test_promote_trace_errors(tmp_path):
    store = Store(tmp_path / "store")
    store.save_trace(sample_trace())
    with pytest.raises(CaseValidationError, match="expected one of"):
        store.promote_trace("trc_sample", name="case_one", assertions=[{"type": "made_up"}])
    with pytest.raises(StoreError):
        store.promote_trace("trc_sample", name="Bad Name", assertions=[])
    with pytest.raises(NotFoundError):
        store.promote_trace("trc_missing", name="case_two", assertions=[])


def test_validate_case_reports_multiple_problems():
    case = {
        "schema_version": 2,
        "name": "Bad Name",
        "agent": "",
        "input": 123,
        "tags": "not-a-list",
        "assertions": [{"type": "max_steps", "value": "three"}],
        "llm_script": [{"request_hash": "nope", "response": {"tool_calls": "bad"}}],
        "tool_script": [{"name": "", "arguments": [], "result": "bad"}],
        "unexpected": True,
    }
    errors = validate_case(case)
    joined = "\n".join(errors)
    assert "unknown field(s): unexpected" in joined
    assert "schema_version: expected 1" in joined
    assert "name: must match" in joined
    assert "agent: must be a non-empty string" in joined
    assert "input: must be a string" in joined
    assert "tags: must be a list" in joined
    assert "assertions[0].value" in joined
    assert "llm_script[0].request_hash" in joined
    assert "llm_script[0].response" in joined
    assert "tool_script[0].name" in joined
    assert "tool_script[0].result" in joined
    assert validate_case({"schema_version": 1})  # missing fields still produce a list


def test_list_cases_checks_filename_and_json(tmp_path):
    store = Store(tmp_path / "store")
    store.ensure_dirs()
    case = {
        "schema_version": 1,
        "name": "real_name",
        "agent": "support",
        "input": "hi",
        "assertions": [],
        "llm_script": [],
        "tool_script": [],
    }
    (store.cases_dir / "other_name.json").write_text(json.dumps(case), encoding="utf-8")
    with pytest.raises(CaseValidationError, match="does not match file name"):
        store.list_cases()
    (store.cases_dir / "bad.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(StoreError, match="cannot read"):
        store.list_cases()


def test_record_and_list_runs(tmp_path):
    store = Store(tmp_path / "store")
    assert store.list_runs() == []
    report = {
        "run_id": "run_1",
        "started_at": "2026-12-24T00:00:00Z",
        "finished_at": "2026-12-24T00:00:01Z",
        "strict": False,
        "summary": {"total": 2, "passed": 1, "failed": 1},
        "cases": [],
    }
    store.record_run(report)
    runs = store.list_runs()
    assert len(runs) == 1
    assert runs[0]["run_id"] == "run_1"
    assert runs[0]["total"] == 2 and runs[0]["passed"] == 1 and runs[0]["failed"] == 1
    assert runs[0]["strict"] == 0
