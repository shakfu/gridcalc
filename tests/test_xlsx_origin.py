"""The author and dates in an xlsx gridcalc saves (`docProps/core.xml`)."""

from __future__ import annotations

import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime
from pathlib import Path

import openpyxl
import pytest

from gridcalc.engine import Grid
from gridcalc.loader import load_workbook, save_workbook


def _core(path: Path) -> str:
    with zipfile.ZipFile(path) as z:
        text = z.read("docProps/core.xml").decode()
    ET.fromstring(text)  # noqa: S314 -- our own file; it must be well-formed
    return text


def _made_by(path: Path, author: str) -> Path:
    wb = openpyxl.Workbook()
    wb.active["A1"] = 1
    wb.properties.creator = author
    wb.properties.lastModifiedBy = "Someone Else"
    wb.properties.created = datetime(2020, 5, 6, 7, 8, 9)
    wb.save(path)
    return path


def test_a_new_workbook_names_no_author(tmp_path) -> None:
    g = Grid()
    g.setcell(0, 0, "1")
    save_workbook(g, tmp_path / "new.xlsx")
    text = _core(tmp_path / "new.xlsx")
    assert "Balslev" not in text
    assert "creator" not in text
    assert "2019" not in text


@pytest.mark.parametrize("author", ["Ada", "A & B <c>", "\u5c71\u7530"])
def test_the_author_and_creation_date_are_kept(tmp_path, author) -> None:
    g = load_workbook(_made_by(tmp_path / "in.xlsx", author))
    save_workbook(g, tmp_path / "out.xlsx")
    props = openpyxl.load_workbook(tmp_path / "out.xlsx").properties
    assert props.creator == author
    assert props.created == datetime(2020, 5, 6, 7, 8, 9)
    assert "Someone Else" not in _core(tmp_path / "out.xlsx")


def test_the_template_author_of_an_older_save_is_dropped(tmp_path) -> None:
    path = _made_by(tmp_path / "old.xlsx", "Kenneth Balslev")
    with zipfile.ZipFile(path) as z:
        parts = {n: z.read(n) for n in z.namelist()}
    core = parts["docProps/core.xml"].replace(b"2020-05-06T07:08:09Z", b"2019-08-16T00:34:14Z")
    assert core != parts["docProps/core.xml"]
    with zipfile.ZipFile(path, "w") as z:
        for name, data in (parts | {"docProps/core.xml": core}).items():
            z.writestr(name, data)
    save_workbook(load_workbook(path), tmp_path / "out.xlsx")
    assert "Balslev" not in _core(tmp_path / "out.xlsx")


def test_the_author_does_not_carry_to_the_next_workbook(tmp_path) -> None:
    g = load_workbook(_made_by(tmp_path / "in.xlsx", "Ada"))
    other = Grid()
    other.setcell(0, 0, "1")
    assert other.jsonsave(str(tmp_path / "b.json")) == 0
    assert g.jsonload(str(tmp_path / "b.json")) == 0
    save_workbook(g, tmp_path / "out.xlsx")
    assert "Ada" not in _core(tmp_path / "out.xlsx")
