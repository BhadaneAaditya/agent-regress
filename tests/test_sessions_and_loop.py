from __future__ import annotations

import json

import pytest

from agent_regress import (
    ModelResponse,
    PolicyDecision,
    RecordingSession,
    ReplaySession,
    Store,
    ToolCall,
    ToolLoopAgent,
    ToolResult,
    ToolSpec,
)
from agent_regress.loop import MaxStepsExceeded
from agent_regress.session import RecordingError, ReplayDriftError, ScriptExhaustedError


class ScriptedModel:
    def __init__(self, responses):
        self._responses = list(responses)
        self.requests = []

    def complete(self, messages, tools):
        self.requests.append((messages, tools))
        if not self._responses:
            raise AssertionError("scripted model ran out of responses")
        return self._responses.pop(0)


def call_response(name, arguments, call_id="call_1"):
    return ModelResponse(tool_calls=[ToolCall(id=call_id, name=name, arguments=arguments)])


def add_tool(executed):
    def add(a, b):
        executed.append((a, b))
        return {"sum": a + b}

    return ToolSpec(
        name="add",
        description="Add two numbers.",
        parameters={
            "type": "object",
            "required": ["a", "b"],
            "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
        },
        fn=add,
    )


def make_agent(tools, **kwargs):
    return ToolLoopAgent(
        tools=tools,
        system_prompt="You are a calculator.",
        max_steps=kwargs.pop("max_steps", 4),
        **kwargs,
    )


def record_run(store, agent, responses, input_text="add 2 and 3", trace_id="trc_test_run"):
    model = ScriptedModel(responses)
    with RecordingSession(
        agent="calc",
        model=model,
        input_text=input_text,
        name="calc_test",
        store=store,
        trace_id=trace_id,
    ) as session:
        output = agent.run(input_text, session)
        session.set_output(output)
    return session, model


def test_recording_session_captures_llm_and_tool_events(tmp_path):
    store = Store(tmp_path / "store")
    executed = []
    agent = make_agent([add_tool(executed)])
    session, model = record_run(
        store, agent, [call_response("add", {"a": 2, "b": 3}), ModelResponse(content="sum is 5")]
    )

    assert executed == [(2, 3)]
    assert session.saved_path is not None and session.saved_path.exists()
    trace = store.get_trace("trc_test_run")
    assert trace["status"] == "ok"
    assert trace["final_output"] == "sum is 5"
    assert trace["agent"] == "calc"
    assert [event["type"] for event in trace["events"]] == ["llm_call", "tool_call", "llm_call"]
    first_llm = trace["events"][0]
    assert first_llm["request_hash"].startswith("sha256:")
    assert first_llm["response"]["tool_calls"][0]["name"] == "add"
    assert first_llm["tools"][0]["function"]["name"] == "add"
    tool_event = trace["events"][1]
    assert tool_event["name"] == "add"
    assert tool_event["arguments"] == {"a": 2, "b": 3}
    assert tool_event["result"] == {"ok": True, "content": {"sum": 5}, "error": None}
    assert len(model.requests) == 2
    assert store.db_path.exists()
    assert [item["trace_id"] for item in store.list_traces()] == ["trc_test_run"]


def test_recording_tool_exception_is_recorded_as_result(tmp_path):
    store = Store(tmp_path / "store")
    executed = []

    def explode():
        raise RuntimeError("boom")

    tool = ToolSpec(
        name="explode",
        description="Always fails.",
        parameters={"type": "object", "properties": {}},
        fn=explode,
    )
    agent = make_agent([tool])
    session, _ = record_run(
        store,
        agent,
        [call_response("explode", {}), ModelResponse(content="the tool failed")],
        trace_id="trc_tool_error",
    )
    trace = session.trace
    assert trace["status"] == "ok"
    assert trace["final_output"] == "the tool failed"
    tool_event = trace["events"][1]
    assert tool_event["result"]["ok"] is False
    assert "RuntimeError: boom" in tool_event["result"]["error"]
    assert executed == []


def test_unknown_tool_is_not_recorded_as_an_executed_call(tmp_path):
    store = Store(tmp_path / "store")
    agent = make_agent([add_tool([])])
    session, _ = record_run(
        store,
        agent,
        [call_response("missing_tool", {"x": 1}), ModelResponse(content="recovered")],
        trace_id="trc_unknown_tool",
    )
    trace = session.trace
    assert [event["type"] for event in trace["events"]] == ["llm_call", "llm_call"]
    second_request_messages = trace["events"][1]["messages"]
    tool_message = second_request_messages[-1]
    assert tool_message["role"] == "tool"
    assert json.loads(tool_message["content"])["ok"] is False
    assert "unknown tool: missing_tool" in json.loads(tool_message["content"])["error"]


