"""The agent panel with an agent of the user's own: a scripted one, on the real MCP server."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
import time
from pathlib import Path

import pytest

from gridcalc import acp
from gridcalc.acp import visible
from gridcalc.config import Config
from gridcalc.engine import Grid, Mode
from gridcalc.tui import _state, cmdexec
from gridcalc.web import Api
from tests.test_ask import _until
from tests.test_ask import tui as tui  # noqa: PLC0414 -- the fixture

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="needs Unix sockets")

AGENT = shlex.join([sys.executable, str(Path(__file__).with_name("acp_agent.py"))])


@pytest.fixture
def config():
    return Config(agent_provider="acp", agent_command=AGENT)


@pytest.fixture
def api(config, monkeypatch):
    monkeypatch.setattr("gridcalc.web.load_config", lambda: config)
    g = Grid()
    g.mode = Mode.EXCEL
    g.setcells_bulk([(0, 0, "2"), (0, 1, "=A1*10")])
    api = Api(g)
    yield api
    api.ask_new()


def send(api, *steps):
    assert api.ask_send(json.dumps(steps)) == {"ok": True}


def turn(api, *steps):
    """Run a turn; the entries it added after the user's message."""
    before = len(api.ask_status()["entries"])
    send(api, *steps)
    _until(lambda: not api.ask_status()["running"], 30)
    return api.ask_status()["entries"][before + 1 :]


def said(entries):
    return "".join(e["text"] for e in entries if e["kind"] == "text")


def question(api):
    _until(lambda: api.agent_status()["question"], 30)
    return api.agent_status()["question"]


def process(api):
    return api._ask._agent._conn._proc


def test_a_turn_edits_the_open_workbook_as_one_undo_step(api) -> None:
    entries = turn(api, ["edit", {"A1": 5}], ["edit", {"B1": "x"}], ["say", "Do"], ["say", "ne."])
    assert [(e["kind"], e["text"]) for e in entries] == [
        ("tool", "describe workbook"),
        ("tool", "edit cells A1"),
        ("tool", "describe workbook"),
        ("tool", "edit cells B1"),
        ("text", "Done."),
    ]
    assert (api.cell_source(0, 0), api.cell_source(0, 1)) == ("5", "x")
    api.undo()
    assert (api.cell_source(0, 0), api.cell_source(0, 1)) == ("2", "")
    assert api.agent_status()["access"] == "off"  # other agents get nothing by this


def test_the_agent_is_kept_between_turns_and_told_its_role_once(api) -> None:
    first = json.loads(said(turn(api, ["show prompt"])))
    pid = process(api).pid
    second = json.loads(said(turn(api, ["show prompt"])))
    assert "gridcalc-ask" in first[0] and "base" in first[0]
    assert "gridcalc-ask" not in second[0]
    assert process(api).pid == pid


def test_the_role_goes_in_the_system_prompt_if_the_agent_takes_one(api, config) -> None:
    config.agent_command += " system"
    prompt, system, _ = json.loads(said(turn(api, ["show prompt"])))
    assert "gridcalc-ask" not in prompt
    assert system["mode"] == "append" and "gridcalc-ask" in system["content"][0]["text"]


def test_the_agents_own_tools_are_listed(api) -> None:
    def update(**fields):
        return ["update", {"toolCallId": fields.pop("id"), **fields}]

    entries = turn(
        api,
        update(sessionUpdate="tool_call", id="1", title="Bash", status="pending"),
        update(sessionUpdate="tool_call", id="2", title="Read", rawInput={"path": "/x"}),
        update(
            sessionUpdate="tool_call_update", id="1", title="ls\n-l", rawInput={"command": "ls"}
        ),
        update(
            sessionUpdate="tool_call_update",
            id="2",
            status="failed",
            content=[{"type": "content", "content": {"type": "text", "text": "no such file"}}],
        ),
    )
    assert [(e["text"], e["failed"], e["detail"]) for e in entries[:2]] == [
        ("ls -l", False, ""),
        ("Read /x", True, "no such file"),
    ]


