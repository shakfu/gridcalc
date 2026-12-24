from __future__ import annotations

import functools
import inspect
import itertools
import math
import operator
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from time import monotonic
from types import ModuleType
from typing import Any

from ..dates import parse_date, parse_time
from ..sandbox import ModuleFacade
from .ast_nodes import (
    Apply,
    ArrayLit,
    BinOp,
    Bool,
    Call,
    CellRef,
    ErrorLit,
    Missing,
    Name,
    Node,
    Number,
    Percent,
    PyCall,
    RangeOp,
    RangeRef,
    Ref3D,
    SpillRef,
    String,
    StructRef,
    UnaryOp,
)
from .deps import name_key, resize_sum_range
from .errors import ExcelError, explain, first_error
from .lexer import parse_number_text

Value = Any


class _Omitted:
    """A LAMBDA argument the call left out. Reads as blank; `ISOMITTED` tells."""

    def __repr__(self) -> str:
        return "OMITTED"


OMITTED = _Omitted()


class TimeLimit(BaseException):  # noqa: N818
    """The calculation ran past `Env.deadline`. A BaseException, so the
    ``except Exception`` around a function call does not swallow it."""


@dataclass(frozen=True)
class Reference:
    """A location (single cell or rectangular range), distinct from the
    value(s) it points at. Produced by ``OFFSET`` and consumed by the
    reference-aware functions (``ROW``/``COLUMN``/``ROWS``/``COLUMNS``/
    ``FORMULATEXT``/``AREAS``). Anywhere a plain value is expected -- a
    normal function argument, an arithmetic operand, a formula's result --
    a Reference materialises to a scalar (1x1) or a Vec, via ``_deref``.
    Coordinates are 0-based inclusive."""

    c1: int
    r1: int
    c2: int
    r2: int
    sheet: str | None = None


class Env:
    def __init__(
        self,
        cell_value: Callable[..., object],
        builtins: dict[str, Callable[..., Any]],
        named_ranges: dict[str, Node] | None = None,
        py_registry: dict[str, Callable[..., Any]] | None = None,
        cell_is_formula: Callable[..., bool] | None = None,
        cell_spill_value: Callable[..., object] | None = None,
        cell_formula_text: Callable[..., object] | None = None,
        sheet_span: Callable[[str, str], list[str] | None] | None = None,
        used_extent: Callable[[], tuple[int, int]] | None = None,
        sheet_names: Callable[[], list[str]] | None = None,
        table_ref: Callable[..., Any] | None = None,
        stored_cells: Callable[[str | None], Collection[tuple[int, int]] | None] | None = None,
        hidden_rows: Callable[[str | None], tuple[set[int], set[int]]] | None = None,
    ) -> None:
        # `cell_value` is `(c, r, sheet=None) -> object`; `cell_is_formula`
        # is `(c, r, sheet=None) -> bool`. The single-sheet case keeps
        # `sheet=None` so existing callers that pass two-arg lambdas
        # still work.
        self.cell_value = cell_value
        # `cell_spill_value(c, r, sheet=None)` returns the whole spilled
        # array anchored at (c, r) as a Vec (or the scalar for a
        # non-array cell). Backs the `A1#` operator. Defaults to
        # `cell_value` so an Env built without spill support degrades to
        # reading the anchor's own value.
        self.cell_spill_value = cell_spill_value or cell_value
        # The globals also serve PYTHON-mode eval; a class (`Vec`), a module
        # (`math`) or a module facade (`np`) there is not a formula function.
        self._builtins = {
            k.lower(): v
            for k, v in builtins.items()
            if not isinstance(v, (type, ModuleType, ModuleFacade))
        }
        self._named = {k.lower(): v for k, v in (named_ranges or {}).items()}
        self.py_registry = py_registry or {}
        self.cell_is_formula = cell_is_formula or (lambda _c, _r, _s=None: False)
        # `cell_formula_text(c, r, sheet=None)` returns the formula text
        # (leading '=' included) of a formula cell, else None. Backs
        # FORMULATEXT.
        self.cell_formula_text = cell_formula_text or (lambda _c, _r, _s=None: None)
        # `sheet_span(first, last)` names the sheets a 3D reference covers, in
        # workbook order, or None when either end does not exist.
        self.sheet_span = sheet_span or (lambda _a, _b: None)
        # `used_extent()` is the last used (col, row) across the workbook.
        # `_eval_range` trims a large range to it. None never trims.
        self.used_extent = used_extent
        # `stored_cells(sheet)` is the (c, r) positions a sheet stores, or None
        # for an unknown sheet. `_eval_range` reads only these in a large range.
        self.stored_cells = stored_cells
        # `hidden_rows(sheet)` is (rows hidden, the subset a filter hid), for
        # SUBTOTAL and AGGREGATE.
        self.hidden_rows = hidden_rows or (lambda _s: (set(), set()))
        # `sheet_names()` lists the workbook's sheets in order, for SHEET/SHEETS.
        self.sheet_names = sheet_names or (lambda: [])
        # `table_ref(node, sheet, cell)` resolves a `StructRef` read by the
        # formula at ``cell`` on ``sheet`` to a Reference or an ExcelError.
        self.table_ref = table_ref or (lambda _n, _s, _c: ExcelError.REF)
        self._extent: tuple[int, int] | None = None
        # Set by recalc before evaluating each formula. Functions in
        # `RAW_ARG_FUNCS` (e.g. ROW(), COLUMN()) consult this when called
        # with no arguments.
        self.current_cell: tuple[int, int] | None = None
        # Name of the sheet `current_cell` is on. An unqualified range resolves
        # against it, so it is part of the range cache key.
        self.current_sheet: str | None = None
        # Per-recalc cache for materialised range Vecs. Key is
        # `(sheet, c1, r1, c2, r2)`. Cleared at the start of each recalc
        # pass -- downstream consumers re-evaluate when sources change,
        # so cache liveness is bounded by the closure pass.
        self._range_cache: dict[tuple[str | None, int, int, int, int], Any] = {}
        # Lexical scope stack for LET bindings. Each frame maps a
        # lowercased local name to an already-evaluated value. Searched
        # top-down so inner LETs shadow outer ones and named ranges.
        self._local_scopes: list[dict[str, Any]] = []
        # Names being evaluated, so one defined in terms of itself stops.
        self._names_active: set[str] = set()
        # `time.monotonic()` past which `tick` stops the calculation; None
        # never stops. Function calls and lambda applications tick.
        self.deadline: float | None = None
        self._ticks = 0
        # True while evaluating a legacy formula: one an xlsx stored without
        # the dynamic-array flag. Excel reads a range in a one-value position
        # of such a formula as the cell on the formula's row or column (`@`).
        # `array_depth` counts the array-typed arguments being evaluated,
        # where it does not.
        self.legacy = False
        self.array_depth = 0

    def tick(self) -> None:
        """Count one call; every 4096th, raise `TimeLimit` past ``deadline``."""
        self._ticks += 1
        if self._ticks & 0xFFF == 0 and self.deadline is not None and monotonic() > self.deadline:
            raise TimeLimit

    def clear_range_cache(self) -> None:
        self._range_cache.clear()
        self._extent = None

    def extent(self) -> tuple[int, int] | None:
        """`used_extent()`, read once per range cache lifetime."""
        if self._extent is None and self.used_extent is not None:
            self._extent = self.used_extent()
        return self._extent

    def push_scope(self) -> dict[str, Any]:
        """Push a fresh local scope and return it so a caller can add
        bindings incrementally. Must be paired with ``pop_scope``."""
        scope: dict[str, Any] = {}
        self._local_scopes.append(scope)
        return scope

    def pop_scope(self) -> None:
        self._local_scopes.pop()

    def lookup_local(self, name: str) -> tuple[bool, Any]:
        """Resolve a LET-bound local. Returns ``(found, value)`` so a
        legitimately-bound ``None`` is distinguishable from a miss."""
        key = name.lower()
        for scope in reversed(self._local_scopes):
            if key in scope:
                return True, scope[key]
        return False, None

    def lookup_func(self, name: str) -> Callable[..., Any] | None:
        return self._builtins.get(name.lower())

    def lookup_name(self, name: str) -> Node | None:
        """A defined name as the current formula's sheet sees it: its own
        sheet-scoped name first, then the workbook's."""
        return self._named.get(name_key(self._named, name, self.current_sheet))

    def get_cell(self, c: int, r: int, sheet: str | None = None) -> object:
        return self.cell_value(c, r, sheet)

    def get_spill(self, c: int, r: int, sheet: str | None = None) -> object:
        return self.cell_spill_value(c, r, sheet)

    def eval_node(self, node: Node) -> Any:
        """Evaluate a sub-expression AST node in this environment. Used by
        reference-aware functions to compute their non-reference arguments."""
        return _eval(node, self)

    def resolve_ref(self, node: Node) -> Reference | None:
        """Resolve an AST node to a Reference, or None if it is not a
        reference. Cell/range refs resolve statically; a call (e.g. a
        nested OFFSET) is evaluated and accepted only if it yields a
        Reference."""
        if isinstance(node, CellRef):
            return Reference(node.col, node.row, node.col, node.row, node.sheet)
        if isinstance(node, RangeRef):
            s, e = node.start, node.end
            return Reference(
                min(s.col, e.col),
                min(s.row, e.row),
                max(s.col, e.col),
                max(s.row, e.row),
                s.sheet,
            )
        if isinstance(node, Name):
            found, local = self.lookup_local(node.name)
            if found:  # a LET or LAMBDA name bound to a reference stays one
                return local if isinstance(local, Reference) else None
            target = self.lookup_name(node.name)
            key = node.name.lower()
            if target is None or key in self._names_active:
                return None
            self._names_active.add(key)
            try:
                return self.resolve_ref(target)
            finally:
                self._names_active.discard(key)
        if isinstance(node, StructRef):
            ref = self.table_ref(node, self.current_sheet, self.current_cell)
            return ref if isinstance(ref, Reference) else None
        if isinstance(node, Call) and node.name.lower() == "index":
            ref = _index_reference(node, self)
            if ref is not None:
                return ref
        if isinstance(node, Call) and node.name.lower() in ("choose", "if"):
            picked = _picked_arg(node, self)
            return self.resolve_ref(picked) if picked is not None else None
        if isinstance(node, (Call, Apply, RangeOp)):
            v = _eval(node, self)
            return v if isinstance(v, Reference) else None
        return None

    def ref_or_value(self, node: Node) -> Any:
        """``node`` as a Reference when it is one, else its value. Evaluates once."""
        if isinstance(node, (CellRef, RangeRef, Name)):
            ref = self.resolve_ref(node)
            if ref is not None:
                return ref
        return _eval(node, self)


class LambdaValue:
    """A first-class function produced by ``LAMBDA(param..., body)``.

    Closes over the local scopes in effect where it was defined (a
    shallow snapshot, since scopes are mutated and popped as evaluation
    proceeds). Calling it swaps that captured scope stack in for the
    duration of the body, then restores the caller's -- so lexical
    scoping and re-entrancy both hold. The range cache stays on the
    shared ``Env``.
    """

    __slots__ = ("params", "body", "env", "captured")

    def __init__(
        self, params: tuple[str, ...], body: Node, env: Env, captured: list[dict[str, Any]]
    ) -> None:
        self.params = params
        self.body = body
        self.env = env
        self.captured = captured

    def __call__(self, *args: Any) -> Any:
        if len(args) > len(self.params):
            return ExcelError.VALUE
        # As Excel, trailing arguments may be left out; `ISOMITTED` sees them.
        args = args + (OMITTED,) * (len(self.params) - len(args))
        env = self.env
        env.tick()
        saved = env._local_scopes
        env._local_scopes = list(self.captured)
        scope = env.push_scope()
        try:
            for name, value in zip(self.params, args, strict=True):
                scope[name] = 0.0 if value is None else value
            return _eval(self.body, env)
        finally:
            env._local_scopes = saved


