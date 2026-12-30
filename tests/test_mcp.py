"""Tests for `gridcalc-mcp`: the protocol (`gridcalc.mcp`) and its tools (`gridcalc.mcptools`)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from gridcalc import commands, mcptools
from gridcalc.engine import Grid, Mode, NamedRange
from gridcalc.loader import load_workbook
from gridcalc.mcp import LEGACY, Server
from gridcalc.mcptools import ToolError, Workspace

META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientCapabilities": {},
}


def _grid(cells: dict[tuple[int, int], str], mode: Mode = Mode.EXCEL) -> Grid:
    g = Grid()
    g.mode = mode
    g._apply_mode_libs()
    g.setcells_bulk([(c, r, t) for (c, r), t in cells.items()])
    return g


@pytest.fixture
def book(tmp_path: Path) -> Path:
    """Rate, Qty and Total = Rate * Qty, as JSON."""
    g = _grid({(0, 0): "rate", (1, 0): "2", (0, 1): "qty", (1, 1): "10", (1, 2): "=B1*B2"})
    for name, r in (("Rate", 0), ("Qty", 1), ("Total", 2)):
        g.names.append(NamedRange(name, 1, r, 1, r, sheet=g.sheets[0].name))
    path = tmp_path / "book.json"
    assert g.jsonsave(str(path)) == 0
    return path


@pytest.fixture
def ws(book: Path) -> Workspace:
    return Workspace(book.parent, write=True)


def call(ws: Workspace, tool: str, **args: Any) -> Any:
    args.setdefault("path", "book.json")
    return json.loads(ws.call(tool, args))


def revision(ws: Workspace, path: str = "book.json") -> str:
    return str(call(ws, "describe_workbook", path=path)["revision"])


# --- protocol ---------------------------------------------------------------


def rpc(server: Server, method: str, params: Any = None, rid: Any = 1) -> Any:
    msg = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        msg["params"] = params
    reply = server.handle(json.dumps(msg))
    return None if reply is None else json.loads(reply)


def test_modern_discover_and_list(ws):
    s = Server(ws)
    r = rpc(s, "server/discover", {"_meta": META})["result"]
    assert r["resultType"] == "complete"
    assert "2026-07-28" in r["supportedVersions"]
    assert r["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "gridcalc"
    assert {"ttlMs", "cacheScope"} <= r.keys()
    tools = rpc(s, "tools/list", {"_meta": META})["result"]["tools"]
    assert [t["name"] for t in tools][0] == "describe_workbook"


def test_modern_request_is_checked(ws):
    s = Server(ws)
    bad = {**META, "io.modelcontextprotocol/protocolVersion": "1900-01-01"}
    err = rpc(s, "tools/list", {"_meta": bad})["error"]
    assert err["code"] == -32022
    assert err["data"]["requested"] == "1900-01-01"
    del bad["io.modelcontextprotocol/clientCapabilities"]
    bad["io.modelcontextprotocol/protocolVersion"] = "2026-07-28"
    assert rpc(s, "tools/list", {"_meta": bad})["error"]["code"] == -32602
    # Neither era: no version stated and no handshake.
    assert rpc(s, "tools/list")["error"]["code"] == -32602


@pytest.mark.parametrize("asked", [*LEGACY, "2030-01-01"])
def test_legacy_handshake(ws, asked):
    s = Server(ws)
    r = rpc(s, "initialize", {"protocolVersion": asked, "capabilities": {}})["result"]
    assert r["protocolVersion"] == (asked if asked in LEGACY else LEGACY[0])
    assert s.handle('{"jsonrpc":"2.0","method":"notifications/initialized"}') is None
    listed = rpc(s, "tools/list")["result"]
    assert listed["tools"] and "resultType" not in listed
    # A dual-era client probes with server/discover; without _meta it must fail.
    assert "error" in rpc(s, "server/discover")


def test_malformed_messages(ws):
    s = Server(ws)
    assert json.loads(s.handle("{nope"))["error"]["code"] == -32700
    assert json.loads(s.handle("[]"))["error"]["code"] == -32600
    assert rpc(s, "ping", rid=None)["error"]["code"] == -32600
    assert rpc(s, "nope", {"_meta": META})["error"]["code"] == -32601
    assert rpc(s, "tools/call", {"_meta": META, "name": "nope"})["error"]["code"] == -32602
    batch = json.dumps([{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in (1, 2)])
    assert [m["id"] for m in json.loads(s.handle(batch))] == [1, 2]


def test_tool_failure_is_a_result(ws):
    s = Server(ws)
    params = {"_meta": META, "name": "read_cells", "arguments": {"path": "x.json", "targets": []}}
    r = rpc(s, "tools/call", params)["result"]
    assert r["isError"] and "no such file" in r["content"][0]["text"]


def _spawn(cwd: Path, *argv: str, send: list[dict[str, Any]]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *argv],
        input="".join(json.dumps(m) + "\n" for m in send),
        capture_output=True,
        text=True,
        cwd=cwd,
        timeout=60,
        env={**os.environ, "GRIDCALC_SANDBOX": "1"},
    )


# A tool that, like a solver, writes to descriptor 1 and reads descriptor 0.
NOISY = """
import os
from gridcalc import mcp
real = mcp.Workspace.call
def call(self, name, args):
    os.write(1, b"NOISE")
    assert os.read(0, 10) == b""
    return real(self, name, args)
