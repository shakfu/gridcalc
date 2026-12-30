"""The conversation behind the agent panels: `gridcalc.ask`, and each frontend's use of it."""

from __future__ import annotations

import curses
import re
import threading
import time
from pathlib import Path

import pytest

from gridcalc.ask import _choices_path, _summary
from gridcalc.config import Config
from gridcalc.engine import Grid, Mode
from gridcalc.tui import _SafeScreen, _state, cmdexec, mainloop
from gridcalc.tui.completion import complete
from gridcalc.tui.widgets import _line_input
from gridcalc.undo import UndoManager
from gridcalc.web import Api
from tests.test_agent import model as model  # noqa: PLC0414 -- the fixture
from tests.test_agent import say, use
from tests.test_tui import MockStdscr, _setup_curses_constants

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
LOOP = "from pulp import *\nLpProblem\nn = 0\nwhile True:\n    n += 1\n"


NAMES = ["large", "small"]


def _until(done, seconds=10.0):
    end = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.005)


def _revision(body) -> str:
    """The newest revision in the conversation."""
    text = "".join(m["content"] or "" for m in body["messages"] if m["role"] == "tool")
    return re.findall(r'"revision": "([\w-]+)"', text)[-1]


def edit(**cells):
    return lambda body: use(("edit_cells", {"base_revision": _revision(body), "cells": cells}))


LOOK = use(("describe_workbook", {}))


@pytest.fixture
def config(model):
    return Config(agent_provider="local", agent_url=model.base)


@pytest.fixture
def api(config, monkeypatch):
    monkeypatch.setattr("gridcalc.web.load_config", lambda: config)
    g = Grid()
    g.mode = Mode.EXCEL
    g.setcells_bulk([(0, 0, "2"), (0, 1, "=A1*10")])
    api = Api(g)
    yield api
    api.ask_new()


def _turn(api, text="go", selected=""):
    assert api.ask_send(text, selected) == {"ok": True}
    _until(lambda: not api.ask_status()["running"])
    return api.ask_status()


# --- the desktop app --------------------------------------------------------


def test_a_turn_is_one_undo_step(api, model) -> None:
    model.script = [LOOK, edit(A1=5), edit(B1=1), edit(B2=2), say("Done.")]
    api.set_cell(5, 5, "mine")
    s = _turn(api, selected="Sheet1!A1:A2")
    assert [(e["kind"], e["text"]) for e in s["entries"]] == [
        ("user", "go"),
        ("tool", "describe workbook"),
        ("tool", "edit cells A1"),
        ("tool", "edit cells B1"),
        ("tool", "edit cells B2"),
        ("text", "Done."),
    ]
    assert not any(e["failed"] for e in s["entries"])
    assert model.seen[0]["messages"][1]["content"] == "[Selected: Sheet1!A1:A2]\n\ngo"
    assert s["cost"] == 0.5 and "go to 127.0.0.1" in s["notice"]
    assert (api.agent_status()["access"], api.agent_status()["edits"]) == ("off", 3)
    assert len(api._undo.undo_stack) == 2
    api.undo()
    assert [api.cell_source(*at) for at in ((0, 0), (0, 1), (1, 1), (5, 5))] == [
        "2",
        "",
        "",
        "mine",
    ]
    api.redo()
    assert [api.cell_source(*at) for at in ((0, 0), (0, 1), (1, 1))] == ["5", "1", "2"]


def test_the_users_edit_during_a_turn_keeps_its_own_undo_step(api, model) -> None:
    def user_then(body):
        api.set_cell(5, 5, "mine")
        return LOOK

    model.script = [LOOK, edit(A1=5), edit(B1=1), user_then, edit(B2=2), edit(B3=3), say("ok")]
    _turn(api)
    assert len(api._undo.undo_stack) == 3
    api.undo()
    assert (api.cell_source(1, 1), api.cell_source(5, 5), api.cell_source(0, 1)) == (
        "",
        "mine",
        "1",
    )
    api.undo()
    api.undo()
    assert (api.cell_source(5, 5), api.cell_source(0, 1), api.cell_source(0, 0)) == ("", "", "2")


