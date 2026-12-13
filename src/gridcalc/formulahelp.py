"""Formula entry assistance: completion candidates and call signatures.

`hint` reads the formula text before the caret and reports what both frontends
show while a formula is typed. Signatures come from the registered functions
themselves (`inspect.signature`), so a new builtin needs no entry here.
"""

from __future__ import annotations

import functools
import inspect
import re
from dataclasses import dataclass
from typing import Any

from .engine import Grid, Mode, Table, _quote_sheet, ref
from .formula.evaluator import RAW_ARG_FUNCS
from .formula.lexer import escape_column

# Special forms: the evaluator handles them before any function lookup.
_SPECIAL: dict[str, tuple[tuple[str, ...], str]] = {
    "LET": (
        ("name", "value", "...", "calculation"),
        "Bind names to values; the last argument is the result.",
    ),
    "LAMBDA": (
        ("parameter", "...", "calculation"),
        "A function of the named parameters; the last argument is its body.",
    ),
}
_CONSTANTS = frozenset({"TRUE", "FALSE"})
# Structured-reference items, as Excel spells them.
_ITEMS = ("#All", "#Data", "#Headers", "#Totals", "#This Row")
_UNESCAPE = re.compile(r"'(.)")
# An operand can start after one of these.
_OPENS_OPERAND = frozenset("=(,+-*/^&<>:{ ;%@")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*\Z")
# A token after one of these is a cell, a sheet member or part of a name.
_NOT_BEFORE_TOKEN = frozenset("!:$#.'\"]")


@dataclass(frozen=True)
class Candidate:
    """One completion. ``insert`` replaces the text from `Hint.start` to the caret."""

    name: str
    kind: str  # "function", "name", "table", "column", "item" or "sheet"
    insert: str
    signature: str = ""
    summary: str = ""


@dataclass(frozen=True)
class CallHint:
    """The call the caret is inside. ``active`` indexes ``params``, or is -1."""

    name: str
    params: tuple[str, ...]
    active: int
    summary: str = ""

    @property
    def signature(self) -> str:
        return signature(self.name, self.params)


@dataclass(frozen=True)
class Hint:
    start: int = 0
    candidates: tuple[Candidate, ...] = ()
    call: CallHint | None = None


def signature(name: str, params: tuple[str, ...]) -> str:
    return f"{name}({', '.join(params)})"


@functools.cache
def _describe(fn: Any, raw: bool) -> tuple[tuple[str, ...], str]:
    """The parameter labels and one-line summary of ``fn``.

    An optional parameter is bracketed and variable arguments read ``...``.
    ``raw`` drops the evaluator environment a `RAW_ARG_FUNCS` member takes first.
    """
    doc = inspect.getdoc(fn) or ""
    summary = doc.split("\n", 1)[0].strip()
    try:
        params = list(inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        return ("...",), summary
    out: list[str] = []
    for p in params[1:] if raw else params:
        if p.kind is p.VAR_POSITIONAL:
            out.append("...")
        elif p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD):
            out.append(p.name if p.default is p.empty else f"[{p.name}]")
    return tuple(out), summary


def functions(g: Grid) -> dict[str, tuple[tuple[str, ...], str]]:
    """Each function a formula in ``g`` can call: its parameters and summary.

    EXCEL and HYBRID names are upper case, since those modes ignore case.
    PYTHON names are spelled as `eval` needs them.
    """
    out: dict[str, tuple[tuple[str, ...], str]] = {}
    if g.mode == Mode.PYTHON:
        pool = {**g._eval_globals["__builtins__"], **g._eval_globals, **g.code_functions}
        for name, fn in pool.items():
            if callable(fn) and not name.startswith("_"):
                out[name] = _describe(fn, False)
        return out
    for name, fn in g._eval_globals.items():
        if callable(fn) and not inspect.isclass(fn) and not name.startswith("_"):
            out[name.upper()] = _describe(fn, name.lower() in RAW_ARG_FUNCS)
    out.update(_SPECIAL)
    if g.mode == Mode.HYBRID:
        for name, fn in g.code_functions.items():
            out["py." + name] = _describe(fn, False)
    return out