def _materialize_ref(ref: Reference, env: Env) -> Any:
    """Read the cells a Reference points at: a scalar for a 1x1 reference,
    otherwise a Vec carrying the rectangle's 2D shape."""
    if ref.c1 == ref.c2 and ref.r1 == ref.r2:
        return env.get_cell(ref.c1, ref.r1, ref.sheet)
    # Through `_eval_range`, so a large reference is trimmed and cached too.
    start = CellRef(ref.c1, ref.r1, False, False, ref.sheet)
    end = CellRef(ref.c2, ref.r2, False, False, ref.sheet)
    return _eval_range(RangeRef(start, end), env)


def _deref(v: Any, env: Env) -> Any:
    """Materialise a Reference to its value(s); pass everything else through
    unchanged. A no-op for every value that is not a Reference, so formulas
    that never touch OFFSET are unaffected."""
    return _materialize_ref(v, env) if isinstance(v, Reference) else v


def text_number(v: str) -> float | None:
    """The number text ``v`` reads as in arithmetic, or None. Date or time
    text reads as its serial: `"2024-01-10"+1` is 45302. Spaces around a
    number are ignored; around a date they are not."""
    n = parse_number_text(v.strip())
    if n is None and v == v.strip():
        n = parse_date(v)
        if n is None:
            n = parse_time(v)
    return n


def _to_number(v: object) -> float | ExcelError:
    if isinstance(v, ExcelError):
        return v
    if v is None:
        return 0.0
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        # Excel: `=""+1` is #VALUE!; an empty *cell* is None, handled above.
        n = text_number(v)
        return ExcelError.VALUE if n is None else n
    return ExcelError.VALUE


def _to_number_or_zero(v: object) -> float | ExcelError:
    if isinstance(v, ExcelError):
        return v
    if v is None:
        return 0.0
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return 0.0
        try:
            return float(s)
        except ValueError:
            return 0.0
    return 0.0


# Plain text longer than this, sign excluded, is written in scientific form.
# The bound fits all 19 `text-*` cases in docs/dev/excel-check.md; Microsoft
# does not document it.
_PLAIN_MAX = 20


def number_text(v: float) -> str:
    """``v`` as Excel converts a number to text: 15 significant digits."""
    if v == 0:
        return "0"
    if not math.isfinite(v):
        return format(v, ".15g")
    mant, exp = format(v, ".14e").split("e")
    e = int(exp)
    digits = mant.lstrip("-").replace(".", "").rstrip("0")
    sign = "-" if v < 0 else ""
    if e < 0:
        plain = f"0.{'0' * (-e - 1)}{digits}"
    else:
        whole, frac = digits[: e + 1].ljust(e + 1, "0"), digits[e + 1 :]
        plain = f"{whole}.{frac}" if frac else whole
    if len(plain) <= _PLAIN_MAX:
        return sign + plain
    frac = f".{digits[1:]}" if len(digits) > 1 else ""
    return f"{sign}{digits[0]}{frac}E{'-' if e < 0 else '+'}{abs(e):02d}"


def _to_string(v: object) -> str | ExcelError:
    if isinstance(v, ExcelError):
        return v
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, float):
        return number_text(v)
    if isinstance(v, int):
        return str(v)
    if isinstance(v, str):
        return v
    return str(v)


def _to_bool(v: object) -> bool | ExcelError:
    if isinstance(v, ExcelError):
        return v
    if v is None:
        return False
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, str):
        u = v.upper()
        if u == "TRUE":
            return True
        if u == "FALSE":
            return False
        return ExcelError.VALUE
    return ExcelError.VALUE


def _is_vec(v: object) -> bool:
    # Vec is engine.Vec; we duck-type to avoid a circular import.
    return type(v).__name__ == "Vec" and hasattr(v, "data")


def _vec_data(v: object) -> list[Any]:
    return list(v.data)  # type: ignore[attr-defined]


def _make_vec(data: list[Any], cols: int | None = None) -> Any:
    from ..engine import Vec  # lazy import to break cycle

    return Vec(data, cols=cols)


def _vec_cols(v: object) -> int | None:
    return getattr(v, "cols", None)


def _vec_shape(v: object) -> tuple[int, int]:
    shape = getattr(v, "shape", None)
    return shape if shape is not None else (len(v.data), 1)  # type: ignore[attr-defined]


def _fill_info(v: Any) -> tuple[tuple[int, int], Any] | None:
    """The untrimmed shape of ``v`` and the value of its trimmed positions."""
    full = getattr(v, "full", None)
    return (full, None) if full else getattr(v, "fill_to", None)


def _untrim(v: Any, info: tuple[tuple[int, int], Any]) -> Any:
    """``v`` padded out to its untrimmed shape."""
    (rows, cols), fill = info
    r, c = _vec_shape(v)
    data = _vec_data(v)
    out: list[Any] = []
    for i in range(r):
        out += data[i * c : (i + 1) * c] + [fill] * (cols - c)
    out += [fill] * ((rows - r) * cols)
    return _make_vec(out, cols=cols)


def _with_fill(out: Any, info: tuple[tuple[int, int], Any] | None, fill: Callable[[], Any]) -> Any:
    if info is not None:
        out.fill_to = (info[0], fill())
    return out


def _vec_apply2(op: Callable[[Any, Any], Any], a: Any, b: Any) -> Any:
    if _is_vec(a) and _is_vec(b):
        ad, bd = _vec_data(a), _vec_data(b)
        ca, cb = _vec_cols(a), _vec_cols(b)
        fa, fb = _fill_info(a), _fill_info(b)
        if len(ad) == len(bd) and (not ca or not cb or _vec_shape(a) == _vec_shape(b)):
            out_cols = ca if ca else cb
            out = _make_vec([op(x, y) for x, y in zip(ad, bd, strict=False)], cols=out_cols)
            same = fa is not None and fb is not None and fa[0] == fb[0]
            return _with_fill(out, fa if same else None, lambda: op(fa[1], fb[1]))  # type: ignore[index]
        # A range trimmed past the used extent is blank there: pad it back
        # when that makes the shapes agree, so `(B:B<>"")*ROW(B:B)` lines up.
        if fa is not None and fa[0] == _vec_shape(b):
            return _vec_apply2(op, _untrim(a, fa), b)
        if fb is not None and fb[0] == _vec_shape(a):
            return _vec_apply2(op, a, _untrim(b, fb))
        return _broadcast2(op, ad, _vec_shape(a), bd, _vec_shape(b))
    if _is_vec(a):
        out = _make_vec([op(x, b) for x in _vec_data(a)], cols=_vec_cols(a))
        info = _fill_info(a)
        return _with_fill(out, info, lambda: op(info[1], b))  # type: ignore[index]
    if _is_vec(b):
        out = _make_vec([op(a, y) for y in _vec_data(b)], cols=_vec_cols(b))
        info = _fill_info(b)
        return _with_fill(out, info, lambda: op(a, info[1]))  # type: ignore[index]
    return op(a, b)


def _broadcast2(
    op: Callable[[Any, Any], Any],
    ad: list[Any],
    ash: tuple[int, int],
    bd: list[Any],
    bsh: tuple[int, int],
) -> Any:
    """``op`` over two arrays of different shapes, as `_lift_call` broadcasts:
    a dimension of 1 repeats, and a position past either edge is #N/A."""
    (ra, wa), (rb, wb) = ash, bsh
    n_rows, n_cols = max(ra, rb), max(wa, wb)
    if n_rows * n_cols > MAX_ARRAY_CELLS:  # a column against a row multiplies
        return explain(ExcelError.NUM, f"result over {MAX_ARRAY_CELLS} cells")
    out: list[Any] = []
    for r in range(n_rows):
        for c in range(n_cols):
            ia, ja = (0 if ra == 1 else r), (0 if wa == 1 else c)
            ib, jb = (0 if rb == 1 else r), (0 if wb == 1 else c)
            if ia >= ra or ja >= wa or ib >= rb or jb >= wb:
                out.append(ExcelError.NA)
            else:
                out.append(op(ad[ia * wa + ja], bd[ib * wb + jb]))
    return _make_vec(out, cols=n_cols)


def _vec_apply1(op: Callable[[Any], Any], a: Any) -> Any:
    if _is_vec(a):
        out = _make_vec([op(x) for x in _vec_data(a)], cols=_vec_cols(a))
        info = _fill_info(a)
        return _with_fill(out, info, lambda: op(info[1]))  # type: ignore[index]
    return op(a)


# Operands arithmetic reads as numbers with no conversion: a logical is 1 or 0.
_NUM_TYPES = frozenset({float, int, bool})


def _finite(r: float) -> Any:
    """``r``, or ``#NUM!`` for an overflow: Excel has no infinity."""
    return ExcelError.NUM if math.isinf(r) else r


def _add(a: Any, b: Any) -> Any:
    if type(a) in _NUM_TYPES and type(b) in _NUM_TYPES:
        return _finite(float(a + b))
    err = first_error(a, b)
    if err:
        return err
    na = _to_number(a)
    if isinstance(na, ExcelError):
        return na
    nb = _to_number(b)
    if isinstance(nb, ExcelError):
        return nb
    return _finite(na + nb)


def _sub(a: Any, b: Any) -> Any:
    if type(a) in _NUM_TYPES and type(b) in _NUM_TYPES:
        return _finite(float(a - b))
    err = first_error(a, b)
    if err:
        return err
    na = _to_number(a)
    if isinstance(na, ExcelError):
        return na
    nb = _to_number(b)
    if isinstance(nb, ExcelError):
        return nb
    return _finite(na - nb)


def _mul(a: Any, b: Any) -> Any:
    if type(a) in _NUM_TYPES and type(b) in _NUM_TYPES:
        return _finite(float(a * b))
    err = first_error(a, b)
    if err:
        return err
    na = _to_number(a)
    if isinstance(na, ExcelError):
        return na
    nb = _to_number(b)
    if isinstance(nb, ExcelError):
        return nb
    return _finite(na * nb)


def _div(a: Any, b: Any) -> Any:
    if type(a) in _NUM_TYPES and type(b) in _NUM_TYPES and b != 0:
        return _finite(a / b)
    err = first_error(a, b)
    if err:
        return err
    na = _to_number(a)
    if isinstance(na, ExcelError):
        return na
    nb = _to_number(b)
    if isinstance(nb, ExcelError):
        return nb
    if nb == 0:
        return ExcelError.DIV0
    return _finite(na / nb)


def _pow(a: Any, b: Any) -> Any:
    err = first_error(a, b)
    if err:
        return err
    na = _to_number(a)
    if isinstance(na, ExcelError):
        return na
    nb = _to_number(b)
    if isinstance(nb, ExcelError):
        return nb
    if na == 0 and nb == 0:
        return ExcelError.NUM  # Excel: 0^0 is undefined
    if na == 0 and nb < 0:
        return ExcelError.DIV0
    if na < 0 and nb != int(nb):
        # Excel takes the real root when the exponent is 1/n for an odd n:
        # `(-8)^(1/3)` is -2, `(-8)^(2/3)` #NUM!.
        n = 1 / nb
        if abs(n - round(n)) < 1e-9 and round(n) % 2 == 1:
            return _finite(-((-na) ** nb))
        return ExcelError.NUM
    try:
        r = na**nb
    except (ValueError, OverflowError, ZeroDivisionError):
        return ExcelError.NUM
    if isinstance(r, complex):
        return ExcelError.NUM
    return _finite(r)


def _concat(a: Any, b: Any) -> Any:
    err = first_error(a, b)
    if err:
        return err
    sa = _to_string(a)
    if isinstance(sa, ExcelError):
        return sa
    sb = _to_string(b)
    if isinstance(sb, ExcelError):
        return sb
    return sa + sb


def _empty_as(other: Any) -> Any:
    """The value an empty cell takes when compared against ``other``.

    Excel gives an empty cell the type of the value it is compared against,
    and that type's zero. Returns ``None`` unchanged when ``other`` is not a
    scalar, leaving the type-ranking path below to deal with it.
    """
    if isinstance(other, bool):
        return False
    if isinstance(other, str):
        return ""
    if isinstance(other, (int, float)):
        return 0.0
    return None