mcp.Workspace.call = call
mcp.main()
"""


@pytest.mark.parametrize("argv", [["-m", "gridcalc.mcp"], ["-c", NOISY]])
def test_process_keeps_stdio_for_the_protocol(book, argv):
    args = {"path": "book.json", "targets": ["Total"]}
    params = {"_meta": META, "name": "read_cells", "arguments": args}
    send = [{"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": params} for i in "ab"]
    p = _spawn(book.parent, *argv, send=send)
    assert p.returncode == 0, p.stderr  # it exits at end of input
    replies = [json.loads(line) for line in p.stdout.splitlines()]
    assert [r["id"] for r in replies] == ["a", "b"]
    for r in replies:
        assert json.loads(r["result"]["content"][0]["text"])["values"] == {"Total": 20}
    assert p.stderr.count("NOISE") == (2 if argv[0] == "-c" else 0)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX root")
def test_filesystem_root_must_be_named():
    p = _spawn(Path("/"), "-m", "gridcalc.mcp", send=[])
    assert p.returncode == 2 and "--root" in p.stderr


# --- what the server may do -------------------------------------------------


def test_tools_follow_the_flags(tmp_path):
    def names(**kw: bool) -> set[str]:
        return set(Workspace(tmp_path, **kw).tools)

    read = names()
    assert not any(t.writes for t in Workspace(tmp_path).tools.values())
    assert names(write=True) - read == {
        "edit_cells",
        "edit_model",
        "edit_sheet",
        "run_command",
        "create_workbook",
        "undo_edit",
    }
    assert names(trust=True) - read == {"run_model"}
    assert names(models=True) - read == {"run_model"}


def test_files_outside_root_are_refused(ws, tmp_path):
    inner = tmp_path / "inner"
    inner.mkdir()
    (inner / "link.json").symlink_to(tmp_path / "book.json")
    small = Workspace(inner, write=True)
    for path in ("../book.json", str(tmp_path / "book.json"), "link.json"):
        with pytest.raises(ToolError, match="outside"):
            call(small, "describe_workbook", path=path)
    with pytest.raises(ToolError, match="outside"):
        call(small, "create_workbook", path="../new.json")
    with pytest.raises(ToolError, match="outside"):
        call(ws, "edit_cells", base_revision=revision(ws), cells={"A1": 1}, save_as="../x.json")
    with pytest.raises(ToolError, match="not a workbook"):
        call(ws, "describe_workbook", path="notes.txt")


@pytest.mark.parametrize("text", ['{"version": 1}', '{"name": "pkg"}', "[1]", "nope"])
def test_other_json_is_refused(ws, tmp_path, text):
    other = tmp_path / "package.json"
    other.write_text(text)
    with pytest.raises(ToolError):
        call(ws, "describe_workbook", path="package.json")
    assert other.read_text() == text


def test_python_does_not_run_without_trust(tmp_path):
    """Even in a PYTHON workbook with no code, where the loader's default would trust it."""
    assert _grid({(0, 0): "1"}, Mode.PYTHON).jsonsave(str(tmp_path / "p.json")) == 0
    args = {"path": "p.json", "formulas": ["=6*7"]}
    r = call(Workspace(tmp_path), "evaluate", **args)["results"][0]["value"]
    assert isinstance(r, dict) and "error" in r
    assert call(Workspace(tmp_path, trust=True), "evaluate", **args)["results"][0]["value"] == 42


