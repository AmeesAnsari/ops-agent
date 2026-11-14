"""Tests for the tools and the loop's guardrails. No API calls: the model is faked."""

from types import SimpleNamespace

import pytest

from ops_agent.agent import Limits, investigate
from ops_agent.replay import ScriptedClient
from ops_agent.tools import TOOLS, ToolInputError, api_tools, run_tool


# ---------------------------------------------------------------- tools


def test_metrics_show_the_step_change():
    out = run_tool("get_metrics", {"service": "checkout-api", "metric": "latency_p95_ms", "minutes": 120})
    assert "at 09:15" in out


def test_logs_are_fenced_and_filtered():
    out = run_tool("search_logs", {"service": "checkout-api", "level": "ERROR", "contains": "pool size 5"})
    assert out.startswith("14 matching ERROR lines") and "<log_lines>" in out


def test_deploy_window():
    assert "DB_POOL_MAX 50 -> 5" in run_tool("get_deploys", {"service": "checkout-api", "minutes": 60})
    assert run_tool("get_deploys", {"service": "checkout-api", "minutes": 30}).startswith("No deploys")


@pytest.mark.parametrize("name,args,message", [
    ("get_metrics", {"service": "billing", "metric": "latency_p95_ms", "minutes": 60}, "choose one of"),
    ("get_metrics", {"service": "checkout-api", "metric": "latency_p95_ms"}, "missing required"),
    ("get_metrics", {"service": "checkout-api", "metric": "latency_p95_ms", "minutes": 2}, "between 5 and 1440"),
    ("get_deploys", {"service": "checkout-api", "minutes": "60"}, "must be an integer"),
    ("list_services", {"verbose": True}, "unknown argument"),
    ("restart_service", {}, "unknown tool"),
])
def test_bad_calls_get_actionable_errors(name, args, message):
    with pytest.raises(ToolInputError, match=message):
        run_tool(name, args)


def test_api_tools_are_strict_and_free_of_unsupported_keywords():
    import json
    for tool in api_tools():
        assert tool["strict"] is True
        text = json.dumps(tool)
        assert "minimum" not in text and "maxLength" not in text
    assert "maximum" in json.dumps(TOOLS)  # still enforced client-side


def test_every_tool_is_read_only():
    writes = ("restart", "delete", "update", "set_", "create", "rollback", "scale")
    assert not [t["name"] for t in TOOLS if t["name"].startswith(writes)]


# ---------------------------------------------------------------- loop


def tool_use(name, args, i=1):
    return SimpleNamespace(type="tool_use", id=f"t{i}", name=name, input=args)


def reply(content, stop, i=100, o=20):
    return SimpleNamespace(content=content, stop_reason=stop,
                           usage=SimpleNamespace(input_tokens=i, output_tokens=o, cache_read_input_tokens=0))


class FakeClient:
    def __init__(self, replies):
        self.replies, self.requests = list(replies), []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **kwargs):
        # Snapshot: the agent keeps appending to the same messages list after this call.
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        return self.replies.pop(0)


def test_offline_replay_runs_end_to_end():
    result = investigate("checkout is slow", ScriptedClient())
    assert result.stopped_because == "done"
    assert all(c.ok for c in result.calls) and len(result.calls) == 8
    assert "DB_POOL_MAX" in result.report


def test_invalid_args_go_back_as_error_results():
    client = FakeClient([
        reply([tool_use("get_metrics", {"service": "nope", "metric": "x", "minutes": 1})], "tool_use"),
        reply([SimpleNamespace(type="text", text="done")], "end_turn"),
    ])
    result = investigate("q", client)
    sent = client.requests[1]["messages"][-1]["content"][0]
    assert sent["is_error"] is True and "Invalid call" in sent["content"]
    assert result.stopped_because == "done" and result.calls[0].ok is False


def test_parallel_results_return_in_one_message():
    client = FakeClient([
        reply([tool_use("list_services", {}, 1), tool_use("get_deploys", {"service": "checkout-api", "minutes": 60}, 2)],
              "tool_use"),
        reply([SimpleNamespace(type="text", text="done")], "end_turn"),
    ])
    investigate("q", client)
    last = client.requests[1]["messages"][-1]
    assert last["role"] == "user" and [r["tool_use_id"] for r in last["content"]] == ["t1", "t2"]


def test_turn_limit_stops_a_looping_model():
    loop = [reply([tool_use("list_services", {}, n)], "tool_use") for n in range(10)]
    result = investigate("q", FakeClient(loop), limits=Limits(max_turns=3))
    assert result.stopped_because == "turn_limit" and result.turns == 3


def test_repeated_identical_calls_are_refused():
    loop = [reply([tool_use("list_services", {}, n)], "tool_use") for n in range(3)]
    loop.append(reply([SimpleNamespace(type="text", text="done")], "end_turn"))
    result = investigate("q", FakeClient(loop), limits=Limits(max_identical_calls=2))
    assert [c.ok for c in result.calls] == [True, True, False]


def test_token_budget_stops_the_run():
    loop = [reply([tool_use("list_services", {}, n)], "tool_use", i=60_000, o=1_000) for n in range(5)]
    result = investigate("q", FakeClient(loop), limits=Limits(max_total_tokens=100_000))
    assert result.stopped_because == "token_budget" and result.turns == 2


def test_refusal_is_reported_not_crashed():
    result = investigate("q", FakeClient([reply([], "refusal")]))
    assert result.stopped_because == "refusal" and "declined" in result.report


def test_request_shape():
    client = FakeClient([reply([SimpleNamespace(type="text", text="ok")], "end_turn")])
    result = investigate("q", client)
    req = client.requests[0]
    assert req["model"] == "claude-opus-5-5" and req["output_config"] == {"effort": "medium"}
    assert req["fallbacks"] == "default" and "server-side-fallback-2026-07-01" in req["betas"]
    assert "thinking" not in req and "temperature" not in req and "tool_choice" not in req
    assert result.cost_usd == pytest.approx(100 / 1e6 * 4 + 20 / 1e6 * 20)