_COMPARE_OPS: dict[str, Callable[[Any, Any], bool]] = {
    "=": operator.eq,
    "<>": operator.ne,
    "<": operator.lt,
    ">": operator.gt,
    "<=": operator.le,
    ">=": operator.ge,
}


def sig15(v: float) -> float:
    """``v`` at Excel's 15 significant digits, so ``0.1+0.2`` compares equal to ``0.3``."""
    return float(f"{v:.15g}") if math.isfinite(v) else v


def _compare(op: str, a: Any, b: Any) -> Any:
    ta, tb = type(a), type(b)
    if ta is float and tb is float:
        # Rounding to 15 digits moves a value by under 1e-14 of it, so it can
        # change the answer only for two floats closer than that.
        x, y = a, b
        if abs(a - b) <= 2e-14 * max(abs(a), abs(b)):
            x, y = sig15(a), sig15(b)
        return _COMPARE_OPS[op](x, y)
    if ta is str and tb is str:
        return _COMPARE_OPS[op](a.lower(), b.lower())
    err = first_error(a, b)
    if err:
        return err
    # An empty cell is `None` here, and `None` compares with nothing: ordering
    # two of them raised a TypeError that surfaced as a bare NaN with no error
    # set, and `=A1=0` answered FALSE where Excel answers TRUE. Arithmetic
    # already reads an empty cell as 0 (`_to_number`); this makes comparison
    # agree with it.
    if a is None and b is None:
        a = b = 0.0
    elif a is None:
        a = _empty_as(b)
    elif b is None:
        b = _empty_as(a)
    a_is_num = isinstance(a, (int, float)) and not isinstance(a, bool)
    b_is_num = isinstance(b, (int, float)) and not isinstance(b, bool)
    if a_is_num and b_is_num:
        x, y = sig15(a), sig15(b)
    elif isinstance(a, str) and isinstance(b, str):
        x, y = a.lower(), b.lower()  # Excel compares text case-insensitively
    elif isinstance(a, bool) and isinstance(b, bool):
        x, y = a, b
    else:
        # mixed: rank by type (number < string < bool) approximating Excel
        def rk(v: Any) -> int:
            if isinstance(v, bool):
                return 2
            if isinstance(v, str):
                return 1
            if isinstance(v, (int, float)):
                return 0
            return 3

        ra, rb = rk(a), rk(b)
        if ra != rb:
            x, y = ra, rb
        else:
            x, y = a, b
    if op == "=":
        return x == y
    if op == "<>":
        return x != y
    # Ordering can still meet a pair Python refuses to compare (a Vec against
    # None, say). Report that as #VALUE!, not as an exception that becomes a
    # valueless NaN further up.
    try:
        if op == "<":
            return x < y
        if op == ">":
            return x > y
        if op == "<=":
            return x <= y
        if op == ">=":
            return x >= y
    except TypeError:
        return ExcelError.VALUE
    raise AssertionError(f"unknown compare op {op}")


_BINOP: dict[str, Callable[[Any, Any], Any]] = {
    "+": _add,
    "-": _sub,
    "*": _mul,
    "/": _div,
    "^": _pow,
    "&": _concat,
}


def evaluate(node: Node, env: Env) -> Value:
    # A formula whose result is a bare Reference (e.g. `=OFFSET(A1,1,1)`)
    # materialises to the referenced value(s) for storage/display.
    return _deref(_eval(node, env), env)


def _eval(node: Node, env: Env) -> Value:
    handler = _EVAL.get(type(node))
    if handler is None:
        raise AssertionError(f"unknown node {type(node).__name__}")
    return handler(node, env)


def _picked_arg(node: Call, env: Env) -> Node | None:
    """The argument node `CHOOSE` or `IF` returns, so a reference there stays
    one; None when the choice is an error or out of range."""
    if not node.args:
        return None
    v = _deref(_eval(node.args[0], env), env)
    if node.name.lower() == "if":
        if not 2 <= len(node.args) <= 3:
            return None
        b = _to_bool(v)
        if isinstance(b, ExcelError):
            return None
        i = 1 if b else 2
        return node.args[i] if i < len(node.args) else None
    k = _to_number(v)
    if isinstance(k, ExcelError) or not 1 <= int(k) < len(node.args):
        return None
    return node.args[int(k)]


def _index_reference(node: Call, env: Env) -> Reference | None:
    """`INDEX(range, row, [col])` as the reference Excel gives it, for the
    range operator and the reference-taking functions; None when its first
    argument is not a reference or an index is out of range."""
    if not 2 <= len(node.args) <= 3:
        return None
    base = env.resolve_ref(node.args[0])
    if base is None:
        return None
    nums = []
    for a in node.args[1:]:
        v = _to_number(_deref(_eval(a, env), env)) if not isinstance(a, Missing) else 0.0
        if isinstance(v, ExcelError):
            return None
        nums.append(int(v))
    rows, cols = base.r2 - base.r1 + 1, base.c2 - base.c1 + 1
    r, c = nums[0], nums[1] if len(nums) > 1 else 0
    if len(nums) == 1 and rows == 1 and cols > 1:
        r, c = 1, r  # one row: the index picks a column
    elif len(nums) == 1:
        c = 1 if cols == 1 else 0
    if not (0 <= r <= rows and 0 <= c <= cols):
        return None
    r1, r2 = (base.r1, base.r2) if r == 0 else (base.r1 + r - 1,) * 2
    c1, c2 = (base.c1, base.c2) if c == 0 else (base.c1 + c - 1,) * 2
    return Reference(c1, r1, c2, r2, base.sheet)


def _eval_rangeop(node: RangeOp, env: Env) -> Any:
    """``left:right``: the reference spanning both sides, as Excel's `:`."""
    a, b = env.resolve_ref(node.left), env.resolve_ref(node.right)
    if a is None or b is None:
        return ExcelError.VALUE
    if (a.sheet or "").casefold() != (b.sheet or a.sheet or "").casefold():
        return ExcelError.REF
    return Reference(min(a.c1, b.c1), min(a.r1, b.r1), max(a.c2, b.c2), max(a.r2, b.r2), a.sheet)


def _eval_value(node: Any, env: Env) -> Any:
    return node.value


def _eval_cell(node: CellRef, env: Env) -> Any:
    return env.cell_value(node.col, node.row, node.sheet)


def _eval_array(node: ArrayLit, env: Env) -> Any:
    return _make_vec([v for row in node.rows for v in row], cols=len(node.rows[0]))


# The most cells an array a function builds may hold: `SEQUENCE`, `MAKEARRAY`,
# a column lifted against a row. A range of data is not capped.
MAX_ARRAY_CELLS = 1 << 20

# A range of more cells than this is trimmed to the used extent. Excel's
# `A:A` is 1048576 cells, nearly all blank.
TRIM_CELLS = 1 << 16


def _range_elem(v: Any) -> Any:
    return float(v) if isinstance(v, int) and not isinstance(v, bool) else v


def _read_sparse(
    env: Env,
    sheet: str | None,
    stored: Collection[tuple[int, int]],
    c1: int,
    r1: int,
    c2: int,
    r2: int,
) -> list[Any]:
    """A range's elements, reading only the stored cells; the rest are blank.

    Reads in row-major order, as the dense loop does. Reading a cell can run a
    pending formula whose spill adds cells, so new positions are read until
    none appear.
    """
    w = c2 - c1 + 1
    data: list[Any] = [None] * ((r2 - r1 + 1) * w)
    seen: set[tuple[int, int]] = set()
    while True:
        todo = sorted(
            (
                (r, c)
                for c, r in list(stored)
                if c1 <= c <= c2 and r1 <= r <= r2 and (c, r) not in seen
            )
        )
        if not todo:
            return data
        for r, c in todo:
            seen.add((c, r))
            data[(r - r1) * w + c - c1] = _range_elem(env.get_cell(c, r, sheet))


def _eval_range(node: RangeRef, env: Env) -> Any:
    """Evaluate a range to a ``Vec``. A cell error stays in its element;
    ``_eval_call`` decides whether a function sees it (see
    ``_ARRAY_ERROR_TOLERANT_FUNCS``)."""
    # Normalise B3:A1 -> A1:B3. Matches Excel's range semantics.
    c1, c2 = sorted([node.start.col, node.end.col])
    r1, r2 = sorted([node.start.row, node.end.row])
    sheet = node.start.sheet  # parser guarantees start.sheet == end.sheet
    key = (sheet if sheet is not None else env.current_sheet, c1, r1, c2, r2)
    cached = env._range_cache.get(key)
    if cached is not None:
        return cached
    full = (r2 - r1 + 1, c2 - c1 + 1)
    if full[0] * full[1] > TRIM_CELLS and (ext := env.extent()) is not None:
        # Past the used extent every cell is blank, so leave them out.
        c2, r2 = min(c2, max(c1, ext[0])), min(r2, max(r1, ext[1]))
    area = (r2 - r1 + 1) * (c2 - c1 + 1)
    stored = env.stored_cells(sheet) if env.stored_cells and area > TRIM_CELLS else None
    if stored is not None and len(stored) < area:
        data = _read_sparse(env, sheet, stored, c1, r1, c2, r2)
    else:
        data = []
        for r in range(r1, r2 + 1):
            for c in range(c1, c2 + 1):
                data.append(_range_elem(env.get_cell(c, r, sheet)))
    from ..engine import Vec  # lazy import to break cycle

    result = Vec(data, cols=c2 - c1 + 1)
    result.origin = (key[0], c1, r1)
    if (r2 - r1 + 1, c2 - c1 + 1) != full:
        result.full = full
    env._range_cache[key] = result
    return result


# The functions Excel accepts a 3D reference in. Anywhere else it is #VALUE!.
_3D_FUNCS = frozenset(
    {
        "sum",
        "average",
        "averagea",
        "count",
        "counta",
        "max",
        "maxa",
        "min",
        "mina",
        "product",
        "stdev",
        "stdev.s",
        "stdev.p",
        "stdeva",
        "stdevp",
        "stdevpa",
        "var",
        "var.s",
        "var.p",
        "vara",
        "varp",
        "varpa",
    }
)


def _ref3d_values(node: Ref3D, env: Env) -> Any:
    """The cells of a 3D reference on each sheet it spans, as one ``Vec``."""
    sheets = env.sheet_span(node.first, node.last)
    if sheets is None:
        return ExcelError.REF
    data: list[Any] = []
    for sheet in sheets:
        start = CellRef(node.start.col, node.start.row, False, False, sheet)
        end = CellRef(node.end.col, node.end.row, False, False, sheet)
        data.extend(_eval_range(RangeRef(start, end), env).data)
    from ..engine import Vec

    return Vec(data)


def _eval_ref3d(node: Ref3D, env: Env) -> Any:
    # Reached only outside the argument list of a `_3D_FUNCS` function.
    return ExcelError.VALUE


def _eval_spill(node: SpillRef, env: Env) -> Any:
    a = node.anchor
    return env.get_spill(a.col, a.row, a.sheet)


def _eval_name(node: Name, env: Env) -> Any:
    found, value = env.lookup_local(node.name)
    if found:
        return None if value is OMITTED else value
    target = env.lookup_name(node.name)
    if target is None:
        return ExcelError.NAME
    key = node.name.lower()
    if key in env._names_active:  # `X = X+1` in the Name Manager
        return ExcelError.CIRC
    env._names_active.add(key)
    try:
        return _eval(target, env)
    finally:
        env._names_active.discard(key)


