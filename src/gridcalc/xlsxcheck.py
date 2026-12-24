"""Compare a workbook's results with the values Excel saved in it.

    from gridcalc.xlsxcheck import check
    check("model.xlsx")["mismatches"]

Excel saves each formula's last result beside the formula. `check` reads
those, recalculates the workbook here, and reports the cells that differ. It
is `gridcalc FILE --check`; the result's keys are in `docs/reference/cli.md`.

A formula that reads the clock or a random number is not compared. It is held
at the value Excel saved, so the formulas that read it still are.
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

from .engine import (
    _XLSX_NS,
    FORMULA,
    SPILL,
    Grid,
    _xlsx_date1904,
    _xlsx_rich_errors,
    _xlsx_saved_by,
    _xlsx_sheet_parts,
    _xlsx_value,
    _xlsx_workbook_xml,
    cellname,
    ref,
)
from .formula.deps import VOLATILE_FUNCS, RangeKey
from .formula.errors import ExcelError, parse_error_literal
from .loader import load_workbook

REL_TOL = 1e-9
ABS_TOL = 1e-12

Key = tuple[str, int, int]  # (sheet, col, row), 0-based
_Area = tuple[int, int, int, int]  # (c1, r1, c2, r2)
_Diff = tuple[Key, Any, Any]  # where a result differs, Excel's value, gridcalc's

_QUOTED_RE = re.compile(r"\"(?:[^\"]|\"\")*\"|'(?:[^']|'')*'")
_WORD_RE = re.compile(r"[^\W\d][\w.]*")
# Excel writes a control character in a string as `_xHHHH_`.
_XML_ESCAPE_RE = re.compile(r"_x([0-9A-Fa-f]{4})_")
_EPOCH_SHIFT = 1462.0  # days between the 1900 and 1904 date systems


class CheckError(Exception):
    """The file holds nothing to compare with."""


def check(path: str | Path, rel_tol: float = REL_TOL) -> dict[str, Any]:
    """Compare every formula in the xlsx at ``path`` with its saved value.

    Raises :class:`CheckError` for another format, or a file whose formulas
    have no saved values or gridcalc's, and ``OSError`` for one that cannot
    be read.
    """
    if Path(path).suffix.lower() != ".xlsx":
        raise CheckError(f"{path}: only an .xlsx holds the values Excel saved")
    g = load_workbook(path)
    saved_by = _xlsx_saved_by(str(path))
    if saved_by == "gridcalc":
        raise CheckError(
            f"{path} was last saved by gridcalc, so its saved results are gridcalc's own; "
            "open and save it in Excel first"
        )
    root = _xlsx_workbook_xml(str(path))
    formulas, saved, arrays = _saved_values(str(path), root)
    if formulas and not (formulas & saved.keys()):
        raise CheckError(f"{path} has no saved results: Excel has not calculated this file")
    if formulas and _calc_setting(root, "fullCalcOnLoad") in ("1", "true"):
        # Libraries such as XlsxWriter save 0 beside every formula and ask for this.
        raise CheckError(
            f"{path} asks to be recalculated when opened, so its saved results may be "
            "placeholders; open and save it in Excel first"
        )

    # Excel also marks some cells inside an array's result as formulas.
    formulas = {k for k in formulas if (cl := _cell(g, k)) is None or cl.type != SPILL}
    # Formulas the loader kept at Excel's value would only be compared with themselves.
    kept = {
        k
        for k in formulas
        if (cl := _cell(g, k)) is None or cl.type != FORMULA or cl.cached is not None
    }
    volatile = _hold_volatile(g, saved)
    skip = kept | volatile
    shift = _EPOCH_SHIFT if _xlsx_date1904(root) else 0.0
    compared: set[Key] = set()
    unsaved = 0
    bad: dict[Key, _Diff] = {}

    def differs(at: Key, key: Key, want: Any, got: Any) -> None:
        # An array's cells are one result, listed at its first difference.
        if at in compared:
            bad.setdefault(at, (key, want, got))

    for s in g.sheets:
        for (c, r), cl in s._cells.items():
            key = (s.name, c, r)
            if cl.type != FORMULA or key in skip:
                continue
            if key not in saved:
                unsaved += 1
                continue
            compared.add(key)
            want, got = saved[key], _result(cl)
            if not _same(want, got, rel_tol, shift):
                differs(key, key, want, got)
    for s in g.sheets:
        for (c, r), cl in s._cells.items():
            if cl.type != SPILL or cl.spill_parent is None:
                continue
            key, at = (s.name, c, r), (s.name, *cl.spill_parent)
            if key in saved:
                want, got = saved[key], _result(cl)
                if not _same(want, got, rel_tol, shift):
                    differs(at, key, want, got)
            elif at in arrays and not _inside(key, arrays[at]):
                differs(at, key, None, _result(cl))
    for key, want in saved.items():
        if want != "" and _cell(g, key) is None:  # Excel's array is larger than ours
            for at, area in arrays.items():
                if at[0] == key[0] and _inside(key, area):
                    differs(at, key, want, None)
    roots = _roots(g, bad)
    out: dict[str, Any] = {
        "formulas": len(formulas),
        "compared": len(compared),
        "agree": len(compared) - len(bad),
        "mismatches": [_mismatch(g, k, *bad[k]) for k in roots],
        "downstream": len(bad) - len(roots),
        "not_compared": {
            "volatile": sum(
                (cl := _cell(g, k)) is not None and cl.type == FORMULA for k in volatile
            ),
            "no_saved_value": unsaved,
            "kept_excel_value": len(kept),
        },
    }
    warnings = list(g.load_warnings)
    if saved_by and (not saved_by.startswith("Microsoft") or "Compatible" in saved_by):
        warnings.append(f"last saved by {saved_by}, so the saved values may not be Excel's")
    if _calc_setting(root, "calcMode") == "manual":
        warnings.append("calculation is manual, so saved values may be out of date")
    if _calc_setting(root, "iterate") in ("1", "true"):
        warnings.append("calculation is iterative, so a cycle's value depends on how often it ran")
    if _calc_setting(root, "fullPrecision") in ("0", "false"):
        warnings.append("Excel calculated with precision as displayed, which gridcalc does not")
    if warnings:
        out["warnings"] = warnings
    return out


def _calc_setting(root: Any, name: str) -> str:
    pr = None if root is None else root.find(f"{_XLSX_NS}calcPr")
    return "" if pr is None else pr.get(name, "").lower()


def _saved_values(filename: str, root: Any) -> tuple[set[Key], dict[Key, Any], dict[Key, _Area]]:
    """The formula cells, each cell's saved value, and the area of each array formula."""
    formulas: set[Key] = set()
    saved: dict[Key, Any] = {}
    arrays: dict[Key, _Area] = {}
    if root is None:
        return formulas, saved, arrays
    try:
        with zipfile.ZipFile(filename) as z:
            for sheet, part in _xlsx_sheet_parts(z, root).items():
                with z.open(part) as f:
                    for _, el in ET.iterparse(f):  # noqa: S314 -- expands no external entity
                        if el.tag != f"{_XLSX_NS}c":
                            continue
                        at, kind = ref(el.get("r", "")), el.get("t", "n")
                        v = el.find(f"{_XLSX_NS}v")
                        if at is not None:
                            key = (sheet, at[1], at[2])
                            f_el = el.find(f"{_XLSX_NS}f")
                            if f_el is not None:
                                formulas.add(key)
                                if f_el.get("t") == "array":
                                    ends = [ref(x) for x in f_el.get("ref", "").split(":")]
                                    if ends[0] is not None and ends[-1] is not None:
                                        arrays[key] = (*ends[0][1:3], *ends[-1][1:3])
                            if v is not None and kind != "s":  # never a formula's result
                                val = _xlsx_value(kind, v.text or "")
                                if isinstance(val, str):
                                    val = _XML_ESCAPE_RE.sub(_unescape, val)
                                if val is not None:
                                    saved[key] = val
                        el.clear()
    except (KeyError, zipfile.BadZipFile, ET.ParseError) as exc:
        raise OSError(f"could not read {filename}: {exc}") from exc
    for key, text in _xlsx_rich_errors(filename, root).items():
        if key in saved:
            saved[key] = parse_error_literal(text)
    return formulas, saved, arrays


