"""`gridcalc FILE --check`: results against the values saved in the file."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest

from gridcalc import cli
from gridcalc.loader import load_workbook, save_workbook
from gridcalc.tui import cli_parser
from gridcalc.xlsxcheck import CheckError, check

SAMPLES = Path(__file__).parent / "xlsx"
_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG = "http://schemas.openxmlformats.org/package/2006"
_APP = "application/vnd.openxmlformats-officedocument.spreadsheetml"


def f(ref: str, formula: str, value: object = None, kind: str = "n", array: str = "") -> str:
    """A formula cell with the value Excel would have saved for it."""
    attrs = f' t="array" ref="{array}"' if array else ""
    saved = "" if value is None else f"<v>{value}</v>"
    cm = ' cm="1"' if array else ""
    return f'<c r="{ref}" t="{kind}"{cm}><f{attrs}>{formula}</f>{saved}</c>'


def v(ref: str, value: object, kind: str = "n") -> str:
    return f'<c r="{ref}" t="{kind}"><v>{value}</v></c>'


def book(tmp_path: Path, *rows: str, calc: str = "", date1904: bool = False) -> Path:
    """An xlsx with one sheet; ``rows`` holds the cells of rows 1, 2, ..."""
    data = "".join(f'<row r="{i}">{cells}</row>' for i, cells in enumerate(rows, 1))
    pr = '<workbookPr date1904="1"/>' if date1904 else "<workbookPr/>"
    head = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    parts = {
        "[Content_Types].xml": f'<Types xmlns="{_PKG}/content-types">'
        '<Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        f'<Override PartName="/xl/workbook.xml" ContentType="{_APP}.sheet.main+xml"/>'
        f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{_APP}.worksheet+xml"/>'
        f'<Override PartName="/xl/styles.xml" ContentType="{_APP}.styles+xml"/></Types>',
        "_rels/.rels": f'<Relationships xmlns="{_PKG}/relationships"><Relationship Id="rId1" '
        f'Type="{_REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": f'<workbook xmlns="{_MAIN}" xmlns:r="{_REL}">{pr}<sheets>'
        f'<sheet name="S" sheetId="1" r:id="rId1"/></sheets><calcPr calcId="1" {calc}/></workbook>',
        "xl/_rels/workbook.xml.rels": f'<Relationships xmlns="{_PKG}/relationships">'
        f'<Relationship Id="rId1" Type="{_REL}/worksheet" Target="worksheets/sheet1.xml"/>'
        f'<Relationship Id="rId2" Type="{_REL}/styles" Target="styles.xml"/></Relationships>',
        "xl/styles.xml": f'<styleSheet xmlns="{_MAIN}"><fonts count="1"><font/></fonts>'
        '<fills count="1"><fill/></fills><borders count="1"><border/></borders>'
        '<cellStyleXfs count="1"><xf/></cellStyleXfs><cellXfs count="1"><xf/></cellXfs>'
        "</styleSheet>",
        "xl/worksheets/sheet1.xml": f'<worksheet xmlns="{_MAIN}"><sheetData>{data}</sheetData>'
        "</worksheet>",
    }
    path = tmp_path / "book.xlsx"
    with zipfile.ZipFile(path, "w") as z:
        for name, text in parts.items():
            z.writestr(name, head + text)
    return path


def _run(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = cli.run(cli_parser().parse_args(list(argv)), out=out, err=err)
    return code, out.getvalue(), err.getvalue()


# --- the comparison ----------------------------------------------------------


def test_every_kind_of_result_can_agree(tmp_path) -> None:
    rep = check(
        book(
            tmp_path,
            v("A1", 2) + f("B1", "A1*2", 4) + f("C1", '"x"&amp;A1', "x2", "str"),
            f("A2", "A1=2", 1, "b") + f("B2", "1/0", "#DIV/0!", "e"),
        )
    )
    assert (rep["formulas"], rep["compared"], rep["agree"]) == (4, 4, 4)
    assert (rep["mismatches"], rep["downstream"]) == ([], 0)
    assert "warnings" not in rep


def test_a_formula_that_reads_a_mismatch_is_only_counted(tmp_path) -> None:
    rep = check(book(tmp_path, v("A1", 2) + f("B1", "A1*2", 7) + f("C1", "SUM(B1:B3)", 8)))
    assert rep["mismatches"] == [{"cell": "S!B1", "formula": "=A1*2", "excel": 7.0, "gridcalc": 4}]
    assert (rep["downstream"], rep["agree"]) == (1, 0)


@pytest.mark.parametrize(
    "cell",
    [f("A1", "1=1", 1), f("A1", "1", "1", "str"), f("A1", "1/0", "#N/A", "e")],
    ids=["boolean-number", "number-text", "error-error"],
)
def test_a_result_of_another_type_differs(tmp_path, cell) -> None:
    assert len(check(book(tmp_path, cell))["mismatches"]) == 1


def test_an_error_carries_its_explanation(tmp_path) -> None:
    (m,) = check(book(tmp_path, f("A1", "SUM(", 3)))["mismatches"]
    assert m["gridcalc"] == {"error": "#NAME?"}
    assert "syntax error" in m["message"]


def test_tolerance_is_relative(tmp_path) -> None:
    path = book(tmp_path, f("A1", "1000", 1000.001))
    assert len(check(path)["mismatches"]) == 1
    assert check(path, 1e-5)["mismatches"] == []


# --- what is not compared ----------------------------------------------------


def test_a_clock_formula_is_skipped_and_its_reader_is_checked(tmp_path) -> None:
    rep = check(
        book(tmp_path, f("A1", "TODAY()", 40000) + f("B1", "A1+1", 40001) + f("C1", "A1+2", 9))
    )
    assert rep["not_compared"]["volatile"] == 1
    assert rep["compared"] == 2
    assert [(m["cell"], m["gridcalc"]) for m in rep["mismatches"]] == [("S!C1", 40002)]


def test_a_volatile_name_in_a_string_is_not_volatile(tmp_path) -> None:
    rep = check(book(tmp_path, f("A1", '"TODAY()"', "TODAY()", "str")))
    assert (rep["compared"], rep["not_compared"]["volatile"]) == (1, 0)


def test_readers_of_a_volatile_spill_are_skipped(tmp_path) -> None:
    rep = check(
        book(
            tmp_path,
            f("A1", "_xlfn.RANDARRAY(2)", 0.5, array="A1:A2") + f("C1", "SUM(A1:A2)", 0.9),
            v("A2", 0.4) + f("C2", "1+1", 2),
        )
    )
    assert rep["not_compared"]["volatile"] == 2
    assert (rep["compared"], rep["mismatches"]) == (1, [])


def test_a_formula_without_a_saved_value_is_counted(tmp_path) -> None:
    rep = check(book(tmp_path, f("A1", "1+1", 2) + f("B1", "1+2")))
    assert rep["not_compared"]["no_saved_value"] == 1
    assert (rep["compared"], rep["mismatches"]) == (1, [])


@pytest.mark.parametrize("value", [0, 5])
def test_a_link_kept_at_excels_value_is_not_an_agreement(tmp_path, value) -> None:
    """0 is falsy, so a truth test on the cached value would count it as calculated."""
    rep = check(book(tmp_path, f("A1", "[1]Data!A1", value) + f("B1", "A1+1", value + 1)))
    assert rep["not_compared"]["kept_excel_value"] == 1
    assert (rep["compared"], rep["agree"]) == (1, 1)


# --- arrays ------------------------------------------------------------------

SEQ = "_xlfn.SEQUENCE(3)"


def test_an_arrays_cells_are_compared(tmp_path) -> None:
    rows = [f("A1", SEQ, 1, array="A1:A3"), v("A2", 2), v("A3", 3)]
    assert check(book(tmp_path, *rows))["mismatches"] == []
    rows[2] = v("A3", 9)
    (m,) = check(book(tmp_path, *rows))["mismatches"]
    assert (m["cell"], m["differs_at"], m["excel"], m["gridcalc"]) == ("S!A1", "A3", 9.0, 3)


def test_array_cells_marked_as_formulas_are_one_formula(tmp_path) -> None:
    rep = check(
        book(
            tmp_path,
            f("A1", SEQ, 1, array="A1:A3"),
            '<c r="A2"><f ca="1"/><v>2</v></c>',
            v("A3", 3),
        )
    )
    assert (rep["formulas"], rep["compared"], rep["agree"]) == (1, 1, 1)
    assert rep["not_compared"]["kept_excel_value"] == 0


def test_an_array_smaller_than_excels_differs(tmp_path) -> None:
    rows = [f("A1", SEQ, 1, array="A1:A4"), v("A2", 2), v("A3", 3), v("A4", 4)]
    (m,) = check(book(tmp_path, *rows))["mismatches"]
    assert (m["differs_at"], m["excel"], m["gridcalc"]) == ("A4", 4.0, None)


def test_an_array_larger_than_excels_differs(tmp_path) -> None:
    rows = [f("A1", SEQ, 1, array="A1:A2"), v("A2", 2)]
    (m,) = check(book(tmp_path, *rows))["mismatches"]
    assert (m["differs_at"], m["excel"], m["gridcalc"]) == ("A3", None, 3)


# --- workbook settings -------------------------------------------------------


def test_1904_dates_agree(tmp_path) -> None:
    rep = check(book(tmp_path, f("A1", "DATE(2020,1,1)", 43831 - 1462), date1904=True))
    assert rep["mismatches"] == []


@pytest.mark.parametrize(
    ("calc", "word"),
    [
        ('calcMode="manual"', "manual"),
        ('iterate="1"', "iterative"),
        ('fullPrecision="0"', "precision"),
    ],
)
def test_a_setting_that_affects_saved_values_warns(tmp_path, calc, word) -> None:
    rep = check(book(tmp_path, f("A1", "1+1", 2), calc=calc))
    assert any(word in w for w in rep["warnings"])


def test_nothing_to_compare_is_an_error(tmp_path) -> None:
    with pytest.raises(CheckError, match="no saved results"):
        check(book(tmp_path, f("A1", "1+1")))
    with pytest.raises(CheckError, match="recalculated when opened"):
        check(book(tmp_path, f("A1", "1+1", 0), calc='fullCalcOnLoad="1"'))
    with pytest.raises(CheckError, match="xlsx"):
        check(tmp_path / "book.json")


def _add_part(path: Path, name: str, text: str) -> Path:
    with zipfile.ZipFile(path, "a") as z:
        z.writestr(name, text)
    return path


def test_a_workbook_gridcalc_saved_is_refused(tmp_path) -> None:
    """Its saved values are gridcalc's own, so they would always agree."""
    path = tmp_path / "again.xlsx"
    save_workbook(load_workbook(SAMPLES / "hidden_excel.xlsx"), path)
    with zipfile.ZipFile(path) as z:
        assert b"<Application>gridcalc</Application>" in z.read("docProps/app.xml")
    with pytest.raises(CheckError, match="last saved by gridcalc"):
        check(path)