# Functions that see an error argument instead of being short-circuited by it.
# The IS-predicates answer FALSE for an error rather than propagating it, and
# the two type reporters exist to describe one: `ERROR.TYPE(A1)` over a
# `#DIV/0!` is 2, not `#DIV/0!`. `ISEVEN`/`ISODD` are deliberately absent --
# Excel propagates through those.
_ERROR_AWARE_FUNCS = frozenset(
    {
        # COUNT skips an error argument, COUNTA counts it, COUNTBLANK does not.
        "count",
        "counta",
        "countblank",
        "iferror",
        "ifna",
        "iserror",
        "iserr",
        "isna",
        "isblank",
        "islogical",
        "isnumber",
        "istext",
        "isnontext",
        "error.type",
        "type",
        "valuetotext",
        "arraytotext",
        "textbefore",  # an if_not_found error counts only when returned
        "textafter",
        "wraprows",  # a pad_with error pads; WRAPROWS checks its other arguments
        "wrapcols",
    }
)

# Excel's Analysis ToolPak functions refuse a logical argument, even inside an
# array, where the others read TRUE as 1: `ERF(TRUE)` is #VALUE!, `ABS(TRUE)` 1.
# Probed against Excel 16.114. `NETWORKDAYS.INTL` and `XNPV` are exceptions.
_TOOLPAK_FUNCS = frozenset(
    [
        "accrint",
        "accrintm",
        "besseli",
        "besselj",
        "besselk",
        "bessely",
        "bin2dec",
        "bin2hex",
        "bin2oct",
        "complex",
        "convert",
        "coupdaybs",
        "coupdays",
        "coupdaysnc",
        "coupncd",
        "coupnum",
        "couppcd",
        "cumipmt",
        "cumprinc",
        "dec2bin",
        "dec2hex",
        "dec2oct",
        "delta",
        "disc",
        "dollarde",
        "dollarfr",
        "duration",
        "edate",
        "effect",
        "eomonth",
        "erf",
        "erfc",
        "erf.precise",
        "erfc.precise",
        "factdouble",
        "fvschedule",
        "gcd",
        "gestep",
        "hex2bin",
        "hex2dec",
        "hex2oct",
        "imreal",
        "imaginary",
        "imabs",
        "imargument",
        "imconjugate",
        "imsum",
        "imsub",
        "improduct",
        "imdiv",
        "impower",
        "imsqrt",
        "imexp",
        "imln",
        "imlog10",
        "imlog2",
        "imsin",
        "imcos",
        "imtan",
        "imsinh",
        "imcosh",
        "imsec",
        "imcsc",
        "imcot",
        "imsech",
        "imcsch",
        "intrate",
        "iseven",
        "isodd",
        "lcm",
        "mduration",
        "mround",
        "multinomial",
        "networkdays",
        "nominal",
        "oct2bin",
        "oct2dec",
        "oct2hex",
        "oddfprice",
        "oddfyield",
        "oddlprice",
        "oddlyield",
        "price",
        "pricedisc",
        "pricemat",
        "quotient",
        "randbetween",
        "received",
        "seriessum",
        "sqrtpi",
        "tbilleq",
        "tbillprice",
        "tbillyield",
        "weeknum",
        "workday",
        "workday.intl",
        "yearfrac",
        "yield",
        "yielddisc",
        "yieldmat",
    ]
)

# ToolPak functions that take a date first. A first date out of range makes a
# later error, logical or text #NUM!: `WEEKNUM(-1,TRUE)` and `WEEKNUM(-1,1/0)`
# are #NUM!, `WEEKNUM(1,TRUE)` #VALUE!.
_TOOLPAK_DATE_FIRST = frozenset(
    [
        "coupdaybs",
        "coupdays",
        "coupdaysnc",
        "coupncd",
        "coupnum",
        "couppcd",
        "disc",
        "duration",
        "edate",
        "eomonth",
        "intrate",
        "mduration",
        "networkdays",
        "oddfprice",
        "oddfyield",
        "oddlprice",
        "oddlyield",
        "price",
        "pricedisc",
        "pricemat",
        "received",
        "tbilleq",
        "tbillprice",
        "tbillyield",
        "weeknum",
        "workday",
        "workday.intl",
        "yearfrac",
        "yield",
        "yielddisc",
        "yieldmat",
    ]
)
_LAST_SERIAL = 2958465  # 9999-12-31
# Functions that check their basis, by position, before any other argument:
# `YEARFRAC(1/0,200,9)` is #NUM!, `YEARFRAC(-1,200,TRUE)` #VALUE!. COUPDAYS,
# DURATION and the ODD* functions do not.
_TOOLPAK_BASIS_FIRST = {
    "yearfrac": 2,
    "disc": 4,
    "intrate": 4,
    "pricedisc": 4,
    "received": 4,
    "yielddisc": 4,
    "pricemat": 5,
    "yieldmat": 5,
    "price": 6,
    "yield": 6,
}
# Positions where a ToolPak function takes a logical: ACCRINT's calc_method.
_TOOLPAK_LOGICAL_ARGS = {"accrint": (7,)}

# Functions whose array arguments may hold error elements. Every other function
# receives the first error in an array argument instead, so aggregates
# propagate (`=SUM(A1:A3)` over a `#DIV/0!` is `#DIV/0!`). The COUNT family
# ignores error values (COUNTA counts them); lookups and reshapers only touch
# the elements they return. Conditional aggregates propagate an error only from
# a matching row. A scalar error argument still short-circuits.
_ARRAY_ERROR_TOLERANT_FUNCS = frozenset(
    {
        "count",
        "counta",
        "countblank",
        "countif",
        "countifs",
        "sumif",
        "sumifs",
        "averageif",
        "averageifs",
        "maxifs",
        "minifs",
        "vlookup",
        "hlookup",
        "lookup",
        "index",
        "match",
        "xlookup",
        "xmatch",
        "filter",
        "sort",
        "sortby",
        "arraytotext",
        "unique",
        "take",
        "drop",
        "choosecols",
        "chooserows",
        "vstack",
        "hstack",
        "tocol",
        "torow",
        "wraprows",
        "wrapcols",
        "transpose",
        "expand",
        "map",
        "byrow",
        "bycol",
        "reduce",
        "scan",
        # The D-functions skip an error in a row the criteria do not match.
        "daverage",
        "dcount",
        "dcounta",
        "dget",
        "dmax",
        "dmin",
        "dproduct",
        "dstdev",
        "dstdevp",
        "dsum",
        "dvar",
        "dvarp",
    }
)

# Criteria functions. A one-cell range reaches them as a scalar, so an error
# there is a cell value to test, as it is inside a larger range.
_CRITERIA_FUNCS = frozenset(
    {"countif", "countifs", "sumif", "sumifs", "averageif", "averageifs", "maxifs", "minifs"}
)

# Aggregates that coerce a value typed directly as an argument (`SUM("3",TRUE)`
# is 4) but skip the same value read from a cell or range. COUNT skips
# non-numeric text instead of failing on it. AND/OR/XOR are here so a typed
# number counts and other typed text is skipped, as in Excel (`misc-3`,
# `logic-1` in docs/dev/excel-check.md).
_DIRECT_ARG_COERCE_FUNCS = frozenset(
    {
        "sum",
        "small",
        "large",
        "average",
        "min",
        "max",
        "count",
        "product",
        "median",
        "stdev",
        "stdev.s",
        "stdev.p",
        "stdevp",
        "var",
        "var.s",
        "var.p",
        "varp",
        "mode",
        "mode.sngl",
        "geomean",
        "harmean",
        "avedev",
        "devsq",
        "skew",
        "kurt",
        "and",
        "or",
        "xor",
        "maxa",
        "mina",
        "averagea",
        "sumsq",
        "gcd",
        "lcm",
    }
)


_REF_NODES = (CellRef, RangeRef, SpillRef, Ref3D)

# Excel: an omitted argument (`MROUND(,5)`) to these is #N/A, not a blank.
_MISSING_NA_FUNCS = frozenset({"gcd", "lcm", "mround", "erf", "multinomial"})  # `ERF(7,)` is #N/A
# An omitted argument to these takes its default, where a blank cell is 0:
# `DEC2BIN(5,)` and `BASE(0,2,)` have no padding, `WORKDAY.INTL(d,1,)` a
# Saturday-Sunday weekend, `LINEST(y,x,)` an intercept.
_MISSING_DEFAULT_FUNCS = frozenset(
    f"{a}2{b}" for a in ("bin", "oct", "dec", "hex") for b in ("bin", "oct", "dec", "hex") if a != b
) | {
    "base",
    "networkdays.intl",
    "workday.intl",
    "linest",
    "logest",
    "trend",
    "growth",
    "textbefore",
    "textafter",
}
# A range as a logical argument of these is its first cell; an array still lifts.
_FIRST_CELL_FLAG_FUNCS = frozenset({"linest", "logest", "trend", "growth"})


@functools.lru_cache(maxsize=256)
def _param_default(fn: Any, i: int) -> Any:
    """The default of ``fn``'s parameter ``i``; None if it has none."""
    params = [
        p
        for p in inspect.signature(fn).parameters.values()
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
    ]
    if i >= len(params) or params[i].default is inspect.Parameter.empty:
        return None
    return params[i].default


def _coerce_direct_args(name: str, nodes: tuple[Node, ...], env: Env) -> list[Any] | ExcelError:
    """Evaluate aggregate arguments, converting direct scalar values to numbers."""
    out: list[Any] = []
    for node in nodes:
        if isinstance(node, Missing):  # `MAX(,-1)` is 0: an omitted argument is 0
            out.append(ExcelError.NA if name in _MISSING_NA_FUNCS else 0.0)
            continue
        raw = _ref3d_values(node, env) if isinstance(node, Ref3D) else _eval(node, env)
        is_ref = isinstance(raw, Reference) or isinstance(node, _REF_NODES)
        if isinstance(node, Name) and not env.lookup_local(node.name)[0]:
            is_ref = True  # a named range
        v = _deref(raw, env)
        if not is_ref and isinstance(v, ExcelError) and name not in ("count", "counta"):
            return v  # left to right: `MAX(NA(),"abc")` is #N/A, `MAX("abc",NA())` #VALUE!
        if not is_ref and isinstance(v, (bool, str)):
            if name in ("and", "or", "xor") and isinstance(v, str):
                u = v.strip().upper()
                if u in ("TRUE", "FALSE"):
                    out.append(u == "TRUE")
                continue
            n = _to_number(v)
            if isinstance(n, ExcelError) and name != "count":
                return n
            v = v if isinstance(n, ExcelError) else n
        out.append(v)
    return out


# Element-wise lifting: an array passed where a function takes one value
# evaluates the function per element, as Excel does, so `SIN(A1:A3)` and
# `ISNUMBER(A1:A3)` are arrays. A parameter takes one value when its annotation
# names a scalar type, when it is an unannotated C builtin (`math.sin`), or when it
# is `Any` under one of these names in a function without varargs. Varargs
# never lift: they are aggregates.
_SCALAR_ANY_PARAMS = frozenset(
    {
        "a",
        "b",
        "a1",
        "approx",
        "cumulative",
        "inumber",
        "lookup",
        "lookup_value",
        "no_switch",
        "text",
        "value",
        "x",
    }
)
# TYPE reports an array as 64; INDEX and TEXTJOIN define their own array
# arguments; `fsum` takes a sequence.
_NO_LIFT_FUNCS = frozenset({"type", "index", "textjoin", "fsum"})
# Parameters annotated with a number or bool type. Text reaching one converts
# as Excel converts it, and is #VALUE! when it does not: `float("apple")` would
# raise ValueError, which `_call_value` reports as #NUM!, and any non-empty
# text is truthy.
_NUMERIC_ANNOTATIONS = frozenset({"float", "int", "float | None", "int | None"})
# A blank (empty cell or omitted argument) reaching a number parameter reads as
# 0 and a bool one as FALSE, as in Excel. `X | None` keeps it: there None means
# omitted, and the function picks the default.
_BLANK = {"num": 0.0, "bool": False}
_param_cache: dict[Any, tuple[tuple[bool, ...], tuple[str, ...]]] = {}