def test_the_agent_can_take_back_its_last_edit_or_last_turn(api, model) -> None:
    def undo(body):
        return use(("undo_edit", {"base_revision": _revision(body)}))

    model.script = [LOOK, edit(A1=5), edit(B1=1), edit(B2=2), undo, edit(B3=3), say("ok")]
    s = _turn(api)
    assert not any(e["failed"] for e in s["entries"])
    values = [api.cell_source(r, c) for r, c in ((0, 0), (0, 1), (1, 1), (2, 1))]
    assert values == ["5", "1", "", "3"]
    assert len(api._undo.undo_stack) == 1
    model.script = [undo, say("ok")]
    _turn(api, "undo that")
    assert [api.cell_source(r, c) for r, c in ((0, 0), (0, 1), (2, 1))] == ["2", "", ""]


def test_stop_ends_a_running_model(api, model) -> None:
    def write(body):
        return use(("edit_model", {"base_revision": _revision(body), "text": LOOP}))

    model.script = [LOOK, write, use(("run_model", {"timeout": 100}))]
    api.ask_send("go")
    _until(lambda: api.agent_status()["question"])
    api.answer_agent(api.agent_status()["question"]["id"], True)
    time.sleep(0.5)  # the child is running
    assert api.ask_status()["running"]
    start = time.monotonic()
    api.ask_stop()
    _until(lambda: not api.ask_status()["running"])
    assert time.monotonic() - start < 3
    assert api.ask_status()["entries"][-1]["text"] == "Stopped."


def test_stop_refuses_a_waiting_model(api, model) -> None:
    assert api.open_file(str(EXAMPLES / "example_crosstab.json"), {"load_code": True})["ok"]
    model.script = [use(("run_model", {}))]
    api.ask_send("go")
    _until(lambda: api.agent_status()["question"])
    api.ask_stop()
    _until(lambda: not api.ask_status()["running"])
    assert api.agent_status()["question"] is None


def test_opening_another_workbook_ends_the_conversation(api, model, tmp_path) -> None:
    """A turn under way must not read the new workbook, whose text would go to the provider."""
    other = tmp_path / "other.csv"
    other.write_text("secret\n")
    go = threading.Event()

    def late(body):
        go.wait(5)
        return LOOK

    model.script = [LOOK, late, LOOK, say("no")]
    api.ask_send("go")
    _until(lambda: len(model.seen) == 2)
    old = api._ask
    assert api.open_file(str(other))["ok"]
    go.set()
    _until(lambda: not old.running)
    assert len(model.seen) == 2
    assert api.ask_status()["entries"] == []
    assert old.send("more") == "this conversation has ended"


def test_status_sends_only_what_is_new(api, model) -> None:
    model.script = [say("Hello.")]
    s = _turn(api)
    again = api.ask_status(s["id"], 2)
    assert (again["start"], [e["text"] for e in again["entries"]]) == (1, ["Hello."])
    api.ask_new()
    new = api.ask_status(s["id"], 2)
    assert (new["start"], new["entries"], new["id"] != s["id"]) == (0, [], True)


def test_what_stops_a_message(api, config, model, monkeypatch) -> None:
    assert "nothing" in api.ask_send("  ")["error"]
    api._g.mode = Mode.PYTHON
    assert "formulas are code" in api.ask_send("go")["error"]
    api._g.mode = Mode.EXCEL
    model.script = [[2.0, *say("late")]]
    api.ask_send("go")
    assert "still working" in api.ask_send("again")["error"]
    api.ask_new()
    config.agent_provider, config.agent_url = "openrouter", ""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert "OPENROUTER_API_KEY" in api.ask_send("go")["error"]
    assert api.ask_status()["entries"] == []


def test_choosing_a_provider(api, config, model, monkeypatch) -> None:
    config.agent_model = "mine"
    model.script = [say("ok")]
    _turn(api)
    assert not api.ask_new("other")["ok"] and api.ask_status()["entries"]
    monkeypatch.setenv("OPENROUTER_API_KEY", "secret")
    api.ask_new("openrouter")
    s = api.ask_status()
    # The configured address must not receive another provider's key.
    assert s["entries"] == [] and "go to openrouter.ai" in s["notice"]
    assert (s["provider"], s["model"]) == ("openrouter", "anthropic/claude-haiku-5.5")
    api.ask_new()
    assert api.ask_status()["provider"] == "openrouter"
    api.ask_new("local")
    s = api.ask_status()
    assert "127.0.0.1" in s["notice"] and s["model"] == "mine"


