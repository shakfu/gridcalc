"""Tests for the agent tools on the workbook open in the desktop app (`gridcalc.live`)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from gridcalc import live
from gridcalc.engine import Grid, Mode, NamedRange
from gridcalc.live import LiveWorkspace, Relay
from gridcalc.mcptools import ToolError
from gridcalc.web import Api

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
unix = pytest.mark.skipif(sys.platform == "win32", reason="Unix sockets only")


def _api(access: str = "edit") -> Api:
    g = Grid()
    g.mode = Mode.EXCEL
    g._apply_mode_libs()
    g.setcells_bulk([(0, 0, "2"), (0, 1, "10"), (0, 2, "=A1*A2")])
    g.names.append(NamedRange("Rate", 0, 0, 0, 0, sheet=g.sheets[0].name))
    api = Api(g)
    api._live.access = access
    return api


def call(where: Any, tool: str, **args: Any) -> Any:
    ws = where._live if isinstance(where, Api) else where
    return json.loads(ws.call(tool, args))


def revision(where: Any) -> str:
    return str(call(where, "describe_workbook")["revision"])


def text(api: Api, r: int, c: int) -> str:
    return api.cell_source(r, c)


# --- what is offered, and when ----------------------------------------------


def test_the_tools_name_no_file():
    tools = LiveWorkspace(None).tools
    assert {"edit_cells", "edit_model", "run_model", "undo_edit"} <= set(tools)
    assert not {"create_workbook", "check_workbook"} & set(tools)
    for t in tools.values():
        assert not {"path", "save_as", "allow_loss"} & {*t.properties, *t.required}
        assert "file" not in t.description, t.name


def test_access_limits_the_tools():
    api = _api("off")
    with pytest.raises(ToolError, match="no workbook is shared"):
        revision(api)
    api._live.access = "read"
    rev = revision(api)
    with pytest.raises(ToolError, match="reading only"):
        call(api, "edit_cells", base_revision=rev, cells={"A1": 3})
    api._live.access = "edit"
    call(api, "edit_cells", base_revision=rev, cells={"A1": 3})
    api._g.mode = Mode.PYTHON
    with pytest.raises(ToolError, match="formulas are code"):
        revision(api)


def test_a_python_workbook_cannot_be_shared():
    api = _api("off")
    api._g.mode = Mode.PYTHON
    assert "formulas are code" in api.set_agent_access("read")["error"]
    assert not api.set_agent_access("all")["ok"]


# --- reading ----------------------------------------------------------------


def test_reads_see_unsaved_changes_and_leave_the_workbook_alone():
    api = _api()
    api.set_cell(0, 0, "5")
    before = (api._changes, len(api._undo.undo_stack), dict(api._g._on_disk), api._dirty)
    assert "50" in json.dumps(call(api, "read_cells", targets=["A3"]))
    runs = call(api, "run_cases", cases=[{"Rate": 7}], outputs=["A3"])["runs"]
    assert runs[0]["outputs"] == {"A3": 70}
    assert (api._changes, len(api._undo.undo_stack), dict(api._g._on_disk), api._dirty) == before
    assert text(api, 0, 0) == "5"


def test_the_copy_is_reused_until_the_workbook_changes(monkeypatch):
    api = _api()
    loads = []
    real = live.load_workbook
    monkeypatch.setattr(live, "load_workbook", lambda *a: loads.append(1) or real(*a))
    for _ in range(2):
        call(api, "evaluate", formulas=["=A1"])
    assert len(loads) == 1
    api.set_cell(0, 0, "3")
    assert call(api, "evaluate", formulas=["=A1"])["results"][0]["value"] == 3
    assert len(loads) == 2


def test_quick_reads_need_no_copy(monkeypatch):
    api = _api()
    monkeypatch.setattr(live, "load_workbook", None)
    rev = revision(api)
    assert call(api, "read_cells", targets=["A3"])["values"] == {"A3": 20}
    assert call(api, "explain_cell", cell="A3")["formula"] == "=A1*A2"
    assert revision(api) == rev and not api._dirty


def test_the_copy_never_loads_a_module_the_user_declined(tmp_path, monkeypatch):
    """`requires` lists what the file asked for, not what the user allowed."""
    (tmp_path / "declined_mod.py").write_text("raise SystemExit('imported')\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    api = _api()
    api._g.requires = ["declined_mod"]
    call(api, "evaluate", formulas=["=A1"])
    assert "declined_mod" not in sys.modules


def test_untrusted_code_does_not_run_in_the_copy(tmp_path):
    g = Grid()
    g.mode = Mode.HYBRID
    g._apply_mode_libs()
    marker = tmp_path / "book.json"
    g.code = "def f(x):\n    return x + 1\n"
    g.setcell(0, 0, "=py.f(1)")
    g.jsonsave(str(marker))
    api = Api(Grid())
    assert api.open_file(str(marker), {"load_code": False})["ok"]
    api._live.access = "read"
    got = call(api, "describe_workbook")
    assert any("did not run" in n for n in got["warnings"])
    assert api.open_file(str(marker), {"load_code": True})["ok"]
    api._live.access = "read"
    assert "2" in json.dumps(call(api, "read_cells", targets=["A1"])["values"])


# --- editing ----------------------------------------------------------------


def test_an_edit_is_one_undo_step_and_is_not_saved():
    api = _api()
    api.add_sheet("Plan")
    api.set_active(0)
    steps = len(api._undo.undo_stack)
    r = call(
        api,
        "edit_cells",
        base_revision=revision(api),
        cells={"Sheet1!A1": 4, "Plan!B2": "=Sheet1!A3"},
    )
    assert r["revision"] == revision(api)
    assert api._g.active == 0
    assert len(api._undo.undo_stack) == steps + 1
    assert api.dims()["dirty"]
    status = api.agent_status()
    assert status["edits"] == 1
    assert status["message"] == "Agent: 2 cells on Plan, Sheet1"
    assert "A1" in status["cells"] and "B2" not in status["cells"]
    api.undo()
    assert text(api, 0, 0) == "2"
    assert api._g._sheet_cells("Plan").get((1, 1)) is None
    assert api.agent_status()["cells"] == []


def test_switching_sheets_does_not_redirect_an_edit():
    """The active sheet is not part of the revision, so an edit must name its sheet."""
    api = _api()
    api.add_sheet("Costs")
    api.set_cell(0, 0, "keep")
    api.set_active(0)
    d = call(api, "describe_workbook")
    assert d["active_sheet"] == "Sheet1"
    rev = d["revision"]
    call(api, "evaluate", formulas=["=A1"])
    api.set_active(1)
    assert revision(api) == rev
    for tool, args in (
        ("edit_cells", {"cells": {"A1": "x"}}),
        ("run_command", {"command": "blank", "range": "A1"}),
        ("run_command", {"command": "colwidth"}),
        ("run_command", {"commands": [{"command": "format", "args": ["b"], "range": "A1"}]}),
        ("edit_model", {"text": "x"}),
    ):
        with pytest.raises(ToolError, match="names no sheet"):
            call(api, tool, base_revision=rev, **args)
    assert revision(api) == rev and text(api, 0, 0) == "keep"
    # Reads follow the user, in the workbook and in the copy.
    assert call(api, "describe_workbook")["active_sheet"] == "Costs"
    assert call(api, "read_cells", targets=["A1"])["values"] == {"A1": "keep"}
    assert call(api, "evaluate", formulas=["=A1"])["results"][0]["value"] == "keep"
    # A name that has a sheet, and a command on the whole workbook, need none.
    r = call(api, "edit_cells", base_revision=rev, cells={"Rate": 5})
    call(api, "run_command", base_revision=r["revision"], command="gformat", args=["I"])
    assert text(api, 0, 0) == "keep" and api._g._sheet_cells("Sheet1")[(0, 0)].val == 5


def test_a_change_to_no_cell_is_said_so():
    api = _api()
    rev = revision(api)
    api.run_command("format", ["b"], {"c1": 0, "r1": 0, "c2": 0, "r2": 0})
    assert revision(api) != rev
    with pytest.raises(ToolError, match="No cell changed, so a name, format"):
        call(api, "edit_cells", base_revision=rev, cells={"A1": 1})


def test_read_access_does_not_call_the_workbooks_python():
    api = _api("read")
    g = api._g
    g.mode = Mode.HYBRID
    g.code = "def f(x):\n    return x + 1\n"
    g.python_trusted = True
    g.recalc()
    for formula in ("=py.f(1)", "=SUM(A1, IF(TRUE, py.f(1)))", "py.f(1)"):
        with pytest.raises(ToolError, match="reading only"):
            call(api, "evaluate", formulas=[formula])
    assert call(api, "evaluate", formulas=['="py.f(1)"'])["results"][0]["value"] == "py.f(1)"
    api._live.access = "edit"
    assert call(api, "evaluate", formulas=["=py.f(1)"])["results"][0]["value"] == 2


def test_sheet_edits_are_undone():
    api = _api()
    api.add_sheet("Plan")
    r = call(
        api, "edit_sheet", base_revision=revision(api), action="rename", sheet="Sheet1", name="In"
    )
    assert r["sheets"] == ["In", "Plan"] and api._g._active.name == "Plan"
    call(api, "edit_sheet", base_revision=r["revision"], action="delete", sheet="Plan")
    assert api._g.sheet_names() == ["In"]
    api.undo()
    api.undo()
    assert api._g.sheet_names() == ["Sheet1", "Plan"] and api._g._active.name == "Plan"


def test_an_edit_based_on_an_old_read_is_refused_with_the_changes():
    api = _api()
    rev = revision(api)
    api.set_cell(0, 0, "9")
    with pytest.raises(ToolError, match=r"1 cells changed|2 cells changed") as exc:
        call(api, "edit_cells", base_revision=rev, cells={"A1": 1})
    assert "Sheet1!A1" in str(exc.value) and "9" in str(exc.value)
    assert text(api, 0, 0) == "9"


def test_a_failed_edit_leaves_no_trace():
    api = _api()
    api.set_cell(5, 5, "1")
    api.undo()  # leaves a redo step, which a failed edit must keep
    before = (api._revision(), len(api._undo.undo_stack), len(api._undo.redo_stack))
    names = [n.name for n in api._g.names]
    for tool, args in (
        ("edit_cells", {"cells": {"A1": 7, "Nope": 1}}),
        ("edit_cells", {"cells": {"A1": 7}, "new_sheets": ["Sheet1"]}),
        ("run_command", {"command": "name", "args": ["9bad"], "range": "A1"}),
        ("edit_model", {"text": "x", "items": {"Good": "A1", "Bad[": "A2"}}),
    ):
        with pytest.raises(ToolError):
            call(api, tool, base_revision=before[0], **args)
    assert (api._revision(), len(api._undo.undo_stack), len(api._undo.redo_stack)) == before
    assert text(api, 0, 0) == "2" and api._g.cell(0, 2).val == 20
    assert [n.name for n in api._g.names] == names
    assert api._g.sheet_names() == ["Sheet1"] and api._g._active.model_text == ""


def test_undo_after_edit_model_restores_everything():
    api = _api()
    call(
        api,
        "edit_model",
        base_revision=revision(api),
        text="Top = 1",
        backend="pulp",
        items={"Top output": "B1"},
    )
    assert api._g.data_items and api._g._active.model_text
    api.undo()
    sh = api._g._active
    assert (api._g.data_items, sh.model_text, sh.model_backend) == ({}, "", "builtin")
    assert [n.name for n in api._g.names] == ["Rate"]


def test_undo_edit_takes_back_only_the_agents_last_change():
    api = _api()
    r = call(api, "edit_cells", base_revision=revision(api), cells={"A1": 4})
    r = call(api, "undo_edit", base_revision=r["revision"])
    assert text(api, 0, 0) == "2"
    with pytest.raises(ToolError, match="not yours"):
        call(api, "undo_edit", base_revision=r["revision"])
    call(api, "edit_cells", base_revision=r["revision"], cells={"A1": 4})
    api.set_cell(1, 0, "11")
    with pytest.raises(ToolError, match="not yours"):
        call(api, "undo_edit", base_revision=revision(api))
    assert text(api, 0, 0) == "4"


def test_edits_from_both_sides_at_once_lose_nothing():
    api = _api()
    done = threading.Event()

    def user() -> None:
        for i in range(40):
            api.set_cell(i, 3, str(i))
        done.set()

    t = threading.Thread(target=user)
    t.start()
    kept = 0
    for i in range(200):
        try:
            call(api, "edit_cells", base_revision=revision(api), cells={f"C{kept + 1}": i})
            kept += 1
        except ToolError as exc:
            assert "revision" in str(exc)
        if done.is_set() and kept >= 3:
            break
    t.join()
    assert [text(api, i, 3) for i in range(40)] == [str(i) for i in range(40)]
    assert all(text(api, i, 2) for i in range(kept))


def test_typing_over_an_agents_change_is_reported_not_written():
    api = _api()
    started_from = text(api, 0, 0)
    call(api, "edit_cells", base_revision=revision(api), cells={"A1": 4})
    assert api.set_cell(0, 0, "9", started_from)["conflict"] == "4"
    assert text(api, 0, 0) == "4"
    assert "conflict" not in api.set_cell(0, 0, "9", "4")
    assert text(api, 0, 0) == "9"


# --- models -----------------------------------------------------------------


def _modelled() -> Api:
    api = Api(Grid())
    assert api.open_file(str(EXAMPLES / "example_crosstab.json"), {"load_code": True})["ok"]
    api._live.access = "edit"
    return api


def _answer(api: Api, allow: bool) -> threading.Thread:
    """Answer the next question, as the user would."""

    def wait() -> None:
        for _ in range(500):
            q = api.agent_status()["question"]
            if q:
                assert "LpProblem" in q["text"]
                api.answer_agent(q["id"], allow)
                return
            time.sleep(0.01)

    t = threading.Thread(target=wait)
    t.start()
    return t


def test_a_model_runs_only_when_the_user_allows_it():
    api = _modelled()
    t = _answer(api, False)
    with pytest.raises(ToolError, match="did not allow"):
        call(api, "run_model", outputs=["flow"])
    t.join()
    t = _answer(api, True)
    before = api._changes
    assert call(api, "run_model", outputs=["flow"])["runs"][0]["model"]["status"] == "Optimal"
    t.join()
    call(api, "run_model", outputs=["flow"])  # the same text is not asked about again
    assert api._changes == before
    api.set_model(api._g._active.model_text + "\nx = 1\n")
    t = _answer(api, False)
    with pytest.raises(ToolError, match="did not allow"):
        call(api, "run_model", outputs=["flow"])
    t.join()


def test_an_unanswered_question_times_out(monkeypatch):
    monkeypatch.setattr("gridcalc.live.ANSWER_S", 0.05)
    api = _modelled()
    with pytest.raises(ToolError, match="did not allow"):
        call(api, "run_model")
    assert api.agent_status()["question"] is None


def test_the_grid_stays_usable_while_a_model_runs():
    api = _modelled()
    text_ = "from pulp import *\nLpProblem\nn = 0\nwhile True:\n    n += 1\n"
    call(api, "edit_model", base_revision=revision(api), text=text_)
    t = _answer(api, True)
    out: list[str] = []
    run = threading.Thread(
        target=lambda: out.append(json.dumps(call(api, "run_model", timeout=1.5)))
    )
    run.start()
    t.join()
    start = time.monotonic()
    api.set_cell(30, 0, "7")
    api.viewport(0, 0, 10, 10)
    assert time.monotonic() - start < 0.5
    assert run.is_alive()
    run.join()
    assert "error" in out[0]


# --- the connection ---------------------------------------------------------


@pytest.fixture
def where(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A short private directory: a socket's path holds about 100 bytes."""
    d = Path(tempfile.mkdtemp(dir="/tmp"))
    monkeypatch.setenv("GRIDCALC_LIVE_DIR", str(d))
    yield d
    shutil.rmtree(d)


