"""The built-in agent against a scripted model server."""

from __future__ import annotations

import json
import re
import threading
import time
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from gridcalc import agent
from gridcalc.agent import DROPPED, Agent, AgentError, model_names
from gridcalc.mcptools import Workspace


def say(text, finish="stop"):
    return [{"choices": [{"delta": {"content": c}}]} for c in text] + [
        {
            "choices": [{"delta": {}, "finish_reason": finish}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2, "cost": 0.5},
        }
    ]


def use(*calls):
    """Tool calls, each argument string split in two as servers do."""
    out = []
    for i, (name, args) in enumerate(calls):
        raw = args if isinstance(args, str) else json.dumps(args)
        head = {"index": i, "id": f"id{i}", "function": {"name": name, "arguments": raw[:3]}}
        tail = {"index": i, "function": {"arguments": raw[3:]}}
        out += [{"choices": [{"delta": {"tool_calls": [d]}}]} for d in (head, tail)]
    return [*out, {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}]


class Model:
    """Answers each request with the next item of ``script``: events, (status, body), or a
    function of the request that returns either. A number in the events is a pause."""

    def __init__(self) -> None:
        self.script: list = []
        self.seen: list = []
        self.headers: list = []
        self.gets: list = []
        self.retry_after = ""
        self.models = (200, {"data": [{"id": "small"}, {"id": "large"}], "has_more": False})
        model = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                model.gets.append((self.path, self.headers))
                status, body = model.models
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                model.seen.append(body)
                model.headers.append((self.path, self.headers))
                item = model.script.pop(0)
                item = item(body) if callable(item) else item
                status, events = item if isinstance(item, tuple) else (200, item)
                try:
                    self.send_response(status)
                    if status != 200 and model.retry_after:
                        self.send_header("Retry-After", model.retry_after)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    if status != 200:
                        self.wfile.write(json.dumps(events).encode())
                        return
                    for e in events:
                        if isinstance(e, (int, float)):
                            time.sleep(e)
                        else:
                            head = f"event: {e['type']}\n" if "type" in e else ""
                            self.wfile.write(f"{head}data: {json.dumps(e)}\n\n".encode())
                except OSError:
                    pass  # the client left

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.block_on_close = False
        self.base = f"http://127.0.0.1:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()


@pytest.fixture
def model(monkeypatch):
    monkeypatch.setattr(agent, "RETRY_DELAY_S", 0.01)
    m = Model()
    yield m
    m.server.shutdown()
    m.server.server_close()


@pytest.fixture
def work(tmp_path):
    return Workspace(tmp_path, write=True)


def make_agent(model, work, **kw):
    return Agent(work, "m", "local", base=model.base, **kw)


def created(work, name="a.json"):
    return "create_workbook", {"path": name, "cells": {"A1": 2, "A2": "=A1*10"}}


def test_a_turn_runs_tools_until_the_model_answers(model, work) -> None:
    def edit(body):
        rev = re.search(r'"revision": "(\w+)"', body["messages"][-1]["content"]).group(1)
        return use(("edit_cells", {"path": "a.json", "base_revision": rev, "cells": {"A1": 7}}))

    model.script = [use(created(work)), edit, say("Done.")]
    text, tools, results = [], [], []
    c = make_agent(
        model,
        work,
        on_text=text.append,
        on_tool=lambda name, args: tools.append(name),
        on_result=lambda t, failed: results.append(failed),
    )
    turn = c.ask("go")
    assert (turn.outcome, turn.text, turn.calls) == ("complete", "Done.", 2)
    assert "".join(text) == "Done."
    assert tools == ["create_workbook", "edit_cells"]
    assert results == [False, False]
    assert (turn.usage.tokens_in, turn.usage.tokens_out, turn.usage.cost) == (10, 2, 0.5)
    assert "70" in work.call("read_cells", {"path": "a.json", "targets": ["A2"]})
    assert [m["role"] for m in c.messages] == [
        "system",
        "user",
        "assistant",
        "tool",
        "assistant",
        "tool",
        "assistant",
    ]