def test_code_block_is_withheld_and_kept(tmp_path):
    g = _grid({(0, 0): "=py.f(2)", (1, 0): "1"}, Mode.HYBRID)
    g.code = "def f(x):\n    return x * 21\n"
    assert g.jsonsave(str(tmp_path / "h.json")) == 0
    ws = Workspace(tmp_path, write=True)
    d = call(ws, "describe_workbook", path="h.json")
    assert any("--trust" in w for w in d["warnings"])
    call(ws, "edit_cells", path="h.json", base_revision=d["revision"], cells={"B1": 5})
    assert json.loads((tmp_path / "h.json").read_text())["code"] == g.code


def test_mode_is_not_a_command(ws):
    with pytest.raises(ToolError, match="must be one of"):
        call(ws, "run_command", base_revision=revision(ws), command="mode", args=["python"])


def test_every_command_is_in_the_registry():
    for name in mcptools.COMMANDS:
        assert commands.BY_NAME[name].name == name


def test_guide_lists_every_tool(tmp_path):
    guide = (Path(__file__).parents[1] / "docs" / "guide" / "mcp.md").read_text(encoding="utf-8")
    for name in Workspace(tmp_path, write=True, trust=True).tools:
        assert f"| `{name}` |" in guide


# --- arguments --------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "says"),
    [
        ({}, "needs targets"),
        ({"targets": "A1"}, "must be of type array"),
        ({"targets": [1]}, "each item of targets"),
        ({"targets": ["A1"], "nope": 1}, "no argument 'nope'"),
        ({"targets": ["A1"], "formulas": 1}, "must be of type boolean"),
        ({"targets": ["Nope"]}, "no defined name or cell"),
        ({"targets": ["A1:Z9999"]}, "limit"),
    ],
)
def test_bad_arguments(ws, args, says):
    with pytest.raises(ToolError, match=says):
        call(ws, "read_cells", **args)


# --- reading and calculating ------------------------------------------------


def test_describe(ws):
    d = call(ws, "describe_workbook")
    assert d["mode"] == "EXCEL"
    assert d["sheets"] == [{"name": "Sheet1", "used": "A1:B3", "formulas": 1, "errors": 0}]
    assert set(d["names"]) == {"Rate", "Qty", "Total"}


def test_read_formulas_and_display(ws):
    r = call(ws, "read_cells", targets=["Total", "A1:B2"], formulas=True, display=True)
    assert r["values"] == {"Total": 20, "A1:B2": [["rate", 2], ["qty", 10]]}
    assert r["formulas"] == {"Total": {"B3": "=B1*B2"}, "A1:B2": {}}
    assert r["display"]["Total"] == [["20"]]


def test_explain_finds_where_an_error_starts(tmp_path):
    g = _grid({(0, 0): "0", (0, 1): "=1/A1", (0, 2): "=A2+1", (0, 3): "=SUM(A2:A3)", (1, 0): "7"})
    assert g.jsonsave(str(tmp_path / "e.json")) == 0
    ws = Workspace(tmp_path)
    r = call(ws, "explain_cell", path="e.json", cell="A4")
    assert r["value"] == {"error": "#DIV/0!"}
    assert [e["cell"] for e in r["error_sources"]] == ["Sheet1!A2"]
    assert r["error_sources"][0]["formula"] == "=1/A1"
    r = call(ws, "explain_cell", path="e.json", cell="A2")
    assert r["reads"] == [{"cell": "Sheet1!A1", "value": 0}]
    assert r["read_by"] == ["Sheet1!A3", "Sheet1!A4"]  # A4 reads it through a range
    assert "error_sources" not in call(ws, "explain_cell", path="e.json", cell="B1")


def test_explain_a_cycle_ends(tmp_path):
    g = _grid({(0, 0): "=B1", (1, 0): "=A1"})
    assert g.jsonsave(str(tmp_path / "c.json")) == 0
    r = call(Workspace(tmp_path), "explain_cell", path="c.json", cell="A1")
    assert r["error_sources"][0]["cell"] == "Sheet1!A1"