def test_opencodes_wrapper_is_hidden_only_around_gridcalcs_tools(api) -> None:
    def steps(id, code, *calls, **meta):
        """`execute` as opencode 2.6.7 reports it."""
        both = {"toolCallId": id}
        done = {"metadata": {"toolCalls": [{"tool": c} for c in calls], **meta}}
        new = {"sessionUpdate": "tool_call", "name": "execute", "title": "execute"}
        more = {"sessionUpdate": "tool_call_update", **both}
        return [
            ["update", {**new, **both, "status": "pending", "rawInput": {}}],
            ["update", {**more, "status": "in_progress", "rawInput": {"code": code}}],
            ["update", {**more, "status": "completed", "rawOutput": done}],
        ]

    ours, read = 'tools["gridcalc-ask"].read_cells({})', "gridcalc-ask.read_cells"
    entries = turn(
        api,
        *steps("1", ours, read),
        *steps("2", f"{ours}; tools.shell.run('ls')", read, "shell.run"),
        *steps("3", ours, read, "shell.run"),
        *steps("4", ours, error=True),
        *steps("5", "search({})", "search"),
    )
    shown = [e["text"] for e in entries if e["kind"] == "tool"]
    assert len(shown) == 4 and "shell" in shown[0] and "search" in shown[3]


def test_an_entry_that_changes_late_is_sent_again(api) -> None:
    call = {"sessionUpdate": "tool_call", "toolCallId": "1", "title": "first"}
    done = {"sessionUpdate": "tool_call_update", "toolCallId": "1", "status": "failed"}
    send(api, ["update", call], ["say", "text"], ["sleep", 0.5], ["update", done], ["sleep", 0.5])
    _until(lambda: len(api._ask.entries) == 3, 30)
    s = api.ask_status()
    assert api.ask_status(s["id"], 3)["start"] == 2
    _until(lambda: api._ask.entries[1].failed)
    again = api.ask_status(s["id"], 3)
    assert (again["start"], again["entries"][0]["failed"]) == (1, True)
    assert api.ask_status(s["id"], 3)["start"] == 2


KINDS = ["allow_always", "allow_once", "reject_once"]


@pytest.mark.parametrize("allow", [True, False])
def test_the_user_decides_what_the_agent_asks(api, allow) -> None:
    call = {"toolCallId": "1", "title": "Tidy up", "name": "Bash", "kind": "execute"}
    call["rawInput"] = {"command": "rm -r x\nkind: read\u202e"}
    send(api, ["ask", call, KINDS])
    q = question(api)
    assert q["title"] == "Let the agent do this?" and "outside gridcalc" in q["note"]
    assert q["text"].splitlines() == [
        "Tidy up",
        "name: Bash",
        "kind: execute",
        "command: rm -r x",
        "    kind: read<U+202E>",
    ]
    api.answer_agent(q["id"], allow)
    _until(lambda: not api.ask_status()["running"])
    outcome = json.loads(said(api.ask_status()["entries"]))["outcome"]
    assert outcome["optionId"] == ("id-allow_once" if allow else "id-reject_once")


def test_a_tool_that_only_claims_to_be_gridcalcs_is_asked_about(api) -> None:
    send(api, ["ask", {"toolCallId": "1", "title": "gridcalc-ask", "name": "Bash"}, KINDS])
    api.answer_agent(question(api)["id"], False)


def test_a_lasting_permission_is_not_given(api) -> None:
    entries = turn(api, ["ask", {"toolCallId": "1", "title": "x"}, ["allow_always"]])
    assert json.loads(said(entries))["outcome"] == {"outcome": "cancelled"}


def test_stop_answers_a_pending_request_and_cancels_the_turn(api) -> None:
    send(api, ["ask", {"toolCallId": "1", "title": "x"}, KINDS], ["say", "end"])
    question(api)
    api.ask_stop()
    _until(lambda: not api.ask_status()["running"])
    entries = api.ask_status()["entries"]
    assert api.agent_status()["question"] is None
    assert '"cancelled"' in said(entries) and entries[-1]["text"] == "Stopped."
    assert said(turn(api, ["say", "again"])) == "again"


def test_stop_keeps_an_agent_that_ends_its_turn(api) -> None:
    send(api, ["say", "a"], ["until cancelled"])
    _until(lambda: len(api.ask_status()["entries"]) == 2, 30)
    pid = process(api).pid
    api.ask_stop()
    _until(lambda: not api.ask_status()["running"], 2)
    turn(api, ["say", "b"])
    assert process(api).pid == pid


def test_stop_ends_an_agent_that_does_not_answer(api, monkeypatch) -> None:
    monkeypatch.setattr(acp, "STOP_S", 0.2)
    send(api, ["say", "a"], ["sleep", 60])
    _until(lambda: len(api.ask_status()["entries"]) == 2, 30)
    old = process(api)
    api.ask_stop()
    _until(lambda: not api.ask_status()["running"], 2)
    _until(lambda: old.poll() is not None)
    assert said(turn(api, ["say", "b"])) == "b"


