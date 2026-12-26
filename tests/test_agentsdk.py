"""The agent through the `openai` and `anthropic` packages, against scripted servers."""

from __future__ import annotations

import itertools
import json
import re
import sys
import threading
import time

import pytest

from gridcalc.agent import DROPPED, Agent, AgentError, model_names
from tests.test_agent import created
from tests.test_agent import model as model  # noqa: PLC0414 -- the fixture
from tests.test_agent import work as work  # noqa: PLC0414 -- the fixture

_ids = itertools.count()


class OpenAI:
    """Replies as the Responses API streams them, and what to look for in its requests."""

    name, path = "openai", "/v1/responses"
    too_long = (400, {"error": {"code": "context_length_exceeded", "message": "too big"}})

    @staticmethod
    def base(model):
        return model.base

    @staticmethod
    def _reply(output, status="completed", **extra):
        response = {
            "id": "r",
            "object": "response",
            "created_at": 0,
            "model": "m",
            "status": status,
            "output": output,
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
            "usage": {
                "input_tokens": 100,
                "input_tokens_details": {"cached_tokens": 60, "cache_write_tokens": 0},
                "output_tokens": 7,
                "output_tokens_details": {"reasoning_tokens": 0},
                "total_tokens": 107,
            },
            **extra,
        }
        return {"type": f"response.{status}", "sequence_number": 9, "response": response}

    @classmethod
    def say(cls, text, stop=None):
        item = {
            "type": "message",
            "id": f"msg{next(_ids)}",
            "role": "assistant",
            "status": "completed",
            "phase": "final_answer",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }
        added = {**item, "content": []}
        at = {"output_index": 0, "sequence_number": 1}
        extra = {}
        if stop:
            extra = {"status": "incomplete", "incomplete_details": {"reason": stop}}
        return [
            {"type": "response.output_item.added", "item": added, **at},
            *(
                {
                    "type": "response.output_text.delta",
                    "delta": c,
                    "item_id": item["id"],
                    "content_index": 0,
                    "logprobs": [],
                    **at,
                }
                for c in text
            ),
            cls._reply([item], **extra),
        ]

    @classmethod
    def cut(cls, text):
        return cls.say(text, "max_output_tokens")

    @classmethod
    def refuse(cls):
        return cls.say("", "content_filter")

    @classmethod
    def use(cls, *calls):
        reasoning = {
            "type": "reasoning",
            "id": f"rs{next(_ids)}",
            "summary": [],
            "encrypted_content": "secret",
        }
        items = [
            {
                "type": "function_call",
                "id": f"fc{next(_ids)}",
                "call_id": f"call{next(_ids)}",
                "name": name,
                "arguments": args if isinstance(args, str) else json.dumps(args),
                "status": "completed",
            }
            for name, args in calls
        ]
        return [cls._reply([reasoning, *items])]

    @staticmethod
    def results(body):
        return [i["output"] for i in body["input"] if i.get("type") == "function_call_output"]

    @staticmethod
    def reasoning(body):
        return [i["encrypted_content"] for i in body["input"] if i.get("type") == "reasoning"]

    @staticmethod
    def system(body):
        assert body["store"] is False
        assert body["input"][0]["role"] == "developer"
        return body["input"][0]["content"]

    @staticmethod
    def pairs(body):
        """The ids of the calls and of the results, which must match."""
        ids = lambda kind: [i["call_id"] for i in body["input"] if i.get("type") == kind]  # noqa: E731
        return ids("function_call"), ids("function_call_output")