def test_calculating_leaves_the_file_alone(ws, book):
    before = book.read_bytes()
    r = call(ws, "run_cases", cases=[{"Rate": 3}, {"Qty": 0}], outputs=["Total"])
    assert [x["outputs"]["Total"] for x in r["runs"]] == [30, 0]
    r = call(ws, "evaluate", formulas=["=Total*2", "=SEQUENCE(2)", "=1/0"])
    assert [x["value"] for x in r["results"]] == [40, [[1], [2]], {"error": "#DIV/0!"}]
    r = call(ws, "goal_seek", goal="B3 = 100 by B1")
    assert r["goal"]["converged"] and r["goal"]["var_value"] == pytest.approx(10)
    assert call(ws, "read_cells", targets=["Total"])["values"]["Total"] == 20
    assert book.read_bytes() == before


def test_solve(tmp_path):
    src = Path(__file__).parents[1] / "examples" / "example_lp.json"
    (tmp_path / "lp.json").write_bytes(src.read_bytes())
    r = call(Workspace(tmp_path), "solve", path="lp.json", sensitivity=True)
    assert r["solve"]["optimal"] and not r["solve"]["applied"]
    with pytest.raises(ToolError, match="no model named"):
        call(Workspace(tmp_path), "solve", path="lp.json", model="nope")


def test_run_model(tmp_path):
    src = Path(__file__).parents[1] / "examples" / "example_crosstab.json"
    (tmp_path / "m.json").write_bytes(src.read_bytes())
    ws = Workspace(tmp_path, trust=True)
    r = call(ws, "run_model", path="m.json", outputs=["flow"])
    assert r["runs"][0]["model"]["status"] == "Optimal"
    assert (tmp_path / "m.json").read_bytes() == src.read_bytes()
    with pytest.raises(ToolError, match="timeout"):
        call(ws, "run_model", path="m.json", timeout=1e9)


PLANTS = {
    "Data!A1:B3": [["north", 2], ["south", 3], ["need", 10]],
    "Model!A1:A2": [["make"], ["cost"]],
}
ITEMS = {
    "Plants": "Data!A1:A2",
    "cost[Plants]": "Data!B1:B2",
    "need": "Data!B3",
    "make[Plants] output": "B1:C1",
    "total output": "B2",
}
MODEL = """from pulp import *
p = LpProblem("p", LpMinimize)
make = LpVariable.dicts("make", Plants, 0, 6)
p += lpSum(cost[i] * make[i] for i in Plants)
p += lpSum(make[i] for i in Plants) >= need
p.solve()
total = p.objective
"""


@pytest.mark.parametrize("suffix", ["json", "xlsx"])
def test_an_agent_writes_corrects_and_runs_a_model(tmp_path, suffix):
    path = f"m.{suffix}"
    ws = Workspace(tmp_path, write=True, models=True)
    rev = call(ws, "create_workbook", path=path, sheets=["Data", "Model"], cells=PLANTS)
    r = call(
        ws,
        "edit_model",
        path=path,
        base_revision=rev["revision"],
        sheet="Model",
        text="import os\n" + MODEL,
        items=ITEMS,
    )
    assert any("os" in p for p in r["problems"])
    with pytest.raises(ToolError, match="os"):
        call(ws, "run_model", path=path, sheet="Model")
    r = call(ws, "edit_model", path=path, base_revision=r["revision"], sheet="Model", text=MODEL)
    assert r["problems"] == []

    fresh = Workspace(tmp_path, write=True, models=True)
    seen = call(fresh, "describe_workbook", path=path)["sheets"][1]["model"]
    assert seen == {"backend": "builtin", "text": MODEL, "problems": []}
    cases = [{}, {"need": 4}]
    runs = call(
        fresh, "run_model", path=path, sheet="Model", cases=cases, outputs=["make", "total"]
    )["runs"]
    assert [x["outputs"] for x in runs] == [
        {"make": [[6, 4]], "total": 24},
        {"make": [[4, 0]], "total": 8},
    ]
    call(
        fresh,
        "edit_cells",
        path=path,
        base_revision=r["revision"],
        cells=runs[0]["outputs"],
    )
    kept = call(fresh, "read_cells", path=path, targets=["total"])
    assert "24" in json.dumps(kept)


def test_a_failing_model_reports_its_line(ws):
    text = "x = 1\ny = x / 0\n"
    run = Workspace(ws.root, write=True, models=True)
    call(run, "edit_model", base_revision=revision(run), text=text)
    model = call(run, "run_model")["runs"][0]["model"]
    assert "ZeroDivisionError" in model["error"] and "line 2" in model["error"]


