"""A scripted ACP agent for `test_acp.py`. The last line of a prompt is a JSON list of steps."""

import json
import subprocess
import sys
import time

FLAGS = set(sys.argv[1:])
state = {"id": 0, "mcp": None, "cancelled": False}


def send(**message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


def update(**fields):
    send(method="session/update", params={"sessionId": "s1", "update": fields})


def ask(method, params):
    """A request to the client; its answer."""
    state["id"] += 1
    send(id=f"a{state['id']}", method=method, params=params)
    while True:
        message = json.loads(sys.stdin.readline())
        if message.get("method") == "session/cancel":
            state["cancelled"] = True
        elif message.get("id") == f"a{state['id']}":
            return message.get("result", message.get("error"))


def mcp(method, params):
    """A request to gridcalc's MCP server."""
    line = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    state["mcp"].stdin.write(line + "\n")
    state["mcp"].stdin.flush()
    return json.loads(state["mcp"].stdout.readline())["result"]


def start_mcp(server):
    env = {e["name"]: e["value"] for e in server["env"]}
    command = [server["command"], *server["args"]]
    state["name"] = server["name"]
    state["mcp"] = subprocess.Popen(
        command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    mcp("initialize", {"protocolVersion": "2025-06-18"})


def options(kinds):
    return [{"optionId": f"id-{k}", "name": k, "kind": k} for k in kinds]


def edit(cells):
    """Edit at the current revision, reported as Claude's adapter does."""
    look = mcp("tools/call", {"name": "describe_workbook", "arguments": {}})
    revision = json.loads(look["content"][0]["text"])["revision"]
    args = {"base_revision": revision, "cells": cells}
    name = f"mcp__{state['name']}__edit_cells"
    update(sessionUpdate="tool_call", toolCallId="e", title="gridcalc", name=name)
    call = {"toolCallId": "e"}
    kinds = ["allow_always", "allow_once", "reject_once"]
    params = {"sessionId": "s1", "toolCall": call, "options": options(kinds)}
    assert ask("session/request_permission", params)["outcome"]["optionId"] == "id-allow_once"
    mcp("tools/call", {"name": "edit_cells", "arguments": args})
    update(sessionUpdate="tool_call_update", toolCallId="e", status="completed")


def run(step):
    kind, *rest = step
    if kind == "say":
        update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": rest[0]})
    elif kind == "edit":
        edit(rest[0])
    elif kind == "call":
        result = mcp("tools/call", {"name": rest[0], "arguments": rest[1]})
        run(["say", f"<{result['content'][0]['text']}>"])
    elif kind == "update":
        update(**rest[0])
    elif kind == "ask":
        params = {"sessionId": "s1", "toolCall": rest[0], "options": options(rest[1])}
        run(["say", json.dumps(ask("session/request_permission", params))])
    elif kind == "request":
        run(["say", json.dumps(ask(rest[0], {}))])
    elif kind == "sleep":
        time.sleep(rest[0])
    elif kind == "until cancelled":
        while json.loads(sys.stdin.readline()).get("method") != "session/cancel":
            pass
        state["cancelled"] = True
    elif kind == "write":
        with open(rest[0], "w") as f:
            f.write("made")
    elif kind == "exit":
        print(rest[0], file=sys.stderr, flush=True)
        sys.exit(3)


def answer(message):
    method, params = message["method"], message.get("params", {})
    if method == "initialize":
        assert params["clientCapabilities"] == {}
        capabilities = {"sessionCapabilities": {"systemPrompt": {}}} if "system" in FLAGS else {}
        version = 9 if "version" in FLAGS else 1
        return {"protocolVersion": version, "agentCapabilities": capabilities}
    if method == "session/new":
        if "auth" in FLAGS:
            raise PermissionError
        start_mcp(params["mcpServers"][0])
        state["system"] = params.get("systemPrompt")
        choices = [{"value": "small"}, {"name": "more", "options": [{"value": "big"}]}]
        model = {"id": "m", "category": "model", "currentValue": "small", "options": choices}
        return {"sessionId": "s1", "configOptions": [model]}
    if method == "session/set_config_option":
        state["model"] = params["value"]
        return {"configOptions": []}
    if method == "session/prompt":
        state["cancelled"] = False
        text = params["prompt"][0]["text"]
        for step in json.loads(text.splitlines()[-1]):
            if step == ["show prompt"]:
                step = ["say", json.dumps([text, state["system"], state.get("model")])]
            run(step)
        return {"stopReason": "cancelled" if state["cancelled"] else "end_turn"}
    raise ValueError(method)


print("a greeting that is not JSON", flush=True)
while line := sys.stdin.readline():
    message = json.loads(line)
    if "id" not in message or "method" not in message:
        continue
    try:
        send(id=message["id"], result=answer(message))
    except PermissionError:
        send(id=message["id"], error={"code": -32000, "message": "Authentication required"})