def _unescape(m: re.Match[str]) -> str:
    return chr(int(m.group(1), 16))


def _cell(g: Grid, key: Key) -> Any:
    s = g._sheet_by_name(key[0])
    return s._cells.get(key[1:]) if s is not None else None


def _hold_volatile(g: Grid, saved: dict[Key, Any]) -> set[Key]:
    """Hold each volatile formula at its saved value and recalculate.

    Returns the cells that cannot be compared: those formulas and, for one
    that spills, the cells that read it, since a spill cannot be held.
    """
    words = {f.casefold() for f in VOLATILE_FUNCS}

    def reads_clock(text: str) -> bool:
        found = _WORD_RE.findall(_QUOTED_RE.sub("", text))
        return any(w.casefold() in words for w in found)

    named = [(nr.name.casefold(), nr.formula) for nr in g.names if nr.formula is not None]
    more = True
    while more:  # a name may be defined through another
        new = {n for n, f in named if n not in words and reads_clock(f)}
        words |= new
        more = bool(new)

    out: set[Key] = set()
    spread: list[Any] = []
    held = False
    for s in g.sheets:
        for (c, r), cl in s._cells.items():
            if cl.type != FORMULA or cl.cached is not None or not reads_clock(cl.text):
                continue
            key = (s.name, c, r)
            out.add(key)
            if cl.spill_shape is not None or key not in saved:
                spread.append(key)
            else:
                cl.cached = saved[key]
                held = True
    if held:
        g.recalc()
    while spread:
        at = spread.pop()
        readers = set(g._subscribers.get(at, ()))
        for rng in g._ranges:
            if rng.sheet == at[0] and rng.c1 <= at[1] <= rng.c2 and rng.r1 <= at[2] <= rng.r2:
                readers |= g._subscribers.get(rng, set())
        for k in readers - out:
            out.add(k)  # type: ignore[arg-type]
            spread.append(k)
    return out