def test_a_model_edit_is_refused_whole(ws, book):
    before, rev = book.read_bytes(), revision(ws)
    for items, why in (
        ({"Rate": "B2"}, "already defined"),
        ({"Nope": None}, "needs a range"),
        ({"Qty": None, "x[Rate, Rate, Rate]": "B1"}, "at most two"),
        ({"x": 5}, "give a range"),
    ):
        with pytest.raises(ToolError, match=why):
            call(ws, "edit_model", base_revision=rev, text="x = 1", items=items)
    with pytest.raises(ToolError, match="needs text"):
        call(ws, "edit_model", base_revision=rev)
    with pytest.raises(ToolError, match="must be one of"):
        call(ws, "edit_model", base_revision=rev, backend="excel")
    assert book.read_bytes() == before


def test_models_flag_does_not_run_the_code_block(tmp_path):
    g = _grid({(0, 0): "=twice(4)"}, Mode.HYBRID)
    g.code = "def twice(x):\n    return 2 * x\n"
    g.jsonsave(str(tmp_path / "c.json"))
    ws = Workspace(tmp_path, write=True, models=True)
    assert any("did not run" in n for n in call(ws, "describe_workbook", path="c.json")["warnings"])
    call(ws, "edit_model", path="c.json", base_revision=revision(ws, "c.json"), text="x = 1")
    saved = json.loads((tmp_path / "c.json").read_text())
    assert saved["code"] == g.code


def test_large_result_is_refused(ws, monkeypatch):
    monkeypatch.setattr(mcptools, "MAX_CHARS", 50)
    with pytest.raises(ToolError, match="ask for less"):
        call(ws, "describe_workbook")


# --- editing ----------------------------------------------------------------


def test_edit_is_saved_and_moves_the_revision(ws, book):
    rev = revision(ws)
    r = call(
        ws,
        "edit_cells",
        base_revision=rev,
        cells={"Rate": 3, "D1:D3": "=$B$1*B1", "C1": "'=text", "C2": "12", "A2": None},
    )
    assert r["revision"] != rev and r["written"] == 7 and r["errors"] == 0
    g = load_workbook(book)
    assert [g.cell(3, i).text for i in range(3)] == ["=$B$1*B1", "=$B$1*B2", "=$B$1*B3"]
    v = call(ws, "read_cells", targets=["Total", "C1", "C2", "A2"])["values"]
    assert v == {"Total": 30, "C1": "=text", "C2": "12", "A2": None}


def test_edit_reports_new_errors_only(ws):
    r = call(ws, "edit_cells", base_revision=revision(ws), cells={"C1": "=1/0"})
    assert r["new_errors"] == {"Sheet1!C1": "#DIV/0!"}
    r = call(ws, "edit_cells", base_revision=r["revision"], cells={"C2": "=NOPE(1)", "C3": 1})
    assert r["errors"] == 2 and r["new_errors"] == {"Sheet1!C2": "#NAME?"}


def test_edit_other_and_new_sheets(ws):
    r = call(
        ws,
        "edit_cells",
        base_revision=revision(ws),
        new_sheets=["Out put"],
        cells={"'Out put'!A1": "=Sheet1!B3+1", "Sheet1!B1": 4},
    )
    assert r["written"] == 2
    assert call(ws, "read_cells", targets=["'Out put'!A1"])["values"] == {"'Out put'!A1": 41}


def test_stale_edit_is_refused_and_lists_what_changed(ws, book):
    rev = revision(ws)
    g = load_workbook(book)  # someone else saves the file
    g.setcell(1, 0, "5")
    assert g.jsonsave(str(book)) == 0
    theirs = book.read_bytes()
    with pytest.raises(ToolError) as exc:
        call(ws, "edit_cells", base_revision=rev, cells={"Qty": 1})
    text = str(exc.value)
    assert "2 cells changed" in text
    changed = {c["cell"]: c for c in json.loads(text.split("changed: ", 1)[1])}
    assert changed["Sheet1!B1"]["was"]["value"] == 2 and changed["Sheet1!B1"]["now"]["value"] == 5
    assert changed["Sheet1!B3"]["now"] == {"value": 50, "formula": "=B1*B2"}
    assert book.read_bytes() == theirs
    # The refusal names the revision to go on from.
    call(ws, "edit_cells", base_revision=revision(ws), cells={"Qty": 1})
    assert call(ws, "read_cells", targets=["Total"])["values"]["Total"] == 5