def _coercion(annotation: str) -> str:
    """How text reaching a parameter converts: "num", "num?" (optional), "bool", or "" (as is)."""
    if annotation in _NUMERIC_ANNOTATIONS:
        return "num?" if annotation.endswith("None") else "num"
    return "bool" if annotation == "bool" else ""


def _param_info(name: str, fn: Any) -> tuple[tuple[bool, ...], tuple[str, ...]]:
    """Per positional parameter of ``fn``: (takes one value, text coercion)."""
    key = (name, fn)
    cached = _param_cache.get(key)
    if cached is not None:
        return cached
    positions: tuple[bool, ...] = ()
    numeric: tuple[str, ...] = ()
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        sig = None
    if sig is not None:
        # An unannotated C builtin is a `math` function, which takes numbers.
        bare = "num" if inspect.isbuiltin(fn) and name not in _NO_LIFT_FUNCS else ""
        numeric = tuple(
            bare if p.annotation is p.empty else _coercion(str(p.annotation).strip("'"))
            for p in sig.parameters.values()
            if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
        )
    if sig is not None and name not in _NO_LIFT_FUNCS and "Vec" not in str(sig.return_annotation):
        # With varargs, an `Any` parameter is the aggregate's first operand.
        varargs = any(p.kind is p.VAR_POSITIONAL for p in sig.parameters.values())
        out = []
        for p in sig.parameters.values():
            if p.kind not in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD):
                break
            ann = p.annotation
            if ann is inspect.Parameter.empty:
                out.append(inspect.isbuiltin(fn))  # `math.sin`, not an unknown host function
                continue
            ann = str(ann).strip("'")
            if "Vec" in ann:
                out.append(False)
            elif ann == "Any":
                out.append(not varargs and p.name in _SCALAR_ANY_PARAMS)
            else:
                out.append(True)
        positions = tuple(out)
    _param_cache[key] = (positions, numeric)
    return positions, numeric


@functools.lru_cache(maxsize=16)
def _first_element(fn: Any) -> Any:
    """``fn``, giving the first element of an array result: Excel's LINEST and
    LOGEST per element of an array ``const`` or ``stats``."""

    @functools.wraps(fn)
    def first(*args: Any) -> Any:
        v = fn(*args)
        return v.data[0] if _is_vec(v) else v

    return first


def _lift_call(name_lower: str, fn: Any, args: list[Any], lifted: list[int], env: Env) -> Any:
    """Call ``fn`` per element over the array arguments at ``lifted``.

    Shapes broadcast as in Excel: a one-row or one-column array repeats along
    that dimension, and a position past a smaller array's edge is #N/A.
    """
    args = list(args)
    infos = {i: _fill_info(args[i]) for i in lifted}
    shapes = {i: _vec_shape(args[i]) for i in lifted}
    for i in lifted:  # a trimmed array beside a full-height one: pad it back
        info = infos[i]
        if (
            info is not None
            and info[0] != shapes[i]
            and any(shapes[j] == info[0] for j in lifted if j != i)
        ):
            args[i] = _untrim(args[i], info)
            shapes[i], infos[i] = info[0], None
    datas = {i: _vec_data(args[i]) for i in lifted}
    n_rows = max(r for r, _ in shapes.values())
    n_cols = max(c for _, c in shapes.values())
    if n_rows * n_cols > MAX_ARRAY_CELLS:  # a column against a row multiplies
        return explain(ExcelError.NUM, f"result over {MAX_ARRAY_CELLS} cells")
    out: list[Any] = []
    for r in range(n_rows):
        for c in range(n_cols):
            env.tick()
            call = list(args)
            for i in lifted:
                rows, cols = shapes[i]
                rr = 0 if rows == 1 else r
                cc = 0 if cols == 1 else c
                call[i] = datas[i][rr * cols + cc] if rr < rows and cc < cols else ExcelError.NA
            v = _call_value(name_lower, fn, call)
            out.append(ExcelError.CALC if _is_vec(v) else v)  # no nested arrays
    result = _make_vec(out, cols=n_cols)
    full = {info[0] for info in infos.values() if info is not None}
    if len(full) == 1 and all(infos[i] is not None for i in lifted):
        # Every array was trimmed alike: `ISBLANK(B:B)` is TRUE on the trimmed rows.
        call = list(args)
        for i in lifted:
            call[i] = infos[i][1]  # type: ignore[index]
        v = _call_value(name_lower, fn, call)
        result.fill_to = (full.pop(), ExcelError.CALC if _is_vec(v) else v)
    return result


# Functions that receive raw AST nodes (CellRef/RangeRef/...) plus the
# Env, instead of evaluated values. Used for functions whose semantics
# depend on the *reference* rather than the cell's value -- ROW(A5),
# COLUMN(A5), ROWS(A1:B10), COLUMNS(A1:B10).
# Conditional functions evaluate only the arguments their result depends on.
# `=IF(A1=0, "n/a", B1/A1)` is the standard guard against dividing by zero;
# evaluating both branches made it report the very error it exists to prevent,
# because the eager path materialised every argument and then propagated the
# first error it found.
#
# Dependency extraction still walks every branch (see `deps.py`), so a cell
# read only by the branch not taken stays a dependency. That is deliberate:
# the condition can change, and a graph whose shape depended on the current
# values could not be topologically ordered before evaluating it. A
# self-reference in an untaken branch is therefore still circular.
LAZY_FUNCS = frozenset({"if", "ifs", "switch", "iferror", "ifna", "choose"})


def _switch_equal(a: Any, b: Any) -> bool:
    """SWITCH's comparison, stricter than `=`: a blank is 0, never "" or
    FALSE, and a number never matches a logical. Text ignores case."""
    a, b = (0.0 if v is None else v for v in (a, b))
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, str) or isinstance(b, str):
        return isinstance(a, str) and isinstance(b, str) and a.casefold() == b.casefold()
    return _compare("=", a, b) is True


def _switch_match(subject: Any, match: Any) -> bool | ExcelError:
    err = first_error(subject, match)
    return err if err else _switch_equal(subject, match)


def _eval_lazy(name: str, node: Call, env: Env) -> Any:
    """Evaluate a conditional function, materialising only the arguments that
    determine its result. Argument-count errors mirror what the eager path
    produced by way of a TypeError from the underlying function."""
    args = node.args

    def val(i: int) -> Any:
        return _deref(_eval(args[i], env), env)

    if name == "if":
        if not 2 <= len(args) <= 3:
            return ExcelError.VALUE
        # An omitted false branch is FALSE; an empty one (`IF(c,1,)`) is 0.
        return _choose(val(0), lambda: val(1), lambda: val(2) if len(args) == 3 else False)

    if name == "ifs":
        if not args or len(args) % 2 != 0:
            return ExcelError.NA

        def ifs_from(i: int) -> Any:
            if i == len(args):
                return ExcelError.NA
            return _choose(val(i), lambda: val(i + 1), lambda: ifs_from(i + 2))

        return ifs_from(0)

    if name == "switch":
        if not args:
            return ExcelError.VALUE
        subject = val(0)
        if isinstance(subject, ExcelError):
            return subject

        def case(i: int) -> Any:
            if i >= len(args) - 1:  # a trailing unpaired argument is the default
                return val(i) if i == len(args) - 1 else ExcelError.NA
            match = val(i)
            if _is_vec(subject) or _is_vec(match):
                hit = _map_arrays(_switch_match, [subject, match])
                return _choose(hit, lambda: val(i + 1), lambda: case(i + 2))
            hit = _switch_match(subject, match)
            if isinstance(hit, ExcelError):
                return hit
            return val(i + 1) if hit else case(i + 2)

        return case(1)

    if name == "iferror":
        if len(args) != 2:
            return ExcelError.VALUE

        def is_error(x: Any) -> bool:
            return isinstance(x, ExcelError) or (
                isinstance(x, float) and (math.isnan(x) or math.isinf(x))
            )

        return _replace_where(val(0), is_error, lambda: val(1), _scalar_context(env))

    if name == "ifna":
        if len(args) != 2:
            return ExcelError.VALUE
        return _replace_where(
            val(0), lambda x: x is ExcelError.NA, lambda: val(1), _scalar_context(env)
        )

    if name == "choose":
        if len(args) < 2:
            return ExcelError.VALUE
        n = len(args) - 1

        def position(x: Any) -> int | ExcelError:
            k = _to_number(x)
            if isinstance(k, ExcelError):
                return k
            return int(k) if 1 <= int(k) <= n else ExcelError.VALUE

        index = val(0)
        if _scalar_context(env):
            index = _intersect(index, env)
        if _is_vec(index):  # `CHOOSE({1,2},B1:B9,A1:A9)` sets two columns side by side

            def pick(x: Any, *choices: Any) -> Any:
                k = position(x)
                return k if isinstance(k, ExcelError) else choices[k - 1]

            return _map_arrays(pick, [index, *(val(i) for i in range(1, n + 1))])
        at = position(index)
        return at if isinstance(at, ExcelError) else val(at)

    raise AssertionError(f"unhandled lazy function {name}")


def _map_arrays(op: Callable[..., Any], vals: list[Any]) -> Any:
    """``op`` per element over ``vals``, at least one of them an array.

    Shapes broadcast as in `_broadcast2`. A position trimmed from an array (see
    `_fill_info`) holds its fill value, not #N/A.
    """
    full: list[tuple[int, int]] = []  # untrimmed shapes
    fills: list[Any] = []
    shapes: list[tuple[int, int]] = []
    lens = {len(v.data): _vec_shape(v) for v in vals if _is_vec(v) and _vec_cols(v)}
    for v in vals:
        if not _is_vec(v):
            full.append((1, 1))
            fills.append(None)
            shapes.append((1, 1))
            continue
        # An array without columns takes the shape of a peer as long, as in `_vec_apply2`.
        shape = _vec_shape(v) if _vec_cols(v) else lens.get(len(v.data), _vec_shape(v))
        info = _fill_info(v)
        shapes.append(shape)
        full.append(info[0] if info is not None else shape)
        fills.append(info[1] if info is not None else ExcelError.NA)
    rows, cols = max(h for h, _ in shapes), max(w for _, w in shapes)
    if rows * cols > MAX_ARRAY_CELLS:  # a column against a row multiplies
        return explain(ExcelError.NUM, f"result over {MAX_ARRAY_CELLS} cells")

    spread: list[Iterable[Any]] = []
    for v, (h, w), (fh, fw), fill in zip(vals, shapes, full, fills, strict=True):
        if not _is_vec(v):
            spread.append(itertools.repeat(v))
            continue
        data = v.data
        if (h, w) != (rows, cols):
            data = [
                data[i * w + j]
                if i < h and j < w
                else (fill if i < fh and j < fw else ExcelError.NA)
                for i in ((0 if fh == 1 else y) for y in range(rows))
                for j in ((0 if fw == 1 else x) for x in range(cols))
            ]
        spread.append(data)
    has_cols = any(_is_vec(v) and _vec_cols(v) for v in vals)
    out = _make_vec(list(map(op, *spread)), cols=cols if has_cols else None)

    size = (max(h for h, _ in full), max(w for _, w in full))
    if size != (rows, cols):
        tails = [
            _tail(v, f, fill, (rows, cols), size) if _is_vec(v) else v
            for v, f, fill in zip(vals, full, fills, strict=True)
        ]
        if not any(t is _NO_TAIL for t in tails):
            out.fill_to = (size, op(*tails))
    return out


_NO_TAIL = object()


def _tail(
    v: Any, full: tuple[int, int], fill: Any, shape: tuple[int, int], size: tuple[int, int]
) -> Any:
    """The one value array ``v`` holds at every position of ``size`` outside
    ``shape``; `_NO_TAIL` if there is no single one."""
    if full == (1, 1):
        return v.data[0] if v.data else fill
    if full == size:
        return fill
    for a, b in ((0, 1), (1, 0)):
        if shape[b] == size[b]:  # only axis ``a`` is trimmed
            if full[a] == size[a] and full[b] == 1:
                return fill
            if 1 < full[a] <= shape[a]:
                return ExcelError.NA
    return _NO_TAIL