def test_a_workbook_an_older_gridcalc_saved_is_refused(tmp_path) -> None:
    path = _add_part(
        book(tmp_path, f("A1", "1+1", 2)),
        "docProps/core.xml",
        "<x><modified>2019-08-16T00:34:26Z</modified></x>",
    )
    with pytest.raises(CheckError, match="last saved by gridcalc"):
        check(path)


@pytest.mark.parametrize(
    ("app", "warns"),
    [
        ("Microsoft Excel", False),
        ("Microsoft Macintosh Excel", False),
        ("Microsoft Excel Compatible / Openpyxl 3.1.5", True),
        ("LibreOffice/26.2", True),
    ],
)
def test_a_workbook_another_program_saved_warns(tmp_path, app, warns) -> None:
    path = book(tmp_path, f("A1", "1+1", 2))
    _add_part(path, "docProps/app.xml", f"<P><Application>{app}</Application></P>")
    assert any(app in w for w in check(path).get("warnings", [])) is warns


def test_a_workbook_without_formulas_passes(tmp_path) -> None:
    rep = check(book(tmp_path, v("A1", 1)))
    assert (rep["formulas"], rep["mismatches"]) == (0, [])


def test_a_workbook_excel_saved() -> None:
    rep = check(SAMPLES / "hidden_excel.xlsx")
    assert rep["agree"] == rep["compared"] == rep["formulas"] > 0