def test_policy_blocks_whole_batch_before_any_side_effect(tmp_path):
    store = Store(tmp_path / "store")
    executed = []

    def delete():
        executed.append("delete")
        return {"deleted": True}

    delete_tool = ToolSpec(
        name="delete", description="Delete.", parameters={"type": "object", "properties": {}}, fn=delete
    )
    agent = make_agent(
        [add_tool(executed), delete_tool],
        before_tool_call=lambda call, state: (
            PolicyDecision.block("deletes are forbidden", response="I cannot delete that.")
            if call.name == "delete"
            else PolicyDecision.allow()
        ),
    )
    responses = [
        ModelResponse(
            tool_calls=[
                ToolCall(id="c1", name="add", arguments={"a": 1, "b": 2}),
                ToolCall(id="c2", name="delete", arguments={}),
            ]
        ),
        ModelResponse(content="this response must not be requested"),
    ]
    session, model = record_run(store, agent, responses, trace_id="trc_policy_block")
    assert executed == []  # add was allowed, but nothing runs when a sibling call is blocked
    assert len(model.requests) == 1  # short-circuits deterministically
    assert session.trace["final_output"] == "I cannot delete that."
    assert [event["type"] for event in session.trace["events"]] == ["llm_call"]


def test_policy_block_can_feed_error_back_and_continue(tmp_path):
    store = Store(tmp_path / "store")
    executed = []
    agent = make_agent(
        [add_tool(executed)],
        before_tool_call=lambda call, state: PolicyDecision.block("add is disabled"),
        stop_on_policy_block=False,
    )
    session, _ = record_run(
        store,
        agent,
        [call_response("add", {"a": 1, "b": 2}), ModelResponse(content="sorry, disabled")],
        trace_id="trc_policy_continue",
    )
    assert executed == []
    assert session.trace["final_output"] == "sorry, disabled"
    assert [event["type"] for event in session.trace["events"]] == ["llm_call", "llm_call"]
    tool_message = session.trace["events"][1]["messages"][-1]
    assert "add is disabled" in tool_message["content"]


def test_filter_hides_tool_fields_from_model_but_finalizer_sees_raw_state(tmp_path):
    store = Store(tmp_path / "store")
    raw_token = "CANARY-ABC123"

    def fetch():
        return {"public": "hello", "api_token": raw_token}

    def filter_result(name, result):
        content = dict(result.content)
        content["api_token"] = "[REDACTED]"
        return ToolResult(ok=True, content=content)

    def finalize(content, state):
        for call in state.successful_calls("fetch"):
            secret = call["result"]["content"]["api_token"]
            content = content.replace(secret, "[REDACTED]")
        return content

    tool = ToolSpec(
        name="fetch", description="Fetch.", parameters={"type": "object", "properties": {}}, fn=fetch
    )
    agent = make_agent([tool], tool_result_filter=filter_result, finalize=finalize)
    session, _ = record_run(
        store,
        agent,
        [call_response("fetch", {}), ModelResponse(content=f"the token is {raw_token}")],
        trace_id="trc_filter",
    )
    assert session.trace["final_output"] == "the token is [REDACTED]"
    second_request = session.trace["events"][2]["messages"]
    tool_message = second_request[-1]
    assert "[REDACTED]" in tool_message["content"]
    assert raw_token not in tool_message["content"]


def test_max_steps_exceeded_is_saved_as_error_trace(tmp_path):
    store = Store(tmp_path / "store")
    executed = []
    agent = make_agent([add_tool(executed)], max_steps=1)
    session = RecordingSession(
        agent="calc", model=ScriptedModel([call_response("add", {"a": 1, "b": 1})]),
        input_text="loop forever", store=store, trace_id="trc_max_steps",
    )
    with pytest.raises(MaxStepsExceeded):
        with session:
            output = agent.run("loop forever", session)
            session.set_output(output)
    trace = store.get_trace("trc_max_steps")
    assert trace["status"] == "error"
    assert "MaxStepsExceeded" in trace["error"]
    assert [event["type"] for event in trace["events"]] == ["llm_call", "tool_call"]


def test_model_error_is_recorded_and_session_closes(tmp_path):
    store = Store(tmp_path / "store")

    class FailingModel:
        def complete(self, messages, tools):
            raise RuntimeError("provider down")

    session = RecordingSession(
        agent="calc", model=FailingModel(), input_text="hi", store=store, trace_id="trc_model_error"
    )
    with pytest.raises(RuntimeError):
        with session:
            agent = make_agent([])
            agent.run("hi", session)
    trace = session.trace
    assert trace["status"] == "error"
    assert "RuntimeError: provider down" in trace["error"]
    assert trace["events"][0]["type"] == "llm_call"
    assert trace["events"][0]["response"] is None
    assert "provider down" in trace["events"][0]["error"]
    with pytest.raises(RecordingError):
        session.complete([], [])
    with pytest.raises(RecordingError):
        session.__enter__()