def test_it_offers_only_the_workspaces_tools_and_its_instructions(model, work) -> None:
    model.script = [say("hi")]
    make_agent(model, work, key="k").ask("go")
    body = model.seen[0]
    assert {t["function"]["name"] for t in body["tools"]} == set(work.tools)
    assert work.instructions in body["messages"][0]["content"]
    path, headers = model.headers[0]
    assert (path, headers["Authorization"]) == ("/v1/chat/completions", "Bearer k")


def test_failed_calls_are_reported_to_the_model(model, work, monkeypatch) -> None:
    def crash(args):
        raise RuntimeError("broken")

    tool = work.tools["read_cells"]
    monkeypatch.setitem(work.tools, "read_cells", agent_replace(tool, crash))
    model.script = [
        use(
            ("shell", {"command": "ls"}),
            ("describe_workbook", '{"path": '),
            ("describe_workbook", {"path": "none.json"}),
            ("read_cells", {"path": "a.json", "targets": ["A1"]}),
        ),
        say("ok"),
    ]
    assert make_agent(model, work).ask("go").outcome == "complete"
    sent = model.seen[1]["messages"]
    errors = [m["content"] for m in sent if m["role"] == "tool"]
    assert errors == [
        "error: no tool named 'shell'",
        "error: the arguments were not a JSON object",
        "error: no such file: none.json",
        "error: RuntimeError: broken",
    ]
    calls = next(m for m in sent if "tool_calls" in m)["tool_calls"]
    assert calls[1]["function"]["arguments"] == "{}"


def agent_replace(tool, run):
    from dataclasses import replace

    return replace(tool, run=run)


@pytest.mark.parametrize(
    "script", [[30.0], [*say("partial")[:3], 30.0]], ids=["before the reply", "during the reply"]
)
def test_stop_ends_a_request_at_once(model, work, script) -> None:
    model.script = [script, say("again")]
    c = make_agent(model, work)
    out = []
    t = threading.Thread(target=lambda: out.append(c.ask("go")))
    t.start()
    while not model.seen:
        time.sleep(0.01)
    time.sleep(0.1)
    began = time.monotonic()
    c.stop()
    t.join(10)
    assert time.monotonic() - began < 2
    assert out[0].outcome == "stopped"
    assert len(c.messages) == 1
    assert c.ask("more").text == "again"


def test_stop_ends_a_wait_between_retries(model, work, monkeypatch) -> None:
    monkeypatch.setattr(agent, "RETRY_DELAY_S", 30.0)
    model.script = [(503, {})]
    c = make_agent(model, work)
    out = []
    t = threading.Thread(target=lambda: out.append(c.ask("go")))
    t.start()
    while not model.seen:
        time.sleep(0.01)
    c.stop()
    t.join(5)
    assert out[0].outcome == "stopped"


def test_a_stopped_or_failed_turn_remembers_the_edits_it_made(model, work) -> None:
    c = make_agent(model, work, on_result=lambda text, failed: c.stop())
    model.script = [use(created(work), created(work, "b.json"))]
    turn = c.ask("go")
    assert (turn.outcome, turn.calls) == ("stopped", 2)
    assert [m["role"] for m in c.messages] == ["system", "user", "assistant", "tool", "tool"]
    assert "skipped" in c.messages[-1]["content"]
    assert not (work.root / "b.json").exists()

    d = make_agent(model, work)
    model.script = [use(created(work, "c.json")), (401, {"error": {"message": "bad key"}})]
    turn = d.ask("go")
    assert (turn.outcome, turn.error) == ("error", "http 401: bad key")
    assert d.messages[-1]["role"] == "tool"


def test_what_can_pass_is_retried(model, work) -> None:
    cut = [{"choices": [{"delta": {"tool_calls": []}}]}]
    model.script = [(429, {}), (502, {}), [{"error": {"message": "busy"}}], cut, say("ok")]
    assert make_agent(model, work).ask("go").text == "ok"
    model.script = [(503, {"error": {"message": "down"}})] * 5
    turn = make_agent(model, work).ask("go")
    assert (turn.outcome, turn.error) == ("error", "http 503: down")
    assert not model.script


