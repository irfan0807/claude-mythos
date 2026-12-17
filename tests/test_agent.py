"""Tests for the agent loop with a scripted fake model (no API calls)."""

from types import SimpleNamespace as NS

import pytest

from host.agent import BASH_TOOL, EventLog, run_agent
from host.sandbox import LocalSandbox


def text(t):
    return NS(type="text", text=t)


def tool_use(id_, **inp):
    return NS(type="tool_use", id=id_, name="bash", input=inp)


def message(*blocks, stop="tool_use"):
    return NS(content=list(blocks), stop_reason=stop, stop_details=None,
              usage=NS(input_tokens=10, output_tokens=5))


class FakeClient:
    """Mimics client.beta.messages.stream(...) and records every request."""

    def __init__(self, script):
        self.script = list(script)
        self.requests = []
        outer = self

        class _Stream:
            def __init__(self, msg):
                self.msg = msg
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def get_final_message(self):
                return self.msg

        class _Messages:
            def stream(self, **params):
                # snapshot: run_agent keeps appending to the same list
                outer.requests.append({**params, "messages": list(params["messages"])})
                return _Stream(outer.script.pop(0))

        self.beta = NS(messages=_Messages())


@pytest.fixture()
def sandbox(tmp_path):
    with LocalSandbox(tmp_path) as client:
        yield client


def test_loop_runs_commands_and_feeds_results_back(sandbox):
    fake = FakeClient([
        message(text("Let me check."), tool_use("t1", command="python3 -c 'print(41+1)'")),
        message(tool_use("t2", command="cd /; pwd"), tool_use("t3", command="pwd")),
        message(text("Done: the answer is 42."), stop="end_turn"),
    ])
    result = run_agent("compute 41+1", sandbox, client=fake, log=EventLog(console=None))

    assert result.stop == "end_turn" and result.turns == 3
    assert result.final_text == "Done: the answer is 42."

    first = fake.requests[0]
    assert first["tools"] == [BASH_TOOL] and first["model"] == "claude-opus-5-5"
    assert first["fallbacks"] == "default"

    # Turn 2 request carries the tool_result for t1, with the real output.
    results_1 = fake.requests[1]["messages"][-1]["content"]
    assert results_1[0]["tool_use_id"] == "t1" and "42" in results_1[0]["content"]

    # Both parallel calls come back in ONE user message, in order, and the
    # second sees the cwd change made by the first (same persistent shell).
    results_2 = fake.requests[2]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in results_2] == ["t2", "t3"]
    assert results_2[1]["content"].strip() == "/"


def test_declined_command_is_not_run(sandbox, tmp_path):
    fake = FakeClient([
        message(tool_use("t1", command="touch should_not_exist")),
        message(text("ok"), stop="end_turn"),
    ])
    run_agent("x", sandbox, client=fake, approve=lambda cmd: False, log=EventLog(console=None))
    res = fake.requests[1]["messages"][-1]["content"][0]
    assert res["is_error"] and "declined" in res["content"]
    assert not (tmp_path / "should_not_exist").exists()


def test_refusal_and_max_tokens_stop_without_running_tools(sandbox, tmp_path):
    fake = FakeClient([message(tool_use("t1", command="touch nope"), stop="max_tokens")])
    r = run_agent("x", sandbox, client=fake, log=EventLog(console=None))
    assert r.stop == "max_tokens" and not (tmp_path / "nope").exists()

    fake = FakeClient([message(text("no"), stop="refusal")])
    assert run_agent("x", sandbox, client=fake, log=EventLog(console=None)).stop == "refusal"


def test_max_turns_cap(sandbox):
    fake = FakeClient([message(tool_use(f"t{i}", command="true")) for i in range(3)])
    r = run_agent("loop", sandbox, client=fake, max_turns=3, log=EventLog(console=None))
    assert r.stop == "max_turns" and len(fake.requests) == 3


def test_event_log_is_jsonl(sandbox, tmp_path):
    import json
    path = tmp_path / "log.jsonl"
    fake = FakeClient([message(tool_use("t1", command="echo hi")),
                       message(text("bye"), stop="end_turn")])
    log = EventLog(path=path, console=None)
    run_agent("x", sandbox, client=fake, log=log)
    log.close()
    types = [json.loads(line)["type"] for line in path.read_text().splitlines()]
    assert types == ["session_start", "turn", "tool_call", "tool_result",
                     "turn", "assistant_text", "session_end"]