def _scan(text: str, caret: int) -> tuple[list[tuple[str, int, str, int]], int]:
    """The brackets open at ``caret``, outermost first, and the open quote's index or -1.

    Each bracket is (name, argument index, bracket, index after it). The name
    is the function before a `(` or the table before a `[`; a grouping
    parenthesis, array constant or bare `[` has none. A bracket holds its own
    commas, so they do not advance the enclosing call. Inside `[`, a `'`
    escapes the next character.
    """
    stack: list[list[Any]] = []
    quote = ""
    quote_at = -1
    i = 1
    while i < caret:
        ch = text[i]
        in_ref = bool(stack) and stack[-1][2] == "["
        if quote:
            if ch == quote and i + 1 < caret and text[i + 1] == quote:
                i += 1  # a doubled quote stays inside
            elif ch == quote:
                quote = ""
        elif in_ref and ch == "'":
            i += 1
        elif ch in "\"'" and not in_ref:
            quote, quote_at = ch, i
        elif ch in "([{":
            m = _IDENT.search(text, 1, i) if ch in "([" and not in_ref else None
            stack.append([m.group() if m else "", 0, ch, i + 1])
        elif ch in ")]}":
            if stack:
                stack.pop()
        elif ch == "," and stack:
            stack[-1][1] += 1
        i += 1
    return [(n, a, b, at) for n, a, b, at in stack], quote_at if quote else -1


def _call(funcs: dict[str, tuple[tuple[str, ...], str]], name: str, arg: int) -> CallHint | None:
    key = name if name in funcs else name.upper()
    if key not in funcs:
        return None
    params, summary = funcs[key]
    last = params.index("...") if "..." in params else len(params) - 1
    active = min(arg, last) if arg <= last or "..." in params else -1
    return CallHint(key, params, active, summary)


def _python_names(g: Grid) -> dict[str, Any]:
    return {**g._eval_globals, **g.code_functions}


def _own_table(g: Grid, cell: tuple[int, int] | None) -> Table | None:
    """The table on the active sheet holding ``cell`` (column, row)."""
    if cell is None:
        return None
    c, r = cell
    sheet = g.sheets[g.active].name
    return next(
        (t for t in g.tables if t.sheet == sheet and t.c1 <= c <= t.c2 and t.r1 <= r <= t.r2),
        None,
    )


def _structured(
    g: Grid,
    stack: list[tuple[str, int, str, int]],
    text: str,
    caret: int,
    cell: tuple[int, int] | None,
) -> tuple[int, tuple[Candidate, ...]] | None:
    """Columns and items for a structured reference open at ``caret``.

    None when the caret is not inside one. The table is named before the
    outermost `[` of the reference; a bare `[` reads the table holding ``cell``.
    """
    run = 0
    while run < len(stack) and stack[-1 - run][2] == "[":
        run += 1
    if not run:
        return None
    start = stack[-1][3]
    if caret < len(text) and text[caret] not in "],":
        return start, ()  # the caret is inside an item
    outer = stack[-run][0]
    named_at = stack[-run][3] - 1 - len(outer)
    if outer and text[named_at - 1] == "!":
        return start, ()  # another workbook's table, `[1]!Sales[`: its columns are unknown
    table = (
        next((t for t in g.tables if t.name.lower() == outer.lower()), None)
        if outer
        else _own_table(g, cell)
    )
    if table is None:
        return start, ()
    typed = _UNESCAPE.sub(r"\1", text[start:caret])
    at = "@" if typed.startswith("@") else ""
    typed = typed[len(at) :].casefold()
    close = "" if text.startswith("]", caret) else "]"
    found = [
        Candidate(col, "column", at + escape_column(col) + close)
        for col in table.columns
        if col.casefold().startswith(typed)
    ]
    if not at:
        found += [Candidate(i, "item", i + close) for i in _ITEMS if i.casefold().startswith(typed)]
    return start, tuple(found)


def _quoted_sheets(g: Grid, text: str, quote_at: int, caret: int) -> tuple[Candidate, ...]:
    """Sheets completing a `'` that opens a sheet name, as in `='My Da`."""
    if g.mode == Mode.PYTHON or text[quote_at] != "'" or text[quote_at - 1] not in _OPENS_OPERAND:
        return ()
    typed = text[quote_at + 1 : caret].replace("''", "'").casefold()
    return tuple(
        Candidate(sh.name, "sheet", sh.name.replace("'", "''") + "'!")
        for sh in g.sheets
        if sh.name.casefold().startswith(typed)
    )