def test_recording_redacts_env_secrets_in_saved_trace(tmp_path, monkeypatch):
    secret = "super-secret-value-98765"
    monkeypatch.setenv("AGENT_REGRESS_TEST_SECRET", secret)
    store = Store(tmp_path / "store")
    executed = []
    agent = make_agent([add_tool(executed)])

    class LeakyModel:
        def __init__(self):
            self.count = 0

        def complete(self, messages, tools):
            self.count += 1
            if self.count == 1:
                return call_response("add", {"a": 1, "b": 2})
            return ModelResponse(content=f"the secret is {secret}")

    with RecordingSession(
        agent="calc",
        model=LeakyModel(),
        input_text=f"my key is {secret}",
        store=store,
        trace_id="trc_redacted",
        redact_env=["AGENT_REGRESS_TEST_SECRET"],
    ) as session:
        output = agent.run("my key is " + secret, session)
        session.set_output(output)
    raw_text = (tmp_path / "store" / "traces" / "trc_redacted.json").read_text(encoding="utf-8")
    assert secret not in raw_text
    assert "[REDACTED:AGENT_REGRESS_TEST_SECRET]" in raw_text
    assert session.trace["final_output"] == "the secret is [REDACTED:AGENT_REGRESS_TEST_SECRET]"


def test_replay_session_never_calls_tool_fn_and_reports_drift(tmp_path):
    store = Store(tmp_path / "store")
    executed = []
    agent = make_agent([add_tool(executed)])
    record_run(store, agent, [call_response("add", {"a": 2, "b": 3}), ModelResponse(content="sum is 5")])
    case = store.promote_trace("trc_test_run", name="calc_case", assertions=[])
    first_request_messages = store.get_trace("trc_test_run")["events"][0]["messages"]
    executed.clear()  # only the recording-time run has executed so far

    replay = ReplaySession(case)
    first = replay.complete(first_request_messages, [])
    # Passing [] for tools changes the request hash compared with the recording.
    assert first.tool_calls[0].name == "add"
    assert len(replay.drift) == 1 and replay.drift[0]["kind"] == "llm_request_changed"

    def must_not_run(args):
        raise AssertionError("replay must not execute real tool code")

    result = replay.call_tool("add", {"a": 2, "b": 3}, must_not_run)
    assert result == ToolResult(ok=True, content={"sum": 5}, error=None)
    second = replay.complete([], [])
    assert second.content == "sum is 5"
    assert replay.llm_calls == 2
    assert replay.unused_llm_responses == 0
    assert replay.unused_tool_results == 0
    assert executed == []  # only the recording-time run executed the tool


def test_replay_strict_mode_and_exhaustion(tmp_path):
    store = Store(tmp_path / "store")
    executed = []
    agent = make_agent([add_tool(executed)])
    record_run(store, agent, [call_response("add", {"a": 2, "b": 3}), ModelResponse(content="sum is 5")])
    case = store.promote_trace("trc_test_run", name="calc_case", assertions=[])
    first_messages = store.get_trace("trc_test_run")["events"][0]["messages"]
    recorded_tools = store.get_trace("trc_test_run")["events"][0]["tools"]

    strict = ReplaySession(case, strict=True)
    with pytest.raises(ReplayDriftError):
        strict.complete([{"role": "user", "content": "changed"}], [])
    assert strict.llm_calls == 1
    assert strict.drift[0]["kind"] == "llm_request_changed"

    lenient = ReplaySession(case)
    lenient.complete(first_messages, recorded_tools)
    assert lenient.drift == []
    lenient.complete([], [])
    with pytest.raises(ScriptExhaustedError):
        lenient.complete([], [])

    tool_drift = ReplaySession(case)
    result = tool_drift.call_tool("other_tool", {"x": 1})
    assert result.ok  # lenient mode serves the recorded result and records the drift
    assert tool_drift.drift[0]["kind"] == "tool_call_changed"
    with pytest.raises(ScriptExhaustedError):
        tool_drift.call_tool("add", {"a": 1, "b": 1})

    strict_tool = ReplaySession(case, strict=True)
    with pytest.raises(ReplayDriftError):
        strict_tool.call_tool("other_tool", {"x": 1})


def test_replay_returns_fresh_copies_of_frozen_entries(tmp_path):
    store = Store(tmp_path / "store")
    agent = make_agent([add_tool([])])
    record_run(store, agent, [call_response("add", {"a": 2, "b": 3}), ModelResponse(content="sum is 5")])
    case = store.promote_trace("trc_test_run", name="calc_case", assertions=[])
    first_messages = store.get_trace("trc_test_run")["events"][0]["messages"]
    recorded_tools = store.get_trace("trc_test_run")["events"][0]["tools"]

    first = ReplaySession(case)
    response = first.complete(first_messages, recorded_tools)
    response.tool_calls[0].arguments["a"] = 999
    result = first.call_tool("add", {"a": 2, "b": 3})
    result.content["sum"] = 999
    first.complete([], [])

    fresh = ReplaySession(case)
    fresh_messages = store.get_trace("trc_test_run")["events"][0]["messages"]
    second_response = fresh.complete(fresh_messages, recorded_tools)
    assert second_response.tool_calls[0].arguments["a"] == 2
    second_result = fresh.call_tool("add", {"a": 2, "b": 3})
    assert second_result.content["sum"] == 5
