"""Saving over a file that another program changed: `Grid.changed_on_disk` and both apps."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from gridcalc.engine import Grid, Mode
from gridcalc.loader import load_workbook, save_workbook
from gridcalc.mcptools import Workspace
from gridcalc.tui import commands as tui
from gridcalc.web import Api


def _new(path: Path, a1: str = "1") -> None:
    g = Grid()
    g.mode = Mode.EXCEL
    g._apply_mode_libs()
    g.setcell(0, 0, a1)
    save_workbook(g, path)


def _agent_edit(path: Path) -> None:
    """Set B1 to 99 through the MCP tools."""
    ws = Workspace(path.parent, write=True)
    rev = json.loads(ws.call("describe_workbook", {"path": path.name}))["revision"]
    ws.call(
        "edit_cells",
        {"path": path.name, "base_revision": rev, "cells": {"B1": 99}, "allow_loss": True},
    )


def _b1(path: Path) -> object:
    cl = load_workbook(path).cell(1, 0)
    return cl.val if cl is not None else None


@pytest.fixture(params=["json", "xlsx", "csv"])
def path(request, tmp_path) -> Path:
    p = tmp_path / f"book.{request.param}"
    _new(p)
    return p


def test_changed_only_by_others(path):
    g = load_workbook(path)
    assert not g.changed_on_disk(str(path))
    g.setcell(0, 0, "2")
    save_workbook(g, path)
    assert not g.changed_on_disk(str(path))  # our own save
    _agent_edit(path)
    assert g.changed_on_disk(str(path))
    path.unlink()
    assert not g.changed_on_disk(str(path))  # nothing left to lose


def test_an_export_elsewhere_does_not_reset_it(path, tmp_path):
    g = load_workbook(path)
    _agent_edit(path)
    save_workbook(g, tmp_path / "copy.json")
    assert g.changed_on_disk(str(path))


def test_a_failed_load_does_not_reset_it(tmp_path):
    p = tmp_path / "book.json"
    _new(p)
    g = load_workbook(p)
    p.write_text("[]")
    assert g.jsonload(str(p)) == -1
    assert g.changed_on_disk(str(p))


def test_a_link_to_the_file_is_the_file(tmp_path):
    p, link = tmp_path / "book.json", tmp_path / "link.json"
    _new(p)
    link.symlink_to(p)
    g = load_workbook(link)
    _agent_edit(p)
    assert g.changed_on_disk(str(link)) and g.changed_on_disk(str(p))


def test_new_workbook_whose_file_appeared(tmp_path):
    """`gridcalc new.json` names a missing file, which someone then creates."""
    p = tmp_path / "new.json"
    g = Grid()
    g.filename = str(p)
    assert not g.changed_on_disk(str(p))
    _new(p)
    assert g.changed_on_disk(str(p))


# --- the terminal app -------------------------------------------------------


@pytest.mark.parametrize("command", ["w", "wq"])
def test_terminal_asks(path, command):
    run = {"w": tui.cmd_save, "wq": tui.cmd_savequit}[command]
    g = load_workbook(path)
    g.setcell(0, 0, "2")
    _agent_edit(path)
    with (
        patch.object(tui, "save_losses", return_value=[]),
        patch.object(tui, "_confirm", return_value=False) as ask,
    ):
        assert run(None, g, "") is False  # `:wq` stays open
        assert "changed by another program" in ask.call_args.args[1]
        assert _b1(path) == 99 and g.dirty
        ask.return_value = True
        run(None, g, "")
        assert _b1(path) is None and not g.dirty
        ask.reset_mock()
        run(None, g, "")  # the file is ours again
        ask.assert_not_called()


def test_terminal_asks_on_export(tmp_path):
    p = tmp_path / "book.xlsx"
    _new(p)
    g = load_workbook(p)
    _agent_edit(p)
    with (
        patch.object(tui, "save_losses", return_value=[]),
        patch.object(tui, "_confirm", return_value=False) as ask,
    ):
        tui.cmd_xlsx(None, g, None, f"save {p}")
    ask.assert_called_once()
    assert _b1(p) == 99


# --- the desktop app --------------------------------------------------------


def test_desktop_asks(path):
    api = Api(load_workbook(path))
    api.set_cell(0, 0, "2")
    _agent_edit(path)
    res = api.save()
    assert res == {"ok": False, "changed_on_disk": True, "path": str(path)}
    assert _b1(path) == 99 and api.dims()["dirty"]
    assert api.save(str(path), True)["ok"]
    assert _b1(path) is None and not api.dims()["dirty"]
    assert api.save()["ok"]


def test_desktop_reopen_takes_the_change(path):
    api = Api(load_workbook(path))
    _agent_edit(path)
    assert api.open_file(str(path), {"load_code": False})["ok"]
    assert api.save()["ok"]
    assert _b1(path) == 99