@unix
def test_the_relay_reaches_the_app_only_while_it_shares(where):
    api, relay = _api("off"), Relay()
    with pytest.raises(ToolError, match="Agent access"):
        revision(relay)
    assert api.set_agent_access("read")["access"] == "read"
    rev = revision(relay)
    with pytest.raises(ToolError, match="reading only"):
        call(relay, "edit_cells", base_revision=rev, cells={"A1": 3})
    api.set_agent_access("edit")
    call(relay, "edit_cells", base_revision=rev, cells={"A1": 3})
    assert text(api, 0, 0) == "3"
    api.set_agent_access("off")
    assert list(where.iterdir()) == []
    with pytest.raises(ToolError, match="Agent access"):
        revision(relay)


@unix
def test_opening_another_workbook_stops_sharing(where):
    api = _api("off")
    api.set_agent_access("edit")
    assert api.open_file(str(EXAMPLES / "example_lp.json"), {"load_code": False})["ok"]
    assert api.agent_status()["access"] == "off"
    with pytest.raises(ToolError, match="Agent access"):
        revision(Relay())


@unix
def test_one_window_shares_at_a_time_and_a_dead_socket_is_replaced(where):
    first, second = _api("off"), _api("off")
    (where / "app.sock").touch()  # what a crash leaves
    assert first.set_agent_access("read")["ok"]
    assert "another gridcalc window" in second.set_agent_access("read")["error"]
    first.set_agent_access("off")
    assert second.set_agent_access("read")["ok"]
    second.set_agent_access("off")


