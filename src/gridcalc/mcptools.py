"""The tools `gridcalc-mcp` offers an agent, apart from the protocol (`mcp.py`).

The file is the state. Each result carries the file's ``revision``, a hash of
its bytes. An edit names the revision it was based on, is refused if the file
has changed since, and is saved before the call returns. MCP forbids inferring
state from the connection, so there is no "open" workbook and no unsaved draft.

What the tools may do is fixed when the server starts:

* files outside ``root`` are refused;
* the editing tools exist only with ``write``;
* a workbook's Python runs only with ``trust``;
* sheet models, which run in a sandboxed process, need ``trust`` or ``models``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, cast

from . import cli, commands
from .book import Book, BookError, Target, _cells_of, _json, _put, _quote, _rows, _unquote, errors
from .cellstyle import SIDES
from .display import cell_text
from .engine import (
    EMPTY,
    FORMULA,
    SPILL,
    Grid,
    Mode,
    Sheet,
    _write_atomic,
    adjust_refs,
    cellname,
    col_name,
)
from .formula.deps import RangeKey
from .loader import load_workbook, save_losses, save_workbook
from .modelrun import BACKENDS, ModelError, _text_problems, check_model, set_backend
from .optspec import parse_goal
from .sandbox import LoadPolicy
from .undo import UndoManager
from .xlsxcheck import REL_TOL, CheckError, check

SUFFIXES = (".json", ".xlsx", ".csv")
MAX_CELLS = 10_000  # one read
MAX_CHARS = 200_000  # one result
MAX_LISTED = 50  # changes, errors, precedents in one result
MAX_TIMEOUT_S = 600.0
_BOOKS = 4  # workbooks kept loaded
_SNAPSHOTS = 8  # revisions kept to report what changed
_SNAPSHOT_CELLS = 100_000  # a larger workbook's conflict lists no cells
_UNDO_BYTES = 100_000_000

# Registry commands an agent may run. `mode` is left out: PYTHON mode evaluates
# formulas as Python. The listing commands are covered by describe_workbook.
COMMANDS = (
    "blank",
    "colwidth",
    "delcol",
    "delrow",
    "format",
    "gformat",
    "inscol",
    "insrow",
    "item",
    "iterate",
    "name",
    "sort",
    "table",
    "unitem",
    "unname",
)

# Those that act on the whole workbook, so need no sheet.
_WHOLE_BOOK = ("gformat", "item", "iterate", "name", "table", "unitem", "unname")

CellAt = tuple[str, int, int]

STYLE = (
    " When you build a sheet: give each input and assumption its own labelled cell and refer to "
    "it, thresholds included, so that no formula holds a number the user may want to change. "
    "Then, unless the sheet has its own style (read_cells with styles shows it), use run_command, "
    "with all the changes in one call, to make titles and headings bold "
    "(format b), to format money (format ,.2f), percentages (format .1%) and dates (format "
    "yyyy-mm-dd), and last to fit each sheet's columns (colwidth, with no range)."
)


class ToolError(Exception):
    """A failure the agent can act on; its text is the tool's result."""


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    properties: dict[str, Any]
    required: tuple[str, ...]
    run: Callable[[dict[str, Any]], dict[str, Any]]
    writes: bool = False

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": {
                "type": "object",
                "properties": self.properties,
                "required": list(self.required),
                "additionalProperties": False,
            },
            "annotations": {
                "readOnlyHint": not self.writes,
                "destructiveHint": self.writes,
                "openWorldHint": False,
            },
        }


_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "object": (dict,),
    "array": (list,),
    "boolean": (bool,),
    "number": (int, float),
}


def _check(tool: Tool, args: dict[str, Any]) -> None:
    """Refuse a missing, unknown or mistyped argument."""
    missing = [k for k in tool.required if k not in args]
    if missing:
        raise ToolError(f"{tool.name} needs {', '.join(missing)}")
    for key, value in args.items():
        schema = tool.properties.get(key)
        if schema is None:
            raise ToolError(f"{tool.name} has no argument {key!r}")
        _check_type(key, value, schema)


def _check_type(key: str, value: Any, schema: dict[str, Any]) -> None:
    kind = schema.get("type")
    if kind is None:
        return
    if not isinstance(value, _TYPES[kind]) or (kind == "number" and isinstance(value, bool)):
        raise ToolError(f"{key} must be of type {kind}")
    if "enum" in schema and value not in schema["enum"]:
        raise ToolError(f"{key} must be one of {', '.join(schema['enum'])}")
    if kind == "object" and "properties" in schema:
        given = cast("dict[str, Any]", value)
        for name in schema.get("required", ()):
            if name not in given:
                raise ToolError(f"{key} needs {name}")
        for name, item in given.items():
            if name not in schema["properties"]:
                raise ToolError(f"{key} has no {name!r}")
            _check_type(f"{name} in {key}", item, schema["properties"][name])
    if kind == "array":
        for item in cast("list[Any]", value):
            _check_type(f"each item of {key}", item, schema.get("items", {}))