def _choose(cond: Any, then: Callable[[], Any], other: Callable[[], Any]) -> Any:
    """IF semantics: a scalar condition evaluates one branch; an array
    condition evaluates both and picks per element."""
    if not _is_vec(cond):
        b = _to_bool(cond)
        if isinstance(b, ExcelError):
            return b
        return then() if b else other()

    def pick(c: Any, t: Any, f: Any) -> Any:
        b = _to_bool(c)
        return b if isinstance(b, ExcelError) else t if b else f

    return _map_arrays(pick, [cond, then(), other()])


def _pad_to_peers(vals: list[Any]) -> list[Any]:
    """``vals`` with each trimmed array padded to the full size of another
    one, as `B:B*2` beside `ROW(B:B)`."""
    shapes = {_vec_shape(v) for v in vals if _is_vec(v)}
    out = []
    for v in vals:
        info = _fill_info(v) if _is_vec(v) else None
        padded = info is not None and info[0] in shapes and info[0] != _vec_shape(v)
        out.append(_untrim(v, info) if padded else v)  # type: ignore[arg-type]
    return out


def _replace_where(
    v: Any, test: Callable[[Any], bool], fallback: Callable[[], Any], legacy: bool = False
) -> Any:
    """IFERROR/IFNA: ``fallback()`` where ``test`` holds, per element for an array."""
    if not _is_vec(v):
        return fallback() if test(v) else v
    info = _fill_info(v)
    hit = any(test(x) for x in v.data) or (info is not None and test(info[1]))
    if legacy and not hit:
        return v  # still a range, for implicit intersection
    fb = fallback()
    if not hit and not _is_vec(fb):
        return v
    return _map_arrays(lambda x, f: f if test(x) else x, [v, fb])


RAW_ARG_FUNCS = frozenset(
    {
        "row",
        "column",
        "rows",
        "columns",
        "isref",
        "isformula",
        "offset",
        "indirect",
        "sheet",
        "sheets",
        "subtotal",
        "aggregate",
        "cell",
        "single",
        "trimrange",
        "_tro_leading",
        "_tro_trailing",
        "_tro_all",
        "isomitted",
        "anchorarray",
        "formulatext",
        "areas",
    }
)


def _eval_let(node: Call, env: Env) -> Any:
    """Evaluate LET(name1, value1, [name2, value2, ...], calculation).

    Binding forms cannot go through the eager call-by-value dispatch:
    the odd arguments are identifiers being *declared*, and the final
    calculation reads them. So LET is handled here, binding each value
    into a pushed scope (later pairs may reference earlier ones) before
    evaluating the calculation. A blank cell used as a value binds 0.0,
    matching how ranges materialise elsewhere.
    """
    args = node.args
    # Valid shape: an odd count >= 3 (>=1 name/value pair plus the final
    # calculation). Anything else is a #VALUE! in Excel.
    if len(args) < 3 or len(args) % 2 == 0:
        return ExcelError.VALUE
    scope = env.push_scope()
    try:
        for i in range(0, len(args) - 1, 2):
            name_node = args[i]
            if not isinstance(name_node, Name):
                return ExcelError.VALUE
            # A reference binds as one, so `ISREF(x)` and `ROW(x)` see it.
            value = env.ref_or_value(args[i + 1])
            if value is None:
                value = 0.0
            scope[name_node.name.lower()] = value
        return _eval(args[-1], env)
    finally:
        env.pop_scope()


def _make_lambda(node: Call, env: Env) -> Any:
    """Build a LambdaValue from LAMBDA(param1, ..., paramN, calculation).

    Every argument but the last is a parameter *name* being declared;
    the last is the body. Zero parameters is legal (a thunk). The
    current local scopes are snapshotted so the lambda closes over any
    enclosing LET bindings.
    """
    args = node.args
    if len(args) < 1:
        return ExcelError.VALUE
    params = args[:-1]
    body = args[-1]
    names: list[str] = []
    for p in params:
        if not isinstance(p, Name):
            return ExcelError.VALUE
        names.append(p.name.lower())
    captured = [dict(s) for s in env._local_scopes]
    return LambdaValue(tuple(names), body, env, captured)


def _apply_named(fn: Any, node: Call | Apply, env: Env) -> Any:
    """Evaluate the arguments of a call/apply and invoke a LambdaValue.

    Errors in arguments are passed through to the body rather than
    short-circuited, so a lambda wrapping IFERROR can still see them.
    """
    # An empty argument slot, `f(1,)`, is omitted as much as a missing one.
    # A reference argument stays a reference, as in Excel: `LAMBDA(x, ISREF(x))(A1)`.
    args = [OMITTED if isinstance(a, Missing) else env.ref_or_value(a) for a in node.args]
    return fn(*args)


def _eval_apply(node: Apply, env: Env) -> Any:
    fn = _eval(node.func, env)
    if isinstance(fn, ExcelError):
        return fn
    if not isinstance(fn, LambdaValue):
        return ExcelError.VALUE
    return _apply_named(fn, node, env)


def _eval_call(node: Call, env: Env) -> Any:
    env.tick()
    name_lower = node.name.lower()
    if name_lower == "let":
        return _eval_let(node, env)
    if name_lower == "lambda":
        return _make_lambda(node, env)
    # A LET-bound name used as a function: apply it if it is a lambda.
    found, local = env.lookup_local(node.name)
    if found:
        if isinstance(local, LambdaValue):
            return _apply_named(local, node, env)
        return ExcelError.VALUE
    # A named-range/Name-Manager lambda (`=LAMBDA(...)`), resolved
    # dynamically each call so a self-referential named lambda recurses.
    # Restricted to syntactic LAMBDA definitions so ordinary named ranges
    # (cell references) are not evaluated here for their side effects.
    named = env.lookup_name(node.name)
    if isinstance(named, Call) and named.name.lower() == "lambda":
        target = _eval(named, env)
        if isinstance(target, LambdaValue):
            return _apply_named(target, node, env)
    fn = env.lookup_func(node.name)
    if fn is None:
        return ExcelError.NAME
    if name_lower in LAZY_FUNCS:
        try:
            return _eval_lazy(name_lower, node, env)
        except ZeroDivisionError:
            return ExcelError.DIV0
        except (ValueError, OverflowError, ArithmeticError):
            return ExcelError.NUM
        except (TypeError, AttributeError):
            return ExcelError.VALUE
    if name_lower in RAW_ARG_FUNCS:
        array_arg = env.legacy and name_lower in LEGACY_ARRAY_FUNCS
        env.array_depth += array_arg
        try:
            return fn(env, *node.args)
        except ZeroDivisionError:
            return ExcelError.DIV0
        except (ValueError, OverflowError, ArithmeticError):
            return ExcelError.NUM
        except (TypeError, AttributeError):
            return ExcelError.VALUE
        finally:
            env.array_depth -= array_arg
    if name_lower in ("sumif", "averageif"):
        node = resize_sum_range(node)
    if env.legacy and name_lower in LEGACY_ARRAY_FUNCS:
        env.array_depth += 1
        try:
            return _eval_value_call(name_lower, fn, node, env)
        finally:
            env.array_depth -= 1
    return _eval_value_call(name_lower, fn, node, env)


def _eval_value_call(name_lower: str, fn: Any, node: Call, env: Env) -> Any:
    if name_lower in _CRITERIA_FUNCS:
        # A deleted range (`Data!#REF!`) is the error; an error in a cell of
        # a range, or as a criterion, is a value to match.
        for i in _criteria_range_positions(name_lower, len(node.args)):
            if isinstance(node.args[i], ErrorLit):
                return _eval(node.args[i], env)
    has_3d = any(isinstance(a, Ref3D) for a in node.args)
    if has_3d and name_lower not in _3D_FUNCS:
        return ExcelError.VALUE
    # Normal (value) functions receive materialised values: any Reference
    # argument (from a nested OFFSET) is dereferenced before the call.
    if name_lower in _DIRECT_ARG_COERCE_FUNCS:
        coerced = _coerce_direct_args(name_lower, node.args, env)
        if isinstance(coerced, ExcelError):
            return coerced
        args = coerced
    elif has_3d:
        args = [
            _ref3d_values(a, env) if isinstance(a, Ref3D) else _deref(_eval(a, env), env)
            for a in node.args
        ]
    elif name_lower in _MISSING_DEFAULT_FUNCS:
        args = [
            _param_default(fn, i) if isinstance(a, Missing) else _deref(_eval(a, env), env)
            for i, a in enumerate(node.args)
        ]
    elif name_lower in _MISSING_NA_FUNCS:
        args = [
            ExcelError.NA if isinstance(a, Missing) else _deref(_eval(a, env), env)
            for a in node.args
        ]
    else:
        args = [_deref(_eval(a, env), env) for a in node.args]
    positions, kinds = _param_info(name_lower, fn)
    if name_lower in _FIRST_CELL_FLAG_FUNCS:
        for i, kind in enumerate(kinds[: len(args)]):
            if kind == "bool" and _is_vec(args[i]) and isinstance(node.args[i], _REF_NODES):
                args[i] = args[i].data[0] if args[i].data else None
        flags = [i for i, a in enumerate(args) if kinds[i : i + 1] == ("bool",) and _is_vec(a)]
        if flags and name_lower in ("linest", "logest"):
            return _lift_call(name_lower, _first_element(fn), args, flags, env)
    if _scalar_context(env):
        args = [
            _intersect(a, env)
            if (i < len(positions) and positions[i]) or name_lower in _SCALAR_VARARGS
            else a
            for i, a in enumerate(args)
        ]
    lifted = [i for i, a in enumerate(args[: len(positions)]) if positions[i] and _is_vec(a)]
    if name_lower in _CRITERIA_FUNCS and name_lower.endswith("s"):
        # `*IFS` take their criteria as varargs, which carry no annotation;
        # an array criterion gives one result per element, as in `COUNTIF`.
        ranges = set(_criteria_range_positions(name_lower, len(args)))
        lifted = [i for i, a in enumerate(args) if i not in ranges and _is_vec(a)]
    resolved = _resolve_tails(name_lower, args, set(lifted), env)
    if isinstance(resolved, _TailResult):
        return resolved.value
    if isinstance(resolved, ExcelError):
        return resolved
    args = resolved
    if lifted:
        return _lift_call(name_lower, fn, args, lifted, env)
    return _call_value(name_lower, fn, args)


# Functions that skip a logical, text or blank inside an array, so only a number
# in a trimmed tail counts (docs/dev/whole-column-tails.md).
_SKIP_NON_NUMBERS = frozenset(
    {
        "sum",
        "sumsq",
        "product",
        "average",
        "count",
        "median",
        "large",
        "small",
        "stdev",
        "stdev.s",
        "stdev.p",
        "stdevp",
        "var",
        "var.s",
        "var.p",
        "varp",
        "geomean",
        "harmean",
        "avedev",
        "devsq",
        "skew",
        "kurt",
        "mode",
        "mode.sngl",
        "skew.p",
    }
)
# The value a number in the tail may hold without changing the result.
_NEUTRAL_NUMBER = {"sum": 0.0, "sumsq": 0.0, "product": 1.0}
# One copy of the tail value gives the same result as a million.
_IDEMPOTENT = frozenset({"max", "min", "maxa", "mina", "and", "or"})


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _tail_neutral(name: str, fills: list[Any], args: list[Any]) -> bool:
    """Whether the trimmed rows, holding ``fills``, leave ``name``'s result as it is."""
    if name in _SKIP_NON_NUMBERS:  # an error propagates; only COUNT skips it
        return all(
            (not _is_number(f) and (name == "count" or not isinstance(f, ExcelError)))
            or f == _NEUTRAL_NUMBER.get(name)
            for f in fills
        )
    if name == "sumproduct":  # a non-number multiplies as 0; an error propagates
        tails = [(_fill_info(a) or (None, 1.0))[1] for a in args if _is_vec(a)]
        if any(isinstance(f, ExcelError) for f in tails):
            return False
        return any(not _is_number(f) or f == 0 for f in tails)
    if name == "filter" and len(args) > 1:  # trimmed rows the filter drops
        info = _fill_info(args[1])
        return info is not None and (info[1] is None or info[1] is False or info[1] == 0)
    if name in ("counta", "averagea"):
        return all(f is None for f in fills)
    if name == "concat" or (name == "textjoin" and len(args) > 2):
        empty = all(f is None or f == "" for f in fills)
        return empty and (name == "concat" or args[0] == "" or args[1] is True or args[1] == 1)
    if name in _EXACT_LOOKUPS and len(args) > 1:
        return _tail_cannot_match(name, args)
    return False