class Anthropic:
    """The same for the Messages API."""

    name, path = "anthropic", "/v1/messages"
    too_long = (
        400,
        {
            "type": "error",
            "error": {"type": "invalid_request_error", "message": "prompt is too long: 9 > 8"},
        },
    )

    @staticmethod
    def base(model):
        return model.base.removesuffix("/v1")

    @staticmethod
    def _reply(blocks, stop):
        start = {
            "id": "msg",
            "type": "message",
            "role": "assistant",
            "model": "m",
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {
                "input_tokens": 30,
                "cache_read_input_tokens": 60,
                "cache_creation_input_tokens": 10,
                "output_tokens": 1,
            },
        }
        out = [{"type": "message_start", "message": start}]
        for i, (block, deltas) in enumerate(blocks):
            out.append({"type": "content_block_start", "index": i, "content_block": block})
            out += [{"type": "content_block_delta", "index": i, "delta": d} for d in deltas]
            out.append({"type": "content_block_stop", "index": i})
        end = {"stop_reason": stop, "stop_sequence": None}
        out.append({"type": "message_delta", "delta": end, "usage": {"output_tokens": 7}})
        return [*out, {"type": "message_stop"}]

    @staticmethod
    def _text(text):
        return {"type": "text", "text": ""}, [{"type": "text_delta", "text": c} for c in text]

    @classmethod
    def say(cls, text):
        return cls._reply([cls._text(text)], "end_turn")

    @classmethod
    def cut(cls, text):
        return cls._reply([cls._text(text), cls._call("describe_workbook", {})], "max_tokens")

    @classmethod
    def refuse(cls):
        return cls._reply([], "refusal")

    @staticmethod
    def _call(name, args):
        raw = args if isinstance(args, str) else json.dumps(args)
        block = {"type": "tool_use", "id": f"toolu{next(_ids)}", "name": name, "input": {}}
        parts = [{"type": "input_json_delta", "partial_json": p} for p in (raw[:3], raw[3:])]
        return block, parts

    @classmethod
    def use(cls, *calls):
        thinking = (
            {"type": "thinking", "thinking": "", "signature": ""},
            [{"type": "signature_delta", "signature": "secret"}],
        )
        return cls._reply([thinking, *(cls._call(*c) for c in calls)], "tool_use")

    @staticmethod
    def _blocks(body, kind):
        return [
            b
            for m in body["messages"]
            if isinstance(m["content"], list)
            for b in m["content"]
            if b["type"] == kind
        ]

    @classmethod
    def results(cls, body):
        return [b["content"] for b in cls._blocks(body, "tool_result")]

    @classmethod
    def reasoning(cls, body):
        return [b["signature"] for b in cls._blocks(body, "thinking")]

    @staticmethod
    def system(body):
        assert body["cache_control"] == {"type": "ephemeral"}
        return body["system"]

    @classmethod
    def pairs(cls, body):
        uses, results = (cls._blocks(body, k) for k in ("tool_use", "tool_result"))
        return [b["id"] for b in uses], [b["tool_use_id"] for b in results]


@pytest.fixture(params=[OpenAI, Anthropic], ids=lambda p: p.name)
def api(request, monkeypatch):
    pytest.importorskip(request.param.name)
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    return request.param


def make_agent(api, model, work, **kw):
    return Agent(work, "m", api.name, base=api.base(model), key="k", **kw)


def test_a_turn_runs_tools_until_the_model_answers(api, model, work) -> None:
    def edit(body):
        rev = re.search(r'"revision": "(\w+)"', api.results(body)[-1]).group(1)
        args = {"path": "a.json", "base_revision": rev, "cells": {"A1": 7}}
        return api.use(("edit_cells", args), ("shell", {"command": "ls"}))

    model.script = [api.use(created(work)), edit, api.say("Done.")]
    text, tools = [], []
    c = make_agent(
        api, model, work, on_text=text.append, on_tool=lambda name, args: tools.append(name)
    )
    turn = c.ask("go")
    assert (turn.outcome, turn.error, turn.text, turn.calls) == ("complete", "", "Done.", 3)
    assert ("".join(text), len(text)) == ("Done.", 5)
    assert tools == ["create_workbook", "edit_cells"]
    assert "70" in work.call("read_cells", {"path": "a.json", "targets": ["A2"]})
    used = turn.usage
    assert (used.requests, used.tokens_in, used.cached, used.tokens_out) == (3, 300, 180, 21)
    last = model.seen[-1]
    assert api.reasoning(last) == ["secret", "secret"]
    calls, results = api.pairs(last)
    assert calls == results and len(calls) == 3
    assert api.results(last)[-1] == "error: no tool named 'shell'"
    assert work.instructions in api.system(last)
    assert [t["name"] for t in last["tools"]] == list(work.tools)
    path, headers = model.headers[0]
    assert (path, headers["Authorization"]) == (api.path, "Bearer k")


def test_the_history_only_grows(api, model, work) -> None:
    """A changed prefix loses the cache, and reasoning tied to it is refused."""
    look = api.use(("read_cells", {"path": "a.json", "targets": ["A1"]}))
    model.script = [api.use(created(work)), look, api.say("One."), look, api.say("Two.")]
    c = make_agent(api, model, work)
    assert [c.ask("go").text, c.ask("more").text] == ["One.", "Two."]
    key = "input" if api is OpenAI else "messages"
    sent = [b[key] for b in model.seen]
    for old, new in itertools.pairwise(sent):
        assert new[: len(old)] == old and len(new) > len(old)


