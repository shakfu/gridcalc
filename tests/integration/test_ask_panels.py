"""The agent panels against a scripted model server: the built page, and the real terminal."""

from __future__ import annotations

import json
import os
import sys

import pytest

from gridcalc.config import Config
from gridcalc.engine import Grid, Mode
from tests.test_acp import AGENT, KINDS
from tests.test_agent import model as model  # noqa: PLC0414 -- the fixture
from tests.test_agent import say
from tests.test_ask import LOOK, edit


@pytest.mark.tty
@pytest.mark.skipif(sys.platform == "win32", reason="needs a pty")
def test_the_terminal_panel(model, tmp_path) -> None:
    from .conftest import GRIDCALC_BIN, TuiSession, _shutdown, _spawn

    (tmp_path / "gridcalc").mkdir()
    (tmp_path / "gridcalc" / "gridcalc.toml").write_text(
        f'agent_provider = "local"\nagent_url = "{model.base}"\n'
    )
    model.script = [LOOK, edit(A1="from-agent"), [*say("All")[:-1], 0.6, *say(" set.")]]
    proc, fd = _spawn([GRIDCALC_BIN], {"XDG_CONFIG_HOME": str(tmp_path)}, size=(30, 120))
    session = TuiSession(proc=proc, master_fd=fd, _buffer=bytearray())
    try:
        session.wait_for("[HYBRID]")
        os.write(fd, b":ask h\xc3\xa9llo\n")
        session.wait_for("127.0.0.1")
        os.write(fd, " \u00e9t\u00e9\n".encode())
        text = session.wait_for("set.", settle=0.5)
        assert "from-agent" in text and "edit cells A1" in text
        assert model.seen[0]["messages"][1]["content"].endswith(" \u00e9t\u00e9")
        os.write(fd, b"\x03:q!\n")
        for _ in range(20):  # read what it draws, or it cannot exit
            session.drain(idle_seconds=0.1, total_cap=0.3)
            if proc.poll() is not None:
                break
        assert proc.poll() == 0
    finally:
        _shutdown(proc, fd)


@pytest.mark.browser
def test_the_desktop_panel(model, monkeypatch) -> None:
    pytest.importorskip("playwright.sync_api")
    from .test_web_model import real_page

    config = Config(agent_provider="local", agent_url=model.base)
    monkeypatch.setattr("gridcalc.web.load_config", lambda: config)
    g = Grid()
    g.mode = Mode.EXCEL
    g.setcells_bulk([(0, 0, "2"), (0, 1, "=A1*10")])
    model.script = [LOOK, edit(A1=5), edit(C3="last"), say("All set.")]
    with real_page(g) as page:
        page.get_by_role("menuitem", name="Data").click()
        page.get_by_role("menuitem", name="Ask an Agent").click()
        page.get_by_text("go to 127.0.0.1").wait_for()
        page.get_by_label("Provider").select_option("anthropic")
        page.get_by_text("go to api.anthropic.com").wait_for()
        page.get_by_label("Model").fill("claude-sonnet-5-6")
        page.keyboard.press("Enter")
        page.wait_for_function("document.activeElement.ariaLabel === 'Message'")
        assert page.get_by_label("Message").input_value() == ""
        page.get_by_label("Provider").select_option("local")
        page.get_by_text("go to 127.0.0.1").wait_for()
        page.get_by_label("Message").fill("go")
        page.keyboard.press("Enter")
        page.get_by_text("All set.").wait_for()
        cells = page.locator(".cell-layer .cell")
        cells.filter(has_text="last").wait_for()
        cells.filter(has_text="50").wait_for()
        page.wait_for_function("document.querySelectorAll('.annot.agent').length === 1")
        panel, grid = (page.locator(s).bounding_box() for s in (".ask-panel", ".grid"))
        assert panel["x"] >= grid["x"] + grid["width"] - 1 and panel["x"] + panel["width"] <= 1400
        page.get_by_role("button", name="Undo").click()
        cells.filter(has_text="last").wait_for(state="detached")
        cells.filter(has_text="20").wait_for()
        page.api.ask_new()


@pytest.mark.browser
@pytest.mark.skipif(sys.platform == "win32", reason="needs Unix sockets")
def test_an_agent_of_the_users_own_in_the_desktop_panel(monkeypatch) -> None:
    pytest.importorskip("playwright.sync_api")
    from .test_web_model import real_page

    config = Config(agent_provider="acp", agent_command=AGENT)
    monkeypatch.setattr("gridcalc.web.load_config", lambda: config)
    g = Grid()
    g.mode = Mode.EXCEL
    g.setcells_bulk([(0, 0, "2"), (0, 1, "=A1*10")])
    call = {"toolCallId": "1", "title": "Tidy", "rawInput": {"command": "rm -r x"}}
    steps = [["edit", {"A1": 5}], ["ask", call, KINDS], ["say", " All set."]]
    with real_page(g) as page:
        page.get_by_role("menuitem", name="Data").click()
        page.get_by_role("menuitem", name="Ask an Agent").click()
        page.get_by_text("with its own tools, such as a shell").wait_for()
        page.get_by_label("Message").fill(json.dumps(steps))
        page.keyboard.press("Enter")
        dialog = page.get_by_role("dialog", name="Let the agent do this?")
        dialog.get_by_text("command: rm -r x").wait_for()
        dialog.get_by_role("button", name="Refuse").click()
        page.get_by_text("id-reject_once").wait_for()
        page.locator(".cell-layer .cell").filter(has_text="50").wait_for()
        page.api.ask_new()