# Lookup functions, and the position and default of their match mode.
_EXACT_LOOKUPS = {"match": (2, 1), "xmatch": (2, 0), "xlookup": (4, 0)}


def _tail_cannot_match(name: str, args: list[Any]) -> bool:
    """Whether an exact lookup cannot find its value in the trimmed rows of
    its lookup array, so those rows cannot change the result."""
    info = _fill_info(args[1])
    if info is None or info[1] is None:  # a range's blank rows: the lookup reads those
        return True
    pos, default = _EXACT_LOOKUPS[name]
    mode = args[pos] if len(args) > pos and args[pos] is not None else default
    search = 5 if name == "xlookup" else 3  # binary search walks the tail too
    if mode != 0 or (len(args) > search and args[search] not in (None, 1, -1)):
        return False
    x, f = args[0], info[1]
    if _is_vec(x):
        return False
    if isinstance(x, str) and isinstance(f, str):
        return x.lower() != f.lower() and not (name == "match" and any(ch in x for ch in "*?~"))
    if _is_number(x) and _is_number(f):
        return bool(x != f)
    return type(x) is not type(f) or bool(x != f)


@dataclass(frozen=True)
class _TailResult:
    value: Any


# Functions that pair their arrays row by row: `SUMPRODUCT(--(B:B<>""),ROW(B:B))`.
_ROW_ALIGNED = frozenset({"sumproduct", "filter", "match", "xmatch", "xlookup"})


def _cut_to_used(args: list[Any], lifted: set[int]) -> list[Any]:
    """``args`` with each full-size array cut to the used rows of a trimmed
    one of that full size. Only for a call whose trimmed rows cannot matter."""
    used = {
        info[0]: _vec_shape(a)
        for i, a in enumerate(args)
        if i not in lifted and _is_vec(a) and (info := _fill_info(a)) is not None
    }
    out = list(args)
    for i, a in enumerate(args):
        if i in lifted or not _is_vec(a) or _fill_info(a) is not None:
            continue
        shape = used.get(_vec_shape(a))
        if shape is not None and shape != _vec_shape(a):
            (rows, cols), width = shape, _vec_shape(a)[1]
            data = _vec_data(a)
            cut = [x for r in range(rows) for x in data[r * width : r * width + cols]]
            out[i] = _make_vec(cut, cols=cols)
    return out


# Longest text Excel holds in a cell.
MAX_TEXT = 32767


def _joined_tail(name: str, args: list[Any], lifted: set[int]) -> ExcelError | None:
    """CONCAT or TEXTJOIN's error from its trimmed rows: the first error they
    hold, or #CALC! when they add more than ``MAX_TEXT`` characters."""
    parts = args if name == "concat" else args[2:]
    keeps_empty = (
        name == "textjoin"
        and len(args) > 2
        and not _is_vec(args[1])
        and args[1] in (False, 0)
        and args[0] != ""
    )
    added = 0
    for i, a in enumerate(parts, start=len(args) - len(parts)):
        info = _fill_info(a) if i not in lifted and _is_vec(a) else None
        if info is None:
            continue
        (rows, cols), f = info
        if isinstance(f, ExcelError):
            return f
        if keeps_empty or not _is_blankish(f):  # each row adds a character or more
            added += rows * cols - len(_vec_data(a))
    return explain(ExcelError.CALC, "text over 32767 characters") if added > MAX_TEXT else None


def _is_blankish(v: Any) -> bool:
    return v is None or (isinstance(v, str) and v == "")


def _resolve_tails(
    name: str, args: list[Any], lifted: set[int], env: Env
) -> list[Any] | ExcelError | _TailResult:
    """``args`` with each computed array's trimmed rows accounted for.

    Returns the args to call ``name`` with, the call's value computed here
    (``_TailResult``), or an error. See docs/dev/whole-column-tails.md.
    """
    if name in ("concat", "textjoin"):
        joined = _joined_tail(name, args, lifted)
        if joined is not None:
            return joined
    computed = [
        i
        for i, a in enumerate(args)
        if i not in lifted and _is_vec(a) and getattr(a, "fill_to", None) is not None
    ]
    if not computed:  # a range's blank rows, which only a lookup for a blank finds
        if name not in _ROW_ALIGNED:
            return args
        if name in _EXACT_LOOKUPS and args and _is_blankish(args[0]):
            kept = [i for i in range(len(args)) if i not in lifted]
            padded = _pad_to_peers([args[i] for i in kept])
            return [padded[kept.index(i)] if i in kept else a for i, a in enumerate(args)]
        return _cut_to_used(args, lifted)
    fills = [args[i].fill_to[1] for i in computed]
    if _tail_neutral(name, fills, args):
        return _cut_to_used(args, lifted) if name in _ROW_ALIGNED else args
    out = list(args)
    if name in _IDEMPOTENT:
        for i in computed:
            out[i] = _make_vec([*_vec_data(args[i]), args[i].fill_to[1]])
        return out
    if not lifted and name in _TAIL_COUNTED:
        value = _tail_counted(name, args, computed, env)
        if value is not _NO_SHORTCUT:
            return _TailResult(value)
    infos = {
        i: info
        for i, a in enumerate(args)
        if i not in lifted and _is_vec(a) and (info := _fill_info(a)) is not None
    }
    # Past one column, padding costs too much: read the used rows only.
    if any(rows * cols > MAX_ARRAY_CELLS for (rows, cols), _ in infos.values()):
        return args
    for i, info in infos.items():
        out[i] = _untrim(args[i], info)
    return out


_TAIL_COUNTED = _SKIP_NON_NUMBERS | {"counta", "averagea", "sumproduct"}
# These need each value's distance from the mean, or its rank.
_TAIL_WEIGHED = frozenset({"median", "mode", "mode.sngl", "avedev", "skew", "skew.p", "kurt"})
_NO_SHORTCUT = object()


def _tail_counted(name: str, args: list[Any], computed: list[int], env: Env) -> Any:
    """``name`` over ``args``, each trimmed tail counted, not padded; or ``_NO_SHORTCUT``."""
    if name in ("sumproduct", "averagea"):
        return _tail_counted_a(name, args, computed, env)
    base = list(args)
    tails: dict[int, tuple[float, int]] = {}
    for i in computed:
        (rows, cols), f = args[i].fill_to
        n = rows * cols - len(_vec_data(args[i]))
        if name == "counta" and f is not None:
            tails[i] = (1.0, n)
        elif name != "counta" and _is_number(f):
            tails[i] = (float(f), n)
        elif name != "counta":  # skipped, or an error that one copy carries
            base[i] = _make_vec([*_vec_data(args[i]), f])
    groups = list(tails.values())

    def call(fname: str, argv: list[Any] = base) -> Any:
        fn = env.lookup_func(fname)
        if fn is None:
            raise LookupError(fname)
        return _call_value(fname, fn, argv)

    def with_copies(k: int) -> Any:
        extra = _make_vec([f for f, n in groups for _ in range(min(n, k))])
        if name in ("large", "small"):
            return call(name, [_make_vec([*_vec_data(base[0]), *extra.data]), *base[1:]])
        return call(name, [*base, extra])

    try:
        if not groups:
            return call(name)
        if name in ("count", "counta"):  # these skip errors, so need no SUM check
            return call(name) + sum(n for _, n in groups)
        total = call("sum")
        if isinstance(total, ExcelError):
            return total
        count = call("count")
        size = count + sum(n for _, n in groups)
        if name == "sum":
            return total + sum(f * n for f, n in groups)
        if name == "sumsq":
            return call("sumsq") + sum(f * f * n for f, n in groups)
        if name == "average":
            return (total + sum(f * n for f, n in groups)) / size
        if name == "product":
            p = call("product") if count else 1.0
            for f, n in groups:
                p *= math.pow(f, n)
            return p if math.isfinite(p) else ExcelError.NUM
        if name in ("geomean", "harmean"):
            if any(f <= 0 for f, _ in groups):
                return ExcelError.NUM
            part = call(name) if count else 1.0
            if isinstance(part, ExcelError):
                return part
            if name == "geomean":
                logs = count * math.log(part) + sum(n * math.log(f) for f, n in groups)
                return math.exp(logs / size)
            return size / (count / part + sum(n / f for f, n in groups))
        if name in ("large", "small"):
            k = _to_number(args[1]) if len(args) == 2 else None
            if computed != [0] or not isinstance(k, float):
                return _NO_SHORTCUT
            return with_copies(max(1, math.ceil(k)))
        if name in _TAIL_WEIGHED:
            pairs: list[tuple[float, int]] = []
            for i, a in enumerate(base):
                values = _vec_data(a) if _is_vec(a) else [a]
                pairs += [(float(x), 1) for x in values if _is_number(x) and x == x]
                if i in tails:
                    pairs.append(tails[i])
            return _weighted_stat(name, pairs)
        # DEVSQ and the variances: merge each group's mean and squared deviations.
        mean = call("average") if count else 0.0
        dev = call("devsq") if count else 0.0
        for f, n in groups:
            delta, merged = f - mean, count + n
            mean += delta * n / merged
            dev += delta * delta * count * n / merged
            count = merged
    except LookupError:
        return _NO_SHORTCUT
    except OverflowError:
        return ExcelError.NUM
    if name == "devsq":
        return dev
    sample = name in ("var", "var.s", "stdev", "stdev.s")
    if sample and count < 2:
        return ExcelError.DIV0
    var = dev / (count - 1 if sample else count)
    return math.sqrt(var) if name.startswith("stdev") else var


def _tail_counted_a(name: str, args: list[Any], computed: list[int], env: Env) -> Any:
    """SUMPRODUCT or AVERAGEA with the trimmed tails counted, or ``_NO_SHORTCUT``."""
    fn = env.lookup_func(name)
    if fn is None:
        return _NO_SHORTCUT
    if name == "sumproduct":
        vecs = [a for a in args if _is_vec(a)]
        infos = [info for a in vecs if (info := _fill_info(a)) is not None]
        shapes = {info[0] for info in infos}
        if len(infos) != len(vecs) or len(shapes) != 1 or len({_vec_shape(a) for a in vecs}) != 1:
            return _NO_SHORTCUT
        rows, cols = shapes.pop()
        term = float(rows * cols - len(_vec_data(vecs[0])))
        for _, f in infos:
            if isinstance(f, ExcelError):
                return f
            term *= float(f) if _is_number(f) else 0.0
        part = _call_value(name, fn, args)
        return part if isinstance(part, ExcelError) else part + term
    base, total, n_tail = list(args), 0.0, 0
    for i in computed:
        (rows, cols), f = args[i].fill_to
        if isinstance(f, ExcelError):
            return f
        if f is not None:
            n = rows * cols - len(_vec_data(args[i]))
            total += n * (float(f) if _is_number(f) or isinstance(f, bool) else 0.0)
            n_tail += n
    count_fn = env.lookup_func("counta")
    if count_fn is None:
        return _NO_SHORTCUT
    count = _call_value("counta", count_fn, base)
    part = _call_value(name, fn, base) if count else 0.0
    if isinstance(part, ExcelError):
        return part
    size = count + n_tail
    return (part * count + total) / size if size else ExcelError.DIV0