def test_choosing_a_provider_in_the_terminal(tui, model) -> None:
    raw, scr, g, undo = tui
    shown = []
    raw.queue_getch(lambda: shown.append(raw.text), 27)
    cmdexec(scr, g, undo, "provider openrouter")
    assert "openrouter.ai" in shown[0].replace("\n| ", "") and "> _" in shown[0]
    model.script = [say("ok")]
    raw.queue_getch(27)
    cmdexec(scr, g, undo, "provider local")
    raw.queue_getch(_idle, 27)
    cmdexec(scr, g, undo, "ask local sums")
    entries = _state.ask.session.entries
    assert [e.text for e in entries] == ["local sums", "ok"]
    raw.queue_getch(27)
    cmdexec(scr, g, undo, "provider local")  # the current one keeps its conversation
    assert _state.ask.session.entries is entries


def test_the_choice_is_kept_for_the_next_run(api, config) -> None:
    config.agent_model = "mine"
    api.ask_new("anthropic", " sonnet ")
    api.ask_new("openai")
    api.ask_new(model="luna")

    def next_run():
        later = Api(Grid())
        s = later.ask_status()
        later.ask_new()
        return s["provider"], s["model"], s["chosen_model"]

    assert next_run() == ("openai", "luna", "luna")
    api.ask_new("anthropic")
    assert next_run() == ("anthropic", "sonnet", "sonnet")
    api.ask_new(model="")
    assert next_run() == ("anthropic", "claude-haiku-5-5", "")
    api.ask_new("local", "other")
    assert next_run() == ("local", "other", "other")
    api.ask_new(model="")
    assert next_run() == ("local", "mine", "mine")
    api.ask_new("openai")
    config.agent_model = "edited"  # an edit to the config wins
    assert next_run() == ("local", "edited", "edited")


@pytest.mark.parametrize(
    "text", ["", "[]", "{}", "{", '{"config": ["local", ""], "provider": "x", "models": {}}',
             '{"config": ["local", ""], "provider": "openai", "models": {"openai": 1}}',
             '{"config": ["local", ""], "provider": [], "models": {}}']
)  # fmt: skip
def test_a_damaged_choice_is_ignored(api, text) -> None:
    path = _choices_path()
    path.parent.mkdir(parents=True)
    path.write_text(text)
    assert api.ask_status()["provider"] == "local"
    api.ask_new("openai")
    assert api.ask_status()["provider"] == "openai"


def test_a_choice_that_cannot_be_saved_says_so(api, tui) -> None:
    _choices_path().parent.write_text("in the way")
    assert "cannot save" in api.ask_new("openai")["error"]
    assert api.ask_status()["provider"] == "local"
    raw, scr, g, undo = tui
    raw.queue_getch(lambda: shown.append(raw.text), 27)
    shown: list[str] = []
    cmdexec(scr, g, undo, "provider openai")
    assert "cannot save" in shown[0] and "127.0.0.1" in shown[0].replace("\n| ", "")


@pytest.mark.parametrize("args", ["openia", "openai a b"])
def test_a_mistyped_provider_is_refused(tui, args) -> None:
    raw, scr, g, undo = tui
    raw.queue_getch(13)
    cmdexec(scr, g, undo, f"provider {args}")
    assert _state.ask is None and not _choices_path().exists()


def test_choosing_a_model_in_the_terminal(tui, model) -> None:
    raw, scr, g, undo = tui

    def run(line):
        raw.queue_getch(27)
        cmdexec(scr, g, undo, line)
        s = _state.ask.session
        return s.provider, s.model

    assert run("provider local big") == ("local", "big")
    assert run("provider openai luna") == ("openai", "luna")
    assert run("provider local") == ("local", "big")
    _state.ask.close()
    _state.ask = None
    assert run("provider") == ("local", "big")
    assert run("provider local default") == ("local", "default")
    run("ask local")
    s = _state.ask.session
    assert s.model == "default" and s.entries[0].text == "local"


