"""Agent access end to end: the built page, a real `Api`, and calls through the real relay."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import threading

import pytest

from gridcalc.engine import Grid, Mode
from gridcalc.live import Relay
from gridcalc.mcptools import ToolError

pytest.importorskip("playwright.sync_api")

from .test_web_model import real_page  # noqa: E402

pytestmark = [
    pytest.mark.browser,
    pytest.mark.skipif(sys.platform == "win32", reason="Unix sockets only"),
]

MODEL = "from pulp import *\np = LpProblem('p', LpMaximize)\n" + (
    "x = LpVariable('x', 0, 7)\np += x\np.solve()\nBest = p.objective\n"
)


@pytest.fixture
def page(monkeypatch):
    where = tempfile.mkdtemp(dir="/tmp")  # a socket path holds about 100 bytes
    monkeypatch.setenv("GRIDCALC_LIVE_DIR", where)
    g = Grid()
    g.mode = Mode.EXCEL
    g._apply_mode_libs()
    g.setcells_bulk([(0, 0, "2"), (0, 1, "10"), (0, 2, "=A1*A2")])
    with real_page(g) as pg:
        yield pg
        pg.api.set_agent_access("off")
    shutil.rmtree(where)


class Agent:
    """Calls a tool on another thread, since the page's bridge runs on this one."""

    def __init__(self, page) -> None:
        self.page = page
        self.relay = Relay()

    def start(self, tool, **args):
        out: dict = {}

        def run() -> None:
            try:
                out["result"] = json.loads(self.relay.call(tool, args))
            except ToolError as exc:
                out["error"] = str(exc)

        t = threading.Thread(target=run)
        t.start()
        return t, out

    def finish(self, started):
        t, out = started
        while t.is_alive():
            self.page.wait_for_timeout(20)
        return out

    def __call__(self, tool, **args):
        return self.finish(self.start(tool, **args))

    def edit(self, cells):
        rev = self("describe_workbook")["result"]["revision"]
        return self("edit_cells", base_revision=rev, cells=cells)


def _allow(page, level: str) -> Agent:
    page.get_by_label("Agent access").click()
    page.get_by_role("option", name=level).click()
    page.wait_for_function("document.querySelector('.agent-on') !== null")
    return Agent(page)


def _cell(page, text: str):
    return page.locator(".cell-layer .cell", has_text=text)


def test_an_agent_edit_appears_outlined_and_undo_takes_it_back(page) -> None:
    agent = Agent(page)
    assert "Agent access" in agent("describe_workbook")["error"]
    agent = _allow(page, "Read")
    assert "reading only" in agent.edit({"A1": 5})["error"]
    agent = _allow(page, "Edit")
    assert "result" in agent.edit({"A1": 5, "C2": "from the agent"})
    _cell(page, "from the agent").wait_for()
    _cell(page, "50").wait_for()
    assert page.locator(".annot.agent").count() == 2
    assert page.get_by_role("status").inner_text() == "Agent: 2 cells on Sheet1"
    assert page.locator(".name-box").input_value() == "A1"
    page.get_by_role("button", name="Undo").click()
    _cell(page, "from the agent").wait_for(state="detached")
    _cell(page, "20").wait_for()
    page.wait_for_function("document.querySelectorAll('.annot.agent').length === 0")


def test_a_sheet_the_agent_adds_gets_a_tab_and_does_not_take_the_view(page) -> None:
    agent = _allow(page, "Edit")
    rev = agent("describe_workbook")["result"]["revision"]
    out = agent("edit_cells", base_revision=rev, cells={"Plan!A1": "x"}, new_sheets=["Plan"])
    assert "result" in out, out
    page.get_by_label("Active sheet").wait_for()
    assert page.get_by_label("Active sheet").inner_text().startswith("Sheet1")


def test_typing_over_the_agents_change_asks(page) -> None:
    agent = _allow(page, "Edit")
    page.locator(".grid-scroll").focus()
    page.keyboard.press("Enter")
    page.locator(".cell-editor").fill("77")
    agent.edit({"A1": 5})
    page.keyboard.press("Enter")
    page.get_by_text("Replace the agent's change to A1?").wait_for()
    page.get_by_role("button", name="Cancel").click()
    page.wait_for_timeout(100)
    assert page.api.cell_source(0, 0) == "5"


def test_a_model_runs_after_the_user_allows_it(page) -> None:
    agent = _allow(page, "Edit")
    rev = agent("describe_workbook")["result"]["revision"]
    out = agent("edit_model", base_revision=rev, text=MODEL, items={"Best output": "C1"})
    assert out["result"]["problems"] == []
    run = agent.start("run_model", outputs=["Best"])
    page.get_by_text("Let the agent run this model?").wait_for()
    assert "LpMaximize" in page.locator("[role=dialog]").inner_text()
    page.get_by_role("button", name="Run model").click()
    assert agent.finish(run)["result"]["runs"][0]["outputs"] == {"Best": 7}
    assert page.api.cell_source(0, 2) == ""  # a run changes nothing by itself


def test_turning_access_off_refuses_a_waiting_model(page) -> None:
    agent = _allow(page, "Edit")
    rev = agent("describe_workbook")["result"]["revision"]
    agent("edit_model", base_revision=rev, text=MODEL, items={"Best output": "C1"})
    run = agent.start("run_model")
    page.get_by_text("Let the agent run this model?").wait_for()
    page.api.set_agent_access("off")
    assert "error" in agent.finish(run)