def test_change_during_an_edit_is_not_overwritten(ws, book, monkeypatch):
    rev = revision(ws)
    real = mcptools.save_losses

    def slow(g: Grid, path: Path) -> list[str]:
        other = load_workbook(book)
        other.setcell(1, 0, "9")
        other.jsonsave(str(book))
        return real(g, path)

    monkeypatch.setattr(mcptools, "save_losses", slow)
    with pytest.raises(ToolError, match="not saved"):
        call(ws, "edit_cells", base_revision=rev, cells={"Rate": 1})
    assert call(ws, "read_cells", targets=["Rate"])["values"]["Rate"] == 9


def test_failed_edit_leaves_no_trace(ws, book):
    before = book.read_bytes()
    rev = revision(ws)
    for cells in ({"Rate": 1, "Nope": 2}, {"Rate": 1, "A1:B2": [1]}):
        with pytest.raises(ToolError):
            call(ws, "edit_cells", base_revision=rev, cells=cells)
    assert call(ws, "read_cells", targets=["Rate"])["values"]["Rate"] == 2
    assert book.read_bytes() == before


def test_undo(ws, book):
    first = book.read_bytes()
    a = call(ws, "edit_cells", base_revision=revision(ws), cells={"Rate": 3})["revision"]
    b = call(ws, "run_command", base_revision=a, command="delrow", range="A1:A1")["revision"]
    assert call(ws, "undo_edit", base_revision=b)["revision"] == a
    call(ws, "undo_edit", base_revision=a)
    assert book.read_bytes() == first
    with pytest.raises(ToolError, match="nothing to undo"):
        call(ws, "undo_edit", base_revision=revision(ws))


def test_undo_does_not_discard_another_edit(ws, book):
    mine = call(ws, "edit_cells", base_revision=revision(ws), cells={"Rate": 3})["revision"]
    g = load_workbook(book)
    g.setcell(1, 1, "99")
    assert g.jsonsave(str(book)) == 0
    with pytest.raises(ToolError, match="not saved"):
        call(ws, "undo_edit", base_revision=mine)
    with pytest.raises(ToolError, match="nothing to undo"):
        call(ws, "undo_edit", base_revision=revision(ws))


def test_run_command(ws):
    r = call(ws, "run_command", base_revision=revision(ws), command="insrow", range="A1:A2")
    assert r["message"] == "inserted 2 rows"
    assert call(ws, "describe_workbook")["names"]["Total"] == "Sheet1!$B$5"
    with pytest.raises(ToolError, match="needs a range"):
        call(ws, "run_command", base_revision=r["revision"], command="delrow")
    with pytest.raises(ToolError, match="no such name"):
        call(ws, "run_command", base_revision=r["revision"], command="unname", args=["Zed"])


def test_new_name_keeps_its_sheet(ws):
    r = call(ws, "edit_cells", base_revision=revision(ws), new_sheets=["B"], cells={"B!A1": 7})
    call(
        ws,
        "run_command",
        base_revision=r["revision"],
        command="name",
        args=["Seven"],
        range="A1",
        sheet="B",
    )
    assert call(ws, "describe_workbook")["names"]["Seven"] == "B!$A$1"
    assert call(ws, "read_cells", targets=["Seven"])["values"]["Seven"] == 7


def test_create(ws, tmp_path):
    with pytest.raises(ToolError, match="needs cells"):
        call(ws, "create_workbook", path="new.xlsx")
    r = call(ws, "create_workbook", path="new.xlsx", sheets=["In", "Out"], cells={"In!B1": "=1+1"})
    assert call(ws, "read_cells", path="new.xlsx", targets=["In!B1"])["values"]["In!B1"] == 2
    r = call(
        ws,
        "edit_cells",
        path="new.xlsx",
        base_revision=r["revision"],
        cells={"In!A1": 2, "Out!A1": "=In!A1*2"},
    )
    assert load_workbook(tmp_path / "new.xlsx").sheet_names() == ["In", "Out"]
    assert call(ws, "read_cells", path="new.xlsx", targets=["Out!A1"])["values"]["Out!A1"] == 4
    with pytest.raises(ToolError, match="already exists"):
        call(ws, "create_workbook", path="new.xlsx")