def _weighted_stat(name: str, pairs: list[tuple[float, int]]) -> Any:
    """MEDIAN, MODE, AVEDEV, SKEW, SKEW.P or KURT of ``pairs``, each a value
    and its count, in the order the values occur."""
    size = sum(w for _, w in pairs)
    if name in ("mode", "mode.sngl"):
        counts: dict[float, int] = {}
        first: dict[float, int] = {}
        for i, (x, w) in enumerate(pairs):
            counts[x] = counts.get(x, 0) + w
            first.setdefault(x, i)
        if not counts or max(counts.values()) == 1:
            return ExcelError.NA
        return max(counts, key=lambda x: (counts[x], -first[x]))
    if size == 0:
        return ExcelError.NUM if name in ("median", "avedev") else ExcelError.DIV0
    if name == "median":
        ranked = sorted(pairs)

        def at(k: int) -> float:
            seen = 0
            for x, w in ranked:
                seen += w
                if seen > k:
                    return x
            raise AssertionError(k)

        mid = size // 2
        return (at(mid - 1) + at(mid)) / 2 if size % 2 == 0 else at(mid)
    mean = sum(x * w for x, w in pairs) / size
    if name == "avedev":
        return sum(w * abs(x - mean) for x, w in pairs) / size
    dev = sum(w * (x - mean) ** 2 for x, w in pairs)
    least = {"skew": 3, "kurt": 4, "skew.p": 1}[name]
    if size < least:
        return ExcelError.DIV0
    sd = math.sqrt(dev / (size if name == "skew.p" else size - 1))
    if sd == 0:
        return ExcelError.DIV0
    power = 4 if name == "kurt" else 3
    moment = sum(w * ((x - mean) / sd) ** power for x, w in pairs)
    if name == "skew.p":
        return moment / size
    if name == "skew":
        return size / ((size - 1) * (size - 2)) * moment
    factor = size * (size + 1) / ((size - 1) * (size - 2) * (size - 3))
    return factor * moment - 3 * (size - 1) ** 2 / ((size - 2) * (size - 3))


def _criteria_range_positions(name: str, n: int) -> list[int]:
    """Argument positions of a criteria function that hold ranges, not criteria."""
    if name in ("countif", "sumif", "averageif"):
        return [i for i in (0, 2) if i < n]
    if name == "countifs":
        return list(range(0, n, 2))
    return [0, *range(1, n, 2)]  # SUMIFS, AVERAGEIFS, MAXIFS, MINIFS


def _call_value(name_lower: str, fn: Any, args: list[Any]) -> Any:
    """Apply a value function: error short-circuits, then the call itself."""
    _, coerce = _param_info(name_lower, fn)
    if name_lower not in _ERROR_AWARE_FUNCS:
        if name_lower not in _CRITERIA_FUNCS:
            # Left to right, as Excel: `FLOOR("", 1/0)` fails on its "" first.
            toolpak = name_lower in _TOOLPAK_FUNCS
            basis = _TOOLPAK_BASIS_FIRST.get(name_lower, len(args))
            if basis < len(args):
                err = _basis_error(args[basis])
                if err is not None:
                    return err
            bad_date = False
            for i, a in enumerate(args):
                if isinstance(a, ExcelError):
                    return ExcelError.NUM if bad_date else a
                if toolpak and i not in _TOOLPAK_LOGICAL_ARGS.get(name_lower, ()):
                    if isinstance(a, bool) or (_is_vec(a) and any(type(x) is bool for x in a.data)):
                        return ExcelError.NUM if bad_date else ExcelError.VALUE
                    if i == 0 and name_lower in _TOOLPAK_DATE_FIRST:
                        d = _to_number(a) if isinstance(a, str) else a
                        bad_date = isinstance(d, (int, float)) and not 0 <= d <= _LAST_SERIAL
                kind = coerce[i] if i < len(coerce) else None
                if kind and isinstance(a, str):
                    n = _to_bool(a) if kind == "bool" else _to_number(a)
                    if isinstance(n, ExcelError):
                        return ExcelError.NUM if bad_date else n
        if name_lower not in _ARRAY_ERROR_TOLERANT_FUNCS:
            err = _first_array_error(args)
            if err:
                return err
    for i, a in enumerate(args[: len(coerce)]):
        kind = coerce[i]
        if not kind:
            continue
        if isinstance(a, str):
            n = _to_bool(a) if kind == "bool" else _to_number(a)
            if isinstance(n, ExcelError):
                return n
            args = [*args[:i], n, *args[i + 1 :]]
        elif a is None and kind in _BLANK:
            args = [*args[:i], _BLANK[kind], *args[i + 1 :]]
    try:
        return fn(*args)
    except ZeroDivisionError:
        return ExcelError.DIV0
    except (ValueError, OverflowError, ArithmeticError):
        return ExcelError.NUM
    except (TypeError, AttributeError):
        return ExcelError.VALUE


def _basis_error(b: Any) -> ExcelError | None:
    """The error a day-count basis gives on its own: #VALUE! for a logical or
    text, #NUM! outside 0..4. None for a valid or blank basis."""
    if isinstance(b, ExcelError):
        return b
    if isinstance(b, bool):
        return ExcelError.VALUE
    n = _to_number(b) if isinstance(b, str) else b
    if isinstance(n, ExcelError):
        return n
    if isinstance(n, (int, float)) and not 0 <= int(n) <= 4:
        return ExcelError.NUM
    return None


def _first_array_error(args: list[Any]) -> ExcelError | None:
    for a in args:
        if _is_vec(a):
            err: ExcelError | None = a.first_error()
            if err:
                return err
    return None


def _eval_pycall(node: PyCall, env: Env) -> Any:
    fn = env.py_registry.get(node.name)
    if fn is None:
        return ExcelError.NAME
    args = [_eval(a, env) for a in node.args]
    err = first_error(*args) or _first_array_error(args)
    if err:
        return err
    try:
        return fn(*args)
    except ZeroDivisionError:
        return ExcelError.DIV0
    except (ValueError, OverflowError, ArithmeticError):
        return ExcelError.NUM
    except Exception:
        return ExcelError.VALUE


def _eval_binop(node: BinOp, env: Env) -> Any:
    # `A1+A2+...+A1000` nests 1000 deep on the left; walk that spine in a loop
    # so its length costs no recursion. Operands still evaluate left to right.
    spine = [node]
    while type(spine[-1].left) is BinOp:
        spine.append(spine[-1].left)
    acc = _eval(spine[-1].left, env)
    for n in reversed(spine):
        acc = _binop_value(n, acc, _eval(n.right, env), env)
    return acc


def _intersect(v: Any, env: Env) -> Any:
    """Excel's implicit intersection: the cell of range ``v`` on the formula's
    row (one column) or column (one row); #VALUE! when there is none. Any
    value not read from a range passes through."""
    origin = getattr(v, "origin", None)
    if origin is None or env.current_cell is None:
        return v
    rows, cols = v.full or v.shape
    if rows == 1 and cols == 1:
        return v.data[0]
    c, r = env.current_cell
    if cols == 1:
        i = r - origin[2]
    elif rows == 1:
        i = c - origin[1]
    else:
        return ExcelError.VALUE
    if not 0 <= i < rows * cols:
        return ExcelError.VALUE
    return v.data[i] if i < len(v.data) else None  # past the used extent: blank


# Varargs that each take one value, so a legacy formula intersects a range
# passed to them: CONCATENATE(A1:A3,"!") in B2 joins A2.
_SCALAR_VARARGS = frozenset({"concatenate"})


def _scalar_context(env: Env) -> bool:
    return env.legacy and not env.array_depth


def _legacy_result(v: Any, env: Env) -> Any:
    """A legacy formula's result: one value, as Excel shows it."""
    v = _deref(v, env)
    if isinstance(v, (int, float, str)) or v is None:
        return v
    v = _intersect(v, env)
    if _is_vec(v):
        data = _vec_data(v)
        return data[0] if data else ExcelError.CALC
    return v


def _cse_result(v: Any, env: Env, rows: int, cols: int) -> Any:
    """A legacy array formula's result over its fixed ``rows`` x ``cols`` range.

    As Excel fills one: a single value repeats, a one-row or one-column array
    repeats along the other axis, and a cell past the array is #N/A.
    """
    if rows * cols > MAX_ARRAY_CELLS:
        return explain(ExcelError.NUM, f"array range over {MAX_ARRAY_CELLS} cells")
    v = _deref(v, env)
    if _is_vec(v):
        data = _vec_data(v)
        if not data:
            return ExcelError.CALC
        vr, vc = _vec_shape(v)
    else:
        data, vr, vc = [v], 1, 1
    out = []
    for r in range(rows):
        for c in range(cols):
            i, j = (0 if vr == 1 else r), (0 if vc == 1 else c)
            out.append(data[i * vc + j] if i < vr and j < vc else ExcelError.NA)
    return out[0] if rows * cols == 1 else _make_vec(out, cols=cols)


# Functions whose arguments Excel evaluates as arrays even in a legacy
# formula, so `SUMPRODUCT(A1:A3*B1:B3)` needs no Ctrl+Shift+Enter.
LEGACY_ARRAY_FUNCS = frozenset(
    {
        "sumproduct",
        "mmult",
        "mdeterm",
        "minverse",
        "transpose",
        "frequency",
        "linest",
        "logest",
        "trend",
        "growth",
        "index",
        "lookup",
        "match",
        "aggregate",
    }
)


def _binop_value(node: BinOp, a: Any, b: Any, env: Env) -> Any:
    if type(a) is float and type(b) is float:
        op = _BINOP.get(node.op)
        return _compare(node.op, a, b) if op is None else op(a, b)
    if _scalar_context(env):
        a, b = _intersect(_deref(a, env), env), _intersect(_deref(b, env), env)
    op = _BINOP.get(node.op)  # None for a comparison
    # Two floats: no Reference to materialise and no array to broadcast over.
    if type(a) is float and type(b) is float:
        return _compare(node.op, a, b) if op is None else op(a, b)
    a = _deref(a, env)
    b = _deref(b, env)
    if op is None:
        return _vec_apply2(lambda x, y: _compare(node.op, x, y), a, b)
    return _vec_apply2(op, a, b)


def _eval_unary(node: UnaryOp, env: Env) -> Any:
    v = _deref(_eval(node.operand, env), env)
    if _scalar_context(env):
        v = _intersect(v, env)
    if isinstance(v, ExcelError):
        return v
    if node.op == "+":
        # Unary plus changes nothing, as in Excel: `+TRUE` is TRUE, `+"3"` text.
        return _vec_apply1(lambda x: 0.0 if x is None else x, v)

    # minus
    def neg(x: Any) -> Any:
        n = _to_number(x)
        return n if isinstance(n, ExcelError) else -n

    return _vec_apply1(neg, v)


def _eval_percent(node: Percent, env: Env) -> Any:
    v = _deref(_eval(node.operand, env), env)
    if _scalar_context(env):
        v = _intersect(v, env)
    if isinstance(v, ExcelError):
        return v

    def pct(x: Any) -> Any:
        n = _to_number(x)
        return n if isinstance(n, ExcelError) else n / 100.0

    return _vec_apply1(pct, v)


# Node classes have no subclasses, so `_eval` dispatches on the exact type.
_EVAL: dict[type, Callable[[Any, Env], Any]] = {
    Number: _eval_value,
    String: _eval_value,
    Bool: _eval_value,
    ErrorLit: lambda node, env: node.error,
    Missing: lambda node, env: None,  # blank, as an empty cell reads
    ArrayLit: _eval_array,
    CellRef: _eval_cell,
    RangeRef: _eval_range,
    RangeOp: lambda node, env: _eval_rangeop(node, env),
    StructRef: lambda node, env: env.table_ref(node, env.current_sheet, env.current_cell),
    Ref3D: _eval_ref3d,
    SpillRef: _eval_spill,
    Name: _eval_name,
    Call: _eval_call,
    Apply: _eval_apply,
    PyCall: _eval_pycall,
    BinOp: _eval_binop,
    UnaryOp: _eval_unary,
    Percent: _eval_percent,
}