@pytest.mark.parametrize("shown", [False, True], ids=["before the reply", "during the reply"])
def test_stop_ends_a_request_at_once(api, model, work, shown) -> None:
    model.script = [[*(api.say("partial")[:4] if shown else ()), 30.0], api.say("again")]
    text, out = [], []
    c = make_agent(api, model, work, on_text=text.append)
    t = threading.Thread(target=lambda: out.append(c.ask("go")))
    t.start()
    end = time.monotonic() + 10
    while not (text if shown else model.seen):
        assert time.monotonic() < end
        time.sleep(0.01)
    time.sleep(0.1)
    began = time.monotonic()
    c.stop()
    t.join(10)
    assert time.monotonic() - began < 2
    assert (out[0].outcome, len(c.messages)) == ("stopped", 1)
    assert c.ask("more").text == "again"


def test_what_can_pass_is_retried(api, model, work) -> None:
    broken = api.use(created(work))[:-1]  # the stream ends without its last event
    model.script = [(500, {"error": {"message": "x"}}), (429, {}), broken, api.say("ok")]
    turn = make_agent(api, model, work).ask("go")
    assert (turn.outcome, turn.text, len(model.seen)) == ("complete", "ok", 4)


def test_a_refused_request_says_why(api, model, work) -> None:
    model.script = [(401, {"error": {"message": "bad key"}}), api.refuse()]
    c = make_agent(api, model, work)
    assert (c.ask("go").error, len(model.seen)) == ("http 401: bad key", 1)
    assert "refused" in c.ask("go").error


def test_no_server(api, work, monkeypatch) -> None:
    monkeypatch.setattr("gridcalc.agent.RETRY_DELAY_S", 0.001)
    c = Agent(work, "m", api.name, base="http://127.0.0.1:1", key="k")
    assert "network error" in c.ask("go").error


def test_a_full_context_drops_older_tool_output(api, model, work) -> None:
    look = api.use(("read_cells", {"path": "a.json", "targets": ["A1"]}))
    model.script = [api.use(created(work)), look, api.too_long, look, api.say("ok")]
    assert make_agent(api, model, work).ask("go").text == "ok"
    before, after, last = model.seen[2:]
    assert DROPPED not in api.results(before)
    assert [r == DROPPED for r in api.results(after)] == [True, False]
    assert api.reasoning(before) == ["secret", "secret"]
    assert api.reasoning(after) == []  # it was tied to the messages as they were
    assert api.reasoning(last) == ["secret"]
    for body in (after, last):
        calls, results = api.pairs(body)
        assert calls == results


def test_a_reply_cut_at_the_length_limit_runs_no_tools(api, model, work) -> None:
    model.script = [api.cut("par"), api.say("ok")]
    c = make_agent(api, model, work)
    turn = c.ask("go")
    assert (turn.outcome, turn.text, turn.calls) == ("truncated", "par", 0)
    assert c.ask("more").text == "ok"
    assert api.pairs(model.seen[1]) == ([], [])


def test_the_address_is_not_taken_from_the_environment(api, model, work, monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:1")
    model.script = [api.say("ok")]
    assert make_agent(api, model, work).ask("go").text == "ok"
    default = Agent(work, "m", api.name, key="k")
    assert str(default._client._client.base_url).rstrip("/") == default._provider.base


def test_a_missing_key_or_package_is_explained(api, model, work, monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_CONFIG_DIR", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    try:
        error = Agent(work, "m", api.name, base=api.base(model)).ask("go").error
    except AgentError as exc:
        error = str(exc)
    assert f"{api.name.upper()}_API_KEY is not set" in error
    monkeypatch.setitem(sys.modules, api.name, None)
    line = rf"needs the {api.name} package: pip install 'gridcalc\[extras\]'"
    with pytest.raises(AgentError, match=line):
        make_agent(api, model, work)


def test_model_names(api, model) -> None:
    assert model_names(api.name, api.base(model), "k") == ["large", "small"]
    assert model.gets[0][0].startswith("/v1/models")
    model.models = (401, {"error": {"message": "bad key"}})
    with pytest.raises(AgentError, match="bad key"):
        model_names(api.name, api.base(model), "k")