def test_a_rate_limit_is_waited_out(model, work, monkeypatch) -> None:
    limit = (429, {"error": {"message": "slow down"}})
    model.script = [limit] * 6 + [say("ok")]
    assert make_agent(model, work).ask("go").text == "ok"

    monkeypatch.setattr(agent, "TOLD_S", 0.2)
    waits = []
    model.retry_after = "0.3"
    model.script = [limit, say("ok")]
    began = time.monotonic()
    assert make_agent(model, work, on_wait=waits.append).ask("go").text == "ok"
    assert time.monotonic() - began >= 0.3 and waits == [0.3]

    model.retry_after = "3600"
    model.script = [limit]
    assert "try again in 3600 s" in make_agent(model, work).ask("go").error

    model.retry_after = ""
    model.script = [(429, {"error": {"message": "no credit", "code": "insufficient_quota"}})]
    assert make_agent(model, work).ask("go").error == "http 429: no credit"


def test_retry_after_takes_a_number_or_a_date() -> None:
    assert agent._seconds("7") == 7
    assert 50 < agent._seconds(formatdate(time.time() + 60, usegmt=True)) <= 60
    assert [agent._seconds(v) for v in (None, "", "soon", "-1", "nan", "inf")] == [0] * 6


def test_a_result_too_long_for_the_context_is_cut(model, work) -> None:
    full = (400, {"error": {"code": "context_length_exceeded", "message": "too long"}})
    cells = {f"A{i}": "x" * 40 for i in range(1, 101)}
    work.call("create_workbook", {"path": "a.json", "cells": cells})
    read = use(("read_cells", {"path": "a.json", "targets": ["A1:A100"]}))
    model.script = [read, full, say("ok")]
    c = make_agent(model, work)
    assert c.ask("go").text == "ok"
    sent = model.seen[-1]["messages"][-1]["content"]
    assert "Ask for less" in sent and '"revision"' in sent and len(sent) < 300
    model.script = [read, full, full]
    assert "no longer fits" in make_agent(model, work).ask("go").error


def test_a_request_is_not_repeated_after_text_was_shown(model, work) -> None:
    model.script = [say("partial")[:3], say("again")]
    turn = make_agent(model, work).ask("go")
    assert (turn.outcome, turn.error) == ("error", "the reply ended early")
    assert len(model.seen) == 1


def test_no_server(model, work) -> None:
    model.server.shutdown()
    model.server.server_close()
    assert "no server answers" in make_agent(model, work).ask("go").error


def test_a_full_context_drops_older_tool_output(model, work) -> None:
    full = (400, {"error": {"code": "context_length_exceeded", "message": "too long"}})
    first = use(created(work))
    first[0]["choices"][0]["delta"]["reasoning_details"] = [{"index": 0, "text": "t"}]
    model.script = [first, use(created(work, "b.json")), full, say("ok")]
    c = make_agent(model, work)
    assert c.ask("go").text == "ok"
    sent = [m["content"] for m in model.seen[-1]["messages"] if m["role"] == "tool"]
    assert sent[0] == DROPPED
    assert "revision" in sent[1]
    assert "reasoning_details" in model.seen[2]["messages"][2]
    assert "reasoning_details" not in model.seen[3]["messages"][2]
    assert DROPPED not in json.dumps(c.messages)
    model.script = [full]
    d = make_agent(model, work)
    assert "no longer fits" in d.ask("go").error


def test_a_looping_model_stops_at_the_cap(model, work, monkeypatch) -> None:
    monkeypatch.setattr(agent, "MAX_TOOL_CALLS", 3)
    look = ("describe_workbook", {"path": "none.json"})
    model.script = [use(look, look), use(look, look)]
    c = make_agent(model, work)
    turn = c.ask("go")
    assert (turn.outcome, turn.calls) == ("truncated", 4)
    assert "limit of tool calls" in c.messages[-1]["content"]