def test_lossy_save_needs_consent(ws, book, tmp_path):
    rev = revision(ws)
    with pytest.raises(ToolError, match="would lose formulas"):
        call(ws, "edit_cells", base_revision=rev, cells={"Rate": 3}, save_as="b.csv")
    assert not (tmp_path / "b.csv").exists()
    r = call(ws, "edit_cells", base_revision=rev, cells={"Rate": 3}, save_as="b.json")
    assert r["path"] == "b.json"
    assert revision(ws) == rev  # the original is unchanged
    with pytest.raises(ToolError, match="already exists"):
        call(ws, "edit_cells", base_revision=rev, cells={"Rate": 3}, save_as="b.json")
    call(ws, "edit_cells", base_revision=rev, cells={}, save_as="b.csv", allow_loss=True)
    assert (tmp_path / "b.csv").exists()


def test_edit_renames_a_table_column(tmp_path):
    ws = Workspace(tmp_path, write=True)
    r = call(ws, "create_workbook", path="t.json")
    cells = {"A1:B3": [["Item", "Qty"], ["x", 1], ["y", 2]], "D1": 0}
    r = call(ws, "edit_cells", path="t.json", base_revision=r["revision"], cells=cells)
    r = call(
        ws,
        "run_command",
        path="t.json",
        base_revision=r["revision"],
        command="table",
        args=["T"],
        range="A1:B3",
    )
    r = call(
        ws,
        "edit_cells",
        path="t.json",
        base_revision=r["revision"],
        cells={"D1": "=SUM(T[Qty])"},
    )
    call(ws, "edit_cells", path="t.json", base_revision=r["revision"], cells={"B1": "Count"})
    got = call(ws, "read_cells", path="t.json", targets=["D1"], formulas=True)
    assert got["values"]["D1"] == 3 and got["formulas"]["D1"] == {"D1": "=SUM(T[Count])"}


# --- check_workbook ---------------------------------------------------------

SAMPLES = Path(__file__).parent / "xlsx"


def test_check_workbook_reports_a_difference(tmp_path):
    (tmp_path / "m.xlsx").write_bytes((SAMPLES / "date_model_excel.xlsx").read_bytes())
    w = Workspace(tmp_path)
    got = call(w, "check_workbook", path="m.xlsx")
    assert (got["matches"], got["mismatch_count"], got["compared"]) == (False, 1, 2201)
    assert got["mismatches"][0]["cell"] == "Summary!B9"
    assert got["revision"] == revision(w, "m.xlsx")
    assert call(w, "check_workbook", path="m.xlsx", tolerance=1e-6)["matches"] is True


def test_check_workbook_caps_the_list(tmp_path, monkeypatch):
    (tmp_path / "m.xlsx").write_bytes(b"x")
    many = {"mismatches": [{"cell": f"A{i}"} for i in range(120)], "compared": 120}
    monkeypatch.setattr(mcptools, "check", lambda path, tol: many)
    got = call(Workspace(tmp_path), "check_workbook", path="m.xlsx")
    assert (len(got["mismatches"]), got["mismatch_count"]) == (mcptools.MAX_LISTED, 120)


def test_check_workbook_is_refused_after_an_edit(tmp_path):
    (tmp_path / "m.xlsx").write_bytes((SAMPLES / "hidden_excel.xlsx").read_bytes())
    w = Workspace(tmp_path, write=True)
    assert call(w, "check_workbook", path="m.xlsx")["matches"] is True
    rev = revision(w, "m.xlsx")
    call(w, "edit_cells", path="m.xlsx", base_revision=rev, cells={"Z99": 1}, allow_loss=True)
    with pytest.raises(ToolError, match="^m.xlsx was last saved by gridcalc"):
        call(w, "check_workbook", path="m.xlsx")


@pytest.mark.parametrize(
    ("args", "says"),
    [
        ({}, "only an .xlsx"),
        ({"path": "gone.xlsx"}, "no such file"),
        ({"path": "../x.xlsx"}, "outside"),
        ({"tolerance": 2}, "tolerance"),
    ],
)
def test_check_workbook_bad_arguments(ws, args, says):
    with pytest.raises(ToolError, match=says):
        call(ws, "check_workbook", **args)