# --- the command -------------------------------------------------------------


def test_exit_codes(tmp_path) -> None:
    code, out, err = _run(str(book(tmp_path, f("A1", "1+1", 2))), "--check")
    assert (code, err) == (cli.EXIT_OK, "")
    assert json.loads(out)["check"]["agree"] == 1

    path = str(book(tmp_path, f("A1", "1000", 1000.001)))
    assert _run(path, "--check")[0] == cli.EXIT_FAILED
    assert _run(path, "--check", "--tolerance", "1e-5")[0] == cli.EXIT_OK

    code, out, err = _run(str(book(tmp_path, f("A1", "1+1"))), "--check")
    assert (code, out) == (cli.EXIT_ERROR, "")
    assert "no saved results" in err


@pytest.mark.parametrize("name", ["missing.xlsx", "broken.xlsx"])
def test_an_unreadable_file_exits_1(tmp_path, name) -> None:
    (tmp_path / "broken.xlsx").write_bytes(b"not a zip")
    code, out, err = _run(str(tmp_path / name), "--check")
    assert (code, out) == (cli.EXIT_ERROR, "")
    assert err


@pytest.mark.parametrize(
    "extra",
    [["--eval", "=1"], ["--set", "A1=1"], ["--convert", "x.json"], ["--sheet", "S"]],
)
def test_check_runs_alone(tmp_path, extra) -> None:
    code, _, err = _run(str(book(tmp_path, f("A1", "1+1", 2))), "--check", *extra)
    assert code == cli.EXIT_ERROR
    assert "without other operations" in err


def test_a_bad_or_stray_tolerance_exits_1(tmp_path) -> None:
    path = str(book(tmp_path, f("A1", "1+1", 2)))
    for argv in (["--check", "--tolerance", "nan"], ["--eval", "=1", "--tolerance", "1e-6"]):
        code, _, err = _run(path, *argv)
        assert code == cli.EXIT_ERROR
        assert "--tolerance" in err


def test_text_output_names_the_cell_and_both_values(tmp_path) -> None:
    path = book(
        tmp_path,
        f("A1", SEQ, 1, array="A1:A2") + f("C1", "NOW()", 4),
        v("A2", 2) + f("C2", "A3", 0),
    )
    code, out, _ = _run(str(path), "--check", "--format", "text")
    assert code == cli.EXIT_FAILED
    assert "S!A1  =SEQUENCE(3)" in out
    assert "Excel (blank), gridcalc 3.0 (at A3)" in out
    assert "1 volatile" in out
    assert "downstream: 1" in out