def _revision(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()[:16]


def _at(sheet: str, c: int, r: int) -> str:
    return f"{_quote(sheet)}!{cellname(c, r)}"


def _value(g: Grid, at: CellAt) -> Any:
    return _json(g._cell_lookup_value(at[1], at[2], at[0]))


def _is_error(v: Any) -> bool:
    return isinstance(v, dict) and "error" in v


def _cell_errors(g: Grid) -> dict[str, str]:
    """Each formula cell in error, and which error."""
    out: dict[str, str] = {}
    for s in g.sheets:
        for (c, r), cl in s._cells.items():
            if cl.type == FORMULA and _is_error(v := _value(g, (s.name, c, r))):
                out[_at(s.name, c, r)] = v["error"]
    return out


def _style(cl: Any) -> dict[str, Any]:
    """The formatting a cell has of its own."""
    out: dict[str, Any] = {k: True for k in ("bold", "italic", "underline") if getattr(cl, k)}
    if cl.fmtstr or cl.fmt:
        out["format"] = cl.fmtstr or cl.fmt
    for f in fields(cl.xstyle) if cl.xstyle is not None else ():
        value = getattr(cl.xstyle, f.name)
        if value != f.default:
            out[f.name] = value.style if f.name in SIDES else value
    return out


Snapshot = dict[CellAt, tuple[str, Any]]


def _snapshot(g: Grid) -> Snapshot | None:
    """Each cell's text and value, or None for a workbook too large to keep."""
    if sum(len(s._cells) for s in g.sheets) > _SNAPSHOT_CELLS:
        return None
    return {
        (s.name, c, r): ("" if cl.type == SPILL else cl.text, _value(g, (s.name, c, r)))
        for s in g.sheets
        for (c, r), cl in s._cells.items()
        if cl.type != EMPTY
    }


class Workspace:
    """The workbooks under one directory, and the tools over them."""

    instructions = (
        "gridcalc reads and calculates Excel and gridcalc workbooks without Excel. Start with "
        "describe_workbook. Every result carries the file's revision. An edit must name the "
        "revision it is based on; if the file has changed since, the edit is refused and the "
        "changed cells are listed, so check them before editing again. Edits are saved at once."
    )

    def __init__(
        self,
        root: str | Path,
        *,
        write: bool = False,
        trust: bool = False,
        models: bool = False,
    ) -> None:
        self.root = Path(root).resolve()
        self.write = write
        if write:
            self.instructions += STYLE
        self.trust = trust
        self.models = models or trust
        self._books: OrderedDict[Path, tuple[str, Book]] = OrderedDict()
        self._snaps: OrderedDict[tuple[Path, str], Snapshot | None] = OrderedDict()
        # (path, revision before, bytes before, revision after), oldest first.
        self._undo: list[tuple[Path, str, bytes, str]] = []
        self.tools = {t.name: t for t in self._tools()}

    def call(self, name: str, args: dict[str, Any]) -> str:
        """Run a tool and return its JSON result. Raises :class:`ToolError`."""
        tool = self.tools[name]
        _check(tool, args)
        try:
            text = json.dumps(tool.run(args), ensure_ascii=False, allow_nan=False)
        except (BookError, ModelError, cli.CliError, OSError, ValueError) as exc:
            raise ToolError(str(exc) or type(exc).__name__) from exc
        except Exception:
            self._books.clear()  # the failure may have left one half-changed
            raise
        if len(text) > MAX_CHARS and not tool.writes:
            raise ToolError(
                f"the result is {len(text)} characters (limit {MAX_CHARS}); ask for less at once"
            )
        return text

    # --- files ------------------------------------------------------------

    def _path(self, text: str) -> Path:
        path = (self.root / text).resolve()  # follows symlinks, so none leads out of root
        if not path.is_relative_to(self.root):
            raise ToolError(f"{text} is outside {self.root}, the directory this server may use")
        if path.suffix.lower() not in SUFFIXES:
            raise ToolError(f"{text}: not a workbook; use {', '.join(SUFFIXES)}")
        return path

    def _shown(self, path: Path) -> str:
        return str(path.relative_to(self.root))

    def _read(self, path: Path) -> bytes:
        try:
            return path.read_bytes()
        except FileNotFoundError:
            raise ToolError(f"no such file: {self._shown(path)}") from None

    def _load(self, path: Path) -> tuple[Book, str]:
        """The workbook as it is on disk now, and its revision."""
        raw = self._read(path)
        rev = _revision(raw)
        held = self._books.get(path)
        if held is not None and held[0] == rev:
            self._books.move_to_end(path)
            return held[1], rev
        if path.suffix.lower() == ".json":
            self._require_workbook(path, raw)
        if self.trust:
            book = Book.open(str(path), trust=True)
        else:
            # Not the loader's default, which trusts a file with no code in it:
            # `evaluate` could then run Python on a PYTHON-mode workbook.
            book = Book(load_workbook(path, LoadPolicy.formulas_only()))
            book.grid.python_trusted = False
        if _revision(self._read(path)) != rev:
            raise ToolError(f"{self._shown(path)} changed while it was being read; try again")
        self._books[path] = (rev, book)
        while len(self._books) > _BOOKS:
            self._books.popitem(last=False)
        if self.write:
            self._snaps[(path, rev)] = _snapshot(book.grid)
            self._snaps.move_to_end((path, rev))
            while len(self._snaps) > _SNAPSHOTS:
                self._snaps.popitem(last=False)
        return book, rev

    def _require_workbook(self, path: Path, raw: bytes) -> None:
        """Refuse JSON that is not a workbook; an edit would replace its contents."""
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise ToolError(f"{self._shown(path)}: {exc}") from exc
        if not isinstance(data, dict) or not ({"sheets", "cells"} & data.keys()):
            raise ToolError(f"{self._shown(path)} is JSON, but not a gridcalc workbook")

    def _open(self, args: dict[str, Any]) -> tuple[Book, dict[str, Any]]:
        book, rev = self._load(self._path(args["path"]))
        return book, {"revision": rev}

    # --- reading ----------------------------------------------------------

    def _describe(self, args: dict[str, Any]) -> dict[str, Any]:
        book, out = self._open(args)
        g = book.grid
        out["mode"] = g.mode.name
        out["active_sheet"] = g._active.name
        out["sheets"] = [self._describe_sheet(g, s) for s in g.sheets]
        out["names"] = book.names()
        out["tables"] = {
            t.name: {
                "range": f"{_quote(t.sheet)}!{cellname(t.c1, t.r1)}:{cellname(t.c2, t.r2)}",
                "columns": list(t.columns),
            }
            for t in g.tables
        }
        out["solve_models"] = {name: m.to_json() for name, m in g.models.items()}
        if g.data_items:
            out["data_items"] = list(commands.run("items", g, UndoManager()).lines)
        notes = list(g.load_warnings)
        if g.withheld_code or (g.mode == Mode.PYTHON and not g.python_trusted):
            notes.append(
                "this workbook's Python did not run: the server was started without --trust"
            )
        if g.code_error:
            notes.append(g.code_error)
        if notes:
            out["warnings"] = notes
        return out

    @staticmethod
    def _describe_sheet(g: Grid, s: Sheet) -> dict[str, Any]:
        used = [at for at, cl in s._cells.items() if cl.type != EMPTY]
        cols, rows = [c for c, _ in used], [r for _, r in used]
        out: dict[str, Any] = {
            "name": s.name,
            "used": f"{cellname(min(cols), min(rows))}:{cellname(max(cols), max(rows))}"
            if used
            else None,
            "formulas": sum(cl.type == FORMULA for cl in s._cells.values()),
            "errors": sum(
                cl.type == FORMULA and _is_error(_value(g, (s.name, c, r)))
                for (c, r), cl in s._cells.items()
            ),
        }
        if styled := sum(bool(_style(cl)) for cl in s._cells.values()):
            out["formatted"] = styled
        widths = {
            col_name(c): max(1, round((s.widths[c] - commands.COL_PAD_PX) / commands.COL_CHAR_PX))
            for c in sorted(set(cols) & s.widths.keys())
        }
        if widths:
            out["col_widths"] = widths
        if s.model_text.strip():
            out["model"] = {
                "backend": s.model_backend,
                "text": s.model_text,
                "problems": _text_problems(s),
            }
        return out

    def _read_cells(self, args: dict[str, Any]) -> dict[str, Any]:
        book, out = self._open(args)
        g = book.grid
        targets = {name: book.resolve(name) for name in args["targets"]}
        total = sum(t.shape[0] * t.shape[1] for t in targets.values() if t.formula is None)
        if total > MAX_CELLS:
            raise ToolError(f"{total} cells asked for (limit {MAX_CELLS}); read a smaller range")
        out["values"] = book.get(args["targets"])
        rects = {k: t for k, t in targets.items() if t.formula is None and not t.spill}
        if args.get("formulas"):
            out["formulas"] = {
                name: {
                    cellname(c, r): cl.text
                    for c, r in t.cells()
                    if (cl := self._cell(g, t.sheet, c, r)) is not None and cl.type == FORMULA
                }
                for name, t in rects.items()
            }
        if args.get("display"):
            out["display"] = {}
            for name, t in rects.items():
                flat = [cell_text(self._cell(g, t.sheet, c, r), g.fmt) for c, r in t.cells()]
                n = t.shape[1]
                out["display"][name] = [flat[i : i + n] for i in range(0, len(flat), n)]
        if args.get("styles"):
            out["styles"] = {name: self._styles(g, t) for name, t in rects.items()}
        return out

    def _styles(self, g: Grid, t: Target) -> list[dict[str, Any]]:
        """The formatted cells of ``t``, those formatted alike together."""
        groups: dict[str, dict[str, Any]] = {}
        for c, r in t.cells():
            cl = self._cell(g, t.sheet, c, r)
            if cl is not None and (style := _style(cl)):
                group = groups.setdefault(json.dumps(style), {"cells": [], **style})
                group["cells"].append(cellname(c, r))
        return list(groups.values())

    @staticmethod
    def _cell(g: Grid, sheet: str, c: int, r: int) -> Any:
        s = g._sheet_by_name(sheet)
        return s._cells.get((c, r)) if s is not None else None

    def _explain(self, args: dict[str, Any]) -> dict[str, Any]:
        book, out = self._open(args)
        g = book.grid
        t = book.resolve(args["cell"])
        if t.formula is not None or t.shape != (1, 1):
            raise ToolError(f"{args['cell']} is not a single cell")
        at = (t.sheet, t.c1, t.r1)
        cl = self._cell(g, *at)
        out.update(cell=_at(*at), value=_value(g, at), display=cell_text(cl, g.fmt))
        if cl is not None and cl.type == FORMULA:
            out["formula"] = cl.text
            if cl.err_msg:
                out["message"] = cl.err_msg
        elif cl is not None and cl.type == SPILL and cl.spill_parent is not None:
            out["spilled_from"] = _at(t.sheet, *cl.spill_parent)
        if g.mode == Mode.PYTHON:
            return out  # PYTHON mode keeps no dependency graph
        if not g._dep_graph_built:
            g._rebuild_dep_graph()
        reads = sorted(g._dep_of.get(at, ()), key=str)
        out["reads"] = [self._describe_dep(g, d) for d in reads[:MAX_LISTED]]
        users = set(g._subscribers.get(at, ()))
        for rng in g._ranges:
            if rng.sheet == at[0] and rng.c1 <= at[1] <= rng.c2 and rng.r1 <= at[2] <= rng.r2:
                users |= g._subscribers.get(rng, set())
        out["read_by"] = sorted(_at(u[0] or t.sheet, u[1], u[2]) for u in users)[:MAX_LISTED]
        out["read_by_count"] = len(users)
        if _is_error(out["value"]):
            out["error_sources"] = self._error_sources(g, at)
        return out

    @staticmethod
    def _describe_dep(g: Grid, d: Any) -> dict[str, Any]:
        if isinstance(d, RangeKey):
            ref = f"{_quote(d.sheet)}!{cellname(d.c1, d.r1)}:{cellname(d.c2, d.r2)}"
            return {"range": ref}
        return {"cell": _at(*d), "value": _value(g, d)}

    @staticmethod
    def _error_sources(g: Grid, start: CellAt) -> list[dict[str, Any]]:
        """The cells in error that ``start`` reads, directly or not, which read none themselves."""
        bad: dict[CellAt, str] = {}
        for sh in g.sheets:
            for (c, r), cl in sh._cells.items():
                if cl.type != EMPTY and _is_error(v := _value(g, (sh.name, c, r))):
                    bad[(sh.name, c, r)] = v["error"]

        def causes(at: CellAt) -> set[CellAt]:
            out: set[CellAt] = set()
            for d in g._dep_of.get(at, ()):
                if isinstance(d, RangeKey):
                    out |= {
                        k
                        for k in bad
                        if k[0] == d.sheet and d.c1 <= k[1] <= d.c2 and d.r1 <= k[2] <= d.r2
                    }
                elif d in bad:
                    out.add(cast(CellAt, d))
            return out - {at}

        seen, todo = {start}, [start]
        found: list[CellAt] = []
        while todo and len(found) < MAX_LISTED:
            at = todo.pop()
            more = causes(at)
            if not more:
                found.append(at)
            todo += more - seen
            seen |= more
        out = []
        for at in found or [start]:  # a cycle has no first cell
            entry = {"cell": _at(*at), "error": bad.get(at, "")}
            s = g._sheet_by_name(at[0])
            cell = s._cells.get(at[1:]) if s is not None else None
            if cell is not None and cell.type == FORMULA:
                entry["formula"] = cell.text
                if cell.err_msg:
                    entry["message"] = cell.err_msg
            out.append(entry)
        return out

    # --- calculating ------------------------------------------------------

    def _evaluate(self, args: dict[str, Any]) -> dict[str, Any]:
        book, out = self._open(args)
        g = book.grid
        out["results"] = []
        with book._on_sheet(args.get("sheet")):
            for text in args["formulas"]:
                self._check_formula(g, text)
                if g.mode == Mode.PYTHON:
                    e = cli.run_eval(g, [text])[0]
                    value = {"error": e["message"] or e["error"]} if e["error"] else e["value"]
                else:
                    v = g.evaluate(text, g._active.name)
                    value = _rows(v) if hasattr(v, "data") else _json(v)
                out["results"].append({"formula": text, "value": value})
        return out

    def _check_formula(self, g: Grid, text: str) -> None:
        """Called before `evaluate` runs a formula; raises to refuse it."""

    def _run_cases(self, args: dict[str, Any]) -> dict[str, Any]:
        book, out = self._open(args)
        cases = args["cases"]
        out["runs"] = [
            {"inputs": c, "outputs": o, "errors": errors(o)}
            for c, o in zip(cases, book.run_many(cases, args.get("outputs")), strict=True)
        ]
        return out

    def _solve(self, args: dict[str, Any]) -> dict[str, Any]:
        book, out = self._open(args)
        with book._on_sheet(args.get("sheet")):
            out["solve"] = cli.run_solve(
                book.grid,
                args.get("model", "default"),
                sens=args.get("sensitivity", False),
                diagnose=True,
                apply=False,
            )
        return out

    def _goal_seek(self, args: dict[str, Any]) -> dict[str, Any]:
        book, out = self._open(args)
        with book._on_sheet(args.get("sheet")):
            out["goal"] = cli.run_goal(book.grid, parse_goal(args["goal"]), apply=False)
        return out

    def _run_model(self, args: dict[str, Any]) -> dict[str, Any]:
        timeout = args.get("timeout")
        if timeout is not None and not 0 < timeout <= MAX_TIMEOUT_S:
            raise ToolError(f"timeout must be above 0 and at most {MAX_TIMEOUT_S:g} seconds")
        book, out = self._open(args)
        self._before_model(book, args.get("sheet"))
        cases = args.get("cases", [{}])
        runs = book.solve_many(cases, args.get("outputs"), sheet=args.get("sheet"), timeout=timeout)
        out["runs"] = [
            {"inputs": c, **run, "errors": errors(run["outputs"])}
            for c, run in zip(cases, runs, strict=True)
        ]
        return out

    def _before_model(self, book: Book, sheet: str | None) -> None:
        """Called before a sheet's model runs; raises to refuse it."""

    def _check_workbook(self, args: dict[str, Any]) -> dict[str, Any]:
        tolerance = args.get("tolerance", REL_TOL)
        if not 0 <= tolerance < 1:
            raise ToolError("tolerance must be at least 0 and below 1")
        path = self._path(args["path"])
        rev = _revision(self._read(path))
        try:
            found = check(path, tolerance)
        except CheckError as exc:
            raise ToolError(str(exc).replace(str(path), self._shown(path))) from exc
        if _revision(self._read(path)) != rev:
            raise ToolError(f"{self._shown(path)} changed while it was being read; try again")
        out = {"revision": rev, "matches": not found["mismatches"], **found}
        out["mismatch_count"] = len(found["mismatches"])
        out["mismatches"] = found["mismatches"][:MAX_LISTED]
        return out

    # --- editing ----------------------------------------------------------

    def _edit(
        self, args: dict[str, Any], change: Callable[[Book], dict[str, Any]]
    ) -> dict[str, Any]:
        """Apply ``change`` to the revision the agent read, and save it."""
        path = self._path(args["path"])
        base = args["base_revision"]
        book, rev = self._load(path)
        if rev != base:
            raise ToolError(self._conflict(path, base, rev))
        target = path
        if "save_as" in args:
            target = self._path(args["save_as"])
            if target.exists():
                raise ToolError(f"{self._shown(target)} already exists; save_as makes a new file")
        before = _cell_errors(book.grid)
        # From here the loaded copy differs from the file, so it is not kept.
        del self._books[path]
        out = change(book)
        g = book.grid
        g.recalc()
        lost = save_losses(g, target)
        if lost and not args.get("allow_loss"):
            raise ToolError(
                f"not saved: writing {self._shown(target)} would lose {', '.join(lost)}. "
                "Use save_as with a new .json or .xlsx file, or allow_loss if the user agrees."
            )
        raw = self._read(path)
        if _revision(raw) != base:
            raise ToolError(self._conflict(path, base, _revision(raw)))
        save_workbook(g, target)
        after, new = self._load(target)
        if target == path:
            self._remember(path, base, raw, new)
        now = _cell_errors(after.grid)
        fresh = {k: v for k, v in now.items() if k not in before}
        out = {"path": self._shown(target), "revision": new, **out, "errors": len(now)}
        if fresh:
            out["new_errors"] = dict(list(fresh.items())[:MAX_LISTED])
        return out

    def _conflict(self, path: Path, base: str, rev: str) -> str:
        """Why an edit is refused, listing the cells that changed when both versions are known."""
        name = self._shown(path)
        if (path, rev) not in self._snaps:
            self._load(path)
        old, new = self._snaps.get((path, base)), self._snaps.get((path, rev))
        head = f"not saved: {name} is now revision {rev}, not {base}."
        if old is None or new is None:
            return f"{head} Read what you are changing again."
        moved = [k for k in {**old, **new} if old.get(k) != new.get(k)]
        moved.sort()

        def side(snap: Snapshot, k: CellAt) -> dict[str, Any] | None:
            if k not in snap:
                return None
            text, value = snap[k]
            return {"value": value, "formula": text} if text.startswith("=") else {"value": value}

        if not moved:
            return (
                f"{head} No cell changed, so a name, format, model or other setting did. "
                "Call describe_workbook again."
            )
        listed = [{"cell": _at(*k), "was": side(old, k), "now": side(new, k)} for k in moved]
        body = json.dumps(listed[:MAX_LISTED], ensure_ascii=False)
        return f"{head} {len(moved)} cells changed: {body}"

    def _remember(self, path: Path, base: str, raw: bytes, new: str) -> None:
        self._undo.append((path, base, raw, new))
        while len(self._undo) > 1 and sum(len(u[2]) for u in self._undo) > _UNDO_BYTES:
            self._undo.pop(0)

    def _need_sheet(self, book: Book, what: str) -> None:
        """Called when an edit names no sheet for ``what``; raises to refuse it."""

    def _edit_cells(self, args: dict[str, Any]) -> dict[str, Any]:
        def change(book: Book) -> dict[str, Any]:
            new = args.get("new_sheets", ())
            for name in args["cells"]:
                key = name.strip().casefold()
                if "!" not in key and not any(
                    nr.sheet and nr.name.casefold() == key for nr in book.grid.names
                ):
                    self._need_sheet(book, name)
            for name in new:
                book.grid.add_sheet(name)
            if new and args["cells"]:
                self._require_a_write_to(new, book, args["cells"])
            return {"written": self._write(book, args["cells"])}

        return self._edit(args, change)

    @staticmethod
    def _require_a_write_to(new: list[str], book: Book, cells: dict[str, Any]) -> None:
        """Refuse a table meant for a new sheet that would land on the active one."""
        if not {book.resolve(name).sheet for name in cells} & set(new):
            active = book.grid._active.name
            raise ToolError(
                f"not written: no cell is on the new sheet, since a name without a sheet is on "
                f"{active}. Name it, as {new[0]}!A1, or 'My Sheet'!A1 if it holds a space."
            )

    @staticmethod
    def _write(book: Book, cells: dict[str, Any]) -> int:
        """Write each value or formula, without recalculating. Returns how many cells."""
        g = book.grid
        writes: dict[str, dict[tuple[int, int], Any]] = {}
        for name, value in cells.items():
            t = book.resolve(name)
            if t.formula is not None or t.spill:
                raise ToolError(f"{name} is not a cell or range")
            on = writes.setdefault(t.sheet, {})
            if isinstance(value, str) and value.startswith("="):
                # One formula over a range is filled, as Excel's Ctrl+Enter does.
                whole = g.mode != Mode.PYTHON
                for c, r in t.cells():
                    on[(c, r)] = adjust_refs(value, c - t.c1, r - t.r1, whole)
            elif value is None:
                on.update(dict.fromkeys(t.cells()))
            else:
                on.update(zip(t.cells(), _cells_of(name, value, t.shape), strict=True))
        for sheet, values in writes.items():
            with book._on_sheet(sheet):
                for (c, r), v in values.items():
                    g._spill_predirty(c, r)
                    if isinstance(v, str) and v.startswith("="):
                        g._setcell_no_recalc(c, r, v)
                    else:
                        # `'=` is how Excel types text that starts with an equals sign.
                        _put(g, c, r, v[1:] if isinstance(v, str) and v.startswith("'=") else v)
                g._sync_table_headers(set(values))
        return sum(map(len, writes.values()))

    def _run_command(self, args: dict[str, Any]) -> dict[str, Any]:
        if ("command" in args) == ("commands" in args):
            raise ToolError("run_command needs either command or commands")
        steps = args.get("commands", [args])
        if not steps:
            raise ToolError("commands is empty")

        def change(book: Book) -> dict[str, Any]:
            said = []
            for i, step in enumerate(steps, start=1):
                try:
                    said.append(self._run_step(book, step))
                except (ToolError, BookError, ValueError) as exc:
                    if len(steps) == 1:
                        raise
                    raise ToolError(f"command {i} ({step['command']}): {exc}") from exc
            return {"message": "; ".join(filter(None, said))}

        return self._edit(args, change)

    def _run_step(self, book: Book, step: dict[str, Any]) -> str:
        """Run one command of `run_command`. Returns its message."""
        g = book.grid
        name, text, on = step["command"], step.get("range", ""), step.get("sheet")
        sheet, _, local = text.rpartition("!")
        if sheet:
            sheet = _unquote(sheet)
            if on not in (None, sheet):
                raise ToolError(f"range is on {sheet}, but sheet is {on}")
            on, text = sheet, local
        if on is None and (text or name not in _WHOLE_BOOK):
            self._need_sheet(book, text or name)
        selection = None
        with book._on_sheet(on):
            if text:
                if name == "colwidth":  # which takes columns too, as A:D
                    text = re.sub(r"\b([A-Za-z]+)(?=:|$)", r"\g<1>1", text)
                selection = commands.parse_range(text)
                if selection is None:
                    raise ToolError(f"bad range: {text}; give one, such as A1:B3")
            cmd = commands.lookup(name)
            if cmd is not None and cmd.needs_selection and selection is None:
                raise ToolError(f"{name} needs a range")
            known = {id(nr) for nr in g.names}
            res = commands.run(name, g, UndoManager(), step.get("args", ()), selection)
            if not res.ok:
                raise ToolError(res.message)
            for nr in g.names:
                # `:name` leaves the sheet out, so the name would read the
                # sheet of whichever formula uses it.
                if id(nr) not in known and nr.sheet is None and nr.formula is None:
                    nr.sheet = g._active.name
        return res.message

    def _edit_model(self, args: dict[str, Any]) -> dict[str, Any]:
        def change(book: Book) -> dict[str, Any]:
            g = book.grid
            if "sheet" not in args:
                self._need_sheet(book, "the model")
            for spec, where in args.get("items", {}).items():
                self._add_item(book, spec, where, args.get("sheet"))
            with book._on_sheet(args.get("sheet")):
                sh = g._active
                if "backend" in args:
                    set_backend(sh, args["backend"])
                if "text" in args:
                    sh.model_text = args["text"]
                return {
                    "sheet": sh.name,
                    "backend": sh.model_backend,
                    "data_items": list(commands.run("items", g, UndoManager()).lines),
                    "problems": check_model(g),
                }

        if not args.keys() & {"text", "backend", "items"}:
            raise ToolError("edit_model needs text, backend or items")
        return self._edit(args, change)

    @staticmethod
    def _add_item(book: Book, spec: str, where: Any, sheet: str | None) -> None:
        """Run `:item` for ``spec`` over the range ``where``, or over an existing name or table."""
        g = book.grid
        on, selection = sheet, None
        if where is not None:
            if not isinstance(where, str):
                raise ToolError(f"{spec}: give a range such as B2:F3, or null")
            with book._on_sheet(sheet):
                t = book.resolve(where)
                if t.formula is not None or t.spill:
                    raise ToolError(f"{spec}: {where} is not a range")
                at = (t.sheet, t.c1, t.r1, t.c2, t.r2)
                name = re.split(r"[\s\[]", spec.strip(), maxsplit=1)[0].casefold()
                if any(nr.name.casefold() == name for nr in g.names):
                    # `:item` keeps a name's range, so another one would be ignored.
                    n = book.resolve(name)
                    if (n.sheet, n.c1, n.r1, n.c2, n.r2) != at:
                        raise ToolError(f"{name} is already defined elsewhere; unname it first")
            on, selection = t.sheet, at[1:]
        elif "table=" not in spec.lower():
            name = re.split(r"[\s\[]", spec.strip(), maxsplit=1)[0].casefold()
            if not any(nr.name.casefold() == name for nr in g.names):
                raise ToolError(f"{spec}: {name} is not a defined name, so it needs a range")
        with book._on_sheet(on):
            res = commands.run("item", g, UndoManager(), [spec], selection)
        if not res.ok:
            raise ToolError(res.message)

    def _edit_sheet(self, args: dict[str, Any]) -> dict[str, Any]:
        action, sheet = args["action"], args["sheet"]
        needs = {"rename": "name", "move": "position"}.get(action)
        if needs is not None and needs not in args:
            raise ToolError(f"{action} needs {needs}")

        def change(book: Book) -> dict[str, Any]:
            g = book.grid
            if sheet not in g.sheet_names():
                raise ToolError(f"no such sheet: {sheet!r}")
            if action == "rename":
                g.rename_sheet(sheet, args["name"].strip())
            elif action == "delete":
                g.remove_sheet(sheet)
            else:
                at = args["position"]
                if at not in range(1, len(g.sheets) + 1):
                    raise ToolError(f"position must be a whole number from 1 to {len(g.sheets)}")
                g.move_sheet(sheet, int(at) - 1)
            return {"sheets": g.sheet_names()}

        return self._edit(args, change)

    def _create(self, args: dict[str, Any]) -> dict[str, Any]:
        path = self._path(args["path"])
        if path.suffix.lower() == ".csv":
            raise ToolError("a new workbook is .json or .xlsx")
        if path.exists():
            raise ToolError(f"{self._shown(path)} already exists")
        g = Grid()
        g.mode = Mode.EXCEL
        g._apply_mode_libs()
        names = args.get("sheets") or [g.sheets[0].name]
        if names[0] != g.sheets[0].name:
            g.rename_sheet(g.sheets[0].name, names[0])
        for name in names[1:]:
            g.add_sheet(name)
        cells = args.get("cells", {})
        if not cells and path.suffix.lower() == ".xlsx":
            raise ToolError("a new .xlsx needs cells: gridcalc cannot write an empty one")
        self._write(Book(g), cells)
        g.recalc()
        save_workbook(g, path)
        return {"path": self._shown(path), "revision": self._load(path)[1]}

    def _undo_edit(self, args: dict[str, Any]) -> dict[str, Any]:
        path = self._path(args["path"])
        base = args["base_revision"]
        rev = _revision(self._read(path))
        if rev != base:
            raise ToolError(self._conflict(path, base, rev))
        mine = [u for u in self._undo if u[0] == path]
        if not mine or mine[-1][3] != rev:
            raise ToolError("nothing to undo: this server did not make the file's last change")
        raw = mine[-1][2]

        def write(tmp: str) -> None:
            Path(tmp).write_bytes(raw)

        _write_atomic(str(path), write)
        self._undo.remove(mine[-1])
        return {"path": self._shown(path), "revision": self._load(path)[1]}

    # --- the list ---------------------------------------------------------

    def _tools(self) -> list[Tool]:
        path = {"type": "string", "description": "workbook, relative to the server's directory"}
        sheet = {"type": "string", "description": "sheet to work on; default the active one"}
        strings = {"type": "array", "items": {"type": "string"}}
        outputs = {**strings, "description": "names or cells to read; default every name"}
        cases = {
            "type": "array",
            "items": {"type": "object"},
            "description": 'one object of inputs per case, e.g. [{"Rate": 0.04}, {"Rate": 0.05}]',
        }
        base = {
            "type": "string",
            "description": "the revision this edit is based on, from your last result for the file",
        }
        saving = {
            "path": path,
            "base_revision": base,
            "save_as": {"type": "string", "description": "save to this new file instead"},
            "allow_loss": {
                "type": "boolean",
                "description": "save even if the format drops content; only if the user agrees",
            },
        }
        targets = "A target is a defined name, a cell or range (B2, Sheet1!A1:C9), or Name# "
        targets += "for the array a formula spills. An error reads as {error: ...}."
        tools = [
            Tool(
                "describe_workbook",
                "Sheets with their used ranges, how many cells are formatted and column widths in "
                "characters; the active sheet, defined names, tables, saved models and warnings. "
                "Call it first.",
                {"path": path},
                ("path",),
                self._describe,
            ),
            Tool(
                "read_cells",
                f"Read values. {targets} Dates are Excel serial numbers; display shows them as "
                "formatted.",
                {
                    "path": path,
                    "targets": strings,
                    "formulas": {"type": "boolean", "description": "also return formula text"},
                    "display": {"type": "boolean", "description": "also return formatted text"},
                    "styles": {
                        "type": "boolean",
                        "description": "also return bold, number formats, fills and the like",
                    },
                },
                ("path", "targets"),
                self._read_cells,
            ),
            Tool(
                "explain_cell",
                "One cell's formula, value, what it reads and what reads it. For an error, the "
                "cells it started in.",
                {"path": path, "cell": {"type": "string"}},
                ("path", "cell"),
                self._explain,
            ),
            Tool(
                "evaluate",
                "Evaluate formulas against the workbook without changing it.",
                {"path": path, "formulas": strings, "sheet": sheet},
                ("path", "formulas"),
                self._evaluate,
            ),
            Tool(
                "run_cases",
                "What-if: set inputs, recalculate, read outputs, for each case. Each case starts "
                f"from the file, which is not changed. {targets}",
                {"path": path, "cases": cases, "outputs": outputs},
                ("path", "cases"),
                self._run_cases,
            ),
            Tool(
                "solve",
                "Solve a linear, integer or quadratic model over cells. Reports the solution and "
                "does not write it.",
                {
                    "path": path,
                    "model": {
                        "type": "string",
                        "description": "a saved model's name (default 'default'), or a spec: "
                        "max B4 vars A4:A5 st D4:D6 [bounds ...] [int ...] [bin ...]. "
                        "Each st cell holds a whole comparison as its formula, such as "
                        "=SUMPRODUCT(A4:A5,B1:B2)<=10",
                    },
                    "sensitivity": {"type": "boolean", "description": "add shadow prices"},
                    "sheet": sheet,
                },
                ("path",),
                self._solve,
            ),
            Tool(
                "goal_seek",
                "Find the input that makes a formula reach a target. Does not write it.",
                {
                    "path": path,
                    "goal": {"type": "string", "description": "B10 = 100 by A1 [in 0:50]"},
                    "sheet": sheet,
                },
                ("path", "goal"),
                self._goal_seek,
            ),
            Tool(
                "check_workbook",
                "Recalculate an .xlsx that Excel saved and list the formulas whose results "
                "differ from the values Excel saved. Use it before relying on a workbook's "
                "numbers or editing it: afterwards the saved values are gridcalc's own, and the "
                "check is refused. A match covers the inputs saved in the file only.",
                {
                    "path": path,
                    "tolerance": {
                        "type": "number",
                        "description": "relative difference allowed; default 1e-9",
                    },
                },
                ("path",),
                self._check_workbook,
            ),
        ]
        if self.models:
            tools.append(
                Tool(
                    "run_model",
                    "Run a sheet's PuLP, Pyomo, GMPL, MiniZinc or CP-SAT model, once or per case, "
                    "and read its output items. The file is not changed; to keep a solution, write "
                    "the outputs with edit_cells.",
                    {
                        "path": path,
                        "sheet": sheet,
                        "cases": cases,
                        "outputs": outputs,
                        "timeout": {"type": "number", "description": "seconds per run"},
                    },
                    ("path",),
                    self._run_model,
                )
            )
        if self.write:
            step = {
                "command": {"type": "string", "enum": list(COMMANDS)},
                "args": strings,
                "range": {
                    "type": "string",
                    "description": "what to act on: A2:C9 or Plan!A2:C9",
                },
                "sheet": sheet,
            }
            tools += [
                Tool(
                    "edit_cells",
                    "Write cells and save the file. A string starting with = is a formula; one "
                    "formula given for a range is filled, its relative references shifting from "
                    "the first cell. Other strings are text ('= writes a leading equals sign), "
                    "null clears, and a range takes a list of rows.",
                    {
                        **saving,
                        "cells": {
                            "type": "object",
                            "description": '{"B2": 5, "C2:C9": "=A2*B2", "Rate": 0.05, '
                            '"Plan!A1": "x"}; '
                            "without a sheet name, a cell is on the active sheet",
                        },
                        "new_sheets": {**strings, "description": "sheets to add first"},
                    },
                    ("path", "base_revision", "cells"),
                    self._edit_cells,
                    writes=True,
                ),
                Tool(
                    "run_command",
                    "Change structure or format and save the file. Give one command, or several "
                    "in commands: they run in order, and none is kept if one fails. "
                    + "; ".join(self._usage(name) for name in COMMANDS),
                    {
                        **saving,
                        **step,
                        "commands": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": step,
                                "required": ["command"],
                                "additionalProperties": False,
                            },
                            "description": '[{"command": "format", "args": ["b"], '
                            '"range": "Plan!A1:C1"}, {"command": "colwidth", "sheet": "Plan"}]',
                        },
                    },
                    ("path", "base_revision"),
                    self._run_command,
                    writes=True,
                ),
                Tool(
                    "edit_sheet",
                    "Rename, delete or move a sheet and save the file. Formulas follow a rename; "
                    "those that read a deleted sheet become #REF!. edit_cells adds sheets.",
                    {
                        **saving,
                        "action": {"type": "string", "enum": ["rename", "delete", "move"]},
                        "sheet": {"type": "string"},
                        "name": {"type": "string", "description": "for rename: the new name"},
                        "position": {"type": "number", "description": "for move: 1 is first"},
                    },
                    ("path", "base_revision", "action", "sheet"),
                    self._edit_sheet,
                    writes=True,
                ),
                Tool(
                    "edit_model",
                    "Write a sheet's optimization model and its data items, and save the file. "
                    "Runs nothing; problems lists what would stop it from running. Data items "
                    "are globals in the model: one row or column is a list, one cell a value, and "
                    "NAME[SET] or NAME[ROWS, COLS] a dict by key. The model fills an output item "
                    "by assigning its keys, or by binding its name to the variables. Example, "
                    "with items Plants, cost[Plants] and make[Plants] output: "
                    "from pulp import *; p = LpProblem('p', LpMinimize); "
                    "make = LpVariable.dicts('make', Plants, 0); "
                    "p += lpSum(cost[i] * make[i] for i in Plants); "
                    "p += lpSum(make[i] for i in Plants) >= 10; p.solve()",
                    {
                        **saving,
                        "sheet": sheet,
                        "text": {"type": "string", "description": "the whole model; '' removes it"},
                        "backend": {
                            "type": "string",
                            "enum": list(BACKENDS),
                            "description": "what runs it. builtin (default) is a PuLP subset that "
                            "needs nothing installed; gmpl and minizinc take their own languages",
                        },
                        "items": {
                            "type": "object",
                            "description": "data items to add, each with its range, or null for "
                            'an existing name or a table: {"Plants": "A2:A4", '
                            '"cost[Plants]": "B2:B4", "make[Plants] output": "C2:C4", '
                            '"dist table=Routes keys=From,To value=Km": null}. '
                            "missing=0 reads blanks as 0. The run_command unitem removes one",
                        },
                    },
                    ("path", "base_revision"),
                    self._edit_model,
                    writes=True,
                ),
                Tool(
                    "create_workbook",
                    "Make a new .json or .xlsx workbook. An .xlsx needs at least one cell.",
                    {
                        "path": path,
                        "sheets": {**strings, "description": "sheet names"},
                        "cells": {"type": "object", "description": "as for edit_cells"},
                    },
                    ("path",),
                    self._create,
                    writes=True,
                ),
                Tool(
                    "undo_edit",
                    "Put the file back as it was before this server's last edit to it.",
                    {"path": path, "base_revision": base},
                    ("path", "base_revision"),
                    self._undo_edit,
                    writes=True,
                ),
            ]
        return tools

    @staticmethod
    def _usage(name: str) -> str:
        cmd = commands.BY_NAME[name]
        args = " ".join(a.name if a.required else f"[{a.name}]" for a in cmd.args)
        needs = " (range)" if cmd.needs_selection else ""
        return f"{name}{' ' + args if args else ''}{needs}: {cmd.title.lower()}"


__all__ = ["Tool", "ToolError", "Workspace"]