def test_run_command_takes_a_range_on_another_sheet(ws):
    rev, cells = revision(ws), {"Q1 Data!B2": "x"}
    rev = call(ws, "edit_cells", base_revision=rev, cells=cells, new_sheets=["Q1 Data"])["revision"]
    args = {"command": "blank", "range": "'Q1 Data'!B2"}
    with pytest.raises(ToolError, match="range is on Q1 Data, but sheet is Nope"):
        call(ws, "run_command", base_revision=rev, sheet="Nope", **args)
    with pytest.raises(ToolError, match="no such sheet"):
        call(ws, "run_command", base_revision=rev, command="blank", range="Nope!A1")
    call(ws, "run_command", base_revision=rev, **args)
    assert call(ws, "read_cells", targets=["Q1 Data!B2"])["values"]["Q1 Data!B2"] in ("", None)


@pytest.mark.parametrize("where, n", [("A:B", 2), ("b", 1), ("$A:$C", 3), ("A1:B9", 2), ("B2", 1)])
def test_colwidth_takes_columns(ws, where, n):
    r = call(
        ws,
        "run_command",
        base_revision=revision(ws),
        command="colwidth",
        args=["9"],
        range=where,
    )
    assert r["message"].startswith(f"{n} column")


def test_read_styles(ws):
    r = call(
        ws,
        "run_command",
        base_revision=revision(ws),
        commands=[
            {"command": "format", "args": ["b"], "range": "A1:A2"},
            {"command": "format", "args": [",.2f"], "range": "B1"},
            {"command": "colwidth", "args": ["12"], "range": "A:A"},
        ],
    )
    got = call(ws, "read_cells", targets=["A1:B3"], styles=True)["styles"]["A1:B3"]
    assert got == [{"cells": ["A1", "A2"], "bold": True}, {"cells": ["B1"], "format": ",.2f"}]
    sheet = call(ws, "describe_workbook")["sheets"][0]
    assert (sheet["formatted"], sheet["col_widths"]) == (3, {"A": 12})
    assert "set" in r["message"]


@pytest.mark.parametrize(
    ("args", "says"),
    [
        ({}, "either command or commands"),
        ({"command": "blank", "commands": []}, "either command or commands"),
        ({"commands": []}, "is empty"),
        ({"commands": [{"range": "A1"}]}, "needs command"),
        ({"commands": [{"command": "mode"}]}, "must be one of"),
        ({"commands": [{"command": "blank", "x": 1}]}, "has no 'x'"),
        (
            {"commands": [{"command": "blank", "range": "A1"}, {"command": "delrow"}]},
            r"command 2 \(delrow\): delrow needs a range",
        ),
    ],
)
def test_several_commands_are_kept_whole_or_not(ws, book, args, says):
    before = book.read_bytes()
    with pytest.raises(ToolError, match=says):
        call(ws, "run_command", base_revision=revision(ws), **args)
    assert book.read_bytes() == before


def test_edit_sheet(ws):
    def edit(**args):
        return call(ws, "edit_sheet", base_revision=revision(ws), **args)

    cells = {"B!A1": "=Sheet1!B1"}
    call(ws, "edit_cells", base_revision=revision(ws), new_sheets=["B"], cells=cells)
    assert edit(action="rename", sheet="Sheet1", name="In")["sheets"] == ["In", "B"]
    r = call(ws, "read_cells", targets=["B!A1"], formulas=True)
    assert r["formulas"]["B!A1"] == {"A1": "=In!B1"}
    assert edit(action="move", sheet="B", position=1)["sheets"] == ["B", "In"]
    for args, says in (
        ({"action": "rename", "sheet": "B"}, "needs name"),
        ({"action": "rename", "sheet": "B", "name": "In"}, "already exists"),
        ({"action": "move", "sheet": "B", "position": 1.5}, "whole number"),
        ({"action": "move", "sheet": "B", "position": 3}, "from 1 to 2"),
        ({"action": "delete", "sheet": "Zed"}, "no such sheet"),
    ):
        with pytest.raises(ToolError, match=says):
            edit(**args)
    r = edit(action="delete", sheet="In")
    assert r["sheets"] == ["B"] and "B!A1" in r["new_errors"]
    with pytest.raises(ToolError, match="last sheet"):
        edit(action="delete", sheet="B")