def _token_start(g: Grid, text: str, caret: int) -> int | None:
    """Where the name being typed at ``caret`` starts, or None when nothing completes."""
    if caret < len(text) and (text[caret].isalnum() or text[caret] in "_."):
        return None  # the caret is inside a word
    m = _IDENT.search(text, 1, caret)
    if m is None or text[m.start() - 1].isalnum() or text[m.start() - 1] in _NOT_BEFORE_TOKEN:
        return None
    token = m.group()
    cell = ref(token)
    # Complete input stays as typed: Tab then commits it.
    if (
        token.upper() in _CONSTANTS
        or any(t.name.lower() == token.lower() for t in g.tables)
        or (g.mode == Mode.PYTHON and not callable(_python_names(g).get(token, hint)))
        or (cell is not None and cell[0] == len(token))
        or any(nr.name.lower() == token.lower() for nr in g.names)
    ):
        return None
    return m.start()


def hint(g: Grid, text: str, caret: int | None = None, cell: tuple[int, int] | None = None) -> Hint:
    """What to show for formula ``text`` with the caret at ``caret`` (default: its end).

    ``cell`` (column, row) is the cell being edited on the active sheet; a
    bare `[Column]` reads its table.
    """
    caret = len(text) if caret is None else max(0, min(int(caret), len(text)))
    if not text.startswith("=") or caret < 1:
        return Hint()
    stack, quote_at = _scan(text, caret)
    funcs = functions(g)
    call = next(
        (c for n, a, b, _ in reversed(stack) if b == "(" and n and (c := _call(funcs, n, a))),
        None,
    )
    if quote_at >= 0:
        return Hint(quote_at + 1, _quoted_sheets(g, text, quote_at, caret), call)
    structured = _structured(g, stack, text, caret, cell)
    if structured is not None:
        return Hint(structured[0], structured[1], call)
    start = _token_start(g, text, caret)
    if start is None:
        return Hint(call=call)
    prefix = text[start:caret].upper()
    paren = "" if text.startswith("(", caret) else "("
    found = {
        name: Candidate(name, "function", name + paren, signature(name, params), summary)
        for name, (params, summary) in funcs.items()
        if name.upper().startswith(prefix)
    }
    for nr in g.names:
        if nr.name.upper().startswith(prefix):
            found.setdefault(nr.name, Candidate(nr.name, "name", nr.name))
    if g.mode != Mode.PYTHON:
        for sh in g.sheets:
            if sh.name.upper().startswith(prefix):
                found.setdefault(sh.name, Candidate(sh.name, "sheet", _quote_sheet(sh.name) + "!"))
    bracket = "" if text.startswith("[", caret) else "["
    for t in g.tables:
        if t.name.upper().startswith(prefix):
            found.setdefault(t.name, Candidate(t.name, "table", t.name + bracket))
    ordered = sorted(found.values(), key=lambda c: (c.name.upper(), c.name))
    return Hint(start, tuple(ordered), call)


def _stem(c: Candidate) -> str:
    """``c.insert`` without the bracket, `!` or `'!` it ends with."""
    if c.insert.endswith("'!"):
        return c.insert[:-2]
    return c.insert[:-1] if c.insert[-1:] in ("(", "[", "]", "!") else c.insert


def complete(g: Grid, text: str, cell: tuple[int, int] | None = None) -> tuple[str, Hint]:
    """Tab at the end of ``text``: the completed text, and the hint it came from.

    A single candidate, or one the typed text already spells, is inserted
    whole. Otherwise the typed text extends to the candidates' common prefix.
    The text is unchanged when nothing extends it.
    """
    h = hint(g, text, cell=cell)
    if not h.candidates:
        return text, h
    typed = text[h.start :].casefold()
    whole = [c for c in h.candidates if len(h.candidates) == 1 or _stem(c).casefold() == typed]
    if whole:
        return text[: h.start] + whole[0].insert, h
    stems = [_stem(c) for c in h.candidates]
    lo, hi = min(stems, key=str.casefold), max(stems, key=str.casefold)
    n = next(
        (i for i, (a, b) in enumerate(zip(lo, hi, strict=False)) if a.casefold() != b.casefold()),
        min(len(lo), len(hi)),
    )
    if n > len(typed):
        return text[: h.start] + lo[:n], h
    return text, h