def _result(cl: Any) -> Any:
    """A calculated cell's value, in the form `_xlsx_value` gives a saved one."""
    if cl.err is not None:
        return cl.err
    if isinstance(cl.val, bool):
        return cl.val
    if cl.sval is not None:
        return cl.sval
    return ExcelError.VALUE if math.isnan(cl.val) else cl.val


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _inside(key: Key, area: _Area) -> bool:
    return area[0] <= key[1] <= area[2] and area[1] <= key[2] <= area[3]


def _same(want: Any, got: Any, rel_tol: float, shift: float) -> bool:
    if _is_number(want) and _is_number(got):
        # `shift`: the import moves 1904 dates to the 1900 system.
        return any(
            math.isclose(w, got, rel_tol=rel_tol, abs_tol=ABS_TOL) for w in {want, want + shift}
        )
    return type(want) is type(got) and bool(want == got)


def _roots(g: Grid, bad: dict[Key, _Diff]) -> list[Key]:
    """The mismatches that read no other mismatch. In a cycle, all of them."""
    seen: dict[RangeKey, set[Key]] = {}

    def causes(key: Key) -> set[Any]:
        found: set[Any] = set()
        for d in g._dep_of.get(key, ()):
            if isinstance(d, RangeKey):
                if d not in seen:
                    seen[d] = {
                        k
                        for k in bad
                        if k[0] == d.sheet and d.c1 <= k[1] <= d.c2 and d.r1 <= k[2] <= d.r2
                    }
                found |= seen[d]
            elif d in bad:
                found.add(d)
            elif (cl := _cell(g, d)) is not None and cl.spill_parent is not None:  # type: ignore[arg-type]
                found |= {(d[0], *cl.spill_parent)} & bad.keys()
        return found - {key}

    return [k for k in bad if not causes(k)] or list(bad)


def _mismatch(g: Grid, key: Key, at: Key, want: Any, got: Any) -> dict[str, Any]:
    from .book import _quote

    cl = _cell(g, key)
    out = {"cell": f"{_quote(key[0])}!{cellname(key[1], key[2])}", "formula": cl.text}
    if at != key:
        out["differs_at"] = cellname(at[1], at[2])
    out |= {"excel": _shown(want), "gridcalc": _shown(got)}
    if cl.err_msg:
        out["message"] = cl.err_msg
    return out


def _shown(v: Any) -> Any:
    if isinstance(v, float) and not math.isfinite(v):
        return None  # JSON has no such number
    return v if v is None or isinstance(v, (bool, int, float, str)) else {"error": str(v)}


__all__ = ["CheckError", "check"]