def test_model_names_are_asked_for_once_and_only_of_their_provider(api, model, monkeypatch) -> None:
    monkeypatch.setattr("gridcalc.ask._offered", {})
    for name in ("OPENAI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    api.ask_status()
    assert not model.gets
    assert api.ask_models("local") == api.ask_models("local") == {"ok": True, "models": NAMES}
    assert len(model.gets) == 1
    assert "OPENAI_API_KEY" in api.ask_models("openai")["error"]
    assert "once it has answered" in api.ask_models("acp")["error"]
    assert "no provider" in api.ask_models("x")["error"]
    monkeypatch.setenv("OPENROUTER_API_KEY", "secret")
    asked = []
    monkeypatch.setattr("gridcalc.ask.model_names", lambda *a: asked.append(a) or [])
    api.ask_models("openrouter")
    assert asked == [("openrouter", None)]  # not the address set for `local`


def test_model_names_complete_in_the_terminal(tui, model, monkeypatch) -> None:
    raw, scr, g, undo = tui
    monkeypatch.setattr("gridcalc.ask._offered", {})
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert complete("provider local ", g)[1] == ["default", *NAMES]
    assert complete("provider local la", g)[0] == "provider local large "
    shown = []
    raw.queue_getch(9, lambda: shown.append(raw.text), 27)
    _line_input(scr, 5, prefix=":", initial="provider openai ", complete=lambda b: complete(b, g))
    assert "cannot list models: OPENAI_API_KEY is not set" in shown[0]


def test_a_model_that_repeats_itself_is_told_then_stopped(api, model) -> None:
    read = use(("read_cells", {"targets": ["A1"]}))
    model.script = [read] * 9
    s = _turn(api)
    assert len(model.seen) == 5
    assert "same call 5 times" in s["entries"][-1]["text"]
    told = [
        "Do something else" in m["content"]
        for m in model.seen[-1]["messages"][2:]
        if m["role"] == "tool"
    ]
    assert told == [False, False, True, False]


def test_switching_tabs_during_a_turn_cannot_redirect_an_edit(api, model) -> None:
    api.add_sheet("Costs")
    api.set_cell(0, 0, "keep")
    api.set_active(0)

    def switch(body):
        api.set_active(1)
        return edit(A1="agent")(body)

    model.script = [LOOK, switch, edit(**{"Sheet1!A1": "agent"}), say("ok")]
    entries = _turn(api)["entries"]
    assert [e["failed"] for e in entries if e["kind"] == "tool"] == [False, True, False]
    assert api._g._sheet_cells("Costs")[(0, 0)].text == "keep"
    assert api._g._sheet_cells("Sheet1")[(0, 0)].text == "agent"


def test_a_wait_for_the_provider_is_shown(api, model, monkeypatch) -> None:
    monkeypatch.setattr("gridcalc.agent.TOLD_S", 0.0)
    model.script = [(429, {}), say("ok")]
    assert "Trying again" in _turn(api)["entries"][1]["text"]


def test_batches_and_sheet_edits_are_summarised() -> None:
    steps = [{"command": "format", "args": ["b"], "range": "A1"}, {"command": "colwidth"}]
    assert _summary("run_command", {"commands": steps}) == "run command format b A1; colwidth"
    args = {"action": "rename", "sheet": "A", "name": "B"}
    assert _summary("edit_sheet", args) == "rename sheet A B"


def test_reading_again_after_an_edit_is_no_repeat(api, model) -> None:
    read = use(("read_cells", {"targets": ["A2"]}))
    model.script = [LOOK]
    for i in range(6):
        model.script += [edit(A1=i), read]
    model.script.append(say("ok"))
    assert _turn(api)["entries"][-1]["text"] == "ok"


# --- the terminal -----------------------------------------------------------


class Screen(MockStdscr):
    """Keeps what is drawn, and runs functions found among the keys while it "waits"."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: dict[tuple[int, int], str] = {}

    def addnstr(self, y, x, s, n, *args):
        self.rows[(y, x)] = s[:n]

    def erase(self):
        self.rows.clear()

    def clrtoeol(self):
        pass

    def getch(self):
        ch = super().getch()
        while callable(ch):
            ch()
            ch = -1
        return ch

    @property
    def text(self) -> str:
        return "\n".join(self.rows[k] for k in sorted(self.rows))


@pytest.fixture
def tui(config, monkeypatch):
    _setup_curses_constants()
    monkeypatch.setattr(_state, "_cfg", config)
    monkeypatch.setattr(_state, "ask", None)
    monkeypatch.setattr(curses, "COLS", 100)
    g = Grid()
    g.mode = Mode.EXCEL
    g.setcells_bulk([(0, 0, "2"), (0, 1, "=A1*10")])
    raw = Screen()
    yield raw, _SafeScreen(raw), g, UndoManager()
    if _state.ask is not None:
        _state.ask.close()


def _idle():
    _until(lambda: not _state.ask.running)


def test_the_panel_takes_a_message_and_the_agent_edits_the_grid(tui, model) -> None:
    raw, scr, g, undo = tui
    model.script = [LOOK, edit(A1=5), edit(B1=1), say("All set.")]
    shown = []
    raw.queue_getch(
        lambda: shown.append(raw.text), 13, -1, _idle, lambda: shown.append(raw.text), 27
    )
    cmdexec(scr, g, undo, "ask double it")
    first, last = shown
    assert "> double it_" in first and "127.0.0.1" in first.replace("\n| ", "")
    assert "- edit cells A1" in last and "All set." in last and "$0.500" in last
    assert model.seen[0]["messages"][1]["content"] == "[Selected: Sheet1!A1]\n\ndouble it"
    assert (g.cell(0, 1).val, g.cell(1, 0).val) == (50, 1)
    assert g.dirty and len(undo.undo_stack) == 1
    undo.undo(g)
    assert g.cell(0, 1).val == 20 and g.cell(1, 0) is None
    assert _state.ask.open and not _state.ask.focused


def test_the_agent_edits_only_while_the_terminal_waits_for_a_key(tui, model) -> None:
    raw, scr, g, undo = tui
    model.script = [LOOK, edit(A1=5), say("ok")]
    raw.queue_getch(13, -1, 27)
    cmdexec(scr, g, undo, "ask go")
    time.sleep(0.3)  # this thread is busy: it holds the lock
    assert g.cell(0, 0).val == 2 and _state.ask.running
    _state.ask.wait(_idle)
    assert g.cell(0, 0).val == 5


def test_a_users_edit_in_the_terminal_refuses_a_stale_one(tui, model) -> None:
    raw, scr, g, undo = tui

    def stale(body):
        g.setcell(0, 0, "9")
        return edit(A1=5)(body)

    model.script = [LOOK, stale, say("ok")]
    raw.queue_getch(13, -1, _idle, 27)
    cmdexec(scr, g, undo, "ask go")
    assert g.cell(0, 0).val == 9
    refused = [e for e in _state.ask.session.entries if e.failed]
    assert len(refused) == 1 and "2 cells changed" in refused[0].detail


def test_a_failed_edit_does_not_make_the_next_one_stale(tui, model) -> None:
    raw, scr, g, undo = tui

    def bad(body):
        return use(
            ("edit_cells", {"base_revision": _revision(body), "cells": {"A1": 7, "Nope": 1}})
        )

    model.script = [LOOK, bad, edit(A1=5), say("ok")]
    raw.queue_getch(13, -1, _idle, 27)
    cmdexec(scr, g, undo, "ask go")
    assert [e.failed for e in _state.ask.session.entries] == [False, False, True, False, False]
    assert g.cell(0, 0).val == 5


def test_the_terminal_shows_a_model_and_asks(tui, model) -> None:
    raw, scr, g, undo = tui
    g._active.model_text = "from pulp import *\nLpProblem\nx = '" + "y" * 200 + "END'\n"
    shown = []
    model.script = [use(("run_model", {})), say("Refused.")]
    asked = lambda: _until(lambda: _state.ask.session.approval.question)  # noqa: E731
    raw.queue_getch(13, asked, lambda: shown.append(raw.text), ord("n"), _idle, 27)
    # A wait for the key after Enter comes first; it finds none.
    raw._getch_queue.insert(1, -1)
    cmdexec(scr, g, undo, "ask go")
    assert "Let the agent run this model?" in shown[0]
    assert "The model on Sheet1 (builtin)" in shown[0]
    assert "END'" in shown[0]  # a long line is wrapped, not cut
    assert "did not allow" in _state.ask.session.entries[1].detail


def test_the_keys_of_the_panel(tui, model) -> None:
    raw, scr, g, undo = tui
    model.script = [[5.0, *say("late")]]
    raw.queue_getch(*map(ord, "helxo"), 127, 127, *map(ord, "lo"), 27)
    cmdexec(scr, g, undo, "ask")
    panel = _state.ask
    assert panel.text == "hello"
    raw.queue_getch(13, ord("x"), 21, ord("a"), 13, -1, 3, _idle, 14, 3)
    cmdexec(scr, g, undo, "ask")  # Enter then "x" at once is a paste, so nothing was sent
    assert [m["messages"][-1]["content"][-1] for m in model.seen] in ([], ["a"])
    assert panel.session.entries == [] and not panel.open
    assert panel.width() == 0


def test_cancel_stops_the_agent(tui, model) -> None:
    raw, scr, g, undo = tui
    model.script = [[5.0, *say("late")]]
    raw.queue_getch(13, -1, 27)
    cmdexec(scr, g, undo, "ask go")
    cmdexec(scr, g, undo, "cancel")
    _state.ask.wait(_idle)
    assert _state.ask.session.entries[-1].text == "Stopped."


def test_a_later_message_on_the_command_line_is_sent_at_once(tui, model) -> None:
    raw, scr, g, undo = tui
    model.script = [say("one"), say("two")]
    raw.queue_getch(13, -1, _idle, 27)
    cmdexec(scr, g, undo, "ask first")
    raw.queue_getch(_idle, 27)
    cmdexec(scr, g, undo, "ask second")
    assert [e.text for e in _state.ask.session.entries] == ["first", "one", "second", "two"]


@pytest.mark.parametrize("cols", [20, 34, 60, 70, 200])
def test_the_panel_fits_any_screen(tui, model, monkeypatch, cols) -> None:
    raw, scr, g, undo = tui
    monkeypatch.setattr(curses, "COLS", cols)
    model.script = [say("word " * 200 + "\x1b[8m\x00 end")]
    seen = []
    for rows in (3, 24):
        monkeypatch.setattr(curses, "LINES", rows)
        raw.queue_getch(lambda: seen.append(dict(raw.rows)), 27)
        cmdexec(scr, g, undo, "ask")
    raw.queue_getch(13, -1, _idle, curses.KEY_PPAGE, lambda: seen.append(dict(raw.rows)), 27)
    cmdexec(scr, g, undo, "ask x")
    for screen in seen:
        for (y, x), s in screen.items():
            assert 0 <= y < 24 and x + len(s) <= cols and s.isprintable()


def test_opening_a_workbook_in_the_terminal_ends_the_conversation(tui, model, tmp_path) -> None:
    raw, scr, g, undo = tui
    other = tmp_path / "other.csv"
    other.write_text("1\n")
    model.script = [say("one")]
    raw.queue_getch(13, -1, _idle, 27)
    cmdexec(scr, g, undo, "ask first")
    old = _state.ask.session
    g.dirty = 0
    cmdexec(scr, g, undo, f"o {other}")
    assert _state.ask.session is not old and _state.ask.session.entries == []


def test_a_prompt_waits_for_an_answer_while_the_agent_runs(tui, model) -> None:
    """The main loop's 250 ms timeout answered "Quit anyway?" with no."""
    raw, scr, g, undo = tui
    model.script = [[5.0, *say("late")]]
    timeouts = []
    real = raw.getch
    raw.getch = lambda: (timeouts.append(raw.timeout_ms), real())[1]
    raw.queue_getch(*map(ord, ":ask go"), 13, 13, -1, 27, 3, ord("y"))
    g.dirty = 1
    mainloop(scr, g)
    assert timeouts[-2:] == [250, -1]