@unix
def test_a_directory_others_can_open_is_refused(where):
    os.chmod(where, 0o750)  # noqa: S103
    api = _api("off")
    assert "chmod 700" in api.set_agent_access("read")["error"]
    assert api.agent_status()["access"] == "off"


@unix
def test_the_server_process_lists_tools_before_the_app_runs(where):
    api = _api("off")
    msgs = [
        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"id": 2, "method": "tools/list"},
        {"id": 3, "method": "tools/call", "params": {"name": "describe_workbook"}},
    ]
    send = "".join(json.dumps({"jsonrpc": "2.0", **m}) + "\n" for m in msgs)

    def run() -> list[Any]:
        p = subprocess.run(
            [sys.executable, "-m", "gridcalc.mcp", "--app"],
            input=send,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert p.returncode == 0, p.stderr
        return [json.loads(line)["result"] for line in p.stdout.splitlines()]

    hello, tools, result = run()
    assert "Only the user can save" in hello["instructions"]
    assert len(tools["tools"]) == len(LiveWorkspace(None).tools)
    assert result["isError"] and "Agent access" in result["content"][0]["text"]
    api.set_agent_access("read")
    result = run()[2]
    assert not result["isError"] and "Sheet1" in result["content"][0]["text"]
    api.set_agent_access("off")


def test_app_takes_no_file_options():
    p = subprocess.run(
        [sys.executable, "-m", "gridcalc.mcp", "--app", "--write"], capture_output=True, text=True
    )
    assert p.returncode == 2 and "--app takes no other option" in p.stderr


def test_a_table_for_a_new_sheet_does_not_land_on_the_active_one():
    api = _api()
    rev = revision(api)
    with pytest.raises(ToolError, match="Plan!A1"):
        call(api, "edit_cells", base_revision=rev, cells={"A1": "x"}, new_sheets=["Plan"])
    assert (text(api, 0, 0), api._g.sheet_names()) == ("2", ["Sheet1"])
    cells = {"A1": 3, "Plan!A1": "x"}
    call(api, "edit_cells", base_revision=rev, cells=cells, new_sheets=["Plan"])
    assert text(api, 0, 0) == "3"