def test_a_reply_cut_at_the_length_limit_runs_no_tools(model, work) -> None:
    events = use(created(work))
    events[-1]["choices"][0]["finish_reason"] = "length"
    model.script = [events]
    c = make_agent(model, work)
    turn = c.ask("go")
    assert (turn.outcome, turn.calls) == ("truncated", 0)
    assert c.messages[-1] == {"role": "assistant", "content": ""}


def test_reasoning_goes_back_as_it_came(model, work) -> None:
    def think(**d):
        return {"choices": [{"delta": {"reasoning_details": [{"index": 0, **d}]}}]}

    events = [
        think(type="reasoning.text", text="a", signature=None),
        think(type="reasoning.text", text="b", signature="s"),
        *use(created(work)),
    ]
    model.script = [events, say("ok")]
    make_agent(model, work).ask("go")
    assert model.seen[1]["messages"][2]["reasoning_details"] == [
        {"index": 0, "type": "reasoning.text", "text": "ab", "signature": "s"}
    ]


def test_malformed_events_are_ignored(model, work) -> None:
    junk = ["x", [], {"choices": {}}, {"choices": [3]}, {"choices": [{"delta": 4}]}]
    junk += [{"choices": [{"delta": {"tool_calls": [5, {"index": -1}, {"index": 1e9}]}}]}]
    model.script = [[*junk, *say("ok")]]
    turn = make_agent(model, work).ask("go")
    assert (turn.outcome, turn.text, turn.calls) == ("complete", "ok", 0)


def test_a_missing_key_or_bad_address_is_refused(work, monkeypatch) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    with pytest.raises(AgentError, match="OPENROUTER_API_KEY is not set"):
        Agent(work, "m")
    with pytest.raises(AgentError, match="not an http"):
        Agent(work, "m", "local", base="file:///etc/passwd")


def test_edits_sent_in_one_reply_follow_each_other(model, work) -> None:
    rev = json.loads(work.call(*created(work)))["revision"]

    def edit(cell, base=rev):
        return "edit_cells", {"path": "a.json", "base_revision": base, "cells": {cell: 1}}

    model.script = [use(edit("B1"), edit("B2"), edit("B3")), use(edit("B4")), say("ok")]
    c = make_agent(model, work)
    c.ask("go")
    results = [m["content"] for m in c.messages if m["role"] == "tool"]
    assert [r.startswith("error") for r in results] == [False, False, False, True]
    assert "changed" in results[3]  # a later reply has seen the new revision


def test_another_programs_edit_still_refuses_the_next_one(model, work) -> None:
    rev = json.loads(work.call(*created(work)))["revision"]
    seen = []

    def between(text, failed):
        seen.append(failed)
        if len(seen) == 1:
            path = work.root / "a.json"
            path.write_text(path.read_text() + " ")

    args = {"path": "a.json", "base_revision": rev, "cells": {"B1": 1}}
    model.script = [use(("edit_cells", args), ("edit_cells", args)), say("ok")]
    make_agent(model, work, on_result=between).ask("go")
    assert seen == [False, True]


def test_the_providers_own_error_is_shown(model, work) -> None:
    error = {"message": "Provider returned error", "metadata": {"raw": "no such voice"}}
    model.script = [(400, {"error": error})]
    assert make_agent(model, work).ask("go").error == (
        "http 400: Provider returned error (no such voice)"
    )


def test_model_names(model) -> None:
    assert model_names("local", model.base, "k") == ["large", "small"]
    model_names("openrouter", model.base, "k")
    (local, headers), (router, _) = model.gets
    assert (local, headers["Authorization"]) == ("/v1/models", "Bearer k")
    assert router == "/v1/models?supported_parameters=tools"
    batch = {"id": "batch", "endpoints": ["/api/v1/batches"]}
    model.models = (200, {"data": [batch, {"id": "a", "endpoints": ["/api/v1/chat/completions"]}]})
    assert model_names("local", model.base) == ["a"]
    for body, why in [((401, {"error": {"message": "bad key"}}), "bad key"), ((200, []), "read")]:
        model.models = body
        with pytest.raises(AgentError, match=why):
            model_names("local", model.base)
    with pytest.raises(AgentError):
        model_names("local", "http://127.0.0.1:1")