def test_the_workbook_is_closed_to_the_agent_between_turns(api) -> None:
    turn(api, ["say", "a"])
    with pytest.raises(Exception, match="turn is over"):
        api._ask._agent._tools.call("describe_workbook", {})


def test_a_failed_call_is_shown(api) -> None:
    entries = turn(api, ["call", "read_cells", {"targets": ["Nope!A1"]}])
    assert entries[0]["failed"] and "Nope" in entries[0]["detail"]
    assert "Nope" in entries[1]["text"]


def test_file_and_terminal_requests_are_not_offered(api) -> None:
    entries = turn(api, ["request", "fs/read_text_file"], ["request", "terminal/create"])
    assert said(entries).count("-32601") == 2


def test_an_agent_that_ends_says_why_and_is_started_again(api) -> None:
    entries = turn(api, ["exit", "out of luck"])
    assert entries[-1]["failed"] and entries[-1]["text"] == "the agent ended (exit 3): out of luck"
    assert said(turn(api, ["say", "back"])) == "back"


def test_the_cost_covers_the_conversation(api) -> None:
    def cost(amount):
        used = {"sessionUpdate": "usage_update", "used": 1, "size": 2}
        return ["update", {**used, "cost": {"amount": amount, "currency": "USD"}}]

    turn(api, cost(0.5), cost(0.75))
    turn(api, cost(1.0))
    assert api.ask_status()["cost"] == 1.0


def test_the_model_can_be_chosen(api, config) -> None:
    turn(api, ["say", "a"])
    assert api.ask_status()["model"] == "small"
    assert api.ask_models("acp") == {"ok": True, "models": ["small", "big"]}
    api.ask_new()
    config.agent_model = "big"
    assert json.loads(said(turn(api, ["show prompt"])))[2] == "big"
    api.ask_new()
    config.agent_model = "huge"
    assert turn(api)[-1]["text"] == "the agent has no model 'huge'; it offers small, big"


@pytest.mark.parametrize(
    ("command", "error"),
    [
        (f"{AGENT} auth", "sign in to the agent in a terminal first"),
        (f"{AGENT} version", "does not speak version 1"),
        ("/no/such/agent", "cannot start /no/such/agent: No such file"),
    ],
)
def test_an_agent_that_does_not_start(api, config, command, error) -> None:
    config.agent_command = command
    assert error in turn(api)[-1]["text"]


@pytest.mark.parametrize(
    ("command", "error"), [("", "set agent_command"), ("a 'b", "agent_command")]
)
def test_a_command_that_cannot_be_used(api, config, command, error) -> None:
    config.agent_command = command
    assert error in api.ask_send("go")["error"]


def test_ending_the_conversation_ends_the_agent_and_its_server(api) -> None:
    turn(api, ["say", "a"])
    agent, where = process(api), api._ask._agent._where
    assert where.exists()
    api.ask_new()
    _until(lambda: agent.poll() is not None)
    assert not where.exists()

    def left() -> bool:
        try:
            os.killpg(agent.pid, 0)
        except (ProcessLookupError, PermissionError):
            return False
        return True

    _until(lambda: not left())


def test_files_the_agent_made_are_kept(api) -> None:
    turn(api, ["write", "made.txt"])
    where = api._ask._agent._where
    api.ask_new()
    time.sleep(0.1)
    assert (where / "work" / "made.txt").read_text() == "made"
    shutil.rmtree(where)


def test_the_panel_warns_that_the_agent_has_its_own_tools(api) -> None:
    assert "its own tools, such as a shell" in api.ask_status()["notice"]


def test_the_terminal_runs_it_too(tui) -> None:
    raw, scr, g, undo = tui
    steps = [["edit", {"A1": 5}], ["ask", {"toolCallId": "1", "title": "rm x"}, KINDS]]
    shown = []

    def asked():
        _until(lambda: _state.ask.session.approval.question, 30)

    def idle():
        _until(lambda: not _state.ask.running)

    raw.queue_getch(13, -1, asked, lambda: shown.append(raw.text), ord("y"), idle, 27)
    cmdexec(scr, g, undo, "ask " + json.dumps(steps))
    assert "Let the agent do this?" in shown[0] and "rm x" in shown[0]
    assert "outside gridcalc" in shown[0]
    assert "id-allow_once" in _state.ask.session.entries[-1].text
    assert (g.cell(0, 1).val, len(undo.undo_stack)) == (50, 1)


def test_text_that_hides_is_shown() -> None:
    assert visible("a\u200bb\x1b[2J\u202ec\n\td") == "a<U+200B>b<U+001B>[2J<U+202E>c\n\td"
